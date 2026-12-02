"""Errors for AI organization. Messages must never carry an API key."""

from __future__ import annotations

from urllib.parse import quote


class OrganizeError(Exception):
    """Inventory, the gateway response, or the move plan could not be used."""


def redact(text: str, secret: str | None) -> str:
    """Replace *secret* so a gateway body can be shown."""
    if not text or not secret:
        return text
    cleaned = text.replace(secret, "[redacted]")
    encoded = quote(secret, safe="")
    if encoded and encoded != secret:
        cleaned = cleaned.replace(encoded, "[redacted]")
    return cleaned


def snip(text: str, limit: int = 400) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "…"
