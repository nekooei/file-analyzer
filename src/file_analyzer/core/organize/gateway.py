"""OpenAI-compatible chat completions via urllib. The API key stays out of errors."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from file_analyzer.core.organize.errors import OrganizeError, redact, snip

_READ_LIMIT = 1_000_000
UrlOpen = Callable[..., Any]

_SYSTEM = (
    "You sort files into folders. Reply with one JSON object and no other text. "
    'Shape: {"summary": string, "rules": [{"extensions": [string], '
    '"destination": string, "reason": string}]}. '
    "extensions are lowercase and have no dot. "
    "destination is a relative folder that uses forward slashes. "
    "The only placeholders are {year}, {month}, {ext}, and {stem}. "
    "Do not use an absolute path, a drive letter, or '..'. "
    "Rules are applied in order and the first matching extension wins. "
    "Use only extensions that appear in the inventory."
)


@dataclass(frozen=True, slots=True)
class GatewayConfig:
    url: str
    api_key: str
    model: str

    def __repr__(self) -> str:
        return f"GatewayConfig(url={self.url!r}, model={self.model!r})"


class GatewayError(OrganizeError):
    def __init__(self, status: int, detail: str) -> None:
        self.status = status
        cleaned = detail.strip()
        if status:
            message = f"HTTP {status}: {cleaned}" if cleaned else f"HTTP {status}"
        else:
            message = cleaned or "could not reach the gateway"
        super().__init__(message)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> Request | None:
        del newurl
        raise HTTPError(req.full_url, code, msg, headers, fp)  # type: ignore[arg-type]


def chat_completions_url(base: str) -> str:
    """Resolve a gateway base, a ``/v1`` URL, or a full chat-completions URL."""
    text = base.strip()
    if not text:
        raise OrganizeError("gateway URL is empty")
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise OrganizeError("gateway URL must start with http:// or https://")
    path = parts.path.rstrip("/")
    if path.endswith("/chat/completions"):
        resolved = path
    elif path.endswith("/v1"):
        resolved = path + "/chat/completions"
    else:
        resolved = path + "/v1/chat/completions"
    return urlunsplit((parts.scheme, parts.netloc, resolved, parts.query, ""))


def missing_gateway_settings(url: str, api_key: str | None, model: str) -> tuple[str, ...]:
    missing: list[str] = []
    if not url.strip():
        missing.append("a gateway URL")
    if not (api_key or "").strip():
        missing.append("an API key")
    if not model.strip():
        missing.append("a model name")
    return tuple(missing)


def test_gateway(
    config: GatewayConfig,
    *,
    timeout: float = 60.0,
    urlopen: UrlOpen | None = None,
) -> None:
    """One tiny chat completion. Raises ``GatewayError`` with the key removed."""
    _require_config(config)
    payload = post_chat(
        url=config.url,
        api_key=config.api_key,
        payload={
            "model": config.model,
            "temperature": 0,
            "max_tokens": 8,
            "messages": [{"role": "user", "content": "Reply with ok"}],
        },
        timeout=timeout,
        urlopen=urlopen,
    )
    assistant_content(payload)


def post_chat(
    *,
    url: str,
    api_key: str,
    payload: dict[str, object],
    timeout: float = 60.0,
    urlopen: UrlOpen | None = None,
) -> dict[str, object]:
    """POST a chat completion. Exceptions name the HTTP status and a redacted body."""
    endpoint = chat_completions_url(url)
    body = json.dumps(payload).encode("utf-8")
    request = Request(
        endpoint,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    opener = urlopen or _urlopen
    try:
        with opener(request, timeout=timeout) as response:
            status = _status(response)
            raw = _read_limited(response)
    except HTTPError as exc:
        detail = redact(_body_text(exc), api_key)
        raise GatewayError(int(exc.code), snip(detail)) from None
    except URLError as exc:
        reason = exc.reason
        if isinstance(reason, OSError):
            message = reason.strerror or "could not reach the gateway"
        else:
            message = str(reason)
        raise GatewayError(0, snip(redact(message, api_key))) from None
    except TimeoutError:
        raise GatewayError(0, "timed out") from None
    except OSError as exc:
        message = exc.strerror or "connection failed"
        raise GatewayError(0, snip(redact(message, api_key))) from None
    if status != 200:
        raise GatewayError(status, snip(redact(_decode(raw), api_key)))
    return _json_object(raw)


def _require_config(config: GatewayConfig) -> None:
    if missing_gateway_settings(config.url, config.api_key, config.model):
        raise OrganizeError("gateway settings are incomplete")


def _urlopen(request: Request, timeout: float) -> Any:
    opener = build_opener(_NoRedirect, HTTPHandler, HTTPSHandler)
    return opener.open(request, timeout=timeout)


def _status(response: Any) -> int:
    value = getattr(response, "status", None)
    if isinstance(value, int):
        return value
    code = response.getcode()
    return int(code) if isinstance(code, int) else 0


def _read_limited(response: Any) -> bytes:
    raw = response.read(_READ_LIMIT + 1)
    if not isinstance(raw, bytes):
        raise GatewayError(0, "response was not bytes")
    if len(raw) > _READ_LIMIT:
        raise GatewayError(0, "response is too large")
    return raw


def _body_text(exc: HTTPError) -> str:
    try:
        raw = exc.read(_READ_LIMIT)
    except OSError:
        return ""
    if not isinstance(raw, bytes):
        return ""
    return _decode(raw)


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _json_object(raw: bytes) -> dict[str, object]:
    try:
        loaded: object = json.loads(_decode(raw))
    except json.JSONDecodeError:
        raise GatewayError(200, "response was not JSON") from None
    if not isinstance(loaded, dict):
        raise GatewayError(200, "response was not a JSON object")
    result: dict[str, object] = {}
    for key, value in loaded.items():
        if isinstance(key, str):
            result[key] = value
    return result


def assistant_content(payload: dict[str, object]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise OrganizeError("response did not include a choice")
    first: object = choices[0]
    if not isinstance(first, dict):
        raise OrganizeError("response did not include a choice")
    message = first.get("message")
    if not isinstance(message, dict):
        raise OrganizeError("response did not include a message")
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content
    raise OrganizeError("response did not include message text")


def organization_messages(inventory_text: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": inventory_text},
    ]
