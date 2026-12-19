"""Intercepted-HTTP tests for search_tvdb outcome fidelity (P2 MCP-01).

A TVDB failure must never surface as an empty "no matches" list:
- a versioned (responseVersion=2) backend is requested and mapped by name,
- total backend failure raises MedusaError instead of returning [],
- partial failure is flagged while successful results survive,
- an older backend that cannot report indexer failures is treated as
  ambiguous, never as confirmed "no matches",
- legacy positional tuples map slot 7 as the sanitized title (not an
  overview) and slot 8 as the existing-show association,
- malformed payloads fail loudly and error text is sanitized.
"""

import asyncio
import json
from typing import Any

import httpx
import pytest
from fastmcp import Client

from mcp_medusa import server

PATH = "/api/v2/internal/searchIndexersForShowName"
PREFIX = "https://www.thetvdb.com/dereferrer/series/"

V2_MATCH = {
    "indexer": "TVDB",
    "indexerId": 1,
    "url": PREFIX + "12345",
    "id": 12345,
    "seriesName": "Sample Show",
    "firstAired": "2019-04-06",
    "network": "Fox",
    "overview": "A sample overview.",
    "sanitizedTitle": "Sample Show",
    "existingShow": None,
}
# Legacy positional contract: slot 7 is the SANITIZED TITLE, slot 8 the
# existing-show association (or false).
LEGACY_TUPLE = ["TVDB", 1, PREFIX, 12345, "Sample Show", "2019-04-06", "Fox", "Sample Show",
                ["tvdb", 12345]]


class FakeSearchApi:
    """Replays one canned HTTP response and records request query params."""

    #: attached by the fixture
    call: Any

    def __init__(self) -> None:
        self.response: tuple[int, Any] = (200, {"results": [], "failedIndexers": []})
        self.requests: list[dict[str, str]] = []

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.url.host == "medusa.test"
        assert req.headers["X-Api-Key"] == "test-key"
        self.requests.append(dict(req.url.params))
        status, payload = self.response
        if isinstance(payload, str):
            return httpx.Response(status, text=payload)
        return httpx.Response(status, json=payload)


@pytest.fixture
def medusa(monkeypatch):
    """Route the real search_tvdb tool through an intercepted transport."""
    monkeypatch.setenv("MEDUSA_URL", "http://medusa.test")
    monkeypatch.delenv("MEDUSA_WEB_ROOT", raising=False)
    monkeypatch.setenv("MEDUSA_API_KEY", "test-key")

    api = FakeSearchApi()
    async_client = httpx.AsyncClient

    def call(response: tuple[int, Any], detailed=True) -> Any:
        api.response = response

        async def run():
            async with Client(server.mcp) as client:
                args = {"query": "Sample Show"}
                if detailed:
                    args["detailed"] = True
                result = await client.call_tool("search_tvdb", args)
                return result.data

        monkeypatch.setattr(server.httpx, "AsyncClient", lambda **kw: async_client(
            transport=httpx.MockTransport(api.handle), **kw,
        ))
        return asyncio.run(run())

    api.call = call
    return api


def v2(results: list[Any], failures: list[Any] | None = None) -> dict[str, Any]:
    """Build a responseVersion=2 backend payload."""
    return {
        "results": results,
        "languageId": 7,
        "failedIndexers": [] if failures is None else failures,
        "responseVersion": 2,
        "partialFailure": bool(failures),
    }


# ------------------------------------------------------------ v2 backend --

def test_requests_versioned_response(medusa):
    medusa.call((200, v2([])))
    assert medusa.requests[0]["responseVersion"] == "2"
    assert medusa.requests[0]["query"] == "Sample Show"
    assert medusa.requests[0]["indexerId"] == "1"


def test_v2_confirmed_empty_success(medusa):
    data = medusa.call((200, v2([])))
    assert data["status"] == "ok"
    assert data["results"] == []
    assert data["failedIndexers"] == []


def test_v2_maps_named_fields(medusa):
    data = medusa.call((200, v2([V2_MATCH])))
    assert data["status"] == "ok"
    entry = data["results"][0]
    assert entry["tvdbId"] == 12345
    assert entry["title"] == "Sample Show"
    assert entry["overview"] == "A sample overview."
    assert entry["sanitizedTitle"] == "Sample Show"
    assert entry["url"] == PREFIX + "12345"
    assert entry["existingShow"] is None


def test_v2_partial_failure_keeps_results_and_failures(medusa):
    data = medusa.call((200, v2(
        [V2_MATCH],
        [{"indexerId": 2, "indexerName": "Broken", "error": "search failed: rate limit"}],
    )))
    assert data["status"] == "partial"
    assert len(data["results"]) == 1
    assert data["failedIndexers"][0]["indexerName"] == "unknown"
    assert "search failed" in data["failedIndexers"][0]["error"]


def test_v2_total_failure_raises_not_empty_list(medusa):
    with pytest.raises(Exception, match="all indexers"):
        medusa.call((200, v2([], [{"indexerId": 1, "indexerName": "TVDB",
                                   "error": "initialization failed"}])), detailed=False)


def test_v2_sanitizes_credentials(medusa):
    data = medusa.call((200, v2(
        [V2_MATCH],
        [{"indexerId": 1, "indexerName": "TVDB",
          "error": "unauthorized apikey=SECRETVALUE123 token=ABCDEF"}],
    )))
    dumped = json.dumps(data)
    assert "SECRETVALUE123" not in dumped
    assert "ABCDEF" not in dumped
    assert "search failed" in data["failedIndexers"][0]["error"]


def test_v2_malformed_entry_rejected(medusa):
    with pytest.raises(Exception, match="malformed"):
        medusa.call((200, v2([42])))


def test_v2_missing_failed_indexers_rejected(medusa):
    payload = v2([V2_MATCH])
    del payload["failedIndexers"]
    with pytest.raises(Exception, match="failedIndexers"):
        medusa.call((200, payload))


# ---------------------------------------------------------- legacy backends --

def test_legacy_success_maps_positional_slots(medusa):
    payload = {"results": [LEGACY_TUPLE], "languageId": 7, "failedIndexers": []}
    data = medusa.call((200, payload))
    assert data["status"] == "ok"
    entry = data["results"][0]
    assert entry["tvdbId"] == 12345
    assert entry["title"] == "Sample Show"
    assert entry["url"] == PREFIX + "12345"
    # Slot 7 is a sanitized title, never presented as an overview.
    assert entry["sanitizedTitle"] == "Sample Show"
    assert entry.get("overview") != "Sample Show"
    assert entry["existingShow"] == {"indexerName": "tvdb", "seriesId": 12345}


def test_legacy_empty_unconfirmed(medusa):
    payload = {"results": [], "languageId": 7, "failedIndexers": []}
    with pytest.raises(Exception, match="cannot confirm"):
        medusa.call((200, payload))


def test_legacy_empty_with_failures_raises(medusa):
    payload = {"results": [], "languageId": 7,
               "failedIndexers": [{"indexerId": 1, "indexerName": "TVDB",
                                   "error": "could not initialize"}]}
    with pytest.raises(Exception, match="all indexers"):
        medusa.call((200, payload), detailed=False)


def test_legacy_partial_failure_flagged(medusa):
    payload = {"results": [LEGACY_TUPLE], "languageId": 7,
               "failedIndexers": [{"indexerId": 2, "indexerName": "Other",
                                   "error": "gone"}]}
    data = medusa.call((200, payload))
    assert data["status"] == "partial"
    assert len(data["results"]) == 1


def test_legacy_ambiguous_empty_never_means_no_matches(medusa):
    """A backend that cannot report failures yields an error, not []."""
    payload = {"results": [], "languageId": 7}
    with pytest.raises(Exception, match="cannot confirm"):
        medusa.call((200, payload))


def test_legacy_short_tuple_rejected(medusa):
    payload = {"results": [["TVDB", 1, PREFIX]], "failedIndexers": []}
    with pytest.raises(Exception, match="legacy search result shape"):
        medusa.call((200, payload))


# ------------------------------------------------------------- malformed --

def test_non_dict_payload_rejected(medusa):
    with pytest.raises(Exception, match="unexpected search payload"):
        medusa.call((200, [1, 2, 3]))


def test_missing_results_rejected(medusa):
    with pytest.raises(Exception, match="results"):
        medusa.call((200, {"failedIndexers": []}))


def test_backend_http_error_propagates(medusa):
    with pytest.raises(Exception, match="500"):
        medusa.call((500, {"error": "internal failure"}))


def test_default_list(medusa):
    assert medusa.call((200, v2([])), detailed=False) == []
    assert medusa.call((200, v2([V2_MATCH])), detailed=False)[0]["tvdbId"] == 12345


@pytest.mark.parametrize("payload", [
    dict(v2([]), responseVersion=3), dict(v2([]), partialFailure=True),
    v2([dict(V2_MATCH, id=None)]), v2([dict(V2_MATCH, seriesName=" ")]),
    v2([dict(V2_MATCH, id=True)]), v2([dict(V2_MATCH, indexerId=2)]),
])
def test_untrusted_search_response(medusa, payload):
    with pytest.raises(Exception, match="malformed|version|inconsistent"):
        medusa.call((200, payload))


def test_opaque_failure(medusa):
    failure = {"indexerId": 1, "indexerName": "TVDB", "error": {"access_token": "dummy123"}}
    data = medusa.call((200, v2([], [failure])))
    assert data["status"] == "failed" and data["failedIndexers"][0]["indexerId"] == 1
    assert "dummy123" not in json.dumps(data)
    with pytest.raises(Exception, match="500") as exc:
        medusa.call((500, {"error": {"password": "dummy123"}}))
    assert "dummy123" not in str(exc.value)
    with pytest.raises(Exception, match="partial"):
        medusa.call((200, v2([V2_MATCH], [failure])), detailed=False)


@pytest.mark.parametrize("payload", [
    dict(v2([]), error="dummy123"), v2([dict(V2_MATCH, overview={"token": "dummy123"})]),
    v2([dict(V2_MATCH, existingShow="yes")]),
    v2([dict(V2_MATCH, existingShow={"indexerName": "tvdb", "seriesId": False})]),
])
def test_reject_malformed_metadata(medusa, payload):
    with pytest.raises(Exception, match="malformed"):
        medusa.call((200, payload))


def test_untrusted_indexer_name(medusa):
    failure = {"indexerId": 1, "indexerName": "Bearer dummy123", "error": "failure"}
    data = medusa.call((200, v2([], [failure])))
    assert data["status"] == "failed" and "dummy123" not in json.dumps(data)


@pytest.mark.parametrize("key", ["error", "errors"])
@pytest.mark.parametrize("detailed", [False, True])
def test_outer_error_never_confirms_empty(medusa, key, detailed):
    with pytest.raises(Exception, match="malformed") as exc:
        medusa.call((200, {key: "dummy123", "data": v2([])}), detailed=detailed)
    assert "dummy123" not in str(exc.value)
