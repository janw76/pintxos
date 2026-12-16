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
