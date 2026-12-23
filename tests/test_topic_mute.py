"""Tests for the one-button page that mutes a topic for one feed."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from pintxos.app import app
from pintxos.db import db, now
from pintxos.topics import TOPIC_NAMES

URL = "/feeds/1/mute/sport"
BUTTON = "Mute this topic</button>"
OFF_NOTE = "Topic mute is switched off for this feed"


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def add_feed(title="My feed", url="https://example.com/a.xml", mute=None, classify=1):
    with db() as conn:
        conn.execute(
            "INSERT INTO feeds (url, title, mute_topics, classify_topics, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (url, title, mute, classify, now()),
        )


def muted(feed_id=1):
    with db() as conn:
        return conn.execute("SELECT mute_topics FROM feeds WHERE id = ?", (feed_id,)).fetchone()[0]


def test_page_shows_feed_topic_button_and_tab_link(client):
    add_feed()
    resp = client.get(URL)
    assert resp.status_code == 200
    assert "My feed" in resp.text
    assert TOPIC_NAMES["sport"] in resp.text
    assert '<form method="post">' in resp.text
    assert BUTTON in resp.text
    assert 'href="/feeds/1#topics"' in resp.text
    assert OFF_NOTE not in resp.text


def test_get_never_writes(client):
    add_feed()
    client.get(URL)
    client.get(URL)
    assert muted() is None


@pytest.mark.parametrize("title", ["", None])
def test_empty_title_falls_back_to_url(client, title):
    add_feed(title=title)
    assert "<strong>https://example.com/a.xml</strong>" in client.get(URL).text


@pytest.mark.parametrize(
    "title, url, expected",
    [
        ("A & <b>", "https://example.com/a.xml", "A &amp; &lt;b&gt;"),
        ("", "https://example.com/?a=1&b=<x>", "https://example.com/?a=1&amp;b=&lt;x&gt;"),
    ],
)
def test_title_and_url_are_escaped(client, title, url, expected):
    add_feed(title=title, url=url)
    assert expected in client.get(URL).text


def test_post_mutes_once_and_redirects_to_confirmation(client):
    add_feed()
    for _ in range(2):
        resp = client.post(URL, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == URL
    assert muted() == '["sport"]'
    page = client.get(URL).text
    assert "This topic is muted for this feed" in page
    assert "undo" in page
    assert 'href="/feeds/1#topics"' in page
    assert BUTTON not in page


def test_post_keeps_other_topics_in_topics_order_and_other_feeds(client):
    add_feed(mute='["weather", "arts"]')
    add_feed(url="https://example.com/b.xml", mute='["arts"]')
    client.post(URL)
    assert muted() == '["arts", "sport", "weather"]'
    assert muted(2) == '["arts"]'


@pytest.mark.parametrize("stored", [None, "not json", '{"sport": 1}', "5"])
def test_bad_stored_value_counts_as_empty(client, stored):
    add_feed(mute=stored)
    assert BUTTON in client.get(URL).text
    client.post(URL)
    assert muted() == '["sport"]'


@pytest.mark.parametrize("path", ["/feeds/99/mute/sport", "/feeds/1/mute/nope"])
def test_unknown_feed_or_topic_is_404_and_writes_nothing(client, path):
    add_feed()
    assert client.get(path).status_code == 404
    assert client.post(path).status_code == 404
    assert muted() is None


@pytest.mark.parametrize("classify", [None, 0])
def test_classification_off_saves_and_says_so(client, classify):
    add_feed(classify=classify)
    assert OFF_NOTE in client.get(URL).text
    page = client.post(URL).text
    assert muted() == '["sport"]'
    assert OFF_NOTE in page
    assert 'href="/feeds/1#topics"' in page
    with db() as conn:
        assert conn.execute("SELECT classify_topics FROM feeds").fetchone()[0] == classify
