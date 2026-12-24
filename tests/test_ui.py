"""Tests for the web UI: feed list/add/delete, poll now, settings."""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

import pintxos
import pintxos.app as app_module
from pintxos import feedstats, llm, poll, topics
from pintxos.app import app
from pintxos.config import data_dir, get_setting
from pintxos.cookies import cookie_path, load_jar
from pintxos.db import db, now as db_now

from conftest import FUTURE_EXPIRY, write_cookies


def test_add_feed_appears_in_list(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        resp = c.post(
            "/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/"

        page = c.get("/").text
        assert "/feeds/1.xml" in page


def test_index_shows_feed_count_in_heading(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        page = c.get("/").text
        assert '<h1>Feeds (<span id="feed-count">0</span>)</h1>' in page

        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text
        assert '<h1>Feeds (<span id="feed-count">1</span>)</h1>' in page


def test_index_rows_open_feed_on_click(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text
    assert "pintxosOpenFeedRow" in page
    assert 'document.addEventListener("click", pintxosOpenFeedRow)' in page
    row = page[page.index('<tr id="feed-1"'):]
    assert 'data-feed-id="1"' in row[: row.index(">")]


def test_index_pause_banner_absent_when_not_paused(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        page = c.get("/").text
    assert 'role="alert"' not in page
    assert "needs attention" not in page


def test_index_pause_banner_shown_when_paused(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with db() as conn:
        conn.executemany(
            "INSERT INTO settings(key, value) VALUES (?, ?)",
            [
                ("PINTXOS_PAUSED_UNTIL", "2026-09-11T09:00:00+00:00"),
                ("PINTXOS_PAUSED_SINCE", "2026-09-11T08:15:00+00:00"),
                ("PINTXOS_PAUSED_ERROR", "credit: OpenRouter HTTP 402: insufficient credit"),
            ],
        )
    with TestClient(app) as c:
        page = c.get("/").text
    assert 'class="error" role="alert"' in page
    assert "Pintxøs has stopped summarizing: your AI account needs attention." in page
    assert "2026-09-11 08:15 UTC" in page
    assert "Your AI provider reports that there is no credit left." in page
    assert 'href="/settings"' in page


def test_index_search_box_has_no_match_row_and_non_url_input(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        page = c.get("/").text
        assert "No feeds match." in page
        assert 'type="url"' not in page
        assert 'id="feed-search"' in page
        assert 'name="url"' in page
        assert "required" not in page.split('id="feed-search"')[1].split(">")[0]


def test_index_add_button_starts_disabled(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        page = c.get("/").text
        form = page.split('<form class="add-form"')[1].split("</form>")[0]
        button = [line for line in form.split("<button") if "submit" in line][0]
        assert "disabled" in button


def test_add_feed_triggers_exactly_one_poll(monkeypatch):
    calls = []
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: calls.append(feed_id))
    with TestClient(app) as c:
        resp = c.post(
            "/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False
        )
        assert resp.status_code == 303
    assert calls == [1]


def test_add_feed_invalid_url_rejected(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        resp = c.post("/feeds", data={"url": "ftp://nope"}, follow_redirects=False)
        assert resp.status_code == 303
        assert "err=" in resp.headers["location"]


def test_add_feed_duplicate_rejected(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False
        )
        assert resp.status_code == 303
        assert "err=" in resp.headers["location"]

        page = c.get("/").text
        assert page.count("/feeds/1/poll") == 1  # only one feed row, not two


def test_delete_feed_removes_it(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post("/feeds/1/delete", follow_redirects=False)
        assert resp.status_code == 303

        page = c.get("/").text
        assert "/feeds/1.xml" not in page


def test_poll_now_returns_303(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post("/feeds/1/poll", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/"


def test_poll_now_via_fetch_returns_204(monkeypatch):
    calls = []
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: calls.append(feed_id))
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1/poll",
            headers={"X-Requested-With": "fetch"},
            follow_redirects=False,
        )
        assert resp.status_code == 204
        assert resp.text == ""
        assert calls == [1, 1]  # once from adding the feed, once from "Poll now"


def test_status_endpoint_returns_poll_status(monkeypatch):
    monkeypatch.setattr(app_module, "poll_status", {1: "Summarizing 2/5"})
    with TestClient(app) as c:
        resp = c.get("/status")
        assert resp.status_code == 200
        assert resp.json() == {"1": "Summarizing 2/5"}


def _poll_button(page: str) -> str:
    """The <button …>…</button> inside the /feeds/1/poll form."""
    start = page.index("/feeds/1/poll")
    end = page.index("</form>", start)
    return page[start:end]


def _items_cell(page: str, feed_id: int) -> str:
    """The Items <td> contents for one feed row (count and ads-skipped line only)."""
    row_start = page.index(f'<tr id="feed-{feed_id}"')
    row_end = page.index("</tr>", row_start)
    row = page[row_start:row_end]
    start = row.index('<td class="output">')
    start = row.index("</td>", start) + len("</td>")
    end = row.index('<td class="muted nowrap', start)
    return row[start:end]


def _status_cell(page: str, feed_id: int) -> str:
    """The Status <td> contents (raw HTML) for one feed row in the index table."""
    row_start = page.index(f'<tr id="feed-{feed_id}"')
    row_end = page.index("</tr>", row_start)
    row = page[row_start:row_end]
    start = row.index('<td class="status">')
    end = row.index("</td>", start)
    return row[start:end]


def _feed_page_status(page: str) -> str:
    """The Status block (raw HTML) on the feed-edit page: after the heading, up to the
    Summaries line (a feed-edit-only addition) or, failing that, the next <form> (the
    retry-fallback form when present, else the end of the page)."""
    start = page.index("<h2>Status</h2>") + len("<h2>Status</h2>")
    rest = page[start:]
    candidates = [
        pos
        for pos in (rest.find('<div class="muted">Summaries:'), rest.find("<form"))
        if pos != -1
    ]
    end = start + min(candidates) if candidates else len(page)
    return page[start:end]


def _strip_tags(html: str) -> str:
    """Visible text only: tags dropped, whitespace collapsed."""
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def _titles(html: str) -> list[str]:
    """The title="..." tooltip values found in html, in document order."""
    return re.findall(r'title="([^"]*)"', html)


def _label(text: str) -> str:
    """The <span class="label">text</span> closing fragment for a table button's visible text."""
    return ">" + text + "</span>"


def test_poll_button_carries_poll_state_and_refresh(monkeypatch):
    """Poll progress does not live in the Status column: the poll button itself reads
    Polling… (disabled, progress in the tooltip, page polls /status in place), Failed
    (danger tint, error in the tooltip, still clickable) or Poll now (idle)."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)

        # active: the status text moves into the button's tooltip
        monkeypatch.setattr(app_module, "poll_status", {1: "Summarizing 2/5"})
        page = c.get("/").text
        assert 'http-equiv="refresh"' not in page
        assert "location.reload" not in page
        assert 'fetch("/status")' in page
        btn = _poll_button(page)
        assert _label("Polling…") in btn
        assert "disabled" in btn
        assert 'title="Summarizing 2/5"' in btn
        assert "btn-polling" in btn
        assert "btn-danger" not in btn
        assert "Summarizing 2/5" not in _items_cell(page, 1)
        assert "Summarizing 2/5" not in _status_cell(page, 1)

        # idle
        monkeypatch.setattr(app_module, "poll_status", {})
        page = c.get("/").text
        assert 'http-equiv="refresh"' not in page
        assert "location.reload" not in page
        assert 'fetch("/status")' in page
        btn = _poll_button(page)
        assert _label("Poll now") in btn
        assert "disabled" not in btn
        assert 'title="Poll now"' in btn
        assert "btn-tint-neutral" in btn
        assert "btn-polling" not in btn

        # failed: retry stays enabled, error text is the tooltip (escaped for the attribute)
        with db() as conn:
            conn.execute('UPDATE feeds SET last_error = ? WHERE id = 1', ('HTTP 500: "boom"',))
        page = c.get("/").text
        btn = _poll_button(page)
        assert _label("Failed") in btn
        assert "disabled" not in btn
        assert "btn-danger" in btn
        assert 'title="HTTP 500: &#34;boom&#34;"' in btn
        assert page.count("/feeds/1/poll") == 1

        # active wins over a stale last_error
        monkeypatch.setattr(app_module, "poll_status", {1: "Fetching"})
        btn = _poll_button(c.get("/").text)
        assert _label("Polling…") in btn and 'title="Fetching"' in btn and "btn-danger" not in btn

        page = c.get("/?err=Oops").text
        assert 'class="flash"' in page
        assert "Oops" in page


def test_poll_button_pulse_css_and_reduced_motion():
    with TestClient(app) as c:
        page = c.get("/").text
    assert "@keyframes pintxos-pulse" in page
    assert "animation: pintxos-pulse 1.6s ease-in-out infinite" in page
    assert "@media (prefers-reduced-motion: reduce) { .btn-polling, .btn-polling:hover { animation: none; } }" in page
    assert "td.actions .btn-poll { min-width: 5.5rem; }" in page
    assert "button:disabled { opacity: .7; cursor: default; }" in page


def test_feed_row_endpoint_returns_just_the_row(monkeypatch):
    """GET /feeds/{id}/row renders the shared _feed_row.html partial: one bare <tr>,
    no base layout, so the page can swap a single row in place."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    monkeypatch.setattr(app_module, "poll_status", {})
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.get("/feeds/1/row")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    body = resp.text.strip()
    assert body.startswith("<tr")
    assert body.endswith("</tr>")
    assert "<html" not in body and "<table" not in body
    assert 'id="feed-1"' in body
    assert "/feeds/1.xml" in body
    assert _label("Poll now") in body


def test_feed_row_endpoint_404_for_unknown_feed(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        assert c.get("/feeds/999/row").status_code == 404


def test_feed_row_endpoint_reflects_poll_status(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        monkeypatch.setattr(app_module, "poll_status", {1: "Summarizing 1/2"})
        body = c.get("/feeds/1/row").text

    btn = _poll_button(body)
    assert _label("Polling…") in btn
    assert "disabled" in btn
    assert 'title="Summarizing 1/2"' in btn
    assert 'data-feed-id="1"' in btn


def test_feed_row_endpoint_matches_the_row_on_the_index(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    monkeypatch.setattr(app_module, "poll_status", {})
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text
        row = c.get("/feeds/1/row").text.strip()

    start = page.index('<tr id="feed-1"')
    end = page.index("</tr>", start) + len("</tr>")
    assert page[start:end] == row


def test_status_column_shows_last_error_message_unchanged(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text
        assert "<th>Status</th>" in page
        assert '<td class="status">' in page
        assert '<div class="error">' not in page  # no last_error yet

        with db() as conn:
            conn.execute("UPDATE feeds SET last_error = ? WHERE id = 1", ("timed out",))
        page = c.get("/").text
        assert '<div class="error">timed out</div>' in page


def test_settings_post_persists():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "claude-haiku-5-5",
                "poll_minutes": "15",
                "items_per_feed": "10",
                "api_key": "sk-test-1234",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303

    assert get_setting("PINTXOS_POLL_MINUTES") == "15"
    assert get_setting("PINTXOS_ITEMS_PER_FEED") == "10"


def test_settings_post_invalid_interval_rejected():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "0",
                "items_per_feed": "10",
                "api_key": "",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" in resp.headers["location"]

    # unchanged from default
    assert get_setting("PINTXOS_POLL_MINUTES") == "30"


@pytest.mark.parametrize(
    "data, msg",
    [
        ({"model": "m", "poll_minutes": "", "items_per_feed": "10"}, "numbers"),
        ({"model": "m", "poll_minutes": "15", "items_per_feed": ""}, "numbers"),
        ({"model": "m", "poll_minutes": "  ", "items_per_feed": "10"}, "numbers"),
        ({"model": "m", "poll_minutes": "abc", "items_per_feed": "10"}, "numbers"),
        ({"model": "m"}, "numbers"),  # fields missing entirely
        ({"model": "", "poll_minutes": "15", "items_per_feed": "10"}, "Model"),
        ({"poll_minutes": "15", "items_per_feed": "10"}, "Model"),
    ],
)
def test_settings_post_blank_required_field_redirects_with_error(data, msg):
    with TestClient(app) as c:
        resp = c.post("/settings", data=data, follow_redirects=False)
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert loc.startswith("/settings?") and "err=" in loc and msg in loc


def test_settings_page_shows_warn_defaults():
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert 'name="warn_at" min="1" value="100"' in page
    assert 'name="warn_hard_at" min="1" value="180"' in page


def test_settings_ai_card_has_save_and_test_row_in_one_form():
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert page.count('<form method="post" action="/settings"') == 1
    ai = page[page.index('<section class="set-card" id="ai"'):page.index('id="keys"')]
    assert '<button type="submit" class="btn-primary">Save</button>' in ai
    assert 'formaction="/settings/test"' in ai
    assert ai.index(">Save</button>") < ai.index('formaction="/settings/test"')
    assert page.count('id="info-test"') == 1 and 'id="info-test"' in ai
    assert page.count("Test saved model") == 1
    assert "<summary>Show presets</summary>" in ai and "<details open" not in ai


def test_settings_main_form_has_all_fields_and_per_card_save():
    with TestClient(app) as c:
        page = c.get("/settings").text
    form = page[page.index('<form method="post" action="/settings"'):]
    form = form[:form.index("</form>")]
    for name in (
        "model", "fallback_model", "local_llm_url", "api_key", "openrouter_api_key",
        "poll_minutes", "items_per_feed", "warn_at", "warn_hard_at", "full_text",
        "respect_language", "filter_ads", "ad_title_patterns", "ad_keep_patterns",
            "linkding_url", "linkding_token",
    ):
        assert f'name="{name}"' in form
    assert form.count(">Save</button>") == 5


def test_settings_cookies_redirects_back_to_paywall_tab():
    with TestClient(app) as c:
        resp = c.post("/settings/cookies", data={"remove_all": "1"}, follow_redirects=False)
    loc = resp.headers["location"]
    assert loc.endswith("#paywall") and loc.startswith("/settings?")


def test_settings_page_has_jump_nav_info_buttons_and_all_fields():
    with TestClient(app) as c:
        page = c.get("/settings").text

    # jump nav links to every section, and each target id exists
    for section in ("ai", "keys", "polling", "filters", "paywall"):
        assert f'href="#{section}"' in page
        assert f'id="{section}"' in page

    # info buttons: real buttons, collapsed, pointing at an element that exists
    buttons = re.findall(r'<button type="button" class="info-btn"[^>]*>', page)
    assert buttons
    for tag in buttons:
        assert 'aria-expanded="false"' in tag
        target = re.search(r'aria-controls="([^"]+)"', tag).group(1)
        assert f'id="{target}"' in page
    assert "Leave a field blank to go back to the default (100 / 180)" in page
    fb = page[page.index('aria-controls="info-fallback"') :]
    assert "M9.09 9a3 3" in fb[: fb.index("</button>")]  # Lucide circle-help "?"
    assert "ℹ" not in page

    for name in (
        "model", "fallback_model", "local_llm_url", "api_key", "openrouter_api_key",
        "poll_minutes", "items_per_feed", "warn_at", "warn_hard_at", "full_text",
        "respect_language", "filter_ads", "ad_title_patterns", "ad_keep_patterns",
            "linkding_url", "linkding_token",
        "remove_all", "cookies",
    ):
        assert f'name="{name}"' in page
    assert 'class="set-tabs"' in page and 'aria-label="Settings sections"' in page
    assert 'action="/settings"' in page
    assert 'action="/settings/cookies"' in page
    assert 'name="cookies_text"' not in page
    assert 'formaction="/settings/test"' in page
    assert "Accessing Pay-Walled Content" in page


def test_feed_edit_page_has_jump_nav_info_buttons_and_all_fields(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text

    nav = re.search(r'<nav class="set-nav"[^>]*>(.*?)</nav>', page, re.S).group(1)
    links = re.findall(r'href="#([^"]+)"', nav)
    assert links == ["model", "language", "ads", "topics", "fetch", "volume", "paywall", "filtered", "status"]
    for target in links:
        assert re.search(rf'<section class="set-card[^"]*" id="{target}"', page)
    assert "unreadable" not in links

    ids = []
    for tag in re.findall(r'<button type="button" class="info-btn"[^>]*>', page):
        assert 'aria-expanded="false"' in tag
        ids.append(re.search(r'aria-controls="([^"]+)"', tag).group(1))
    assert ids
    assert len(ids) == len(set(ids))
    for target in ids:
        assert f'<span class="info-box" id="{target}"' in page
    assert "info-presets-feed_model" in ids

    for name in (
        "title", "model", "respect_language", "filter_ads", "ad_patterns_mode",
        "ad_title_patterns", "classify_topics", "mute_topics", "bypass_cache",
        "warn_volume", "daily_budget",
    ):
        assert f'name="{name}"' in page
    assert '<button type="submit" class="btn-primary">Save</button>' in page
    assert '<a href="/" class="cancel">Cancel</a>' in page

    # every fieldset is named: legend first, or aria-labelledby pointing at an existing id
    fieldsets = re.findall(r"<fieldset([^>]*)>\s*(<legend)?", page)
    assert fieldsets
    for attrs, legend in fieldsets:
        if legend:
            continue
        target = re.search(r'aria-labelledby="([^"]+)"', attrs).group(1)
        assert f'id="{target}"' in page


def test_feed_edit_page_is_tabbed_with_per_tab_save(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    monkeypatch.setattr(app_module, "filtered_entry", lambda feed_id, guid: {"guid": guid})
    monkeypatch.setattr(app_module, "summarize_one", lambda feed_id, guid: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text
        resp = c.post("/feeds/1/summarize", data={"guid": "g"}, follow_redirects=False)

    assert 'class="set-tabs"' in page and 'aria-label="Feed sections"' in page
    assert re.search(r'<form id="feed-form"[^>]*\bnovalidate\b', page)
    assert 'name="title"' in page and 'form="feed-form"' in page

    def card(sid):
        return re.search(rf'<section class="set-card[^"]*" id="{sid}".*?</section>', page, re.S).group(0)

    for sid in ("model", "language", "ads", "topics", "fetch", "volume"):
        assert '<button type="submit" class="btn-primary">Save</button>' in card(sid)
    for sid in ("filtered", "status"):
        assert "btn-primary" not in card(sid)
    # the wrapper encloses the cards outside the form too
    assert page.index('class="set-tabs"') < page.index('id="filtered"') < page.index("</script>")

    assert resp.status_code == 303 and resp.headers["location"].endswith("#filtered")


def test_settings_page_shows_version_with_release_link(monkeypatch):
    monkeypatch.setattr(pintxos, "__version__", "26.09.1")
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert "Pintxos 26.09.1" in page
    assert "releases/tag/v26.09.1" in page


def test_settings_page_shows_dev_version_without_release_link(monkeypatch):
    monkeypatch.setattr(pintxos, "__version__", "dev")
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert "Pintxos dev" in page
    assert "releases/tag" not in page


def test_settings_post_persists_warn_thresholds():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "warn_at": "120",
                "warn_hard_at": "240",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]

        page = c.get("/settings").text

    assert get_setting("PINTXOS_WARN_AT") == "120"
    assert get_setting("PINTXOS_WARN_HARD_AT") == "240"
    assert 'name="warn_at" min="1" value="120"' in page
    assert 'name="warn_hard_at" min="1" value="240"' in page


def test_settings_post_warn_hard_below_warn_rejected():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "warn_at": "240",
                "warn_hard_at": "120",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" in resp.headers["location"]

    # unchanged from defaults
    assert get_setting("PINTXOS_WARN_AT") == "100"
    assert get_setting("PINTXOS_WARN_HARD_AT") == "180"


def test_settings_post_warn_at_below_one_rejected():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "warn_at": "0",
                "warn_hard_at": "180",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" in resp.headers["location"]

    # unchanged from default
    assert get_setting("PINTXOS_WARN_AT") == "100"


def test_settings_warn_at_env_pinned_disables_control_and_ignores_submission(monkeypatch):
    monkeypatch.setenv("PINTXOS_WARN_AT", "150")
    with TestClient(app) as c:
        page = c.get("/settings").text
        assert 'name="warn_at" min="1" value="150" disabled' in page
        assert "Set by PINTXOS_WARN_AT in the environment." in page

        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "warn_hard_at": "260",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]

    monkeypatch.delenv("PINTXOS_WARN_AT")
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", ("PINTXOS_WARN_AT",)
        ).fetchone()
    assert row is None
    assert get_setting("PINTXOS_WARN_HARD_AT") == "260"


def test_settings_warn_at_env_pinned_junk_value_does_not_block_save(monkeypatch):
    monkeypatch.setenv("PINTXOS_WARN_AT", "abc")
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "warn_hard_at": "200",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]
        assert "msg=Saved" in resp.headers["location"]

    monkeypatch.delenv("PINTXOS_WARN_AT")
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", ("PINTXOS_WARN_AT",)
        ).fetchone()
    assert row is None
    assert get_setting("PINTXOS_WARN_HARD_AT") == "200"


def test_settings_warn_at_env_pinned_skips_cross_check_even_when_hard_looks_low(
    monkeypatch,
):
    # PINTXOS_WARN_AT is env-pinned, so save_settings can no longer see it and must
    # skip the hard >= warn cross-check entirely (warn_levels() clamps at read time
    # instead). Previously this saved warn_hard_at=50 was rejected because the code
    # fell back to the DEFAULTS value (100) for the pinned key when comparing.
    monkeypatch.setenv("PINTXOS_WARN_AT", "abc")
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "warn_hard_at": "50",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]
        assert "msg=Saved" in resp.headers["location"]

    monkeypatch.delenv("PINTXOS_WARN_AT")
    assert get_setting("PINTXOS_WARN_HARD_AT") == "50"


def test_settings_post_model_only_change_saves_despite_pinned_warn_conflict(monkeypatch):
    # env PINTXOS_WARN_AT=150 conflicts with the stored PINTXOS_WARN_HARD_AT=120; a
    # model-only change (the disabled warn_at input isn't submitted at all) must still
    # save instead of being blocked by an unrelated, unfixable-from-the-UI conflict.
    monkeypatch.setenv("PINTXOS_WARN_AT", "150")
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
            ("PINTXOS_WARN_HARD_AT", "120"),
        )
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m2",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]
        assert "msg=Saved" in resp.headers["location"]

    monkeypatch.delenv("PINTXOS_WARN_AT")


def test_settings_page_env_pinned_warn_at_junk_shows_default(monkeypatch):
    monkeypatch.setenv("PINTXOS_WARN_AT", "abc")
    with TestClient(app) as c:
        page = c.get("/settings").text
    monkeypatch.delenv("PINTXOS_WARN_AT")

    assert 'name="warn_at" min="1" value="100" disabled' in page


def test_settings_page_env_pinned_warn_hard_at_below_warn_is_clamped(monkeypatch):
    monkeypatch.setenv("PINTXOS_WARN_HARD_AT", "50")
    with TestClient(app) as c:
        page = c.get("/settings").text
    monkeypatch.delenv("PINTXOS_WARN_HARD_AT")

    assert 'name="warn_hard_at" min="1" value="100" disabled' in page


def test_settings_post_blank_warn_at_resets_to_default():
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
            ("PINTXOS_WARN_AT", "30"),
        )
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "warn_at": "",
                "warn_hard_at": "180",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]
        assert "msg=Saved" in resp.headers["location"]

        page = c.get("/settings").text

    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", ("PINTXOS_WARN_AT",)
        ).fetchone()
    assert row is None
    assert 'name="warn_at" min="1" value="100"' in page


def test_settings_api_key_stored_and_masked():
    with TestClient(app) as c:
        c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-supersecretvalue1234",
            },
            follow_redirects=False,
        )
        page = c.get("/settings").text

    assert "sk-supersecretvalue1234" not in page
    assert "1234" in page


def test_settings_env_key_set_shows_env_message_and_ignores_submission(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-envkey")
    with TestClient(app) as c:
        page = c.get("/settings").text
        assert "environment variable" in page

        c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-submitted-should-not-be-stored",
            },
            follow_redirects=False,
        )

    monkeypatch.delenv("ANTHROPIC_API_KEY")
    from pintxos.db import db

    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", ("ANTHROPIC_API_KEY",)
        ).fetchone()
    assert row is None


def test_settings_page_shows_model_presets_and_key_fields():
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert "z-ai/glm-5.3-flash" in page
    assert "deepseek/deepseek-v4.1-flash" in page
    assert "claude-haiku-5-5" in page
    assert "google/gemini-2.5-flash-lite" in page
    assert "deepseek/deepseek-v4-flash-0731" in page
    assert "anthropic/claude-haiku-4.5" not in page
    assert "openai/gpt-5-mini" not in page
    assert (
        "Names with a slash (vendor/model) go to OpenRouter, names without go to Anthropic, "
        "names starting with <code>local:</code> go to your own OpenAI-compatible server "
        "such as Ollama, at the address set as &ldquo;Local LLM URL&rdquo; on the Settings page."
    ) in page
    assert 'name="api_key"' in page
    assert 'name="openrouter_api_key"' in page
    assert 'data-model="z-ai/glm-5.3-flash"' in page
    assert "<summary>Model presets</summary>" not in page


def test_settings_page_shows_fallback_model_field():
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert 'name="fallback_model"' in page
    assert 'value="deepseek/deepseek-v4-flash"' in page
    assert "Used automatically when the default model fails; empty means the built-in default." in page


def test_settings_post_saves_fallback_model():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "z-ai/glm-5.3-flash",
                "fallback_model": "vendor/cheap",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "",
                "openrouter_api_key": "sk-or-test",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]

    assert get_setting("PINTXOS_FALLBACK_MODEL") == "vendor/cheap"


def test_settings_post_empty_fallback_model_saves_empty_string():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "z-ai/glm-5.3-flash",
                "fallback_model": "",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "",
                "openrouter_api_key": "sk-or-test",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]

    from pintxos.db import db

    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", ("PINTXOS_FALLBACK_MODEL",)
        ).fetchone()
    assert row is not None and row["value"] == ""
    # An empty value falls through to the built-in default: get_setting treats
    # "" as unset, so the fallback cannot be disabled from the UI (by design).
    from pintxos.config import get_setting

    assert get_setting("PINTXOS_FALLBACK_MODEL") == "deepseek/deepseek-v4-flash"


def test_settings_post_env_pinned_fallback_model_not_overwritten(monkeypatch):
    monkeypatch.setenv("PINTXOS_FALLBACK_MODEL", "vendor/pinned")
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "z-ai/glm-5.3-flash",
                "fallback_model": "vendor/should-not-be-stored",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "",
                "openrouter_api_key": "sk-or-test",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]

    monkeypatch.delenv("PINTXOS_FALLBACK_MODEL")
    from pintxos.db import db

    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", ("PINTXOS_FALLBACK_MODEL",)
        ).fetchone()
    assert row is None


def test_settings_post_openrouter_model_without_key_rejected_and_model_unchanged():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "google/gemini-2.5-flash-lite",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "",
                "openrouter_api_key": "",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert location.startswith("/settings?err=")
        assert "OPENROUTER_API_KEY" in location

    assert get_setting("PINTXOS_MODEL") != "google/gemini-2.5-flash-lite"


def test_settings_post_openrouter_model_with_key_stores_both():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "google/gemini-2.5-flash-lite",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "",
                "openrouter_api_key": "sk-or-test",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]

    assert get_setting("PINTXOS_MODEL") == "google/gemini-2.5-flash-lite"
    assert get_setting("OPENROUTER_API_KEY") == "sk-or-test"


def test_settings_post_openrouter_env_pinned_form_value_not_stored(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-envkey")
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "google/gemini-2.5-flash-lite",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "",
                "openrouter_api_key": "sk-or-submitted-should-not-be-stored",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]

    monkeypatch.delenv("OPENROUTER_API_KEY")
    from pintxos.db import db

    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", ("OPENROUTER_API_KEY",)
        ).fetchone()
    assert row is None


def test_settings_post_anthropic_model_without_key_rejected():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "claude-haiku-5-5",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert location.startswith("/settings?err=")
        assert "ANTHROPIC_API_KEY" in location


def test_settings_post_empty_model_rejected():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "   ",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert location.startswith("/settings?err=")
        assert "Model+is+required" in location or "Model%20is%20required" in location


def test_settings_test_route_success(monkeypatch):
    calls = []

    def fake_complete(*args, **kwargs):
        calls.append((args, kwargs))
        return llm.Completion("OK", "m")

    monkeypatch.setattr(llm, "complete", fake_complete)
    with TestClient(app) as c:
        resp = c.post("/settings/test", follow_redirects=False)
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert "err=" not in location
        page = c.get(location).text
    assert "answered: OK" in page
    (args, kwargs) = calls[0]
    max_tokens = kwargs.get("max_tokens", args[2] if len(args) > 2 else None)
    assert max_tokens == 50
    assert kwargs.get("fallback") is False


def test_settings_test_route_llm_error(monkeypatch):
    def _raise(*a, **k):
        raise llm.LLMError("boom")

    monkeypatch.setattr(llm, "complete", _raise)
    with TestClient(app) as c:
        resp = c.post("/settings/test", follow_redirects=False)
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert "err=" in location
        page = c.get(location).text
    assert "boom" in page


def test_settings_test_route_missing_api_key(monkeypatch):
    def _raise(*a, **k):
        raise llm.MissingApiKey("OPENROUTER_API_KEY not set")

    monkeypatch.setattr(llm, "complete", _raise)
    with TestClient(app) as c:
        resp = c.post("/settings/test", follow_redirects=False)
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert "err=" in location
        page = c.get(location).text
    assert "OPENROUTER_API_KEY not set" in page


def test_feed_table_uses_fixed_layout_and_wraps_long_urls(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    long_url = "https://example.com/" + "a" * 100 + "/feed.xml"
    with TestClient(app) as c:
        resp = c.post("/feeds", data={"url": long_url}, follow_redirects=False)
        assert resp.status_code == 303

        resp = c.get("/")
        assert resp.status_code == 200
        page = resp.text

    assert "table-layout: fixed" in page
    assert "<colgroup>" in page
    assert long_url in page


def test_health_returns_ok_and_feed_count(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "feeds": 1, "version": pintxos.__version__}


def test_base_shell_has_wordmark_favicon_and_github_link():
    with TestClient(app) as c:
        page = c.get("/").text

    assert "Pintxøs" in page
    assert 'rel="icon"' in page
    assert "github.com/janw76/pintxos" in page
    assert "ui-sans-serif" in page


def test_settings_page_shows_ad_filter_defaults():
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert 'name="filter_ads"' in page
    assert 'name="filter_ads" value="1" checked' not in page
    assert '<textarea id="ad_title_patterns" name="ad_title_patterns" rows="4" class="mono" ></textarea>' in page
    assert "Set by PINTXOS_FILTER_ADS" not in page


def test_settings_post_without_filter_ads_stores_off():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        page = c.get("/settings").text

    assert get_setting("PINTXOS_FILTER_ADS") == "0"
    assert 'name="filter_ads" value="1" checked' not in page


def test_settings_post_with_filter_ads_stores_on():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "filter_ads": "1",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        page = c.get("/settings").text

    assert get_setting("PINTXOS_FILTER_ADS") == "1"
    assert 'name="filter_ads" value="1" checked' in page


def test_settings_post_invalid_ad_pattern_rejected_and_nothing_saved():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "15",
                "items_per_feed": "10",
                "api_key": "",
                "ad_title_patterns": "ok\n(\n",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert location.startswith("/settings?err=")

        page = c.get(location).text
        assert "Invalid pattern" in page
        assert "line 2" in page

    # nothing saved: poll_minutes still at its built-in default
    assert get_setting("PINTXOS_POLL_MINUTES") == "30"


def test_settings_post_ad_patterns_roundtrip():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "ad_title_patterns": "best .* deals\nfree shipping",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        page = c.get("/settings").text

    assert "best .* deals" in page
    assert "free shipping" in page
    assert get_setting("PINTXOS_AD_TITLE_PATTERNS") == "best .* deals\nfree shipping"


def test_settings_post_invalid_keep_pattern_rejected_and_nothing_saved():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "15",
                "items_per_feed": "10",
                "api_key": "",
                "ad_keep_patterns": "ok\n(\n",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert location.startswith("/settings?err=")

        page = c.get(location).text
        assert "Invalid keep pattern" in page
        assert "line 2" in page

    # nothing saved: poll_minutes still at its built-in default
    assert get_setting("PINTXOS_POLL_MINUTES") == "30"


def test_settings_post_keep_patterns_roundtrip():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "ad_keep_patterns": "fraud\nnot a scam",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        page = c.get("/settings").text

    assert "fraud" in page
    assert "not a scam" in page
    assert get_setting("PINTXOS_AD_KEEP_PATTERNS") == "fraud\nnot a scam"


def test_settings_keep_patterns_env_pinned_disables_control_and_ignores_submission(monkeypatch):
    monkeypatch.setenv("PINTXOS_AD_KEEP_PATTERNS", "fraud")
    with TestClient(app) as c:
        page = c.get("/settings").text
        assert 'id="ad_keep_patterns" name="ad_keep_patterns" rows="4" class="mono" disabled>' in page
        assert "Set by PINTXOS_AD_KEEP_PATTERNS in the environment." in page

        c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "ad_keep_patterns": "should not be saved",
            },
            follow_redirects=False,
        )

    monkeypatch.delenv("PINTXOS_AD_KEEP_PATTERNS")
    from pintxos.db import db

    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", ("PINTXOS_AD_KEEP_PATTERNS",)
        ).fetchone()
    assert row is None


def test_settings_filter_ads_env_pinned_disables_control_and_ignores_submission(monkeypatch):
    monkeypatch.setenv("PINTXOS_FILTER_ADS", "0")
    with TestClient(app) as c:
        page = c.get("/settings").text
        assert 'name="filter_ads" value="1"  disabled' in page
        assert 'name="filter_ads" value="1" checked' not in page
        assert "Set by PINTXOS_FILTER_ADS in the environment." in page

        c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "filter_ads": "1",
            },
            follow_redirects=False,
        )

    monkeypatch.delenv("PINTXOS_FILTER_ADS")
    from pintxos.db import db

    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", ("PINTXOS_FILTER_ADS",)
        ).fetchone()
    assert row is None


def test_settings_page_shows_full_text_default_on():
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert 'name="full_text" value="1" checked' in page


def test_settings_post_without_full_text_stores_off():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        page = c.get("/settings").text

    assert get_setting("PINTXOS_FULL_TEXT") == "0"
    assert 'name="full_text" value="1" checked' not in page


def test_settings_post_with_full_text_stores_on():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "full_text": "1",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        page = c.get("/settings").text

    assert get_setting("PINTXOS_FULL_TEXT") == "1"
    assert 'name="full_text" value="1" checked' in page


def test_settings_full_text_env_pinned_disables_control_and_ignores_submission(monkeypatch):
    monkeypatch.setenv("PINTXOS_FULL_TEXT", "0")
    with TestClient(app) as c:
        page = c.get("/settings").text
        assert 'name="full_text" value="1"  disabled' in page
        assert 'name="full_text" value="1" checked' not in page
        assert "Set by PINTXOS_FULL_TEXT in the environment." in page

        c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "full_text": "1",
            },
            follow_redirects=False,
        )

    monkeypatch.delenv("PINTXOS_FULL_TEXT")
    from pintxos.db import db

    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", ("PINTXOS_FULL_TEXT",)
        ).fetchone()
    assert row is None


def test_settings_page_shows_respect_language_default_on():
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert 'name="respect_language" value="1" checked' in page


def test_settings_post_without_respect_language_stores_off():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        page = c.get("/settings").text

    assert get_setting("PINTXOS_RESPECT_LANGUAGE") == "0"
    assert 'name="respect_language" value="1" checked' not in page


def test_settings_post_with_respect_language_stores_on():
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "respect_language": "1",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        page = c.get("/settings").text

    assert get_setting("PINTXOS_RESPECT_LANGUAGE") == "1"
    assert 'name="respect_language" value="1" checked' in page


def test_settings_respect_language_env_pinned_disables_control_and_ignores_submission(
    monkeypatch,
):
    monkeypatch.setenv("PINTXOS_RESPECT_LANGUAGE", "0")
    with TestClient(app) as c:
        page = c.get("/settings").text
        assert 'name="respect_language" value="1"  disabled' in page
        assert 'name="respect_language" value="1" checked' not in page
        assert "Set by PINTXOS_RESPECT_LANGUAGE in the environment." in page

        c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "respect_language": "1",
            },
            follow_redirects=False,
        )

    monkeypatch.delenv("PINTXOS_RESPECT_LANGUAGE")
    from pintxos.db import db

    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", ("PINTXOS_RESPECT_LANGUAGE",)
        ).fetchone()
    assert row is None


def test_index_ads_skipped_cell_is_empty_without_a_count(monkeypatch):
    """ads_filtered defaults to 0, so nothing renders in the ads-skipped cell."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text

    assert "<div>0</div>" in page  # the items cell rendered
    assert "filtered" not in page


def test_index_shows_ads_skipped_count(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            conn.execute(
                "UPDATE feeds SET ads_filtered = 1 WHERE url = ?",
                ("https://example.com/feed.xml",),
            )
        page = c.get("/").text

    assert "1 filtered" in page


def test_empty_env_var_does_not_pin_filter_setting(monkeypatch):
    # An empty PINTXOS_FILTER_ADS (e.g. from an undefined compose variable) is
    # "unset" to get_setting, so the UI must treat it as unset too.
    monkeypatch.setenv("PINTXOS_FILTER_ADS", "")
    with TestClient(app) as c:
        page = c.get("/settings").text
        assert "Set by PINTXOS_FILTER_ADS" not in page
        c.post(
            "/settings",
            data={"model": "m", "poll_minutes": "30", "items_per_feed": "50",
                  "api_key": "sk-test-1234", "filter_ads": "1", "ad_title_patterns": ""},
            follow_redirects=False,
        )
    assert get_setting("PINTXOS_FILTER_ADS") == "1"


def test_index_pluralizes_ads_skipped(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            conn.execute("UPDATE feeds SET ads_filtered = 2 WHERE id = 1")
        assert "2 filtered" in c.get("/").text


def test_flash_banner_renders_once_and_url_is_cleaned_client_side(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        page = c.get("/?msg=Saved").text
        assert 'class="msg"' in page and "Saved" in page
        assert "history.replaceState" in page
        clean = c.get("/").text
        assert 'class="msg"' not in clean


def test_delete_feed_drops_queued_manual_poll_and_status():
    import pintxos.poll as poll

    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        # scheduler is not started under PINTXOS_NO_SCHEDULER, so the job stays pending
        assert poll.scheduler.get_job("feed-1") is not None
        assert poll._status.get(1) == "Queued"
        resp = c.post("/feeds/1/delete", follow_redirects=False)
        assert resp.status_code == 303
        assert poll.scheduler.get_job("feed-1") is None
        assert 1 not in poll._status
        assert "Queued" not in c.get("/").text


def test_feed_edit_page_shows_radios_and_global_patterns_box(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post(
            "/settings",
            data={
                "model": "m",
                "poll_minutes": "30",
                "items_per_feed": "50",
                "api_key": "sk-test-1234",
                "ad_title_patterns": "black friday\n\\bgiveaway\\b",
            },
            follow_redirects=False,
        )
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text

    # fifteen radios: three each for respect_language, filter_ads, ad_patterns_mode,
    # two each for classify_topics, bypass_cache and warn_volume
    assert page.count('type="radio"') == 15
    assert 'name="filter_ads"' in page
    assert 'name="ad_patterns_mode"' in page
    assert 'name="ad_title_patterns"' in page
    assert 'name="respect_language"' in page
    # unsaved feed defaults to "inherit" (value="") for both groups
    assert 'name="filter_ads" value="" checked' in page
    assert 'name="filter_ads" value="1" checked' not in page
    assert 'name="filter_ads" value="0" checked' not in page
    assert 'name="ad_patterns_mode" value="" checked' in page
    assert 'name="ad_patterns_mode" value="1" checked' not in page
    assert 'name="ad_patterns_mode" value="0" checked' not in page
    assert 'name="respect_language" value="" checked' in page
    assert 'name="respect_language" value="1" checked' not in page
    assert 'name="respect_language" value="0" checked' not in page
    # read-only global patterns box shows the global text
    assert 'class="mono global-box"' in page
    assert "black friday" in page
    assert "\\bgiveaway\\b" in page


def test_feed_edit_post_off_and_patterns_saved(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={
                "filter_ads": "0",
                "ad_patterns_mode": "1",
                "ad_title_patterns": "giveaway",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/?msg=Saved"

        with db() as conn:
            row = conn.execute(
                "SELECT filter_ads, ad_patterns_mode, ad_title_patterns FROM feeds WHERE id = 1"
            ).fetchone()
        assert row["filter_ads"] == 0
        assert row["ad_patterns_mode"] == 1
        assert row["ad_title_patterns"] == "giveaway"

        # the edit page reflects what was just saved
        page = c.get("/feeds/1").text
        assert page.count('type="radio"') == 15
        assert 'name="filter_ads" value="0" checked' in page
        assert 'name="filter_ads" value="" checked' not in page
        assert 'name="ad_patterns_mode" value="1" checked' in page
        assert 'name="ad_patterns_mode" value="" checked' not in page
        assert "giveaway" in page

        # no pre-normalisation: the raw text is stored verbatim
        resp = c.post(
            "/feeds/1",
            data={
                "filter_ads": "1",
                "ad_patterns_mode": "1",
                "ad_title_patterns": "\n\n  foo  \n\n  bar\n\n",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        with db() as conn:
            row = conn.execute(
                "SELECT ad_title_patterns FROM feeds WHERE id = 1"
            ).fetchone()
        assert row["ad_title_patterns"] == "\n\n  foo  \n\n  bar\n\n"


def test_feed_edit_page_shows_topic_checkboxes_off_by_default(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text

    assert page.count('name="mute_topics"') == len(topics.TOPICS)
    assert 'name="classify_topics" value="0" checked' in page
    assert 'name="classify_topics" value="1" checked' not in page
    assert "%)" not in page
    assert "classified" not in page
    for slug, name, definition in topics.TOPICS:
        assert f'value="{slug}"' in page
        assert f'title="{definition}"' in page
        assert name in page
        assert f'name="mute_topics" value="{slug}" checked' not in page


def test_feed_edit_post_topic_mute_saves_known_slugs(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={
                "filter_ads": "",
                "ad_patterns_mode": "",
                "classify_topics": "1",
                "mute_topics": ["sport", "politics", "not-a-real-topic"],
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303

        with db() as conn:
            row = conn.execute(
                "SELECT classify_topics, mute_topics FROM feeds WHERE id = 1"
            ).fetchone()
        assert row["classify_topics"] == 1
        # stored in topics.TOPICS order, not submission order
        assert json.loads(row["mute_topics"]) == ["politics", "sport"]

        page = c.get("/feeds/1").text
        assert 'name="classify_topics" value="1" checked' in page
        assert 'name="classify_topics" value="0" checked' not in page
        assert 'name="mute_topics" value="sport" checked' in page
        assert 'name="mute_topics" value="politics" checked' in page
        for slug, _name, _definition in topics.TOPICS:
            if slug not in ("sport", "politics"):
                assert f'name="mute_topics" value="{slug}" checked' not in page


def test_feed_edit_page_shows_topic_percentages(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            conn.execute(
                "UPDATE feeds SET topic_counts = ? WHERE id = 1",
                (json.dumps({"sport": 3, "politics": 1}),),
            )
        page = c.get("/feeds/1").text

    assert "of 4 classified" in page
    sport_label = page.split('value="sport"')[1].split("</label>")[0]
    assert "(75%)" in sport_label
    politics_label = page.split('value="politics"')[1].split("</label>")[0]
    assert "(25%)" in politics_label
    # A topic with no classified items yet shows no percentage at all.
    arts_label = page.split('value="arts"')[1].split("</label>")[0]
    assert "%" not in arts_label


def test_feed_edit_page_shows_volume_defaults_and_summary_totals(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text

    assert 'name="warn_volume" value="1" checked' in page
    assert 'name="warn_volume" value="0" checked' not in page
    assert 'name="daily_budget"' in page
    assert 'name="daily_budget" min="0" step="1" value="">' in page
    assert "Summaries: 0 paid today, 0 new items kept, 0 total" in page


def test_feed_edit_page_shows_configured_warn_threshold(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
            ("PINTXOS_WARN_AT", "70"),
        )
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text

    assert "70 or more summaries" in page
    assert 'href="/settings"' in page


def test_feed_edit_page_shows_default_warn_threshold(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text

    assert "100 or more summaries" in page


def test_feed_edit_post_saves_warn_volume_and_daily_budget(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={"filter_ads": "", "ad_patterns_mode": "", "warn_volume": "0", "daily_budget": "25"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/?msg=Saved"

        with db() as conn:
            row = conn.execute(
                "SELECT warn_volume, daily_budget FROM feeds WHERE id = 1"
            ).fetchone()
        assert row["warn_volume"] == 0
        assert row["daily_budget"] == 25

        page = c.get("/feeds/1").text
        assert 'name="warn_volume" value="0" checked' in page
        assert 'name="warn_volume" value="1" checked' not in page
        assert 'name="daily_budget" min="0" step="1" value="25">' in page


def test_feed_edit_post_daily_budget_invalid_values_rejected(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)

        for bad_value in ("abc", "-1"):
            resp = c.post(
                "/feeds/1",
                data={"filter_ads": "", "ad_patterns_mode": "", "daily_budget": bad_value},
                follow_redirects=False,
            )
            assert resp.status_code == 303
            assert resp.headers["location"].startswith("/feeds/1?err=")
            with db() as conn:
                row = conn.execute("SELECT daily_budget FROM feeds WHERE id = 1").fetchone()
            assert row["daily_budget"] is None


def test_feed_edit_page_shows_model_field_and_presets(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text

    assert 'id="feed_model"' in page
    assert 'name="model"' in page
    assert "z-ai/glm-5.3-flash" in page
    assert "deepseek/deepseek-v4.1-flash" in page
    assert "claude-haiku-5-5" in page
    assert "google/gemini-2.5-flash-lite" in page
    assert "deepseek/deepseek-v4-flash-0731" in page
    assert "anthropic/claude-haiku-4.5" not in page
    assert "openai/gpt-5-mini" not in page
    assert "document.getElementById('feed_model').value=this.dataset.model" in page
    assert "<summary>Model presets</summary>" in page
    assert '<details class="muted"><summary>Model presets</summary>' in page
    assert "<details open" not in page


def test_feed_edit_post_model_with_openrouter_key_stores_value(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={
                "filter_ads": "",
                "ad_patterns_mode": "",
                "model": "google/gemini-2.5-flash-lite",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/?msg=Saved"

        with db() as conn:
            row = conn.execute("SELECT model FROM feeds WHERE id = 1").fetchone()
        assert row["model"] == "google/gemini-2.5-flash-lite"


def test_feed_edit_post_model_without_openrouter_key_rejected_and_unchanged(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={
                "filter_ads": "",
                "ad_patterns_mode": "",
                "model": "google/gemini-2.5-flash-lite",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/feeds/1?err=")
        assert "OPENROUTER_API_KEY" in resp.headers["location"]

        with db() as conn:
            row = conn.execute("SELECT model FROM feeds WHERE id = 1").fetchone()
        assert row["model"] is None


def test_feed_edit_post_blank_model_stores_null(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        c.post(
            "/feeds/1",
            data={
                "filter_ads": "",
                "ad_patterns_mode": "",
                "model": "google/gemini-2.5-flash-lite",
            },
            follow_redirects=False,
        )
        resp = c.post(
            "/feeds/1",
            data={"filter_ads": "", "ad_patterns_mode": "", "model": "  "},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/?msg=Saved"

        with db() as conn:
            row = conn.execute("SELECT model FROM feeds WHERE id = 1").fetchone()
        assert row["model"] is None


def test_feed_edit_page_shows_summaries_today_and_total(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            feedstats.bump(conn, 1, summaries=3, day=feedstats.today())
            feedstats.bump(conn, 1, summaries=5, day="2020-01-01")
            conn.execute(
                "INSERT INTO items (feed_id, guid, link, created_at) VALUES (?, ?, ?, ?)",
                (1, "guid-kept-1", "https://example.com/kept-1", db_now()),
            )
            conn.execute(
                "INSERT INTO items (feed_id, guid, link, created_at) VALUES (?, ?, ?, ?)",
                (1, "guid-kept-2", "https://example.com/kept-2", db_now()),
            )
        page = c.get("/feeds/1").text

    assert "Summaries: 3 paid today, 2 new items kept, 8 total" in page


def test_feed_edit_page_shows_item_stats_line(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            conn.execute(
                "INSERT INTO items (feed_id, guid, link, created_at, word_count)"
                " VALUES (?, ?, ?, ?, ?)",
                (1, "guid-1", "https://example.com/1", db_now(), 100),
            )
            conn.execute(
                "INSERT INTO items (feed_id, guid, link, created_at, word_count)"
                " VALUES (?, ?, ?, ?, ?)",
                (1, "guid-2", "https://example.com/2", db_now(), 200),
            )
        page = c.get("/feeds/1").text

    assert "items over" in page
    assert "words per fetched article" in page


def test_feed_edit_page_hides_item_stats_line_when_no_items(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text

    assert "items over" not in page


def _first_item_block(xml_text: str) -> str:
    start = xml_text.index("<item>")
    end = xml_text.index("</item>", start) + len("</item>")
    return xml_text[start:end]


def test_feed_xml_no_warning_below_threshold(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            feedstats.bump(conn, 1, summaries=99, day=feedstats.today())
        body = c.get("/feeds/1.xml").text

    assert "pintxos-warning" not in body


def test_feed_xml_warning_at_100_is_first_item(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            feedstats.bump(conn, 1, summaries=100, day=feedstats.today())
        body = c.get("/feeds/1.xml").text

    today = feedstats.today()
    guid = f"pintxos-warning-1-warn-{today}"
    first_item = _first_item_block(body)
    assert guid in first_item
    link = first_item[first_item.index("<link>") + len("<link>") : first_item.index("</link>")]
    assert "/feeds/1" in link
    assert ".xml" not in link


def test_feed_xml_warning_tiers_follow_settings_table(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                ("PINTXOS_WARN_AT", "20"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                ("PINTXOS_WARN_HARD_AT", "30"),
            )
            feedstats.bump(conn, 1, summaries=25, day=feedstats.today())
        body = c.get("/feeds/1.xml").text

        today = feedstats.today()
        warn_guid = f"pintxos-warning-1-warn-{today}"
        first_item = _first_item_block(body)
        assert warn_guid in first_item
        assert "far more than anyone reads" not in first_item

        with db() as conn:
            feedstats.bump(conn, 1, summaries=10, day=feedstats.today())
        body = c.get("/feeds/1.xml").text

        hard_guid = f"pintxos-warning-1-hard-{today}"
        first_item = _first_item_block(body)
        assert hard_guid in first_item
        assert "far more than anyone reads" in first_item


def test_feed_xml_warning_at_120_uses_warn_tier(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            feedstats.bump(conn, 1, summaries=120, day=feedstats.today())
        body = c.get("/feeds/1.xml").text

    today = feedstats.today()
    guid = f"pintxos-warning-1-warn-{today}"
    first_item = _first_item_block(body)
    assert guid in first_item


def test_feed_xml_warning_at_200_is_hard_tier(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            feedstats.bump(conn, 1, summaries=200, day=feedstats.today())
        body = c.get("/feeds/1.xml").text

    today = feedstats.today()
    guid = f"pintxos-warning-1-hard-{today}"
    first_item = _first_item_block(body)
    assert guid in first_item
    assert "far more than anyone reads" in first_item


def test_feed_xml_warning_names_the_feeds_own_model(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            conn.execute("UPDATE feeds SET model = ? WHERE id = 1", ("openai/gpt-5-mini",))
            feedstats.bump(conn, 1, summaries=100, day=feedstats.today())
        body = c.get("/feeds/1.xml").text
        global_model = get_setting("PINTXOS_MODEL")

    first_item = _first_item_block(body)
    assert "openai/gpt-5-mini" in first_item
    assert global_model not in first_item


def test_feed_xml_warn_volume_off_suppresses_warning(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            conn.execute("UPDATE feeds SET warn_volume = 0 WHERE id = 1")
            feedstats.bump(conn, 1, summaries=120, day=feedstats.today())
        body = c.get("/feeds/1.xml").text

    assert "pintxos-warning" not in body


def test_feed_xml_warning_link_uses_base_url_setting(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    monkeypatch.setenv("PINTXOS_BASE_URL", "https://example.test")
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            feedstats.bump(conn, 1, summaries=100, day=feedstats.today())
        body = c.get("/feeds/1.xml").text

    first_item = _first_item_block(body)
    link = first_item[first_item.index("<link>") + len("<link>") : first_item.index("</link>")]
    assert link.startswith("https://example.test")


def _pages_with_base_links(c) -> tuple[str, str, str]:
    """The feed XML (one item, a volume and a pause warning), the output OPML and the Feeds page."""
    c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
    _insert_item(1, "g1")
    with db() as conn:
        conn.execute("UPDATE items SET topic = 'health' WHERE id = 1")
        feedstats.bump(conn, 1, summaries=100, day=feedstats.today())
        conn.execute(
            "INSERT INTO settings(key, value) "
            "VALUES ('PINTXOS_PAUSED_UNTIL', '2026-09-11T09:00:00+00:00')"
        )
    return c.get("/feeds/1.xml").text, c.get("/feeds.opml?output=1").text, c.get("/").text


def _assert_links_use_base(pages: tuple[str, str, str], base: str) -> None:
    feed, opml, index = pages
    for path in ("/items/1", "/feeds/1/mute/health", "/settings", "/feeds/1<"):
        assert f"{base}{path}" in feed
    assert f'xmlUrl="{base}/feeds/1.xml"' in opml
    assert f"pintxosCopy(this, '{base}/feeds/1.xml')" in index
    host = base.split("://")[1].split("/")[0]
    for page in pages:
        assert f"{base}//" not in page
        assert f"{host}//" not in page


@pytest.mark.parametrize("source", ["env", "db"])
@pytest.mark.parametrize(
    ("configured", "base"),
    [
        ("https://example.test", "https://example.test"),
        ("https://example.test/", "https://example.test"),
        ("https://example.test///", "https://example.test"),
        ("  https://example.test/ ", "https://example.test"),
        ("https://example.test/pintxos/", "https://example.test/pintxos"),
    ],
)
def test_base_url_trailing_slash_ignored_in_links(monkeypatch, source, configured, base):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        if source == "env":
            monkeypatch.setenv("PINTXOS_BASE_URL", configured)
        else:
            monkeypatch.delenv("PINTXOS_BASE_URL", raising=False)
            with db() as conn:
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES ('PINTXOS_BASE_URL', ?)",
                    (configured,),
                )
        _assert_links_use_base(_pages_with_base_links(c), base)


@pytest.mark.parametrize("configured", [None, "", "   ", "/", "///", " / / "])
def test_base_url_blank_falls_back_to_request_address(monkeypatch, configured):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    if configured is None:
        monkeypatch.delenv("PINTXOS_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("PINTXOS_BASE_URL", configured)
    with TestClient(app) as c:
        _assert_links_use_base(_pages_with_base_links(c), "http://testserver")


def test_feed_edit_post_patterns_mode_off_stores_zero(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={"filter_ads": "", "ad_patterns_mode": "0"},
            follow_redirects=False,
        )
        assert resp.status_code == 303

    with db() as conn:
        row = conn.execute("SELECT ad_patterns_mode FROM feeds WHERE id = 1").fetchone()
    assert row["ad_patterns_mode"] == 0


def test_feed_edit_post_invalid_regex_rejected_and_unchanged(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={"filter_ads": "1", "ad_patterns_mode": "1", "ad_title_patterns": "ok\n(\n"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/feeds/1?err=")

    with db() as conn:
        row = conn.execute(
            "SELECT filter_ads, ad_title_patterns FROM feeds WHERE id = 1"
        ).fetchone()
    assert row["filter_ads"] is None
    assert row["ad_title_patterns"] is None


def test_feed_edit_post_inherit_stores_null(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        c.post(
            "/feeds/1",
            data={
                "filter_ads": "0",
                "ad_patterns_mode": "1",
                "ad_title_patterns": "giveaway",
            },
            follow_redirects=False,
        )
        # explicit empty ad_title_patterns (field submitted, but blank) clears it
        resp = c.post(
            "/feeds/1",
            data={"filter_ads": "", "ad_patterns_mode": "", "ad_title_patterns": ""},
            follow_redirects=False,
        )
        assert resp.status_code == 303

    with db() as conn:
        row = conn.execute(
            "SELECT filter_ads, ad_patterns_mode, ad_title_patterns FROM feeds WHERE id = 1"
        ).fetchone()
    assert row["filter_ads"] is None
    assert row["ad_patterns_mode"] is None
    assert row["ad_title_patterns"] is None


def test_feed_edit_post_respect_language_off_saved(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={
                "filter_ads": "",
                "ad_patterns_mode": "",
                "ad_title_patterns": "",
                "respect_language": "0",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/?msg=Saved"

        with db() as conn:
            row = conn.execute("SELECT respect_language FROM feeds WHERE id = 1").fetchone()
        assert row["respect_language"] == 0

        page = c.get("/feeds/1").text
        assert 'name="respect_language" value="0" checked' in page


def test_feed_edit_post_respect_language_unknown_choice_rejected(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={
                "filter_ads": "",
                "ad_patterns_mode": "",
                "ad_title_patterns": "",
                "respect_language": "7",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303 and resp.headers["location"].startswith("/feeds/1?err=")


def test_feed_edit_page_shows_pencil_and_title_input(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        c.post(
            "/feeds/1",
            data={
                "title": "FT World",
                "filter_ads": "",
                "ad_patterns_mode": "",
                "ad_title_patterns": "",
            },
            follow_redirects=False,
        )
        page = c.get("/feeds/1").text

    assert 'aria-label="Edit title"' in page
    assert 'name="title"' in page
    assert 'name="title" maxlength="200" value="FT World"' in page
    assert "<h1" in page and "FT World" in page


def test_feed_edit_post_title_saved_and_shown_on_index(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={
                "title": "FT World",
                "filter_ads": "",
                "ad_patterns_mode": "",
                "ad_title_patterns": "",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/?msg=Saved"

        with db() as conn:
            row = conn.execute("SELECT title FROM feeds WHERE id = 1").fetchone()
        assert row["title"] == "FT World"

        page = c.get("/").text
        assert "FT World" in page


def test_feed_edit_post_blank_title_stores_null(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        c.post(
            "/feeds/1",
            data={
                "title": "FT World",
                "filter_ads": "",
                "ad_patterns_mode": "",
                "ad_title_patterns": "",
            },
            follow_redirects=False,
        )
        resp = c.post(
            "/feeds/1",
            data={
                "title": "   ",
                "filter_ads": "",
                "ad_patterns_mode": "",
                "ad_title_patterns": "",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303

    with db() as conn:
        row = conn.execute("SELECT title FROM feeds WHERE id = 1").fetchone()
    assert row["title"] is None


def test_feed_edit_post_title_too_long_rejected_and_unchanged(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={
                "title": "x" * 201,
                "filter_ads": "",
                "ad_patterns_mode": "",
                "ad_title_patterns": "",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/feeds/1?err=")

        with db() as conn:
            row = conn.execute("SELECT title FROM feeds WHERE id = 1").fetchone()
        assert row["title"] is None


def test_feed_edit_page_404_for_unknown_feed():
    with TestClient(app) as c:
        resp = c.get("/feeds/999")
    assert resp.status_code == 404


def test_feed_edit_post_404_for_unknown_feed():
    with TestClient(app) as c:
        resp = c.post(
            "/feeds/999",
            data={"filter_ads": "1", "ad_patterns_mode": "1", "ad_title_patterns": ""},
            follow_redirects=False,
        )
    assert resp.status_code == 404
    assert "location" not in resp.headers


def test_index_has_edit_filters_link_to_feed(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text
    assert 'action="/feeds/1"' in page
    assert _label("Edit") in page
    assert page.count("/feeds/1/poll") == 1


def test_feed_edit_post_unknown_choice_rejected(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1",
            data={"filter_ads": "maybe", "ad_patterns_mode": "", "ad_title_patterns": ""},
            follow_redirects=False,
        )
        assert resp.status_code == 303 and resp.headers["location"].startswith("/feeds/1?err=")
        with db() as conn:
            assert conn.execute("SELECT filter_ads FROM feeds WHERE id = 1").fetchone()[0] is None


def test_index_copy_button_alone_in_output_cell_and_actions_stay_on_one_line(monkeypatch):
    """Copy is alone in the Output cell and its title is the output URL; the actions cell holds exactly
    Edit, Poll now, Delete in that order and is styled never to wrap."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text

    # One cell holds only the Copy button; hovering it shows the output URL.
    cell_start = page.index('<td class="output">')
    cell = page[cell_start : page.index("</td>", cell_start)]
    assert 'title="http://testserver/feeds/1.xml"' in cell
    assert "pintxosCopy(this, " in cell
    assert _label("Copy") in cell
    assert "output-url" not in page and "output-wrap" not in page
    # One cell, one line: no break and no second cell opens before this one closes.
    assert "<br" not in cell
    assert "<td" not in cell[len('<td class="output">') :]
    assert '<td class="copy">' not in page

    # Actions cell: exactly the three buttons, in order, no Copy, no wrapping container.
    start = page.index('<td class="actions">')
    cell = page[start : page.index("</td>", start)]
    assert cell.count("<button") == 3
    assert _label("Copy") not in cell and "pintxosCopy" not in cell
    assert "actions-row" not in page
    order = [cell.index(_label(label)) for label in ("Edit", "Poll now", "Delete")]
    assert order == sorted(order)
    assert page.count("/feeds/1/poll") == 1

    # String guard: the rule that keeps the three buttons on one line.
    assert "td.actions { white-space: nowrap;" in page


def test_table_buttons_carry_feather_icons_for_narrow_screens(monkeypatch):
    """At <=720px the four table buttons collapse to icon-only Feather svgs; above that
    width they stay text buttons (a .label span wraps the visible text either way)."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text

    row_start = page.index('<tr id="feed-1"')
    row_end = page.index("</tr>", row_start) + len("</tr>")
    row = page[row_start:row_end]

    assert row.count("<svg") == 7  # 5 button icons + 2 info-button icons
    for svg_start in (m.start() for m in re.finditer("<svg", row)):
        svg_tag_end = row.index(">", svg_start)
        svg_tag = row[svg_start:svg_tag_end]
        assert 'class="ico' in svg_tag
        assert 'aria-hidden="true"' in svg_tag

    assert 'aria-label="Copy output URL"' in row
    assert 'aria-label="Edit"' in row
    assert 'aria-label="Poll now"' in row
    assert 'aria-label="Delete feed"' in row
    assert "ico-done" in row

    assert "@media (max-width: 720px)" in page
    assert "table button .label { display: none; }" in page
    assert 'querySelector(".label")' in page
    assert '"copied"' in page

    # Media rules add no specificity, so the override block must come after the base rules
    # it overrides, or the later base rules win the cascade at equal specificity.
    label_hidden = page.index("table button .label { display: none; }")
    assert page.index("table button .ico { display: none;") < label_hidden
    assert page.index("td.actions .btn-poll { min-width: 5.5rem; }") < label_hidden
    assert page.index("table button { font-size: 0.75rem; padding: 0.2rem 0.45rem; }") < label_hidden

    # The check svg carries both .ico and .ico-done: inside the media block the .ico-done hide must
    # follow the .ico show (equal specificity, later wins) and precede the .copied show.
    ico_show = page.index("table button .ico { display: inline-block;")
    done_hide = page.index("table button .ico-done { display: none; }", label_hidden)
    copied_show = page.index(".btn-copy.copied .ico-done { display: inline-block; }")
    assert ico_show < done_hide < copied_show

    license_path = Path(__file__).resolve().parents[1] / "docs" / "licenses" / "feather-icons-LICENSE.txt"
    assert license_path.exists()
    license_text = license_path.read_text()
    assert "MIT License" in license_text
    assert "Cole Bemis" in license_text

    for bad in ("cdn", "unpkg", "jsdelivr", "fonts.googleapis"):
        assert bad not in page


def test_index_colgroup_widths_sum_to_100_percent(monkeypatch):
    """Six fixed columns budgeted to fit 968px (1000px viewport) without scroll."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text

    widths = [int(w) for w in re.findall(r'<col style="width: (\d+)%">', page)]
    assert len(widths) == 6
    assert sum(widths) == 100
    assert len(re.findall(r"<th[ >]", page)) == 6
    assert "<th>Status</th>" in page
    assert "<th>Last error</th>" not in page


def test_index_empty_state_colspan_matches_columns():
    with TestClient(app) as c:
        page = c.get("/").text
    assert '<td colspan="6" class="empty">' in page


def test_index_empty_row_present_but_hidden_when_feeds_exist(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        page = c.get("/").text
        assert 'id="feed-empty">' in page
        assert "No feeds yet" in page

        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text
        assert 'id="feed-empty" hidden>' in page
        assert "No feeds yet" in page


def test_phone_layout_hides_items_and_last_polled_source_url_in_info_box(monkeypatch):
    """At <=600px, Items and Last polled collapse; the source URL lives in the info box behind the name and stays reachable; the table still has
    6 <th> and the fixed-layout escape hatch drops its old 640px min-width floor."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text

    assert page.count('<th class="phone-hide">') == 2
    assert page.index('<th class="phone-hide">Items</th>') < page.index(
        '<th class="phone-hide">Last polled</th>'
    )
    assert len(re.findall(r"<th[ >]", page)) == 6

    row_start = page.index('<tr id="feed-1"')
    row_end = page.index("</tr>", row_start)
    row = page[row_start:row_end]
    assert row.count("phone-hide") == 2
    assert 'class="muted url"' not in row
    assert 'aria-controls="src-1"' in row and 'class="info-btn"' in row
    src_btn = row[row.index('aria-controls="src-1"') :]
    assert "M12 16v-4" in src_btn[: src_btn.index("</button>")]  # Lucide info "i"
    assert "ℹ" not in page
    box = row[row.index('id="src-1"') :]
    assert "https://example.com/feed.xml" in box[: box.index("</span></span>")]
    # the search filter reads the first cell's textContent, hidden info box included
    first_td = row[: row.index("</td>")]
    assert "https://example.com/feed.xml" in first_td

    assert '@media (max-width: 600px) { .phone-hide { display: none; } }' in page
    assert "table-layout: auto;" in page
    assert "td.output { min-width: 5rem; }" in page
    assert "min-width: 640px" not in page


def test_feed_edit_radios_keep_their_controls(monkeypatch):
    """The 100%-width field rule must not reach radios, or the controls collapse."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text

    assert page.count('type="radio"') == 15
    assert ".field input, .field textarea { width: 100%; }" not in page
    assert "accent-color: var(--accent)" in page


def test_feed_edit_page_says_global_linked_to_settings(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text
        assert page.count('<a href="/settings">Global</a>') == 3
        assert "Inherit" not in page


def test_feed_edit_page_shows_filtered_title_and_reason(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            conn.execute(
                "UPDATE feeds SET last_polled_at = ?, last_filtered = ? WHERE id = 1",
                (
                    "2026-09-04T00:00:00+00:00",
                    json.dumps([{"title": "Groupon Promo Codes: 60% Off", "reason": "tag:coupons"}]),
                ),
            )
        page = c.get("/feeds/1").text
    assert "Groupon Promo Codes: 60% Off" in page
    assert "tag:coupons" in page
    assert "Nothing filtered at last poll" not in page


def test_feed_edit_page_filter_log_summarize_button_for_topic_and_ad_entries(monkeypatch):
    """A row with a guid gets a Summarize form/button, for both an ad entry and a
    topic entry; a legacy row without a guid gets none."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            conn.execute(
                "UPDATE feeds SET last_polled_at = ?, last_filtered = ? WHERE id = 1",
                (
                    "2026-09-04T00:00:00+00:00",
                    json.dumps(
                        [
                            {
                                "kind": "ad",
                                "title": "Groupon Promo Codes: 60% Off",
                                "reason": "ad: coupon",
                                "guid": "guid-ad",
                                "link": "https://example.com/ad",
                                "published_at": "2026-09-04T00:00:00+00:00",
                            },
                            {
                                "kind": "topic",
                                "title": "Local Team Wins Match",
                                "reason": "topic: sport",
                                "guid": "guid-topic",
                                "link": "https://example.com/sport",
                                "published_at": "2026-09-04T00:00:00+00:00",
                            },
                            {
                                "kind": "ad",
                                "title": "Legacy Entry No Guid",
                                "reason": "ad: coupon",
                            },
                        ]
                    ),
                ),
            )
        page = c.get("/feeds/1").text

    assert page.count('action="/feeds/1/summarize"') == 2
    assert page.count('name="guid" value="guid-ad"') == 1
    assert page.count('name="guid" value="guid-topic"') == 1
    assert "Legacy Entry No Guid" in page
    legacy_row = page.split("Legacy Entry No Guid")[1].split("</li>")[0]
    assert "guid" not in legacy_row
    assert 'title="Summarize this item and include it in the output feed"' in page
    assert page.count("Summarize</button>") == 2


def test_feed_edit_page_shows_empty_state_when_last_filtered_null(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            conn.execute(
                "UPDATE feeds SET last_polled_at = ? WHERE id = 1",
                ("2026-09-04T00:00:00+00:00",),
            )
        page = c.get("/feeds/1").text
    assert "Nothing filtered at last poll" in page


def test_feed_edit_page_not_polled_yet_shows_placeholder(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text
    assert "Not polled yet" in page


def test_feed_edit_page_malformed_last_filtered_does_not_500(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        with db() as conn:
            conn.execute(
                "UPDATE feeds SET last_polled_at = ?, last_filtered = ? WHERE id = 1",
                ("2026-09-04T00:00:00+00:00", "not json"),
            )
        resp = c.get("/feeds/1")
    assert resp.status_code == 200
    assert "Nothing filtered at last poll" in resp.text


def test_settings_page_no_cookies_file_shows_placeholder():
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert "No login saved yet." in page
    assert "No feeds with a paywall right now." in page
    assert 'name="cookies_text"' not in page
    assert 'type="file"' in page
    assert 'name="remove_all"' in page


def test_settings_page_links_cookie_editor():
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert 'href="https://cookie-editor.com"' in page


def test_settings_page_lists_cookie_domains_expiry_and_expiring_soon():
    soon_expiry = int((datetime.now(UTC) + timedelta(days=3)).timestamp())
    write_cookies(
        f".ft.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tabc\n"
        f".ft.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tuid\tdef\n"
        f".economist.com\tTRUE\t/\tFALSE\t{soon_expiry}\tsid\tghi\n"
    )
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert ".ft.com" in page
    assert ".economist.com" in page
    assert "2100-01-01" in page
    # Domain counts appear in the muted summary line.
    assert re.search(r"\.ft\.com — 2 cookies", page)
    assert re.search(r"\.economist\.com — 1 cookie[^s]", page)
    assert "expires soon" in page  # only .economist.com's near-term expiry trips this


def test_settings_expired_cookies_have_no_remove_button_and_remove_all_clears_them():
    past_expiry = int((datetime.now(UTC) - timedelta(days=1)).timestamp())
    write_cookies(f".ft.com\tTRUE\t/\tFALSE\t{past_expiry}\tsid\tabc\n")
    with TestClient(app) as c:
        page = c.get("/settings").text
        assert "all expired" in page
        assert 'action="/settings/cookies/delete"' not in page

        resp = c.post("/settings/cookies", data={"remove_all": "1"}, follow_redirects=False)
        assert resp.status_code in (302, 303, 307, 308)
        location = resp.headers["location"]
        assert "Cookies+removed" in location or "Cookies%20removed" in location

        assert not (data_dir() / "cookies.txt").exists()

        page = c.get("/settings").text

    assert "No login saved yet." in page


def test_settings_cookies_section_is_outside_the_settings_form():
    write_cookies(f".ft.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tabc\n")
    with TestClient(app) as c:
        page = c.get("/settings").text

    form_start = page.index('action="/settings"')
    form_close = page.index("</form>", form_start)
    cookies_heading = page.index("Accessing Pay-Walled Content")
    assert form_close < cookies_heading


def _netscape_cookies_text(value="UPLOADSECRET42"):
    return (
        "# Netscape HTTP Cookie File\n"
        f".ft.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\t{value}\n"
    )


def test_cookies_upload_file_stores_with_0600_and_lists_domain():
    data = _netscape_cookies_text().encode()
    with TestClient(app) as c:
        resp = c.post(
            "/settings/cookies",
            files={"cookies": ("cookies.txt", data, "text/plain")},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert "Cookies+saved" in location or "Cookies%20saved" in location

        mode = stat.S_IMODE(os.stat(cookie_path()).st_mode)
        assert mode == 0o600

        page = c.get("/settings").text
    assert ".ft.com" in page


def test_cookies_upload_file_flash_count_and_flash_count_reflects_load_jar_rules():
    # Future, session (0-expiry), and past-dated cookies: the flash count must
    # reflect load_jar()'s rules (past-dated dropped), not a raw parse of all three.
    past_expiry = 946684800  # 2000-01-01T00:00:00Z
    text = (
        "# Netscape HTTP Cookie File\n"
        f".a.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tabc\n"
        ".b.com\tTRUE\t/\tFALSE\t0\tsess\tdef\n"
        f".c.com\tTRUE\t/\tFALSE\t{past_expiry}\told\tghi\n"
    )
    with TestClient(app) as c:
        resp = c.post(
            "/settings/cookies",
            files={"cookies": ("cookies.txt", text.encode(), "text/plain")},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert (
            "2+cookies+for+2+domains" in location
            or "2%20cookies%20for%202%20domains" in location
        )

        page = c.get("/settings").text
    assert ".a.com" in page
    assert ".b.com" in page


@pytest.mark.parametrize(
    "payload",
    [
        b'{"not": "cookies"}',
        b"\xff\xfe\x00garbage",
    ],
    ids=["garbage-json", "non-utf8"],
)
def test_cookies_upload_bad_payload_rejected_and_existing_kept(payload):
    valid = _netscape_cookies_text().encode()
    with TestClient(app) as c:
        resp = c.post(
            "/settings/cookies",
            files={"cookies": ("cookies.txt", valid, "text/plain")},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        resp2 = c.post(
            "/settings/cookies",
            files={"cookies": ("cookies.txt", payload, "text/plain")},
            follow_redirects=False,
        )
        assert resp2.status_code == 303
        assert "err=" in resp2.headers["location"]

    assert cookie_path().read_bytes() == valid

    leftover = [
        p
        for p in data_dir().iterdir()
        if p.name != "cookies.txt" and not p.name.startswith("pintxos.db")
    ]
    assert leftover == []


def test_cookies_post_without_file_or_remove_all_keeps_file_and_errors():
    text = _netscape_cookies_text()
    cookie_path().write_text(text)
    with TestClient(app) as c:
        resp = c.post("/settings/cookies", data={}, follow_redirects=False)
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert "Choose+a+cookies.txt+file" in location or "Choose%20a%20cookies.txt%20file" in location
        assert location.endswith("#paywall")

        # an empty file input is not "remove everything" either
        resp = c.post(
            "/settings/cookies",
            files={"cookies": ("", b"", "application/octet-stream")},
            follow_redirects=False,
        )
        assert "err=" in resp.headers["location"]

    assert cookie_path().read_text() == text


def test_cookies_remove_all_deletes_existing_file():
    with TestClient(app) as c:
        c.post(
            "/settings/cookies",
            files={"cookies": ("cookies.txt", _netscape_cookies_text().encode(), "text/plain")},
            follow_redirects=False,
        )
        assert cookie_path().exists()

        resp = c.post("/settings/cookies", data={"remove_all": "1"}, follow_redirects=False)
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert "err=" not in location
        assert "Cookies+removed" in location or "Cookies%20removed" in location

        page = c.get("/settings").text

    assert not cookie_path().exists()
    assert "No login saved yet." in page


def test_settings_page_never_prints_raw_cookie_values():
    write_cookies(f".ft.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tUPLOADSECRET42\n")
    with TestClient(app) as c:
        page = c.get("/settings").text

    assert ".ft.com" in page
    assert "UPLOADSECRET42" not in page
    assert "<textarea" not in page[page.index('id="paywall"'):]


def test_settings_paywall_lists_only_feeds_with_a_paywall(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/a.xml"}, follow_redirects=False)
        c.post("/feeds", data={"url": "https://example.org/b.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth="missing", fetch_status="teaser")
        _insert_item(2, "g2", auth="used", fetch_status="ok")

        page = c.get("/settings").text

    paywall = page[page.index('id="paywall"'):]
    assert 'href="/feeds/1#paywall"' in paywall
    assert 'href="/feeds/2#paywall"' not in paywall
    assert "No feeds with a paywall right now." not in paywall


def _insert_item(
    feed_id,
    guid,
    *,
    auth=None,
    link="https://www.example.com/a",
    published_at=None,
    fallback=0,
    fetch_status=None,
    muted=0,
    headline="Headline",
    summary="Summary.",
    original_title="Original",
):
    with db() as conn:
        conn.execute(
            "INSERT INTO items(feed_id, guid, link, original_title, published_at, "
            "headline, summary, fallback, auth, fetch_status, created_at, muted) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                feed_id,
                guid,
                link,
                original_title,
                published_at or db_now(),
                headline,
                summary,
                fallback,
                auth,
                fetch_status,
                db_now(),
                muted,
            ),
        )


def test_index_items_cell_no_longer_shows_login_indicator_counts(monkeypatch):
    """The 'via login / need login / unreadable with login' line left the Items cell
    for the Status column; Items keeps only the count and the ads-skipped line."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)

        _insert_item(1, "g1", auth="used")
        _insert_item(1, "g2", auth="used")
        _insert_item(1, "g3", auth="missing")
        _insert_item(1, "g4", auth="failed")
        _insert_item(1, "g5", auth=None)

        page = c.get("/").text

    assert "<div>5</div>" in page  # item_count for feed 1

    items_cell = _items_cell(page, 1)
    assert "via login" not in items_cell
    assert "need login" not in items_cell
    assert "unreadable with login" not in items_cell

    # No new column: still 6 <th>s, 6 <col> widths.
    widths = re.findall(r'<col style="width: (\d+)%">', page)
    assert len(widths) == 6
    assert len(re.findall(r"<th[ >]", page)) == 6


def test_status_cell_shows_paywalled_with_tooltip_and_settings_link(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth="missing", fetch_status="teaser")
        _insert_item(1, "g2", auth="missing", fetch_status="teaser")
        _insert_item(1, "g3", auth=None, fetch_status="teaser")

        page = c.get("/").text

    assert "3 paywalled" in page
    assert 'aria-controls="fs-1-1"' in page
    assert "no login cookies are saved for" in page
    assert 'href="/feeds/1#paywall"' in page
    assert "add login" in page


def test_status_cell_shows_login_failed_when_cookies_loaded(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth="failed", fetch_status="teaser")
        write_cookies(f".example.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tabc\n")

        page = c.get("/").text

    assert "unreadable with login" in page
    assert "check login" in page
    assert "Cookies for www.example.com are saved" in page
    assert "(earliest expiry 2100-01-01)" in page


def test_status_shows_blocked_by_site_without_check_login_link(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth="failed", fallback=1, fetch_status="blocked")
        write_cookies(f".example.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tabc\n")

        pages = [c.get("/").text, c.get("/feeds/1").text]

    for page in pages:
        assert "1 blocked by site" in page
        assert "check login" not in page
        assert "unreadable with login" not in page
        assert "1 unreadable" not in page


def test_status_shows_blocked_and_login_failed_each_with_own_count(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth="failed", fallback=1, fetch_status="blocked")
        _insert_item(1, "g2", auth="failed", fallback=1, fetch_status="blocked")
        _insert_item(1, "g3", auth="failed", fallback=1, fetch_status="teaser")
        write_cookies(f".example.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tabc\n")

        pages = [c.get("/").text, c.get("/feeds/1").text]

    for page in pages:
        assert "2 blocked by site" in page
        assert "1 unreadable with login" in page


def test_settings_paywall_list_omits_feed_with_only_blocked_items(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        for n in (1, 2):
            c.post(
                "/feeds",
                data={"url": f"https://example.com/{n}.xml"},
                follow_redirects=False,
            )
        _insert_item(1, "g1", auth="failed", fallback=1, fetch_status="blocked")
        _insert_item(2, "g2", auth="failed", fallback=1, fetch_status="teaser")
        write_cookies(f".example.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tabc\n")

        page = c.get("/settings").text

    paywall = page[page.index('id="paywall"') :]
    assert 'href="/feeds/1#paywall"' not in paywall
    assert 'href="/feeds/2#paywall"' in paywall


def test_status_counts_failed_auth_error_as_unreadable_and_lists_it(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth="failed", fallback=1, fetch_status="error")

        page = c.get("/feeds/1").text

    assert "1 unreadable" in page
    assert 'id="unreadable"' in page
    assert "unreadable with login" not in page


def test_status_cell_shows_unreadable_for_error_and_null_fetch_status(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth=None, fallback=1, fetch_status="error")
        _insert_item(1, "g2", auth=None, fallback=1, fetch_status=None)

        page = c.get("/").text

    assert "2 unreadable" in page


def test_feed_edit_page_lists_unreadable_items(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(
            1,
            "g1",
            auth=None,
            fallback=1,
            fetch_status="error",
            original_title="Broken article",
            headline=None,
        )
        _insert_item(
            1,
            "g2",
            auth=None,
            fallback=1,
            fetch_status=None,
            original_title="Stuck article",
            headline=None,
        )
        _insert_item(
            1,
            "g3",
            auth=None,
            fallback=0,
            fetch_status="ok",
            original_title="Fine article",
        )

        page = c.get("/feeds/1").text

    assert "Unreadable" in page
    label_start = page.index(">Unreadable<")
    block_end = page.index("<h2>Status</h2>", label_start)
    block = page[label_start:block_end]

    assert "Broken article" in block
    assert "Stuck article" in block
    assert "Fine article" not in block

    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.org/feed.xml"}, follow_redirects=False)
        _insert_item(2, "h1", auth=None, fallback=0, fetch_status="ok", original_title="Fine article")

        clean_page = c.get("/feeds/2").text

    assert ">Unreadable<" not in clean_page


def test_status_cell_shows_ok_muted_for_clean_feed(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth=None, fetch_status="ok")
        _insert_item(1, "g2", auth=None, fetch_status="ok")

        page = c.get("/").text

    assert '<span class="muted">OK</span>' in page


def test_feed_row_endpoint_matches_status_cell_on_index(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth="missing", fetch_status="teaser")
        _insert_item(1, "g2", auth="missing", fetch_status="teaser")

        page = c.get("/").text
        row = c.get("/feeds/1/row").text.strip()

    start = page.index('<tr id="feed-1"')
    end = page.index("</tr>", start) + len("</tr>")
    assert page[start:end] == row
    assert "2 paywalled" in row


def test_feed_edit_page_status_shows_paywalled_with_tooltip_and_settings_link(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth="missing", fetch_status="teaser")
        _insert_item(1, "g2", auth="missing", fetch_status="teaser")
        _insert_item(1, "g3", auth=None, fetch_status="teaser")

        page = c.get("/feeds/1").text

    assert "<h2>Status</h2>" in page
    assert "3 paywalled" in page
    assert 'aria-controls="fs-1-1"' in page
    assert "no login cookies are saved for" in page
    assert 'href="/feeds/1#paywall"' in page
    assert "add login" in page


def test_feed_edit_page_status_shows_login_failed_when_cookies_loaded(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth="failed", fetch_status="teaser")
        write_cookies(f".example.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tabc\n")

        page = c.get("/feeds/1").text

    assert "1 unreadable with login" in page
    assert "check login" in page
    assert "Cookies for www.example.com are saved" in page
    assert "(earliest expiry 2100-01-01)" in page


def test_feed_edit_page_status_shows_unreadable_for_error_and_null_fetch_status(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth=None, fallback=1, fetch_status="error")
        _insert_item(1, "g2", auth=None, fallback=1, fetch_status=None)

        page = c.get("/feeds/1").text

    assert "2 unreadable" in page


def test_feed_edit_page_status_shows_ok_muted_for_clean_feed(monkeypatch):
    """The Status heading and its (muted) OK line are always shown, even for a feed
    with nothing wrong -- unlike the old Login section, which was omitted entirely."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth=None, fetch_status="ok")
        _insert_item(1, "g2", auth=None, fetch_status="ok")

        page = c.get("/feeds/1").text

    assert "<h2>Status</h2>" in page
    assert '<span class="muted">OK</span>' in page


def test_feed_edit_page_status_excludes_muted_items(monkeypatch):
    """items.muted = 1 rows are topic-muted items stored without a headline/summary
    and never published; the per-feed counts feeding the Status block and the
    retry-fallback button must not count them."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth=None, fetch_status="ok")
        _insert_item(
            1, "g2", auth=None, fetch_status="ok", muted=1, headline=None, summary=None
        )

        page = c.get("/feeds/1").text

    assert "All 1 articles read in full." in page


def test_feed_edit_page_status_domain_ignores_muted_newest_item(monkeypatch):
    """_feed_login_context derives the cookie domain from the most recently
    published item; a newer muted row (never published) must not hijack that
    domain lookup."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(
            1,
            "g1",
            auth="missing",
            fetch_status="teaser",
            link="https://www.example.com/a",
            published_at="2024-01-01T00:00:00+00:00",
        )
        _insert_item(
            1,
            "g2",
            auth=None,
            fetch_status="ok",
            muted=1,
            headline=None,
            summary=None,
            link="https://muted.example.org/x",
            published_at="2024-06-01T00:00:00+00:00",
        )

        page = c.get("/feeds/1").text

    assert "no login cookies are saved for www.example.com" in page
    assert "muted.example.org" not in page


def test_feed_page_status_matches_feeds_table(monkeypatch):
    """The feed-edit page's Status block and the feeds-table Status cell are built
    from the same counts and the same summarize() call; for the same feed they must
    read identically, both the visible phrases and the tooltip text."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth="missing", fetch_status="teaser")
        _insert_item(1, "g2", auth="failed", fetch_status="teaser")
        _insert_item(1, "g3", auth=None, fallback=1, fetch_status="error")
        _insert_item(1, "g4", auth="used", fetch_status="ok")

        index_page = c.get("/").text
        feed_page = c.get("/feeds/1").text

    index_status = _status_cell(index_page, 1)
    feed_status = _feed_page_status(feed_page)

    index_text = _strip_tags(index_status)
    feed_text = _strip_tags(feed_status)

    assert index_text == feed_text
    assert "paywalled" in index_text
    assert "unreadable with login" in index_text
    assert "unreadable" in index_text
    assert _titles(index_status) == _titles(feed_status)


# --- retry-fallback route and pintxos.poll.retry_fallback -------------------


# Each retry-fallback fixture feed is described as a list of
# (guid, fallback, auth) triples, inserted via the shared _insert_item helper.
_WITH_FALLBACK = [("guid-1", 1, "missing"), ("guid-2", 1, None), ("guid-3", 0, "used")]
_NO_FALLBACK = [("guid-1", 0, "used")]
_SINGLE_FALLBACK = [("guid-1", 1, None)]


def _seed_feed(items, url="https://example.com/feed.xml"):
    with db() as conn:
        feed_id = conn.execute(
            "INSERT INTO feeds(url, title, created_at) VALUES (?, ?, ?)",
            (url, "Example Feed", db_now()),
        ).lastrowid
    for guid, fallback, auth in items:
        _insert_item(feed_id, guid, auth=auth, fallback=fallback)
    return feed_id


def _item_rows(feed_id):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM items WHERE feed_id = ? ORDER BY id", (feed_id,)
        ).fetchall()


def test_retry_fallback_route_updates_in_place_and_queues_retry(monkeypatch):
    """The route never deletes: rows stay put, retry_one is queued instead, and
    only the fallback rows for this feed are reported as being retried."""
    feed_id = _seed_feed(_WITH_FALLBACK)
    other_feed_id = _seed_feed(_SINGLE_FALLBACK, "https://other.example.com/feed.xml")

    calls = []
    monkeypatch.setattr(app_module, "retry_one", lambda fid: calls.append(fid))
    with TestClient(app) as c:
        resp = c.post(f"/feeds/{feed_id}/retry-fallback", follow_redirects=False)

    assert resp.status_code == 303
    location = resp.headers["location"]
    assert "Retrying" in location
    assert "2" in location

    rows = _item_rows(feed_id)
    assert {r["guid"] for r in rows} == {"guid-1", "guid-2", "guid-3"}  # nothing deleted

    other_row = _item_rows(other_feed_id)[0]
    assert other_row["fallback"] == 1  # untouched: different feed, never queued

    assert calls == [feed_id]


def test_retry_fallback_route_no_fallback_items_does_not_queue(monkeypatch):
    feed_id = _seed_feed(_NO_FALLBACK)
    calls = []
    monkeypatch.setattr(app_module, "retry_one", lambda fid: calls.append(fid))
    with TestClient(app) as c:
        resp = c.post(f"/feeds/{feed_id}/retry-fallback", follow_redirects=False)

    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith(f"/feeds/{feed_id}?")
    assert "Nothing to retry" in location or "Nothing%20to%20retry" in location

    assert calls == []

    rows = _item_rows(feed_id)
    assert {r["guid"] for r in rows} == {"guid-1"}


def test_retry_fallback_route_unknown_feed_404(monkeypatch):
    monkeypatch.setattr(app_module, "retry_one", lambda fid: None)
    with TestClient(app) as c:
        resp = c.post("/feeds/999/retry-fallback", follow_redirects=False)
    assert resp.status_code == 404


def test_feed_edit_page_retry_form_pluralizes_fallback_count(monkeypatch):
    monkeypatch.setattr(app_module, "retry_one", lambda fid: None)

    plural_feed_id = _seed_feed(_WITH_FALLBACK, "https://example.com/plural.xml")
    with TestClient(app) as c:
        page = c.get(f"/feeds/{plural_feed_id}").text
    assert "Retry 2 items" in page

    singular_feed_id = _seed_feed(_SINGLE_FALLBACK, "https://example.com/singular.xml")
    with TestClient(app) as c:
        page = c.get(f"/feeds/{singular_feed_id}").text
    assert "Retry 1 item" in page
    assert "Retry 1 items" not in page

    no_fallback_feed_id = _seed_feed(_NO_FALLBACK, "https://example.com/none.xml")
    with TestClient(app) as c:
        page = c.get(f"/feeds/{no_fallback_feed_id}").text
    assert "retry-fallback" not in page


@pytest.mark.parametrize(
    "fetch_ok, expect_auth, expect_fallback, expect_headline",
    [
        (True, None, 0, "New Headline"),
        (False, "missing", 1, "Headline"),
    ],
)
def test_retry_fallback_updates_row_in_place_on_success_or_records_auth_on_failure(
    monkeypatch, fetch_ok, expect_auth, expect_fallback, expect_headline
):
    """poll.retry_fallback updates the existing row (never inserts/deletes): on a
    successful fetch the headline/summary/word_count are refreshed and fallback
    clears; on a repeat failure only auth is recorded and the row stays a fallback."""
    feed_id = _seed_feed(_SINGLE_FALLBACK)

    if fetch_ok:
        monkeypatch.setattr(poll, "fetch_article", lambda link: ("FULL ARTICLE TEXT " * 20, "ok", []))
        monkeypatch.setattr(
            poll,
            "summarize",
            lambda text, original_title, url, respect_language=None, model=None: (
                "New Headline",
                "New summary",
                model,
            ),
        )
    else:
        monkeypatch.setattr(poll, "fetch_article", lambda link: (None, "error", []))

        def boom_summarize(*_args, **_kwargs):
            raise AssertionError("summarize should not be called when the fetch fails")

        monkeypatch.setattr(poll, "summarize", boom_summarize)

    poll.retry_fallback(feed_id)

    rows = _item_rows(feed_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["guid"] == "guid-1"  # same row, not a new insert
    assert row["fallback"] == expect_fallback
    assert row["headline"] == expect_headline
    assert row["auth"] == expect_auth
    assert feed_id not in poll._status


@pytest.mark.parametrize("error", ["missing_api_key", "summarize_error"])
def test_retry_fallback_error_paths(monkeypatch, error):
    """poll.retry_fallback's own try/except around summarize(): MissingApiKey stops
    the loop immediately (later rows untouched, last_error set); SummarizeError
    just skips that row (fallback=1 kept) and the loop continues to the next one."""
    feed_id = _seed_feed([("guid-1", 1, None), ("guid-2", 1, None)])
    monkeypatch.setattr(poll, "fetch_article", lambda link: ("FULL ARTICLE TEXT " * 20, "ok", []))

    from pintxos.summarize import MissingApiKey, SummarizeError

    calls = []

    def fake_summarize(text, original_title, url, respect_language=None, model=None):
        calls.append(url)
        if error == "missing_api_key":
            raise MissingApiKey("ANTHROPIC_API_KEY not set")
        if len(calls) == 1:
            raise SummarizeError("API said no")
        return "New Headline", "New summary", model

    monkeypatch.setattr(poll, "summarize", fake_summarize)

    poll.retry_fallback(feed_id)

    rows = {r["guid"]: r for r in _item_rows(feed_id)}
    if error == "missing_api_key":
        assert len(calls) == 1  # stopped before the second item
        assert rows["guid-1"]["fallback"] == 1
        assert rows["guid-2"]["fallback"] == 1
        with db() as conn:
            feed = conn.execute("SELECT * FROM feeds WHERE id = ?", (feed_id,)).fetchone()
        assert "ANTHROPIC_API_KEY" in feed["last_error"]
    else:
        assert len(calls) == 2  # loop continued past the failed item
        assert rows["guid-1"]["fallback"] == 1  # left as fallback: summarize failed
        assert rows["guid-2"]["fallback"] == 0  # second item's summarize succeeded
        assert rows["guid-2"]["headline"] == "New Headline"


def test_retry_one_queues_retry_fallback(monkeypatch):
    calls = []
    monkeypatch.setattr(poll, "retry_fallback", lambda fid: calls.append(fid))

    class FakeScheduler:
        def add_job(self, func, args, id, replace_existing, misfire_grace_time):
            calls.append(("queued", id))

    monkeypatch.setattr(poll, "scheduler", FakeScheduler())
    poll.retry_one(42)
    assert ("queued", "retry-42") in calls


def _insert_unsummarized(feed_id, guid, *, attempts=3, fallback=0, muted=0):
    """A row with no summary: fallback=0 means the article itself fetched fine."""
    _insert_item(
        feed_id,
        guid,
        fallback=fallback,
        muted=muted,
        headline=None,
        summary=None,
        fetch_status="ok",
        original_title=f"Title {guid}",
    )
    with db() as conn:
        conn.execute(
            "UPDATE items SET summarize_attempts = ?, summarize_error = ? "
            "WHERE feed_id = ? AND guid = ?",
            (attempts, "AI service down", feed_id, guid),
        )


def test_retry_button_counts_exhausted_row_with_fetched_article_end_to_end(monkeypatch):
    """pintxos-hnm: an item whose article fetched fine (fallback = 0) but whose three
    summarize attempts are used up, in a feed with no fallback = 1 rows, must get the
    retry button, the route must queue the retry, and the retry must revive the row
    so the feed output loses the 'Not summarized' note."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)

    class SyncScheduler:
        def add_job(self, func, args, id, replace_existing, misfire_grace_time):
            func(*args)

    monkeypatch.setattr(poll, "scheduler", SyncScheduler())
    monkeypatch.setattr(poll, "fetch_article", lambda link: ("FULL ARTICLE TEXT " * 20, "ok", []))
    monkeypatch.setattr(
        poll, "summarize", lambda text, title, url, **kwargs: ("H", "S", kwargs.get("model"))
    )
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_unsummarized(1, "g1")
        assert all(r["fallback"] == 0 for r in _item_rows(1))

        assert "Not summarized" in c.get("/feeds/1.xml").text
        page = c.get("/feeds/1").text
        assert "Retry 1 item<" in page
        assert "Retry 1 items" not in page

        resp = c.post("/feeds/1/retry-fallback", follow_redirects=False)
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert "Nothing" not in location
        assert "Retrying 1 item" in location.replace("%20", " ")

        row = _item_rows(1)[0]
        assert row["summary"] == "S"
        assert row["summarize_attempts"] == 0
        assert "Not summarized" not in c.get("/feeds/1.xml").text
        assert "retry-fallback" not in c.get("/feeds/1").text


def _set_pause(until_dt):
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
            ("PINTXOS_PAUSED_UNTIL", until_dt.isoformat()),
        )


def test_retry_route_while_paused_says_so_and_queues_nothing(monkeypatch):
    feed_id = _seed_feed(_WITH_FALLBACK)
    calls = []
    monkeypatch.setattr(app_module, "retry_one", lambda fid: calls.append(fid))
    _set_pause(datetime.now(UTC) + timedelta(minutes=20))
    with TestClient(app) as c:
        resp = c.post(f"/feeds/{feed_id}/retry-fallback", follow_redirects=False)
        missing = c.post("/feeds/9999/retry-fallback", follow_redirects=False)
    assert resp.status_code == 303
    location = resp.headers["location"].replace("%20", " ")
    assert location.startswith(f"/feeds/{feed_id}?")
    assert "err=" in location
    assert "paused" in location
    assert "nothing was retried" in location
    assert "msg=" not in location
    assert calls == []
    assert missing.status_code == 404


def test_retry_route_with_past_pause_retries_normally(monkeypatch):
    feed_id = _seed_feed(_WITH_FALLBACK)
    calls = []
    monkeypatch.setattr(app_module, "retry_one", lambda fid: calls.append(fid))
    _set_pause(datetime.now(UTC) - timedelta(minutes=5))
    with TestClient(app) as c:
        resp = c.post(f"/feeds/{feed_id}/retry-fallback", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/?")
    assert "Retrying 2 items" in resp.headers["location"].replace("%20", " ")
    assert calls == [feed_id]


def test_retry_route_paused_with_nothing_to_retry_says_nothing_to_retry(monkeypatch):
    feed_id = _seed_feed(_NO_FALLBACK)
    calls = []
    monkeypatch.setattr(app_module, "retry_one", lambda fid: calls.append(fid))
    _set_pause(datetime.now(UTC) + timedelta(minutes=20))
    with TestClient(app) as c:
        resp = c.post(f"/feeds/{feed_id}/retry-fallback", follow_redirects=False)
    location = resp.headers["location"].replace("%20", " ")
    assert location.startswith(f"/feeds/{feed_id}?")
    assert "Nothing to retry" in location
    assert "paused" not in location
    assert calls == []


def test_retry_route_redirect_pages_show_their_message(monkeypatch):
    monkeypatch.setattr(app_module, "retry_one", lambda fid: None)
    nothing = _seed_feed(_NO_FALLBACK)
    paused = _seed_feed(_WITH_FALLBACK, url="https://example.com/other.xml")
    with TestClient(app) as c:
        r = c.post(f"/feeds/{nothing}/retry-fallback", follow_redirects=True)
        assert r.url.path == f"/feeds/{nothing}"
        assert "Nothing to retry" in r.text
        _set_pause(datetime.now(UTC) + timedelta(minutes=20))
        r = c.post(f"/feeds/{paused}/retry-fallback", follow_redirects=True)
        assert r.url.path == f"/feeds/{paused}"
        assert "nothing was retried" in r.text


def _row_html(page: str, feed_id: int) -> str:
    start = page.index(f'<tr id="feed-{feed_id}"')
    return page[start : page.index("</tr>", start)]


_SKIP_NOTE = "Retry skipped: polling is paused until 2099-01-02 03:04 UTC; nothing was retried"


def _set_last_error(feed_id, text):
    with db() as conn:
        conn.execute("UPDATE feeds SET last_error = ? WHERE id = ?", (text, feed_id))


def test_skipped_retry_note_renders_neutral_not_failed_on_both_paths(monkeypatch):
    feed_id = _seed_feed(_SINGLE_FALLBACK)
    _set_last_error(feed_id, _SKIP_NOTE)
    with TestClient(app) as c:
        for html_ in (_row_html(c.get("/").text, feed_id), c.get(f"/feeds/{feed_id}/row").text):
            assert _SKIP_NOTE in html_
            assert 'class="error"' not in html_
            assert "Failed" not in html_
            assert "btn-danger\" aria-label=\"Poll now" not in html_
            assert "Poll now</span>" in html_
        monkeypatch.setattr(app_module, "poll_status", {feed_id: "Summarizing 1/2"})
        for html_ in (_row_html(c.get("/").text, feed_id), c.get(f"/feeds/{feed_id}/row").text):
            assert "Polling…" in html_
            assert _SKIP_NOTE in html_
            assert 'class="error"' not in html_


def test_real_last_error_still_renders_error_and_failed_on_both_paths():
    feed_id = _seed_feed(_SINGLE_FALLBACK)
    _set_last_error(feed_id, "boom <b>x</b>")
    with TestClient(app) as c:
        for html_ in (_row_html(c.get("/").text, feed_id), c.get(f"/feeds/{feed_id}/row").text):
            assert '<div class="error">boom &lt;b&gt;x&lt;/b&gt;</div>' in html_
            assert "Failed" in html_


def test_retry_queued_before_pause_leaves_note_when_it_runs(monkeypatch):
    """The click is accepted while not paused; a pause begins while the job waits
    behind a running poll; the held job then runs and says it did nothing."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    held = []

    class HoldingScheduler:
        def add_job(self, func, args, id, replace_existing, misfire_grace_time):
            held.append((func, args))

    def boom(*_a, **_k):
        raise AssertionError("must not be called while paused")

    monkeypatch.setattr(poll, "scheduler", HoldingScheduler())
    monkeypatch.setattr(poll, "fetch_article", boom)
    monkeypatch.setattr(poll, "summarize", boom)
    feed_id = _seed_feed(_SINGLE_FALLBACK)
    before = [dict(r) for r in _item_rows(feed_id)]
    with TestClient(app) as c:
        resp = c.post(f"/feeds/{feed_id}/retry-fallback", follow_redirects=False)
        assert resp.headers["location"].startswith("/?")
        assert len(held) == 1
        _set_pause(datetime.now(UTC) + timedelta(minutes=20))
        func, args = held[0]
        func(*args)
        with db() as conn:
            err = conn.execute("SELECT last_error FROM feeds WHERE id = ?", (feed_id,)).fetchone()[0]
        assert err.startswith("Retry skipped: polling is paused until ")
        assert "nothing was retried" in err
        row = _row_html(c.get("/").text, feed_id)
        assert "Retry skipped" in row
        assert "Failed" not in row
    assert [dict(r) for r in _item_rows(feed_id)] == before


def test_retry_count_matches_manual_retry_selection(monkeypatch):
    """Page count and route count use the manual retry's selection: a row that is both
    fallback and unsummarized counts once, a held row on the automatic schedule
    (attempts 1) counts, a muted unsummarized row does not."""
    calls = []
    monkeypatch.setattr(app_module, "retry_one", lambda fid: calls.append(fid))
    feed_id = _seed_feed([("plain", 0, None), ("fb", 1, None)])
    _insert_unsummarized(feed_id, "both", fallback=1)
    _insert_unsummarized(feed_id, "held", attempts=1)
    _insert_unsummarized(feed_id, "muted", muted=1)
    with TestClient(app) as c:
        page = c.get(f"/feeds/{feed_id}").text
        assert "Retry 3 items" in page  # fb, both (once), held
        resp = c.post(f"/feeds/{feed_id}/retry-fallback", follow_redirects=False)
    assert "Retrying 3 items" in resp.headers["location"].replace("%20", " ")
    assert calls == [feed_id]


def test_retry_button_absent_and_route_nothing_when_only_muted_unsummarized(monkeypatch):
    calls = []
    monkeypatch.setattr(app_module, "retry_one", lambda fid: calls.append(fid))
    feed_id = _seed_feed(_NO_FALLBACK)
    _insert_unsummarized(feed_id, "muted", muted=1)
    with TestClient(app) as c:
        assert "retry-fallback" not in c.get(f"/feeds/{feed_id}").text
        resp = c.post(f"/feeds/{feed_id}/retry-fallback", follow_redirects=False)
    assert "Nothing to retry" in resp.headers["location"].replace("%20", " ")
    assert calls == []


def test_retry_fallback_route_clears_status_and_reenables_poll_now(monkeypatch):
    """End-to-end regression for pintxos-q7a: a manual POST /retry-fallback must
    clear the feed's in-memory status once the (synchronous, here) job finishes,
    so /status stops reporting it and the Poll now button re-enables. Before the
    fix, retry_fallback only cleared status if it still held _QUEUED, but retry_one
    replaces _QUEUED with "Retrying i/total" during the run, so the guard never
    fired and the feed was stuck "Queued" forever."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)

    class SyncScheduler:
        def __init__(self):
            self.calls = []

        def add_job(self, func, args, id, replace_existing, misfire_grace_time):
            self.calls.append(id)
            func(*args)

    sync_scheduler = SyncScheduler()
    monkeypatch.setattr(poll, "scheduler", sync_scheduler)
    monkeypatch.setattr(poll, "fetch_article", lambda link: ("FULL ARTICLE TEXT " * 20, "ok", []))
    monkeypatch.setattr(
        poll, "summarize", lambda text, title, url, **kwargs: ("H", "S", kwargs.get("model"))
    )

    with TestClient(app) as c:
        resp = c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        assert resp.status_code == 303
        _insert_item(1, "guid-1", fallback=1)

        resp = c.post("/feeds/1/retry-fallback", follow_redirects=False)
        assert resp.status_code == 303
        assert "retry-1" in sync_scheduler.calls

        rows = _item_rows(1)
        assert len(rows) == 1
        assert rows[0]["fallback"] == 0

        status_json = c.get("/status").json()
        assert "1" not in status_json

        row_html = c.get("/feeds/1/row").text
        assert 'aria-label="Poll now"' in row_html
        assert "btn-polling" not in row_html
        assert "disabled" not in row_html
        assert "Polling…" not in row_html

        # Negative control: with a real "Queued" status the disabled/polling
        # variant must render, proving the assertions above are not vacuous.
        try:
            poll._status[1] = poll._QUEUED
            queued_html = c.get("/feeds/1/row").text
            assert "btn-polling" in queued_html
            assert "disabled" in queued_html
        finally:
            poll._status.pop(1, None)


# --- POST /feeds/{id}/summarize ---------------------------------------------


def test_summarize_route_unknown_feed_404(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        resp = c.post("/feeds/999/summarize", data={"guid": "guid-1"}, follow_redirects=False)
    assert resp.status_code == 404


def test_summarize_route_item_not_found_redirects_with_err(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    monkeypatch.setattr(app_module, "filtered_entry", lambda feed_id, guid: None)
    calls = []
    monkeypatch.setattr(app_module, "summarize_one", lambda feed_id, guid: calls.append((feed_id, guid)))
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post("/feeds/1/summarize", data={"guid": "guid-1"}, follow_redirects=False)

    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith("/feeds/1?")
    assert "err=" in location
    assert "Item+not+found" in location or "Item%20not%20found" in location
    assert calls == []


def test_summarize_route_queues_summarize_one_and_redirects_with_msg(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    monkeypatch.setattr(
        app_module,
        "filtered_entry",
        lambda feed_id, guid: {"kind": "ad", "title": "t", "guid": guid, "link": "l"},
    )
    calls = []
    monkeypatch.setattr(app_module, "summarize_one", lambda feed_id, guid: calls.append((feed_id, guid)))
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post("/feeds/1/summarize", data={"guid": "guid-1"}, follow_redirects=False)

    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith("/feeds/1?")
    assert "msg=" in location
    assert calls == [(1, "guid-1")]


def test_feed_xml_caps_items_at_items_per_feed(monkeypatch):
    """The DB keeps more rows than the output feed shows: the RSS body is capped at
    PINTXOS_ITEMS_PER_FEED, dropping the oldest-dated rows beyond it."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    monkeypatch.setenv("PINTXOS_ITEMS_PER_FEED", "3")
    per_feed = int(get_setting("PINTXOS_ITEMS_PER_FEED"))
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        base = datetime(2026, 1, 1, tzinfo=UTC)
        for n in range(per_feed + 1):  # oldest first, so guid-0 is the one that drops
            _insert_item(1, f"guid-{n}", published_at=(base + timedelta(days=n)).isoformat())
        body = c.get("/feeds/1.xml").text

    assert body.count("<item>") == per_feed
    assert "guid-0" not in body
    for n in range(1, per_feed + 1):
        assert f"guid-{n}" in body


def test_stats_page_empty_db_shows_empty_state_and_nav():
    with TestClient(app) as c:
        resp = c.get("/stats")
    assert resp.status_code == 200
    page = resp.text
    assert (
        "Nothing to count yet. Add a feed and Pintxøs starts tallying after the first poll."
        in page
    )
    assert '<a href="/stats" aria-current="page">Stats</a>' in page
    nav = page[page.index("<nav>") : page.index("</nav>")]
    assert nav.index(">Feeds<") < nav.index(">Stats<") < nav.index(">Settings<")


def test_stats_page_hero_counts_kept_items_today():
    summary_text = " ".join(["word"] * 50)
    created = f"{feedstats.today()}T09:00:00+00:00"
    with db() as conn:
        feed_id = conn.execute(
            "INSERT INTO feeds (url, title, created_at) VALUES (?, ?, ?)",
            ("https://example.com/feed.xml", "Example", created),
        ).lastrowid
        for guid in ("a", "b"):
            conn.execute(
                "INSERT INTO items (feed_id, guid, link, created_at, muted, word_count, summary)"
                " VALUES (?, ?, ?, ?, 0, 500, ?)",
                (feed_id, guid, f"https://example.com/{guid}", created, summary_text),
            )
    with TestClient(app) as c:
        page = c.get("/stats").text

    assert re.search(r'<strong class="fig">2</strong>\s+articles', page)
    saved = re.search(r'corresponding to <strong class="fig">([^<]+)</strong> of reading', page)
    assert saved and saved.group(1) != "0m"
    assert len(re.findall(r'class="spark-bar[ "]', page)) == 7
    assert "Nothing to count yet" not in page


@pytest.mark.parametrize(
    ("minutes", "expected"), [(0, "0m"), (17, "17m"), (180, "3h"), (5237, "87h and 17m")]
)
def test_format_minutes(minutes, expected):
    assert app_module.format_minutes(minutes) == expected


def test_settings_post_local_model_saves_without_any_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "local:glm4:9b",
                "local_llm_url": " http://host.docker.internal:11434/v1 ",
                "poll_minutes": "30",
                "items_per_feed": "50",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]
        page = c.get("/settings").text

    assert get_setting("PINTXOS_MODEL") == "local:glm4:9b"
    assert get_setting("PINTXOS_LOCAL_LLM_URL") == "http://host.docker.internal:11434/v1"
    assert "http://host.docker.internal:11434/v1" in page


def test_settings_test_route_exercises_local_endpoint(monkeypatch):
    seen = []

    def fake_post(url, **kwargs):
        seen.append(url)
        return type("R", (), {
            "status_code": 200,
            "text": "",
            "json": lambda self: {"choices": [{"message": {"content": "OK"}}]},
        })()

    monkeypatch.setenv("PINTXOS_MODEL", "local:m")
    monkeypatch.setenv("PINTXOS_LOCAL_LLM_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setattr("pintxos.llm.httpx.post", fake_post)
    with TestClient(app) as c:
        resp = c.post("/settings/test", follow_redirects=False)
        assert "err=" not in resp.headers["location"]
    assert seen == ["http://127.0.0.1:9/v1/chat/completions"]


def test_settings_post_empty_local_model_rejected():
    before = get_setting("PINTXOS_MODEL")
    with TestClient(app) as c:
        for bad in ("local:", " local: ", "local:   "):
            resp = c.post(
                "/settings",
                data={"model": bad, "poll_minutes": "30", "items_per_feed": "50"},
                follow_redirects=False,
            )
            assert resp.status_code == 303
            assert "err=" in resp.headers["location"]
    assert get_setting("PINTXOS_MODEL") == before


def test_feed_edit_empty_local_model_rejected():
    feed_id = _seed_feed([])
    with TestClient(app) as c:
        for bad in ("local:", " local: ", "local:   "):
            resp = c.post(f"/feeds/{feed_id}", data={"model": bad}, follow_redirects=False)
            assert resp.status_code == 303
            assert "err=" in resp.headers["location"]
    with db() as conn:
        row = conn.execute("SELECT model FROM feeds WHERE id = ?", (feed_id,)).fetchone()
    assert row["model"] is None


def test_settings_post_local_fallback_model_rejected(monkeypatch):
    monkeypatch.delenv("PINTXOS_FALLBACK_MODEL", raising=False)
    with TestClient(app) as c:
        resp = c.post(
            "/settings",
            data={
                "model": "local:glm4:9b",
                "fallback_model": "local:x",
                "poll_minutes": "30",
                "items_per_feed": "50",
            },
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert "err=" in resp.headers["location"]
    assert get_setting("PINTXOS_FALLBACK_MODEL") != "local:x"


def test_model_help_names_local_provider_on_settings_and_feed_edit_pages():
    feed_id = _seed_feed([])
    phrase = "go to your own OpenAI-compatible server such as Ollama"
    with TestClient(app) as c:
        assert phrase in c.get("/settings").text
        assert phrase in c.get(f"/feeds/{feed_id}").text


def _bypass_row():
    with db() as conn:
        return conn.execute(
            "SELECT bypass_cache, typeof(bypass_cache) AS t, title FROM feeds WHERE id = 1"
        ).fetchone()


def test_feed_edit_page_bypass_cache_off_by_default(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text
    assert "Bypass feed cache" in page
    assert 'name="bypass_cache" value="" checked' in page
    assert 'name="bypass_cache" value="1" checked' not in page


def test_feed_edit_post_bypass_cache_on_then_off(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post("/feeds/1", data={"bypass_cache": "1"}, follow_redirects=False)
        assert resp.status_code == 303 and resp.headers["location"] == "/?msg=Saved"
        row = _bypass_row()
        assert row["bypass_cache"] == 1 and row["t"] == "integer"
        page = c.get("/feeds/1").text
        assert 'name="bypass_cache" value="1" checked' in page
        assert 'name="bypass_cache" value="" checked' not in page

        c.post("/feeds/1", data={"bypass_cache": "0"}, follow_redirects=False)
        assert _bypass_row()["bypass_cache"] is None
        page = c.get("/feeds/1").text
        assert 'name="bypass_cache" value="" checked' in page
        assert 'name="bypass_cache" value="1" checked' not in page


def test_feed_edit_post_bypass_cache_invalid_rejected(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        c.post("/feeds/1", data={"bypass_cache": "1", "title": "Keep"}, follow_redirects=False)
        resp = c.post(
            "/feeds/1", data={"bypass_cache": "2", "title": "Changed"}, follow_redirects=False
        )
        assert resp.status_code == 303 and resp.headers["location"].startswith("/feeds/1?err=")
        row = _bypass_row()
        assert row["bypass_cache"] == 1 and row["title"] == "Keep"


def test_feed_edit_post_without_bypass_cache_leaves_it_off(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        resp = c.post("/feeds/1", data={"title": "Hello"}, follow_redirects=False)
        assert resp.status_code == 303
        row = _bypass_row()
        assert row["bypass_cache"] is None and row["title"] == "Hello"


def _fs_ids(html):
    return re.findall(r'aria-controls="(fs-[^"]+)"', html)


def test_index_fetch_status_info_ids_are_unique_across_feeds(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/a.xml"}, follow_redirects=False)
        c.post("/feeds", data={"url": "https://example.com/b.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth=None, fetch_status="teaser")
        _insert_item(2, "h1", auth=None, fetch_status="teaser")
        page = c.get("/").text

    ids = re.findall(r'\bid="([^"]+)"', page)
    assert len(ids) == len(set(ids))
    fs = _fs_ids(page)
    assert len(fs) >= 2 and len(fs) == len(set(fs))
    assert any(i.startswith("fs-1-") for i in fs) and any(i.startswith("fs-2-") for i in fs)


def test_feed_edit_status_card_uses_info_component_without_id_collisions(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth=None, fetch_status="teaser")
        page = c.get("/feeds/1").text

    status = page[page.index("<h2>Status</h2>"):]
    assert 'class="info-btn"' in status and 'aria-controls="fs-1-1"' in status
    assert '<span class="info-box" id="fs-1-1" role="note">' in status
    ids = re.findall(r'\bid="([^"]+)"', page)
    assert len(ids) == len(set(ids))


def test_phone_wraps_titles_and_status_between_words_but_url_fallback_stays_breakable(monkeypatch):
    """pintxos-ijh: the <=600px whole-word rule must come after the base th/td anywhere rule,
    and a URL-only title keeps its own class so it can still break anywhere."""
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/").text

    base = page.index("th, td { text-align: left;")
    rule = page.index("td .title, td .fetch-status")
    assert rule > base
    assert "overflow-wrap: normal" in page[rule : page.index("}", rule)]
    assert "td .url-fallback" not in page[rule : page.index("}", rule)]
    assert "td .fetch-status + a" in page[rule : page.index("}", rule)]
    row = page[page.index('<tr id="feed-1"') :]
    assert '<span class="url-fallback">https://example.com/feed.xml</span>' in row


def _cookie_rows(path=None):
    jar = load_jar(path or cookie_path())
    return sorted((c.name, c.value, c.domain, c.path, c.expires) for c in jar) if jar else []


def _paywall_setup(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    write_cookies(
        f".ft.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tOLDFT\n"
        f"www.ft.com\tFALSE\t/\tFALSE\t{FUTURE_EXPIRY}\tother\tOLDWWW\n"
        f".other.org\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tkeep\tKEEPME\n"
        "news.example\tFALSE\t/x\tTRUE\t0\tsess\tSESS\n"
    )


def test_feed_page_has_paywall_tab_with_prefilled_textarea_and_own_form(monkeypatch):
    _paywall_setup(monkeypatch)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://www.ft.com/rss"}, follow_redirects=False)
        page = c.get("/feeds/1").text
    assert '<a href="#paywall">Paywall</a>' in page
    tabs = page[page.index('class="set-tabs"') :]
    card = tabs[tabs.index('id="paywall"') :]
    card = card[: card.index("</section>")]
    assert page.index("</form>", page.index('id="feed-form"')) < page.index('id="paywall"')
    assert 'action="/feeds/1/cookies"' in card
    assert "<textarea" in card and "OLDFT" in card and "OLDWWW" in card
    assert "KEEPME" not in card
    assert "Shown in plain text" in card


def test_feed_paywall_save_replaces_only_that_site(monkeypatch):
    _paywall_setup(monkeypatch)
    before = _cookie_rows()
    keep = [r for r in before if r[2] in (".other.org", "news.example")]
    paste = f"# Netscape HTTP Cookie File\r\n.ft.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tNEW\r\n"
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://www.ft.com/rss"}, follow_redirects=False)
        resp = c.post("/feeds/1/cookies", data={"cookies_text": paste, "site": "www.ft.com"}, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/feeds/1?msg=Login%20saved")
        assert resp.headers["location"].endswith("#paywall")
        page = c.get("/feeds/1").text
    rows = _cookie_rows()
    assert [r for r in rows if r[2] in (".other.org", "news.example")] == keep
    ft = [r for r in rows if "ft.com" in r[2]]
    assert [(r[0], r[1]) for r in ft] == [("sid", "NEW")]
    assert stat.S_IMODE(os.stat(cookie_path()).st_mode) == 0o600
    assert "NEW" in page and "OLDFT" not in page


def test_feed_paywall_save_without_header_creates_file(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    paste = f".ft.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tNEW\n"
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://www.ft.com/rss"}, follow_redirects=False)
        resp = c.post("/feeds/1/cookies", data={"cookies_text": paste, "site": "www.ft.com"}, follow_redirects=False)
    assert "Login%20saved%3A%201%20cookies" in resp.headers["location"]
    assert [(r[0], r[1]) for r in _cookie_rows()] == [("sid", "NEW")]


def test_feed_paywall_empty_paste_removes_only_that_site(monkeypatch):
    _paywall_setup(monkeypatch)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://www.ft.com/rss"}, follow_redirects=False)
        resp = c.post("/feeds/1/cookies", data={"cookies_text": "", "site": "www.ft.com"}, follow_redirects=False)
    assert "msg=Login%20removed" in resp.headers["location"]
    assert sorted({r[2] for r in _cookie_rows()}) == [".other.org", "news.example"]


def test_feed_paywall_empty_paste_last_site_removes_file(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    write_cookies(f".ft.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tOLD\n")
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://www.ft.com/rss"}, follow_redirects=False)
        c.post("/feeds/1/cookies", data={"cookies_text": "", "site": "www.ft.com"}, follow_redirects=False)
    assert not cookie_path().exists()


@pytest.mark.parametrize("paste", ["this is not a cookie file\n", "x" * (1024 * 1024 + 1)])
def test_feed_paywall_bad_or_huge_paste_errors_and_leaves_file_unchanged(monkeypatch, paste):
    _paywall_setup(monkeypatch)
    before = cookie_path().read_bytes()
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://www.ft.com/rss"}, follow_redirects=False)
        resp = c.post("/feeds/1/cookies", data={"cookies_text": paste, "site": "www.ft.com"}, follow_redirects=False)
    assert resp.headers["location"].startswith("/feeds/1?err=")
    assert resp.headers["location"].endswith("#paywall")
    assert cookie_path().read_bytes() == before


def test_feed_paywall_unknown_feed_is_404():
    with TestClient(app) as c:
        assert c.post("/feeds/99/cookies", data={"cookies_text": "", "site": "x"}).status_code == 404


def _post_paywall(paste, site="www.ft.com"):
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://www.ft.com/rss"}, follow_redirects=False)
        return c.post(
            "/feeds/1/cookies", data={"cookies_text": paste, "site": site}, follow_redirects=False
        )


def test_feed_paywall_form_posts_the_shown_site(monkeypatch):
    _paywall_setup(monkeypatch)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://www.ft.com/rss"}, follow_redirects=False)
        page = c.get("/feeds/1").text
    assert '<input type="hidden" name="site" value="www.ft.com">' in page


@pytest.mark.parametrize(
    "paste",
    [
        "# Netscape HTTP Cookie File\n",
        "# just a comment\n",
        ".ft.com\tTRUE\t/\tFALSE\t1000\tsid\tEXPIRED\n",
    ],
)
def test_feed_paywall_paste_without_live_cookies_errors_and_keeps_login(monkeypatch, paste):
    _paywall_setup(monkeypatch)
    before = cookie_path().read_bytes()
    resp = _post_paywall(paste)
    assert resp.headers["location"].startswith("/feeds/1?err=No%20valid%20cookies")
    assert cookie_path().read_bytes() == before


def test_feed_paywall_site_changed_since_page_was_shown_is_refused(monkeypatch):
    _paywall_setup(monkeypatch)
    before = cookie_path().read_bytes()
    resp = _post_paywall("", site="other.org")
    assert "err=This%20feed%27s%20site%20changed" in resp.headers["location"]
    assert cookie_path().read_bytes() == before
    with TestClient(app) as c:  # missing field is refused too
        r = c.post("/feeds/1/cookies", data={"cookies_text": ""}, follow_redirects=False)
    assert "site%20changed" in r.headers["location"]
    assert cookie_path().read_bytes() == before


def test_feed_paywall_corrupt_existing_file_gets_its_own_error(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    cookie_path().write_text("garbage, not cookies\n")
    before = cookie_path().read_bytes()
    paste = f".ft.com\tTRUE\t/\tFALSE\t{FUTURE_EXPIRY}\tsid\tNEW\n"
    resp = _post_paywall(paste)
    assert "err=The%20saved%20cookies%20file%20could%20not%20be%20read" in resp.headers["location"]
    assert cookie_path().read_bytes() == before


def _input_tag(page: str, input_id: str) -> str:
    return re.search(r'<input[^>]*\bid="%s"[^>]*>' % input_id, page).group(0)


def test_settings_model_fields_render_dropdown_wiring():
    with TestClient(app) as c:
        page = c.get("/settings").text
    for field in ("model", "fallback_model"):
        tag = _input_tag(page, field)
        for attr in ("data-model-search", 'role="combobox"', 'aria-autocomplete="list"',
                     'aria-expanded="false"', f'aria-controls="{field}-list"', 'autocomplete="off"'):
            assert attr in tag
    assert page.count("/api/models?q=") == 1  # the shared script, once


def test_settings_env_pinned_fallback_model_has_no_dropdown(monkeypatch):
    monkeypatch.setenv("PINTXOS_FALLBACK_MODEL", "vendor/cheap")
    with TestClient(app) as c:
        page = c.get("/settings").text
    tag = _input_tag(page, "fallback_model")
    assert "disabled" in tag
    assert "data-model-search" not in tag and "combobox" not in tag
    assert "data-model-search" in _input_tag(page, "model")


def test_feed_edit_model_field_renders_dropdown_wiring(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        page = c.get("/feeds/1").text
    tag = _input_tag(page, "feed_model")
    for attr in ("data-model-search", 'role="combobox"', 'aria-controls="feed_model-list"', 'autocomplete="off"', "placeholder="):
        assert attr in tag
    assert page.count("/api/models?q=") == 1


# --- Linkding settings ---------------------------------------------------------------

_LD_TOKEN = "fake-linkding-token-0001"


def _ld_post(c, **extra):
    data = {
        "model": "local:test",
        "poll_minutes": "30",
        "items_per_feed": "50",
        **extra,
    }
    return c.post("/settings", data=data, follow_redirects=False)


def test_settings_page_shows_linkding_section():
    with TestClient(app) as c:
        html = c.get("/settings").text
    assert 'id="linkding"' in html
    assert 'name="linkding_url"' in html
    assert 'name="linkding_token"' in html
    assert "switched on per feed" in html


def test_settings_linkding_save_stores_address_and_token_never_rendered():
    with TestClient(app) as c:
        resp = _ld_post(c, linkding_url="http://ld:9090/", linkding_token=_LD_TOKEN)
        assert resp.status_code == 303
        assert "err=" not in resp.headers["location"]
        html = c.get("/settings").text
    assert get_setting("LINKDING_URL") == "http://ld:9090/"
    assert get_setting("LINKDING_API_TOKEN") == _LD_TOKEN
    assert 'value="http://ld:9090/"' in html
    assert _LD_TOKEN not in html
    assert 'placeholder="unchanged"' in html


def test_settings_linkding_empty_token_keeps_stored_and_empty_address_clears():
    with TestClient(app) as c:
        _ld_post(c, linkding_url="http://ld", linkding_token=_LD_TOKEN)
        resp = _ld_post(c, linkding_url="", linkding_token="")
        assert "err=" not in resp.headers["location"]
    assert get_setting("LINKDING_API_TOKEN") == _LD_TOKEN
    assert get_setting("LINKDING_URL") is None


def test_settings_linkding_env_pinned_disabled_and_not_overwritten(monkeypatch):
    monkeypatch.setenv("LINKDING_URL", "http://env-ld")
    monkeypatch.setenv("LINKDING_API_TOKEN", "fake-env-token-0002")
    with TestClient(app) as c:
        html = c.get("/settings").text
        assert "fake-env-token-0002" not in html
        assert re.search(r'id="linkding_url"[^>]*disabled', html)
        assert re.search(r'id="linkding_token"[^>]*disabled', html)
        resp = _ld_post(c, linkding_url="http://other", linkding_token=_LD_TOKEN)
        assert "err=" not in resp.headers["location"]
    monkeypatch.delenv("LINKDING_URL")
    monkeypatch.delenv("LINKDING_API_TOKEN")
    assert get_setting("LINKDING_URL") is None
    assert get_setting("LINKDING_API_TOKEN") is None


def test_settings_linkding_bad_address_rejected_nothing_saved():
    with TestClient(app) as c:
        resp = _ld_post(c, linkding_url="ld.example.com", linkding_token=_LD_TOKEN)
        assert resp.status_code == 303
        assert "err=" in resp.headers["location"]
    assert get_setting("LINKDING_URL") is None
    assert get_setting("LINKDING_API_TOKEN") is None
    assert get_setting("PINTXOS_MODEL") != "local:test"


def test_settings_linkding_address_without_host_rejected_nothing_saved():
    with TestClient(app) as c:
        resp = _ld_post(c, linkding_url="http://", linkding_token=_LD_TOKEN)
        assert resp.status_code == 303
        assert "err=" in resp.headers["location"]
    assert get_setting("LINKDING_URL") is None
    assert get_setting("LINKDING_API_TOKEN") is None


@pytest.mark.parametrize("blank", ["   ", "\t", "\n", " \t\n "])
def test_settings_linkding_whitespace_token_keeps_stored(blank):
    with TestClient(app) as c:
        _ld_post(c, linkding_url="http://ld", linkding_token=_LD_TOKEN)
        _ld_post(c, linkding_url="http://ld", linkding_token=blank)
    assert get_setting("LINKDING_API_TOKEN") == _LD_TOKEN


# --- Per-feed Linkding write-back ----------------------------------------------------


def _ld_configure(monkeypatch):
    monkeypatch.setenv("LINKDING_URL", "http://ld:9090")
    monkeypatch.setenv("LINKDING_API_TOKEN", _LD_TOKEN)


def _ld_feed(c, **cols):
    c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
    with db() as conn:
        for col, val in cols.items():
            conn.execute(f"UPDATE feeds SET {col} = ? WHERE id = 1", (val,))


def _ld_stored():
    with db() as conn:
        return conn.execute("SELECT linkding_writeback FROM feeds WHERE id = 1").fetchone()[0]


def test_feed_edit_shows_linkding_option_reflecting_stored_value(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    _ld_configure(monkeypatch)
    with TestClient(app) as c:
        _ld_feed(c)
        off = c.get("/feeds/1").text
        _ld_feed_on = c.post("/feeds/1", data={"linkding_writeback": "1"}, follow_redirects=False)
        on = c.get("/feeds/1").text
    assert 'id="linkding"' in off and "Write back to Linkding" in off
    assert 'name="linkding_writeback" value="0" checked' in off
    assert 'name="linkding_writeback" value="1" checked' not in off
    assert 'name="linkding_writeback" value="1" checked' in on
    assert 'name="linkding_writeback" value="0" checked' not in on
    # the option lives inside the form whose Save submits it
    form = re.search(r'<form id="feed-form".*?</form>', on, re.S).group(0)
    assert 'name="linkding_writeback"' in form


def test_feed_edit_saves_linkding_on_and_off(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    _ld_configure(monkeypatch)
    with TestClient(app) as c:
        _ld_feed(c)
        c.post("/feeds/1", data={"linkding_writeback": "1"}, follow_redirects=False)
        assert _ld_stored() == 1
        c.post("/feeds/1", data={"linkding_writeback": "0"}, follow_redirects=False)
        assert _ld_stored() in (None, 0)


def test_feed_edit_hides_linkding_option_when_not_configured(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        _ld_feed(c)
        page = c.get("/feeds/1").text
    assert "linkding_writeback" not in page
    assert "Write back to Linkding" not in page
    assert 'href="#linkding"' not in page


def test_feed_edit_save_without_field_keeps_stored_linkding_writeback(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        _ld_feed(c, linkding_writeback=1)
        resp = c.post("/feeds/1", data={"title": "T", "bypass_cache": ""}, follow_redirects=False)
        assert resp.status_code == 303 and "err=" not in resp.headers["location"]
        assert _ld_stored() == 1


def test_feed_edit_rejects_invalid_linkding_value(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    _ld_configure(monkeypatch)
    with TestClient(app) as c:
        _ld_feed(c, linkding_writeback=1)
        for bad in ("7", "yes"):
            resp = c.post("/feeds/1", data={"linkding_writeback": bad}, follow_redirects=False)
            assert resp.status_code == 303 and resp.headers["location"].startswith("/feeds/1?err=")
        assert _ld_stored() == 1


def test_feed_edit_shows_linkding_error_escaped_only_when_set(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    _ld_configure(monkeypatch)
    with TestClient(app) as c:
        _ld_feed(c, linkding_writeback=1)
        clean = c.get("/feeds/1").text
        with db() as conn:
            conn.execute("UPDATE feeds SET linkding_error = ? WHERE id = 1", ("Linkding answered 401 <b>x</b>",))
        page = c.get("/feeds/1").text
    assert "Linkding write-back" not in clean.split('id="status"')[1]
    status = page.split('id="status"')[1]
    assert "Linkding write-back" in status and "Linkding answered 401 &lt;b&gt;x&lt;/b&gt;" in status
    assert "<b>x</b>" not in page


@pytest.mark.parametrize("writeback", [None, 0])
def test_feed_edit_hides_linkding_error_when_option_off(monkeypatch, writeback):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    _ld_configure(monkeypatch)
    with TestClient(app) as c:
        _ld_feed(c, linkding_writeback=writeback, linkding_error="Linkding answered 401")
        page = c.get("/feeds/1").text
    assert "Linkding write-back" not in page.split('id="status"')[1]
    assert "Linkding answered 401" not in page


def test_feed_edit_hides_linkding_error_when_not_configured(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        _ld_feed(c, linkding_writeback=1, linkding_error="Linkding answered 401")
        page = c.get("/feeds/1").text
    assert "Linkding write-back" not in page
    assert "Linkding answered 401" not in page
    assert "linkding" not in page.lower()


def test_stats_paywalls_bar_shows_blocked_share(monkeypatch):
    monkeypatch.setattr(app_module, "poll_one", lambda feed_id: None)
    with TestClient(app) as c:
        c.post("/feeds", data={"url": "https://example.com/feed.xml"}, follow_redirects=False)
        _insert_item(1, "g1", auth="failed", fetch_status="blocked")

        page = c.get("/stats").text

    assert 'Blocked <span class="pct">100%</span>' in page
