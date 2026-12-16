"""Small client for the Linkding bookmark manager's REST API.

Two operations: look a bookmark up by its URL, and update it. Every failure raises
LinkdingError; its message is short and never contains the access token.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from urllib.parse import quote, urlsplit

import httpx

from pintxos.config import get_setting
from pintxos.db import db

log = logging.getLogger(__name__)

# Seconds. The look-up makes Linkding fetch the page's metadata, which can take a while.
TIMEOUT = 30.0

# ponytail: look-ups per pass; a big backlog (e.g. right after switching the option on)
# drains over several polls instead of one very long pass.
MAX_LOOKUPS_PER_PASS = 25
TITLE_MAX = 512
# Characters of the notes field (original title + full text); the rest of the text is cut.
NOTES_MAX = 200_000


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


def _title(item) -> str | None:
    """The title to write, or None when the bookmark's current title should stay."""
    return (item["headline"] or "").strip()[:TITLE_MAX] or (
        (item["original_title"] or "").strip()[:TITLE_MAX] or None
    )


def _notes(item) -> str:
    parts = [p for p in ((item["original_title"] or "").strip(), item["text"] or "") if p]
    return "\n\n".join(parts)[:NOTES_MAX]


def _fingerprint(item) -> str:
    payload = [_title(item), item["summary"], _notes(item), item["topic"]]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def _store(item_id: int, fingerprint: str) -> None:
    with db() as conn:
        conn.execute("UPDATE items SET linkding_sync = ? WHERE id = ?", (fingerprint, item_id))


def _set_error(feed_id: int, message: str | None) -> None:
    with db() as conn:
        conn.execute("UPDATE feeds SET linkding_error = ? WHERE id = ?", (message, feed_id))


def _write_item(item, *, transport) -> bool:
    """Look up and update one item's bookmark. True when written, False when skipped."""
    bookmark = find_bookmark(item["link"], transport=transport) if item["link"] else None
    if bookmark is None or bookmark.get("is_archived"):
        return False
    tags = list(bookmark.get("tag_names") or [])
    topic = item["topic"]
    if topic and topic.lower() not in {t.lower() for t in tags}:
        tags.append(topic)
    update_bookmark(
        bookmark["id"],
        title=_title(item) or bookmark.get("title") or "",
        description=item["summary"] or "",
        notes=_notes(item),
        tag_names=tags,
        transport=transport,
    )
    return True


def sync_feed(
    feed_id: int,
    *,
    transport: httpx.BaseTransport | None = None,
    on_work: Callable[[], None] | None = None,
) -> None:
    """Write summarized items of `feed_id` back to their Linkding bookmarks.

    Driven by stored state: an item is pending when the fingerprint of what would be written
    differs from items.linkding_sync. Never raises; failures go to feeds.linkding_error.
    `on_work`, if given, is called once just before the first look-up, and only when there
    is something to write (so callers can show a status for a pass that does work).
    """
    try:
        _sync_feed(feed_id, transport, on_work)
    except Exception:
        log.exception("linkding write-back for feed %s failed", feed_id)


def _sync_feed(
    feed_id: int,
    transport: httpx.BaseTransport | None,
    on_work: Callable[[], None] | None = None,
) -> None:
    if not configured():
        return
    with db() as conn:
        feed = conn.execute(
            "SELECT linkding_writeback FROM feeds WHERE id = ?", (feed_id,)
        ).fetchone()
        if feed is None or feed["linkding_writeback"] != 1:
            return
        rows = conn.execute(
            "SELECT id, link, original_title, headline, summary, text, topic, linkding_sync"
            " FROM items WHERE feed_id = ? AND summary IS NOT NULL AND fallback = 0"
            " ORDER BY COALESCE(published_at, '') DESC, id DESC",
            (feed_id,),
        ).fetchall()
    # no transaction is open below: look-ups can take seconds
    pending = []
    for row in rows:
        fingerprint = _fingerprint(row)
        if fingerprint != row["linkding_sync"]:
            pending.append((row, fingerprint))
    if pending and on_work is not None:
        on_work()
    written = skipped = failed = 0
    error: str | None = None
    for row, fingerprint in pending[:MAX_LOOKUPS_PER_PASS]:
        try:
            if _write_item(row, transport=transport):
                written += 1
            else:
                skipped += 1
            _store(row["id"], fingerprint)
        except LinkdingError as e:
            failed += 1
            error = str(e)
            if e.status in (None, 401, 403):
                break
        except Exception:
            log.exception("linkding write-back of item %s failed", row["id"])
            failed += 1
            error = "Linkding write-back failed unexpectedly"
    _set_error(feed_id, error)
    log.info(
        "linkding write-back feed %s: %d written, %d skipped, %d failed",
        feed_id,
        written,
        skipped,
        failed,
    )
