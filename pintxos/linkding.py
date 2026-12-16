"""Small client for the Linkding bookmark manager's REST API.

Two operations: look a bookmark up by its URL, and update it. Every failure raises
LinkdingError; its message is short and never contains the access token.
"""

from __future__ import annotations

from urllib.parse import quote, urlsplit

import httpx

from pintxos.config import get_setting

# Seconds. The look-up makes Linkding fetch the page's metadata, which can take a while.
TIMEOUT = 30.0


class LinkdingError(Exception):
    """A Linkding call failed. `status` is the HTTP status, None for a transport failure."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _settings() -> tuple[str, str]:
    url = (get_setting("LINKDING_URL") or "").strip()
    token = (get_setting("LINKDING_API_TOKEN") or "").strip()
    return url, token


def configured() -> bool:
    """True only when both the address and the token resolve to non-empty values."""
    url, token = _settings()
    return bool(url and token)


def valid_address(address: str) -> bool:
    """True when `address` is an http(s) URL with a host."""
    try:
        parts = urlsplit(address)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def _transport_reason(e: httpx.HTTPError) -> str:
    # fixed phrases only: the text of a transport error could echo the URL or headers
    if isinstance(e, httpx.TimeoutException):
        return "timed out"
    if isinstance(e, httpx.ConnectError):
        return "could not connect"
    return "network error"


def _request(
    method: str,
    path: str,
    *,
    json: dict | None = None,
    parse_json: bool = True,
    transport: httpx.BaseTransport | None = None,
) -> tuple[object, int]:
    base, token = _settings()
    if not (base and token):
        raise LinkdingError("Linkding is not configured")
    if not valid_address(base):
        raise LinkdingError("Linkding address is not valid")
    url = base.rstrip("/") + path
    try:
        with httpx.Client(timeout=TIMEOUT, transport=transport) as client:
            response = client.request(
                method, url, json=json, headers={"Authorization": f"Token {token}"}
            )
    except (httpx.InvalidURL, httpx.UnsupportedProtocol, ValueError):
        raise LinkdingError("Linkding address is not valid") from None
    except httpx.HTTPError as e:
        raise LinkdingError(f"Linkding unreachable: {_transport_reason(e)}") from None
    if not 200 <= response.status_code < 300:
        raise LinkdingError(f"Linkding answered {response.status_code}", response.status_code)
    if not parse_json:
        return None, response.status_code
    try:
        return response.json(), response.status_code
    except ValueError:
        raise LinkdingError(
            "Linkding sent an unreadable answer (is the address right?)", response.status_code
        ) from None


def find_bookmark(url: str, *, transport: httpx.BaseTransport | None = None) -> dict | None:
    """The bookmark saved for `url` (a dict with id, title, description, notes, tag_names,
    is_archived), or None when Linkding has none."""
    data, status = _request(
        "GET", f"/api/bookmarks/check/?url={quote(url, safe='')}", transport=transport
    )
    if not isinstance(data, dict) or "bookmark" not in data:
        raise LinkdingError("Linkding sent an unexpected answer", status)
    bookmark = data["bookmark"]
    if bookmark is None:
        return None
    if not isinstance(bookmark, dict) or "id" not in bookmark:
        raise LinkdingError("Linkding sent an unexpected answer", status)
    return bookmark


def update_bookmark(
    bookmark_id: int,
    *,
    title: str,
    description: str,
    notes: str,
    tag_names: list[str],
    transport: httpx.BaseTransport | None = None,
) -> None:
    """Overwrite title, description, notes and tags of one bookmark."""
    _request(
        "PATCH",
        f"/api/bookmarks/{int(bookmark_id)}/",
        json={
            "title": title,
            "description": description,
            "notes": notes,
            "tag_names": tag_names,
        },
        parse_json=False,
        transport=transport,
    )
