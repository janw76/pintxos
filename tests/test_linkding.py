"""Linkding API client, against a faked HTTP transport (no network)."""

import json

import httpx
import pytest

from pintxos import linkding
from pintxos.db import db
from pintxos.linkding import LinkdingError

TOKEN = "fake-linkding-token-0001"


def _store(key, value):
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (key, value))


@pytest.fixture
def ld(monkeypatch):
    monkeypatch.setenv("LINKDING_URL", "http://ld.test:9090")
    monkeypatch.setenv("LINKDING_API_TOKEN", TOKEN)


def _transport(handler, seen=None):
    def wrapped(request):
        if seen is not None:
            seen.append(request)
        return handler(request)

    return httpx.MockTransport(wrapped)


def test_configured_matrix(monkeypatch):
    assert not linkding.configured()
    monkeypatch.setenv("LINKDING_URL", "http://x")
    assert not linkding.configured()
    monkeypatch.setenv("LINKDING_API_TOKEN", TOKEN)
    assert linkding.configured()
    monkeypatch.delenv("LINKDING_URL")
    assert not linkding.configured()


def test_configured_from_stored_values():
    _store("LINKDING_URL", "http://x")
    assert not linkding.configured()
    _store("LINKDING_API_TOKEN", TOKEN)
    assert linkding.configured()


def test_configured_mixed_env_and_stored(monkeypatch):
    _store("LINKDING_URL", "http://x")
    monkeypatch.setenv("LINKDING_API_TOKEN", TOKEN)
    assert linkding.configured()


def test_find_bookmark_sends_token_and_encoded_url(ld):
    seen = []
    url = "https://example.com/a b?x=1&y=2#frag/é"
    bm = {"id": 7, "title": "T", "description": "", "notes": "", "tag_names": [], "is_archived": False}
    t = _transport(lambda r: httpx.Response(200, json={"bookmark": bm}), seen)
    assert linkding.find_bookmark(url, transport=t) == bm
    req = seen[0]
    assert req.method == "GET"
    assert req.headers["Authorization"] == f"Token {TOKEN}"
    assert req.url.path == "/api/bookmarks/check/"
    assert req.url.params["url"] == url
    raw = str(req.url)
    assert "%3F" in raw and "%26" in raw and "%23" in raw and "#" not in raw
    assert " " not in raw and "é" not in raw


def test_find_bookmark_none(ld):
    t = _transport(lambda r: httpx.Response(200, json={"bookmark": None, "metadata": {}}))
    assert linkding.find_bookmark("https://e.com", transport=t) is None


@pytest.mark.parametrize(
    "base,expected",
    [("http://h:9090/", "/api/bookmarks/check/"), ("https://h/linkding", "/linkding/api/bookmarks/check/")],
)
def test_base_address_handling(monkeypatch, base, expected):
    monkeypatch.setenv("LINKDING_URL", base)
    monkeypatch.setenv("LINKDING_API_TOKEN", TOKEN)
    seen = []
    t = _transport(lambda r: httpx.Response(200, json={"bookmark": None}), seen)
    linkding.find_bookmark("https://e.com", transport=t)
    assert seen[0].url.path == expected


def test_update_bookmark_patches_four_fields(ld):
    seen = []
    t = _transport(lambda r: httpx.Response(200, json={"id": 7}), seen)
    linkding.update_bookmark(
        7, title="T", description="D", notes="N", tag_names=["a", "b"], transport=t
    )
    req = seen[0]
    assert req.method == "PATCH"
    assert req.url.path == "/api/bookmarks/7/"
    assert req.headers["Authorization"] == f"Token {TOKEN}"
    assert json.loads(req.content) == {
        "title": "T",
        "description": "D",
        "notes": "N",
        "tag_names": ["a", "b"],
    }


@pytest.mark.parametrize("status", [401, 400, 404, 500])
def test_http_errors_raise_with_status(ld, status):
    t = _transport(lambda r: httpx.Response(status, text="nope"))
    with pytest.raises(LinkdingError) as e1:
        linkding.find_bookmark("https://e.com", transport=t)
    assert e1.value.status == status
    assert str(status) in str(e1.value)
    with pytest.raises(LinkdingError) as e2:
        linkding.update_bookmark(1, title="", description="", notes="", tag_names=[], transport=t)
    assert e2.value.status == status


def test_connection_failure_status_none_and_no_token_leak(ld):
    def boom(request):
        raise httpx.ConnectError(f"refused {request.headers['Authorization']}", request=request)

    with pytest.raises(LinkdingError) as e:
        linkding.find_bookmark("https://e.com", transport=httpx.MockTransport(boom))
    assert e.value.status is None
    assert TOKEN not in str(e.value)
    assert "unreachable" in str(e.value)


def test_timeout_status_none(ld):
    def slow(request):
        raise httpx.ReadTimeout("t", request=request)

    with pytest.raises(LinkdingError) as e:
        linkding.update_bookmark(
            1, title="", description="", notes="", tag_names=[], transport=httpx.MockTransport(slow)
        )
    assert e.value.status is None


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>login</html>"),
        httpx.Response(200, json={"metadata": {}}),
        httpx.Response(200, json=["x"]),
        httpx.Response(200, json={"bookmark": "oops"}),
    ],
)
def test_unexpected_body_raises_linkding_error(ld, response):
    with pytest.raises(LinkdingError) as e:
        linkding.find_bookmark("https://e.com", transport=_transport(lambda r: response))
    assert TOKEN not in str(e.value)


def test_not_configured_raises(monkeypatch):
    with pytest.raises(LinkdingError):
        linkding.find_bookmark("https://e.com", transport=_transport(lambda r: httpx.Response(200)))


def test_no_error_message_contains_token(ld):
    for t in (
        _transport(lambda r: httpx.Response(401, text=f"bad {TOKEN}")),
        _transport(lambda r: httpx.Response(200, text=TOKEN)),
    ):
        with pytest.raises(LinkdingError) as e:
            linkding.find_bookmark("https://e.com", transport=t)
        assert TOKEN not in str(e.value)


def test_connection_failure_message_is_readable(ld):
    def boom(request):
        raise httpx.ConnectError("x", request=request)

    with pytest.raises(LinkdingError) as e:
        linkding.find_bookmark("https://e.com", transport=httpx.MockTransport(boom))
    assert str(e.value) == "Linkding unreachable: could not connect"
    assert "ConnectError" not in str(e.value)


def test_timeout_message_is_readable(ld):
    def slow(request):
        raise httpx.ReadTimeout("t", request=request)

    with pytest.raises(LinkdingError) as e:
        linkding.find_bookmark("https://e.com", transport=httpx.MockTransport(slow))
    assert str(e.value) == "Linkding unreachable: timed out"
    assert "Timeout" not in str(e.value)


def test_other_transport_error_message_is_plain(ld):
    def bad(request):
        raise httpx.ReadError("secret", request=request)

    with pytest.raises(LinkdingError) as e:
        linkding.find_bookmark("https://e.com", transport=httpx.MockTransport(bad))
    assert str(e.value) == "Linkding unreachable: network error"


@pytest.mark.parametrize("address", ["http://", "https://", "http:///x"])
def test_address_without_host_raises_linkding_error(monkeypatch, address):
    monkeypatch.setenv("LINKDING_URL", address)
    monkeypatch.setenv("LINKDING_API_TOKEN", TOKEN)
    t = _transport(lambda r: httpx.Response(200, json={"bookmark": None}))
    with pytest.raises(LinkdingError) as e1:
        linkding.find_bookmark("https://e.com", transport=t)
    with pytest.raises(LinkdingError) as e2:
        linkding.update_bookmark(1, title="", description="", notes="", tag_names=[], transport=t)
    for e in (e1, e2):
        assert e.value.status is None
        assert str(e.value) == "Linkding address is not valid"


@pytest.mark.parametrize("response", [httpx.Response(204), httpx.Response(200)])
def test_update_succeeds_on_empty_body(ld, response):
    assert (
        linkding.update_bookmark(
            1, title="", description="", notes="", tag_names=[],
            transport=_transport(lambda r: response),
        )
        is None
    )


def _redirect(request):
    return httpx.Response(
        302,
        headers={"Location": f"https://login.test/?t={TOKEN}"},
        text=f"<html>login {TOKEN}</html>",
    )


def test_redirect_is_an_error_for_both_calls(ld):
    t = _transport(_redirect)
    with pytest.raises(LinkdingError) as e1:
        linkding.update_bookmark(1, title="", description="", notes="", tag_names=[], transport=t)
    with pytest.raises(LinkdingError) as e2:
        linkding.find_bookmark("https://e.com", transport=t)
    for e in (e1, e2):
        assert e.value.status == 302
        assert str(e.value) == "Linkding answered 302"
        assert TOKEN not in str(e.value)


@pytest.mark.parametrize("status", [201, 202])
def test_update_succeeds_on_other_2xx(ld, status):
    t = _transport(lambda r: httpx.Response(status, json={"id": 1}))
    assert (
        linkding.update_bookmark(1, title="", description="", notes="", tag_names=[], transport=t)
        is None
    )


@pytest.mark.parametrize("cause", [None, OSError("Name or service not known")])
def test_connect_error_message_is_truthful(ld, cause):
    def boom(request):
        err = httpx.ConnectError("x", request=request)
        err.__cause__ = cause
        raise err

    with pytest.raises(LinkdingError) as e:
        linkding.find_bookmark("https://e.com", transport=httpx.MockTransport(boom))
    assert str(e.value) == "Linkding unreachable: could not connect"
    assert e.value.status is None
    assert "refused" not in open(linkding.__file__).read()


@pytest.mark.parametrize(
    "response",
    [httpx.Response(201, text="<html>x</html>"), httpx.Response(201, json={"metadata": {}})],
)
def test_unexpected_answer_carries_real_status(ld, response):
    with pytest.raises(LinkdingError) as e:
        linkding.find_bookmark("https://e.com", transport=_transport(lambda r: response))
    assert e.value.status == 201


# --- write-back pass -------------------------------------------------------------------


class FakeLinkding:
    """An httpx transport playing Linkding: bookmarks by URL, records look-ups and updates."""

    def __init__(self, bookmarks=None, fail_update=None, fail_lookup=None):
        self.bookmarks = bookmarks if bookmarks is not None else {}
        self.fail_update = fail_update or {}  # bookmark id -> status
        self.fail_lookup = fail_lookup  # status, or "transport"
        self.lookups: list[str] = []
        self.updates: list[tuple[int, dict]] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request):
        if request.method == "GET":
            url = request.url.params["url"]
            self.lookups.append(url)
            if self.fail_lookup == "transport":
                raise httpx.ConnectError("boom")
            if self.fail_lookup:
                return httpx.Response(self.fail_lookup)
            return httpx.Response(200, json={"bookmark": self.bookmarks.get(url)})
        bookmark_id = int(request.url.path.strip("/").split("/")[-1])
        if bookmark_id in self.fail_update:
            return httpx.Response(self.fail_update[bookmark_id])
        self.updates.append((bookmark_id, json.loads(request.content)))
        return httpx.Response(200, json={})


def bm(n, tags=(), archived=False, title="old"):
    return {
        "id": n,
        "title": title,
        "description": "",
        "notes": "",
        "tag_names": list(tags),
        "is_archived": archived,
    }


def make_feed(writeback=1, url="https://feed.test/rss"):
    with db() as conn:
        return conn.execute(
            "INSERT INTO feeds(url, created_at, linkding_writeback) VALUES (?, 'x', ?)",
            (url, writeback),
        ).lastrowid


def add_item(feed_id, n=1, **kw):
    cols = {
        "feed_id": feed_id,
        "guid": f"g{n}",
        "link": f"https://a.test/{n}",
        "original_title": f"Orig {n}",
        "headline": f"Head {n}",
        "summary": f"Sum {n}",
        "text": f"Text {n}",
        "topic": None,
        "fallback": 0,
        "published_at": f"2026-01-01T00:00:{n:02d}",
        "created_at": "x",
    }
    cols.update(kw)
    with db() as conn:
        return conn.execute(
            f"INSERT INTO items({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            list(cols.values()),
        ).lastrowid


def set_item(item_id, **kw):
    with db() as conn:
        for k, v in kw.items():
            conn.execute(f"UPDATE items SET {k} = ? WHERE id = ?", (v, item_id))


def feed_error(feed_id):
    with db() as conn:
        return conn.execute(
            "SELECT linkding_error FROM feeds WHERE id = ?", (feed_id,)
        ).fetchone()[0]


def run(feed_id, fake):
    linkding.sync_feed(feed_id, transport=fake.transport)


def test_sync_does_nothing_when_not_configured():
    feed = make_feed()
    add_item(feed)
    fake = FakeLinkding({"https://a.test/1": bm(1)})
    run(feed, fake)
    assert fake.lookups == [] and fake.updates == []


def test_sync_does_nothing_when_feed_option_off(ld):
    ids = []
    for flag in (None, 0):
        feed = make_feed(flag, url=f"https://feed.test/{flag}")
        add_item(feed)
        ids.append(feed)
    fake = FakeLinkding({"https://a.test/1": bm(1)})
    for fid in ids:
        run(fid, fake)
    assert fake.lookups == [] and fake.updates == []


def test_sync_updates_bookmark_with_mapped_fields(ld):
    feed = make_feed()
    add_item(feed, topic="sport")
    fake = FakeLinkding({"https://a.test/1": bm(7, tags=["x"])})
    run(feed, fake)
    assert fake.lookups == ["https://a.test/1"]
    assert fake.updates == [
        (
            7,
            {
                "title": "Head 1",
                "description": "Sum 1",
                "notes": "Orig 1\n\nText 1",
                "tag_names": ["x", "sport"],
            },
        )
    ]


def test_sync_cuts_long_headline(ld):
    feed = make_feed()
    add_item(feed, headline="h" * 600)
    fake = FakeLinkding({"https://a.test/1": bm(1)})
    run(feed, fake)
    assert fake.updates[0][1]["title"] == "h" * 512


def test_sync_caps_notes(ld):
    feed = make_feed()
    add_item(feed, text="t" * 300_000)
    fake = FakeLinkding({"https://a.test/1": bm(1)})
    run(feed, fake)
    notes = fake.updates[0][1]["notes"]
    assert len(notes) == 200_000
    assert notes.startswith("Orig 1\n\nttt")


def test_sync_notes_without_text_are_original_title_only(ld):
    feed = make_feed()
    add_item(feed, text=None)
    fake = FakeLinkding({"https://a.test/1": bm(1)})
    run(feed, fake)
    assert fake.updates[0][1]["notes"] == "Orig 1"


def test_sync_notes_without_original_title_are_text_only(ld):
    feed = make_feed()
    add_item(feed, 1, original_title=None)
    add_item(feed, 2, original_title="", text="")
    fake = FakeLinkding({"https://a.test/1": bm(1), "https://a.test/2": bm(2)})
    run(feed, fake)
    notes = {i: p["notes"] for i, p in fake.updates}
    assert notes == {1: "Text 1", 2: ""}


def test_sync_title_fallbacks(ld):
    feed = make_feed()
    add_item(feed, 1, headline=None)
    add_item(feed, 2, headline=None, original_title="")
    fake = FakeLinkding(
        {"https://a.test/1": bm(1), "https://a.test/2": bm(2, title="keep me")}
    )
    run(feed, fake)
    titles = {i: p["title"] for i, p in fake.updates}
    assert titles == {1: "Orig 1", 2: "keep me"}


def test_sync_keeps_tags_in_order_and_adds_topic_once(ld):
    feed = make_feed()
    add_item(feed, topic="sport")
    fake = FakeLinkding({"https://a.test/1": bm(1, tags=["b", "a"])})
    run(feed, fake)
    assert fake.updates[0][1]["tag_names"] == ["b", "a", "sport"]


def test_sync_does_not_add_topic_present_in_other_case(ld):
    feed = make_feed()
    add_item(feed, topic="sport")
    fake = FakeLinkding({"https://a.test/1": bm(1, tags=["b", "Sport"])})
    run(feed, fake)
    assert fake.updates[0][1]["tag_names"] == ["b", "Sport"]


def test_sync_without_topic_sends_tags_unchanged(ld):
    feed = make_feed()
    add_item(feed)
    fake = FakeLinkding({"https://a.test/1": bm(1, tags=["b", "a"])})
    run(feed, fake)
    assert fake.updates[0][1]["tag_names"] == ["b", "a"]


def test_sync_ignores_fallback_and_unsummarized_items(ld):
    feed = make_feed()
    add_item(feed, 1, fallback=1)
    add_item(feed, 2, summary=None)
    fake = FakeLinkding({"https://a.test/1": bm(1), "https://a.test/2": bm(2)})
    run(feed, fake)
    assert fake.lookups == [] and fake.updates == []


def test_sync_empty_link_is_settled_without_lookup(ld):
    feed = make_feed()
    add_item(feed, link="")
    fake = FakeLinkding()
    run(feed, fake)
    run(feed, fake)
    assert fake.lookups == [] and fake.updates == []
    assert feed_error(feed) is None


@pytest.mark.parametrize("kind", ["missing", "archived"])
def test_sync_skips_missing_and_archived_and_settles(ld, kind):
    feed = make_feed()
    item = add_item(feed)
    marks = {} if kind == "missing" else {"https://a.test/1": bm(1, archived=True)}
    fake = FakeLinkding(marks)
    run(feed, fake)
    assert fake.updates == [] and len(fake.lookups) == 1
    assert feed_error(feed) is None
    run(feed, fake)
    assert len(fake.lookups) == 1  # settled
    set_item(item, summary="new summary")
    run(feed, fake)
    assert len(fake.lookups) == 2  # looked up again after the change


def test_sync_unchanged_item_causes_no_request(ld):
    feed = make_feed()
    add_item(feed)
    fake = FakeLinkding({"https://a.test/1": bm(1)})
    run(feed, fake)
    run(feed, fake)
    assert len(fake.lookups) == 1 and len(fake.updates) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"headline": "Other head"},
        {"summary": "Other summary"},
        {"text": "Other text"},
        {"topic": "politics"},
    ],
)
def test_sync_changed_field_causes_second_update(ld, change):
    feed = make_feed()
    item = add_item(feed, topic="sport")
    fake = FakeLinkding({"https://a.test/1": bm(1)})
    run(feed, fake)
    set_item(item, **change)
    run(feed, fake)
    assert len(fake.updates) == 2


def test_sync_limit_is_25_lookups_per_pass_newest_first(ld):
    feed = make_feed()
    for n in range(1, 31):
        add_item(feed, n)
    fake = FakeLinkding({f"https://a.test/{n}": bm(n) for n in range(1, 31)})
    run(feed, fake)
    assert len(fake.lookups) == 25
    assert fake.lookups[0] == "https://a.test/30"
    assert "https://a.test/5" not in fake.lookups
    run(feed, fake)
    assert len(fake.lookups) == 30
    assert len(fake.updates) == 30


def test_sync_limit_counts_skipped_items(ld):
    feed = make_feed()
    for n in range(1, 31):
        add_item(feed, n)
    fake = FakeLinkding({})  # all missing
    run(feed, fake)
    assert len(fake.lookups) == 25


@pytest.mark.parametrize("failure", ["transport", 401, 403])
def test_sync_fatal_error_ends_pass_and_keeps_items_pending(ld, failure):
    feed = make_feed()
    add_item(feed, 1)
    add_item(feed, 2)
    fake = FakeLinkding({}, fail_lookup=failure)
    run(feed, fake)
    assert len(fake.lookups) == 1
    err = feed_error(feed)
    assert err and TOKEN not in err and "feed.test" not in err
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM items WHERE linkding_sync IS NULL").fetchone()[
            0
        ] == 2
    # recovers once Linkding answers
    ok = FakeLinkding({"https://a.test/1": bm(1), "https://a.test/2": bm(2)})
    run(feed, ok)
    assert len(ok.updates) == 2
    assert feed_error(feed) is None


def test_sync_error_on_one_item_continues_and_retries(ld):
    feed = make_feed()
    add_item(feed, 1)
    add_item(feed, 2)
    add_item(feed, 3)
    marks = {f"https://a.test/{n}": bm(n) for n in (1, 2, 3)}
    fake = FakeLinkding(marks, fail_update={2: 400})
    run(feed, fake)
    assert sorted(i for i, _ in fake.updates) == [1, 3]
    assert feed_error(feed) == "Linkding answered 400"
    fake.fail_update = {}
    fake.lookups.clear()
    run(feed, fake)
    assert fake.lookups == ["https://a.test/2"]
    assert sorted(i for i, _ in fake.updates) == [1, 2, 3]
    assert feed_error(feed) is None


def test_sync_clean_pass_clears_error(ld):
    feed = make_feed()
    with db() as conn:
        conn.execute("UPDATE feeds SET linkding_error = 'old' WHERE id = ?", (feed,))
    run(feed, FakeLinkding())
    assert feed_error(feed) is None


def test_sync_unexpected_exception_does_not_raise(ld, monkeypatch):
    feed = make_feed()
    add_item(feed)

    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(linkding, "find_bookmark", boom)
    run(feed, FakeLinkding())  # must not raise
    assert feed_error(feed)


def test_sync_missing_feed_does_not_raise(ld):
    run(999, FakeLinkding())
