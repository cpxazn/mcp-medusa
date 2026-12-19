"""Scheduler status through the real HTTP client with intercepted transport."""
import asyncio

import httpx
import pytest

from mcp_medusa import server

SHOW = {"key": "showQueue", "name": "Show Queue", "isAlive": True, "isEnabled": True,
        "isActive": False, "queueLength": 2}


@pytest.fixture
def status(monkeypatch):
    monkeypatch.setenv("MEDUSA_URL", "http://medusa.test")
    monkeypatch.setenv("MEDUSA_WEB_ROOT", "root")
    monkeypatch.setenv("MEDUSA_API_KEY", "test-key")
    client = httpx.AsyncClient

    def call(payload, code=200):
        calls = []

        def handle(request):
            assert request.headers["X-Api-Key"] == "test-key"
            calls.append((request.method, request.url.path))
            return httpx.Response(code, json=payload)

        monkeypatch.setattr(server.httpx, "AsyncClient", lambda **kw: client(
            transport=httpx.MockTransport(handle), **kw))
        try:
            return asyncio.run(server.scheduler_status())
        finally:
            assert calls == [("GET", "/root/api/v2/config/system/schedulers")]

    return call


def test_queue_and_thread_status(status):
    backlog = dict(SHOW, key="backlog", name="Backlog", isEnabled="Paused", isActive=None, queueLength=None)
    search = dict(SHOW, key="searchQueue", name="Search Queue",
                  queueLength={"backlog": 1, "daily": 0, "proper": 2})
    forced = dict(SHOW, key="forcedSearchQueue", name="Forced Search Queue",
                  queueLength={"backlog_search": 0, "manual_search": 1, "failed": 0})
    snatch = dict(SHOW, key="snatchQueue", name="Snatch Queue", queueLength={"manual_snatch": 0})
    post = dict(SHOW, key="postProcessQueue", name="Post Process Queue", queueLength={"postprocess": 1})
    rows = [SHOW, backlog, search, forced, snatch, post]
    result = status(rows)
    assert result["schedulers"] == {row["key"]: {k: v for k, v in row.items() if k != "key"} for row in rows}
    assert result["issueSummary"] == "ShowQueue has 2 pending items (may be processing or stuck)"
    assert status([dict(SHOW, queueLength=0), backlog, search, forced, snatch, post])["issueSummary"] is None
    assert "DEAD" in status([dict(SHOW, isAlive=False)])["issueSummary"]
    assert "DEAD" in status([{"key": "backlog", "name": "Backlog"}])["issueSummary"]


@pytest.mark.parametrize("payload,code", [
    ({}, 200), ([], 200), ([None], 200), ([SHOW, {}], 200), ([SHOW, SHOW], 200),
    ([dict(SHOW, key=" ")], 200), ([dict(SHOW, isAlive="false")], 200),
    ([dict(SHOW, isEnabled=1)], 200), ([dict(SHOW, isActive="yes")], 200),
    ({"data": [SHOW], "error": "secret"}, 200), ({"data": [SHOW], "errors": []}, 200),
    ([dict(SHOW, key="searchQueue", queueLength=None)], 200),
    ([dict(SHOW, key="searchQueue", queueLength=0)], 200),
    ([dict(SHOW, key="searchQueue", queueLength={})], 200),
    ([dict(SHOW, key="searchQueue", queueLength={"daily": -1})], 200),
    ([dict(SHOW, key="searchQueue", queueLength={"daily": True})], 200),
    ([dict(SHOW, key="postProcessQueue", queueLength={" ": 0})], 200),
    ([dict(SHOW, key="dailySearch", queueLength=0)], 200),
    ([dict(SHOW, name=None)], 200), ([{"key": "showQueue", "isAlive": True}], 200),
    ([dict(SHOW, error="secret")], 200), ([SHOW], 206), ({"error": "secret"}, 503),
    *[([dict(SHOW, queueLength=n)], 200) for n in (None, -1, True, "0", {"a": 1})],
])
def test_invalid_status(status, payload, code):
    with pytest.raises(server.MedusaError) as exc:
        status(payload, code)
    assert "secret" not in str(exc.value)
