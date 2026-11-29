"""Claude implementation (Anthropic Python SDK)."""

from __future__ import annotations

import json
import logging
from typing import Any

import anthropic

from eventscout.config import ClaudeConfig, Home
from eventscout.llm.base import LLM, LLMError, LLMUnavailable

log = logging.getLogger(__name__)

_FALLBACK_BETA = "server-side-fallback-2026-07-01"


def key_hint(key: str | None) -> str:
    """What's visibly wrong with a rejected key, if anything. Never includes any of the key."""
    key = key or ""
    if key[:1] in "\"'" and key:
        return " It's wrapped in quotes; the secret file should hold only the key."
    if any(c.isspace() for c in key):
        return " It has a space or line break in it; the secret file should hold only the key."
    if key.startswith("ANTHROPIC_API_KEY="):
        return " It starts with ANTHROPIC_API_KEY=; the secret file should hold only the key."
    if key.startswith("sk-ant-oat"):
        return " It's a login token, not an API key; create a key in the Claude Console."
    if key.startswith("sk-ant-admin"):
        return " It's an admin key, which can't call models; create a regular API key."
    if not key.startswith("sk-ant-"):
        return " It doesn't look like an Anthropic key (those start with sk-ant-)."
    return " It looks like a key, so it may have been disabled, deleted or cut short; check it in the Claude Console."


class ClaudeLLM(LLM):
    name = "claude"
    supports_web_search = True

    def __init__(self, cfg: ClaudeConfig, home: Home):
        super().__init__()
        self.cfg = cfg
        self.home = home
        # Credentials resolve from ANTHROPIC_API_KEY (or an `ant auth login` profile).
        self.client = anthropic.Anthropic(max_retries=4)

    def _wrap(self, exc: Exception) -> LLMError:
        if isinstance(exc, anthropic.AuthenticationError):
            return LLMUnavailable("Anthropic rejected the API key (401 invalid key)." + key_hint(self.client.api_key))
        if isinstance(exc, anthropic.APIStatusError):
            detail = exc.body.get("error", {}).get("message") if isinstance(exc.body, dict) else None
            message = f"Claude API error {exc.status_code}: {detail or exc.message}"
            # 402 billing, 403 permission, 404 unknown model, 429 rate limit, 5xx outage; no credit can also be a 400.
            down = exc.status_code in (402, 403, 404, 429) or exc.status_code >= 500 or "credit balance" in message
            return (LLMUnavailable if down else LLMError)(message)
        if isinstance(exc, anthropic.APIConnectionError):
            return LLMUnavailable(f"Claude connection error: {exc}")
        if isinstance(exc, TypeError) and "authentication" in str(exc):
            return LLMUnavailable("no Anthropic credentials: set ANTHROPIC_API_KEY")
        return LLMError(f"Claude error: {type(exc).__name__}: {exc}")

    def _common(self, effort: str, model: str | None = None) -> dict[str, Any]:
        model = model or self.cfg.model
        kwargs: dict[str, Any] = {"model": model, "output_config": {"effort": effort}}
        if self.cfg.fallbacks and "haiku" not in model:  # Haiku has no server-side fallback
            kwargs["betas"] = [_FALLBACK_BETA]
            kwargs["fallbacks"] = self.cfg.fallbacks
        return kwargs

    def _record(self, resp: Any, task: str) -> None:
        u = resp.usage
        searches = 0
        stu = getattr(u, "server_tool_use", None)
        if stu is not None:
            searches = getattr(stu, "web_search_requests", 0) or 0
        self.usage.add(
            task=task,
            inp=u.input_tokens or 0,
            out=u.output_tokens or 0,
            cache_read=getattr(u, "cache_read_input_tokens", 0) or 0,
            cache_write=getattr(u, "cache_creation_input_tokens", 0) or 0,
            searches=searches,
        )

    @staticmethod
    def _check(resp: Any) -> None:
        if resp.stop_reason == "refusal":
            details = getattr(resp, "stop_details", None)
            raise LLMError(f"Claude declined the request ({getattr(details, 'category', None)})")
        if resp.stop_reason == "max_tokens":
            raise LLMError("Claude response hit max_tokens (output truncated)")

    def json(self, *, system: str, user: str, schema: dict, task: str) -> dict:
        effort = {
            "extract": self.cfg.effort_extract,
            "enrich": self.cfg.effort_extract,
            "score": self.cfg.effort_score,
            "discover": self.cfg.effort_discover,
        }.get(task, "medium")
        model = {"extract": self.cfg.model_extract, "enrich": self.cfg.model_extract,
                 "score": self.cfg.model_score}.get(task)
        kwargs = self._common(effort, model)
        kwargs["output_config"]["format"] = {"type": "json_schema", "schema": schema}
        try:
            with self.client.beta.messages.stream(
                max_tokens=32000,
                # The system prompt is stable across calls, so cache it.
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user}],
                **kwargs,
            ) as stream:
                resp = stream.get_final_message()
        except (anthropic.AnthropicError, TypeError) as exc:
            raise self._wrap(exc) from exc
        self._record(resp, task)
        self._check(resp)
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if text is None:
            raise LLMError("Claude returned no text block")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError(f"Claude returned invalid JSON: {exc}") from exc

    def research(self, *, system: str, user: str) -> str:
        tools = [{
            "type": "web_search_20260209",
            "name": "web_search",
            "max_uses": self.cfg.max_web_searches,
            "user_location": {
                "type": "approximate",
                "city": self.home.city,
                "region": self.home.region,
                "country": self.home.country,
                "timezone": self.home.timezone,
            },
        }]
        messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
        texts: list[str] = []
        found_urls: list[str] = []
        for _ in range(6):  # pause_turn continuations
            try:
                with self.client.beta.messages.stream(
                    max_tokens=32000,
                    system=system,
                    messages=messages,
                    tools=tools,
                    **self._common(self.cfg.effort_discover),
                ) as stream:
                    resp = stream.get_final_message()
            except (anthropic.AnthropicError, TypeError) as exc:
                raise self._wrap(exc) from exc
            self._record(resp, "discover")
            if resp.stop_reason == "refusal":
                self._check(resp)
            for block in resp.content:
                if block.type == "text":
                    texts.append(block.text)
                elif block.type == "web_search_tool_result" and isinstance(block.content, list):
                    found_urls.extend(r.url for r in block.content if getattr(r, "url", None))
            if resp.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": resp.content})
                continue
            break
        report = "\n".join(texts)
        if found_urls:
            report += "\n\nAll URLs seen in search results:\n" + "\n".join(dict.fromkeys(found_urls))
        return report
