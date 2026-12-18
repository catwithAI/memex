"""OpenAI-compatible LLM client and multi-model router.

The router speaks the plain ``/chat/completions`` protocol over stdlib
``urllib`` so no extra dependency is required.  A ``transport`` callable can be
injected for unit tests, keeping the core logic network-free.
"""

from __future__ import annotations

import base64
import inspect
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Sequence

from .config import LLMConfig, LLMProfile

TRANSIENT_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
DEFAULT_RETRY_BASE_SEC = 0.2
MAX_RETRY_BACKOFF_SEC = 2.0


class LLMRouterError(RuntimeError):
    """Raised when every profile for a tier fails to produce a response."""

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors: list[str] = list(errors or [])


class LLMResponseError(RuntimeError):
    """Raised for malformed or unsuccessful single-profile responses."""


@dataclass(slots=True)
class LLMUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass(slots=True)
class LLMResponse:
    content: str
    parsed_json: dict[str, Any]
    profile_name: str = ""
    model: str = ""
    usage: LLMUsage = field(default_factory=LLMUsage)
    latency_ms: float = 0.0


# --------------------------------------------------------------------- helpers
def _chat_completions_url(base_url: str) -> str:
    """Derive the chat-completions URL from a user-supplied base URL."""
    base = (base_url or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _strip_code_fences(text: str) -> str:
    """Remove a leading/trailing Markdown code fence, if present."""
    text = text.strip()
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().endswith("```"):
        lines[-1] = lines[-1].strip()[: -len("```")]
    return "\n".join(lines).strip()


def _first_json_object(text: str) -> str | None:
    """Return the first balanced ``{...}`` block, respecting JSON strings."""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def parse_json_content(content: str) -> dict[str, Any]:
    """Parse JSON from model output, tolerating fences and surrounding prose."""
    text = _strip_code_fences(content or "")
    if not text:
        raise ValueError("empty model response")
    candidates: list[str] = [text]
    extracted = _first_json_object(text)
    if extracted is not None and extracted != text:
        candidates.append(extracted)
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            return value
        if isinstance(value, list) and value and isinstance(value[0], dict):
            # Be forgiving: some endpoints wrap the object in a one-item array.
            return value[0]
    raise ValueError("response did not contain a JSON object")


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _usage_from_body(body: Mapping[str, Any]) -> LLMUsage:
    raw = body.get("usage")
    if not isinstance(raw, Mapping):
        raw = {}
    prompt = _as_int(raw.get("prompt_tokens"))
    completion = _as_int(raw.get("completion_tokens"))
    total = _as_int(raw.get("total_tokens"), prompt + completion)
    return LLMUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
    )


def _message_content(body: Mapping[str, Any]) -> str:
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMResponseError("response has no choices")
    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise LLMResponseError("response choice is malformed")
    message = choice.get("message")
    content: Any = None
    if isinstance(message, Mapping):
        content = message.get("content")
    if content is None:
        content = choice.get("text")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping):
                parts.append(str(item.get("text") or ""))
            else:
                parts.append(str(item))
        content = "".join(parts)
    if not isinstance(content, str) or not content.strip():
        raise LLMResponseError("response has no textual content")
    return content


def _decode_body(raw: Any) -> dict[str, Any]:
    """Normalize a transport body into a parsed JSON object."""
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", "replace")
    elif isinstance(raw, str):
        text = raw
    else:
        raise LLMResponseError(f"unsupported response body type {type(raw)!r}")
    text = text.strip()
    if not text:
        raise LLMResponseError("empty response body")
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        # A transport may hand back just the model content; wrap it.
        return {"choices": [{"message": {"content": text}}]}
    if isinstance(value, Mapping):
        return dict(value)
    raise LLMResponseError("response body is not a JSON object")


def _http_post_json(
    url: str,
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout: float,
) -> tuple[int, str]:
    """POST ``payload`` and return ``(status, body_text)`` using stdlib urllib."""
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers=dict(headers),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200))
            body = response.read().decode("utf-8", "replace")
        return status, body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:  # pragma: no cover - defensive
            body = ""
        return int(exc.code), body


def _normalize_transport_result(result: Any) -> tuple[int, Any]:
    """Accept the common fake-transport return shapes."""
    status = 200
    body = result
    if isinstance(result, tuple) and len(result) >= 3:
        # http.client-style ``(status, headers, body)``.
        status = _as_int(result[0], 200)
        body = result[2]
    elif isinstance(result, tuple) and len(result) >= 2:
        status = _as_int(result[0], 200)
        body = result[1]
    elif isinstance(result, Mapping):
        if any(key in result for key in ("status", "status_code", "code")):
            status = _as_int(
                result.get("status", result.get("status_code", result.get("code"))),
                200,
            )
            if "body" in result:
                body = result["body"]
            elif "data" in result:
                body = result["data"]
            elif "text" in result:
                body = result["text"]
        else:
            status = 200
            body = result
    elif hasattr(result, "read"):
        status = _as_int(
            getattr(result, "status", getattr(result, "code", 200)), 200
        )
        body = result.read()
    return status, body


def _call_transport(
    transport: Callable[..., Any],
    url: str,
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout: float,
) -> Any:
    """Invoke a transport, adapting to its declared arity."""
    try:
        signature = inspect.signature(transport)
    except (TypeError, ValueError):
        return transport(url, payload, headers, timeout)

    params = list(signature.parameters.values())
    positional = [
        param
        for param in params
        if param.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(
        param.kind is inspect.Parameter.VAR_POSITIONAL for param in params
    )
    names = {param.name for param in positional}

    if has_varargs or len(positional) >= 4:
        return transport(url, payload, headers, timeout)
    if len(positional) == 3:
        if {"url", "payload", "headers"} <= names:
            return transport(url, payload, headers)
        return transport(payload, headers, timeout)
    if len(positional) == 2:
        return transport(payload, headers)
    if len(positional) == 1:
        return transport(payload)
    return transport()


# --------------------------------------------------------------------- router
class ModelRouter:
    """Route JSON-completion calls across ordered LLM profiles."""

    def __init__(
        self,
        llm_config: LLMConfig,
        env: Mapping[str, str] | None = None,
        transport: Callable[..., Any] | None = None,
    ) -> None:
        self.config = llm_config
        self.env = os.environ if env is None else env
        self._transport = transport

    # ------------------------------------------------------------ profiles
    def _usable(self, profile: LLMProfile | None) -> bool:
        if profile is None:
            return False
        if not (profile.base_url or "").strip() or not (profile.model or "").strip():
            return False
        return bool(profile.resolve_api_key(self.env))

    def available_profiles(self, tier: Literal["l1", "l2", "vlm"]) -> list[LLMProfile]:
        """Profiles for ``tier`` that have a URL, model and resolved API key."""
        if tier == "l1":
            names = self.config.l1_models
        elif tier == "l2":
            names = self.config.l2_models
        elif tier == "vlm":
            names = self.config.vlm_models
        else:
            return []
        selected: list[LLMProfile] = []
        seen: set[str] = set()
        for name in names:
            if name in seen:
                continue
            seen.add(name)
            profile = self.config.profiles.get(name)
            if self._usable(profile):
                selected.append(profile)  # type: ignore[arg-type]
        return selected

    # ----------------------------------------------------------- completion
    def complete_json(
        self,
        tier: Literal["l1", "l2", "vlm"],
        system_prompt: str,
        user_prompt: str,
        profile_override: str | None = None,
        temperature: float = 0.0,
        response_format: bool = True,
    ) -> LLMResponse:
        """Return a parsed JSON response from the first healthy profile."""
        return self._complete_content_json(
            tier=tier,
            system_prompt=system_prompt,
            user_content=user_prompt,
            profile_override=profile_override,
            temperature=temperature,
            response_format=response_format,
        )

    def complete_vision_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        image_paths: Sequence[str | Path],
        tier: Literal["vlm", "l1", "l2"] = "vlm",
        profile_override: str | None = None,
        temperature: float = 0.0,
        response_format: bool = True,
    ) -> LLMResponse:
        """Send text + JPEG/PNG screenshots as OpenAI-compatible multimodal content."""
        parts: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        for raw_path in image_paths:
            path = Path(raw_path)
            try:
                raw_bytes = path.read_bytes()
            except OSError:
                continue
            if not raw_bytes:
                continue
            mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
            encoded = base64.b64encode(raw_bytes).decode("ascii")
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{encoded}"},
                }
            )
        if len(parts) == 1:
            raise LLMResponseError("no readable images provided for vision request")
        return self._complete_content_json(
            tier=tier,
            system_prompt=system_prompt,
            user_content=parts,
            profile_override=profile_override,
            temperature=temperature,
            response_format=response_format,
        )

    def _complete_content_json(
        self,
        *,
        tier: Literal["l1", "l2", "vlm"],
        system_prompt: str,
        user_content: Any,
        profile_override: str | None = None,
        temperature: float = 0.0,
        response_format: bool = True,
    ) -> LLMResponse:
        errors: list[str] = []
        if profile_override:
            profile = self.config.profiles.get(profile_override)
            if profile is None:
                raise LLMRouterError(
                    f"unknown LLM profile {profile_override!r}",
                    [f"{profile_override}: profile not found"],
                )
            if not self._usable(profile):
                raise LLMRouterError(
                    f"LLM profile {profile_override!r} is not configured",
                    [f"{profile_override}: missing base_url/model/api_key"],
                )
            profiles = [profile]
        else:
            if tier not in ("l1", "l2", "vlm"):
                raise ValueError(f"unknown model tier {tier!r}")
            profiles = self.available_profiles(tier)
            if not profiles:
                raise LLMRouterError(
                    f"no configured LLM profiles for tier {tier!r}", errors
                )

        for profile in profiles:
            try:
                return self._complete_with_profile(
                    profile,
                    system_prompt=system_prompt,
                    user_prompt=user_content,
                    temperature=temperature,
                    response_format=response_format,
                )
            except Exception as exc:  # network, HTTP, parsing, schema...
                errors.append(f"{profile.name}: {exc}")

        raise LLMRouterError(
            "all LLM profiles failed: " + "; ".join(errors), errors
        )

    # -------------------------------------------------------------- internal
    def _complete_with_profile(
        self,
        profile: LLMProfile,
        *,
        system_prompt: str,
        user_prompt: Any,
        temperature: float,
        response_format: bool,
    ) -> LLMResponse:
        api_key = profile.resolve_api_key(self.env)
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        for key, value in (profile.extra_headers or {}).items():
            if key:
                headers[str(key)] = str(value)

        url = _chat_completions_url(profile.base_url)
        timeout = profile.timeout or self.config.default_timeout
        max_attempts = max(0, int(profile.max_retries)) + 1
        use_response_format = bool(response_format)
        attempts = 0
        started = time.monotonic()

        while True:
            payload: dict[str, Any] = {
                "model": profile.model,
                "temperature": temperature,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            if use_response_format:
                payload["response_format"] = {"type": "json_object"}

            try:
                status, raw_body = self._invoke(
                    url, payload, headers, float(timeout)
                )
            except urllib.error.HTTPError as exc:
                code = _as_int(exc.code, 500)
                if code == 400 and use_response_format:
                    use_response_format = False
                    continue
                if code in TRANSIENT_STATUS and attempts + 1 < max_attempts:
                    attempts += 1
                    self._backoff(attempts)
                    continue
                raise LLMResponseError(
                    f"HTTP {code}: {getattr(exc, 'reason', exc)}"
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                attempts += 1
                if attempts < max_attempts:
                    self._backoff(attempts)
                    continue
                raise LLMResponseError(f"network error: {exc}") from exc

            status = _as_int(status, 200)

            # Some OpenAI-compatible servers reject response_format outright.
            if status == 400 and use_response_format:
                use_response_format = False
                continue

            if status in TRANSIENT_STATUS and attempts + 1 < max_attempts:
                attempts += 1
                self._backoff(attempts)
                continue

            if status >= 400:
                preview = str(raw_body)[:300]
                raise LLMResponseError(f"HTTP {status}: {preview}")

            body = _decode_body(raw_body)
            content = _message_content(body)
            parsed = parse_json_content(content)
            latency_ms = (time.monotonic() - started) * 1000.0
            return LLMResponse(
                content=content,
                parsed_json=parsed,
                profile_name=profile.name,
                model=profile.model,
                usage=_usage_from_body(body),
                latency_ms=latency_ms,
            )

    def _invoke(
        self,
        url: str,
        payload: Mapping[str, Any],
        headers: Mapping[str, str],
        timeout: float,
    ) -> tuple[int, Any]:
        if self._transport is None:
            return _http_post_json(url, payload, headers, timeout)
        result = _call_transport(self._transport, url, payload, headers, timeout)
        return _normalize_transport_result(result)

    @staticmethod
    def _backoff(attempt: int) -> None:
        delay = min(
            MAX_RETRY_BACKOFF_SEC,
            DEFAULT_RETRY_BASE_SEC * (2 ** max(0, attempt - 1)),
        )
        time.sleep(delay)