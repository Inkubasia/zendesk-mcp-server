"""Tests for the Zendesk<->Jira issue link tools."""
# REQUIRED, and must come first: importing this package constructs a
# ZendeskClient at import time (server.py), and zenpy raises
# "password, token or oauth_token are required!" on empty credentials.
# Every other test module does the same — see tests/test_auth.py.
import os
os.environ.setdefault("ZENDESK_SUBDOMAIN", "dummy")
os.environ.setdefault("ZENDESK_EMAIL", "dummy@example.com")
os.environ.setdefault("ZENDESK_API_KEY", "dummy")

import io
import json
import urllib.error
import urllib.parse

import pytest

from zendesk_mcp_server.zendesk_client import ZendeskClient

URLOPEN = "zendesk_mcp_server.zendesk_client.urllib.request.urlopen"


class _FakeResponse:
    """Stands in for the context manager urllib.request.urlopen returns."""

    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _link(link_id, ticket_id="12345", issue_id="10001", issue_key="ABC-123"):
    return {
        "id": link_id,
        "ticket_id": ticket_id,
        "issue_id": issue_id,
        "issue_key": issue_key,
        "created_at": "2026-01-01T00:00:00.000Z",
        "updated_at": "2026-01-01T00:00:00.000Z",
    }


def _query(url):
    """The query string of a request URL, as a flat dict."""
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))


@pytest.fixture
def client(monkeypatch):
    """A ZendeskClient with zenpy stubbed out (no network, no credentials)."""
    monkeypatch.setattr(
        "zendesk_mcp_server.zendesk_client.Zenpy", lambda **kwargs: object()
    )
    c = ZendeskClient(subdomain="example", email="a@b.c", token="tok",
                       jira_projects="ABC, OPS")
    monkeypatch.setattr(c, "get_ticket", lambda tid: {"id": tid})
    return c


def test_list_jira_links_reads_v2_endpoint_filtered_by_ticket(client, monkeypatch):
    requests = []

    def fake_urlopen(req, timeout=None):
        requests.append(req)
        return _FakeResponse({"links": [_link(555)], "total": 1,
                              "meta": {"has_more": False}})

    monkeypatch.setattr(URLOPEN, fake_urlopen)

    result = client.list_jira_links(12345)

    assert len(requests) == 1
    url = requests[0].full_url
    assert url.startswith("https://example.zendesk.com/api/v2/jira/links?")
    assert _query(url) == {"filter[ticket_id]": "12345"}
    assert requests[0].get_header("Authorization").startswith("Basic ")
    assert result == {
        "ticket_id": 12345,
        "total": 1,
        "links": [{
            "link_id": 555, "ticket_id": "12345", "issue_id": "10001",
            "issue_key": "ABC-123", "created_at": "2026-01-01T00:00:00.000Z",
            "updated_at": "2026-01-01T00:00:00.000Z",
        }],
    }


def test_list_jira_links_follows_pages_keeping_the_filter(client, monkeypatch):
    pages = [
        {"links": [_link(100)], "total": 2,
         "meta": {"has_more": True, "after_cursor": "https://elsewhere.example/next"}},
        {"links": [_link(200, issue_key="ABC-200")], "total": 2,
         "meta": {"has_more": False}},
    ]
    urls = []

    def fake_urlopen(req, timeout=None):
        urls.append(req.full_url)
        return _FakeResponse(pages[len(urls) - 1])

    monkeypatch.setattr(URLOPEN, fake_urlopen)

    result = client.list_jira_links(12345)

    # The second request is built here from the last link id, never from the
    # response's after_cursor URL, and it keeps the ticket filter.
    assert [urllib.parse.urlsplit(u).netloc for u in urls] == ["example.zendesk.com"] * 2
    assert _query(urls[1]) == {"filter[ticket_id]": "12345", "page[after]": "100"}
    assert result["total"] == 2
    assert [l["issue_key"] for l in result["links"]] == ["ABC-123", "ABC-200"]


def test_list_jira_links_rejects_unknown_ticket(client, monkeypatch):
    """The endpoint returns [] for a nonexistent ticket; the tool must not."""
    def missing(tid):
        raise Exception("Failed to get ticket: RecordNotFoundException")

    def explode(req, timeout=None):
        raise AssertionError("must not list links for a ticket that does not exist")

    monkeypatch.setattr(client, "get_ticket", missing)
    monkeypatch.setattr(URLOPEN, explode)

    with pytest.raises(Exception, match="Could not confirm Zendesk ticket 999999 exists"):
        client.list_jira_links(999999)


def test_list_jira_links_reports_http_errors(client, monkeypatch):
    def forbidden(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", {}, io.BytesIO(b'{"error":"Forbidden"}')
        )

    monkeypatch.setattr(URLOPEN, forbidden)

    with pytest.raises(Exception, match="Failed to list Jira links for ticket 12345: HTTP 403"):
        client.list_jira_links(12345)


def test_get_jira_links_is_registered_and_dispatches(monkeypatch):
    import anyio
    from zendesk_mcp_server import server as srv

    names = {t.name for t in anyio.run(srv.handle_list_tools)}
    assert "get_jira_links" in names

    monkeypatch.setattr(srv.zendesk_client, "list_jira_links",
                        lambda ticket_id: {"ticket_id": ticket_id, "total": 0, "links": []})

    out = srv._dispatch_tool("get_jira_links", {"ticket_id": 12345})
    assert json.loads(out[0].text)["total"] == 0


def test_dispatch_requires_arguments():
    from zendesk_mcp_server import server as srv
    with pytest.raises(ValueError, match="Missing required argument"):
        srv._dispatch_tool("get_jira_links", {})


class _FakePostResponse:
    """Stands in for the requests.Response that link_jira_issue's POST returns."""

    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


def test_link_jira_issue_creates_link(client, monkeypatch):
    posted = {}
    monkeypatch.setattr(client, "get_ticket", lambda tid: {"id": tid})
    monkeypatch.setattr(client, "list_jira_links",
                        lambda tid: {"ticket_id": tid, "total": 0, "links": []})

    def fake_post(url, headers=None, json=None, timeout=None):
        posted["url"] = url
        posted["body"] = json
        return _FakePostResponse(201, {"link": {
            "id": 555, "ticket_id": "12345",
            "issue_id": "10001", "issue_key": "ABC-123",
        }})

    monkeypatch.setattr(
        "zendesk_mcp_server.zendesk_client._requests.post", fake_post
    )

    result = client.link_jira_issue(12345, "ABC-123", "10001")

    assert posted["url"] == "https://example.zendesk.com/api/services/jira/links"
    assert posted["body"] == {"link": {
        "ticket_id": "12345", "issue_id": "10001", "issue_key": "ABC-123",
    }}
    assert result["created"] is True
    assert result["link_id"] == 555
    assert result["issue_key"] == "ABC-123"


def test_link_jira_issue_is_idempotent(client, monkeypatch):
    """A repeat call must not POST, must not error, and must leave one link."""
    monkeypatch.setattr(client, "get_ticket", lambda tid: {"id": tid})
    monkeypatch.setattr(client, "list_jira_links", lambda tid: {
        "ticket_id": tid, "total": 1,
        "links": [{"link_id": 555, "ticket_id": "12345",
                   "issue_id": "10001", "issue_key": "ABC-123",
                   "created_at": None, "updated_at": None}],
    })

    def explode(*args, **kwargs):
        raise AssertionError("must not POST when the link already exists")

    monkeypatch.setattr(
        "zendesk_mcp_server.zendesk_client._requests.post", explode
    )

    result = client.link_jira_issue(12345, "ABC-123", "10001")

    assert result["created"] is False
    assert result["link_id"] == 555


def test_link_jira_issue_rejects_same_key_with_different_id(client, monkeypatch):
    """Same key + different id means one of them is wrong: refuse, don't duplicate."""
    monkeypatch.setattr(client, "get_ticket", lambda tid: {"id": tid})
    monkeypatch.setattr(client, "list_jira_links", lambda tid: {
        "ticket_id": tid, "total": 1,
        "links": [{"link_id": 1, "ticket_id": "12345", "issue_id": "999",
                   "issue_key": "ABC-123", "created_at": None, "updated_at": None}],
    })
    with pytest.raises(ValueError, match="matches only part"):
        client.link_jira_issue(12345, "ABC-123", "10001")


def test_link_jira_issue_rejects_malformed_issue_key(client, monkeypatch):
    monkeypatch.setattr(client, "get_ticket", lambda tid: {"id": tid})
    with pytest.raises(ValueError, match="not a valid Jira issue key"):
        client.link_jira_issue(12345, "not a key", "10001")


def test_link_jira_issue_rejects_non_numeric_issue_id(client, monkeypatch):
    monkeypatch.setattr(client, "get_ticket", lambda tid: {"id": tid})
    with pytest.raises(ValueError, match="issue_id must be Jira.s numeric issue id"):
        client.link_jira_issue(12345, "ABC-123", "ABC-123")


def test_link_jira_issue_rejects_unknown_ticket(client, monkeypatch):
    def missing(tid):
        raise Exception("Failed to get ticket: RecordNotFoundException")

    def explode(*args, **kwargs):
        raise AssertionError("must not POST for a ticket that cannot be confirmed")

    monkeypatch.setattr(client, "get_ticket", missing)
    monkeypatch.setattr(
        "zendesk_mcp_server.zendesk_client._requests.post", explode
    )
    with pytest.raises(Exception, match="Could not confirm Zendesk ticket 999999 exists"):
        client.link_jira_issue(999999, "ABC-123", "10001")


def test_link_jira_issue_is_registered_and_dispatches(monkeypatch):
    import anyio
    from zendesk_mcp_server import server as srv

    names = {t.name for t in anyio.run(srv.handle_list_tools)}
    assert "link_jira_issue" in names

    calls = {}

    def record_link(**kw):
        calls["link"] = kw
        return {"created": True}

    monkeypatch.setattr(srv.zendesk_client, "link_jira_issue", record_link)

    srv._dispatch_tool("link_jira_issue",
                       {"ticket_id": 12345, "issue_key": "ABC-123", "issue_id": "10001"})
    assert calls["link"] == {
        "ticket_id": 12345, "issue_key": "ABC-123", "issue_id": "10001"
    }


def _stub_links(client, monkeypatch, links):
    monkeypatch.setattr(client, "list_jira_links", lambda tid: {
        "ticket_id": tid, "total": len(links),
        "links": [dict(created_at=None, updated_at=None, **l) for l in links],
    })


def _no_post(monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("must not POST")

    monkeypatch.setattr(
        "zendesk_mcp_server.zendesk_client._requests.post", explode
    )


def test_link_jira_issue_is_refused_when_no_projects_are_allowed(monkeypatch):
    monkeypatch.setattr(
        "zendesk_mcp_server.zendesk_client.Zenpy", lambda **kwargs: object()
    )
    c = ZendeskClient(subdomain="example", email="a@b.c", token="tok")
    _no_post(monkeypatch)
    with pytest.raises(ValueError, match="Linking is disabled"):
        c.link_jira_issue(12345, "ABC-123", "10001")


def test_link_jira_issue_refuses_a_project_not_allowed(client, monkeypatch):
    _no_post(monkeypatch)
    with pytest.raises(ValueError, match="Jira project XYZ is not in the allowed"):
        client.link_jira_issue(12345, "XYZ-1", "10001")


def test_link_jira_issue_finds_exact_match_after_a_conflicting_link(client, monkeypatch):
    """An exact match anywhere in the list wins over a partial match earlier on."""
    _stub_links(client, monkeypatch, [
        {"link_id": 1, "ticket_id": "12345", "issue_id": "999", "issue_key": "ABC-123"},
        {"link_id": 2, "ticket_id": "12345", "issue_id": "10001", "issue_key": "ABC-123"},
    ])
    _no_post(monkeypatch)
    result = client.link_jira_issue(12345, "ABC-123", "10001")
    assert result["created"] is False
    assert result["link_id"] == 2


def test_link_jira_issue_rejects_same_id_with_different_key(client, monkeypatch):
    """A wrong issue_id must not read as "already linked" to another issue."""
    _stub_links(client, monkeypatch, [
        {"link_id": 1, "ticket_id": "12345", "issue_id": "100", "issue_key": "ABC-1"},
    ])
    _no_post(monkeypatch)
    with pytest.raises(ValueError, match="matches only part"):
        client.link_jira_issue(12345, "ABC-2", "100")


def test_link_jira_issue_ignores_links_of_other_tickets(client, monkeypatch):
    _stub_links(client, monkeypatch, [
        {"link_id": 1, "ticket_id": "777", "issue_id": "10001", "issue_key": "ABC-123"},
    ])
    posted = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        posted["body"] = json
        return _FakePostResponse(201, {"link": {"id": 5}})

    monkeypatch.setattr(
        "zendesk_mcp_server.zendesk_client._requests.post", fake_post
    )
    assert client.link_jira_issue(12345, "ABC-123", "10001")["created"] is True
    assert posted["body"]["link"]["ticket_id"] == "12345"


def test_link_jira_issue_normalizes_key_case_and_id_zeros(client, monkeypatch):
    _stub_links(client, monkeypatch, [
        {"link_id": 1, "ticket_id": "12345", "issue_id": "10001", "issue_key": "ABC-123"},
    ])
    _no_post(monkeypatch)
    result = client.link_jira_issue(12345, "abc-123", "0010001")
    assert result["created"] is False
    assert result["issue_key"] == "ABC-123"
    assert result["issue_id"] == "10001"


@pytest.mark.parametrize("bad_id", ["١٢", "²", "0", "-5", "1" * 19, ""])
def test_link_jira_issue_rejects_non_ascii_or_out_of_range_ids(client, monkeypatch, bad_id):
    _no_post(monkeypatch)
    with pytest.raises(ValueError, match="issue_id must be"):
        client.link_jira_issue(12345, "ABC-123", bad_id)


def test_link_jira_issue_rejects_non_ascii_digits_in_key(client, monkeypatch):
    _no_post(monkeypatch)
    with pytest.raises(ValueError, match="not a valid Jira issue key"):
        client.link_jira_issue(12345, "ABC-١", "10001")


def test_link_jira_issue_survives_an_unreadable_success_body(client, monkeypatch):
    _stub_links(client, monkeypatch, [])

    class _BadBody(_FakePostResponse):
        def json(self):
            raise ValueError("not JSON")

    monkeypatch.setattr(
        "zendesk_mcp_server.zendesk_client._requests.post",
        lambda *a, **k: _BadBody(201, {}),
    )
    result = client.link_jira_issue(12345, "ABC-123", "10001")
    assert result["created"] is True
    assert result["link_id"] is None


def test_link_jira_issue_is_marked_as_a_write_tool():
    import anyio
    from zendesk_mcp_server import server as srv

    tool = next(t for t in anyio.run(srv.handle_list_tools) if t.name == "link_jira_issue")
    assert tool.annotations.readOnlyHint is False
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.idempotentHint is False


@pytest.mark.parametrize("bad_key", ["ABC-0123", "ABC-0", "ıNFRA-1"])
def test_link_jira_issue_rejects_zero_padded_or_non_ascii_keys(client, monkeypatch, bad_key):
    _no_post(monkeypatch)
    with pytest.raises(ValueError, match="not a valid Jira issue key"):
        client.link_jira_issue(12345, bad_key, "10001")


def test_link_jira_issue_ignores_links_without_a_ticket_id(client, monkeypatch):
    """A link that names no ticket must not read as "already linked"."""
    _stub_links(client, monkeypatch, [
        {"link_id": 1, "ticket_id": None, "issue_id": "10001", "issue_key": "ABC-123"},
    ])
    monkeypatch.setattr(
        "zendesk_mcp_server.zendesk_client._requests.post",
        lambda *a, **k: _FakePostResponse(201, {"link": {"id": 7}}),
    )
    assert client.link_jira_issue(12345, "ABC-123", "10001")["created"] is True


@pytest.mark.parametrize("payload", [[], "ok", 5, {"link": "x"}])
def test_link_jira_issue_survives_an_unexpected_success_body(client, monkeypatch, payload):
    _stub_links(client, monkeypatch, [])
    monkeypatch.setattr(
        "zendesk_mcp_server.zendesk_client._requests.post",
        lambda *a, **k: _FakePostResponse(201, payload),
    )
    result = client.link_jira_issue(12345, "ABC-123", "10001")
    assert result["created"] is True
    assert result["link_id"] is None


def test_link_jira_issue_conflict_error_says_how_to_remove(client, monkeypatch):
    _stub_links(client, monkeypatch, [
        {"link_id": 42, "ticket_id": "12345", "issue_id": "999", "issue_key": "ABC-123"},
    ])
    _no_post(monkeypatch)
    with pytest.raises(ValueError, match="DELETE /api/services/jira/links/42"):
        client.link_jira_issue(12345, "ABC-123", "10001")


def test_link_jira_issue_normalizes_stored_ids_before_comparing(client, monkeypatch):
    _stub_links(client, monkeypatch, [
        {"link_id": 3, "ticket_id": "12345", "issue_id": " 010001", "issue_key": "abc-123 "},
    ])
    _no_post(monkeypatch)
    result = client.link_jira_issue(12345, "ABC-123", "10001")
    assert result["created"] is False
    assert result["link_id"] == 3


def test_link_jira_issue_reports_unknown_outcome_on_connection_failure(client, monkeypatch):
    import requests

    _stub_links(client, monkeypatch, [])

    def drop(*a, **k):
        raise requests.ConnectionError("connection reset")

    monkeypatch.setattr("zendesk_mcp_server.zendesk_client._requests.post", drop)
    with pytest.raises(Exception, match="may or may not have succeeded") as info:
        client.link_jira_issue(12345, "ABC-123", "10001")
    assert "Do not retry right away" in str(info.value)
    assert "safe" not in str(info.value)
    assert isinstance(info.value.__cause__, requests.ConnectionError)


@pytest.mark.parametrize("link", [
    {"id": 9, "issue_key": None, "issue_id": None},
    {"id": 9, "issue_key": "abc-123", "issue_id": 10001},
])
def test_link_jira_issue_returns_normalized_values(client, monkeypatch, link):
    """The created path reports the same normalized values as the repeat path."""
    _stub_links(client, monkeypatch, [])
    monkeypatch.setattr(
        "zendesk_mcp_server.zendesk_client._requests.post",
        lambda *a, **k: _FakePostResponse(201, {"link": link}),
    )
    result = client.link_jira_issue(12345, "ABC-123", "10001")
    assert result["issue_key"] == "ABC-123"
    assert result["issue_id"] == "10001"


def test_link_jira_issue_accepts_a_numeric_issue_id_over_mcp(monkeypatch):
    import anyio
    import jsonschema
    from zendesk_mcp_server import server as srv

    tool = next(t for t in anyio.run(srv.handle_list_tools) if t.name == "link_jira_issue")
    jsonschema.validate(
        {"ticket_id": 12345, "issue_key": "ABC-123", "issue_id": 10001},
        tool.inputSchema,
    )
    calls = {}
    monkeypatch.setattr(srv.zendesk_client, "link_jira_issue",
                        lambda **kw: calls.update(kw) or {"created": True})
    srv._dispatch_tool("link_jira_issue",
                       {"ticket_id": 12345, "issue_key": "ABC-123", "issue_id": 10001})
    assert calls["issue_id"] == "10001"


def test_link_jira_issue_invalid_key_error_shows_the_input(client, monkeypatch):
    _no_post(monkeypatch)
    with pytest.raises(ValueError, match="'straße-1' is not a valid"):
        client.link_jira_issue(12345, "straße-1", "10001")
