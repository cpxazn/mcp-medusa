"""Exercise the registered FastMCP tool with intercepted Medusa HTTP only."""

import asyncio
import json

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from mcp_medusa import server

PATH = "/api/v2/postprocess"
V1 = PATH + "/priority-v1"
KEY = "singleResourcePriorityVersion"
JOB = "/data/medusa/job-123"
VIDEO = "[Group] Show S01E01.mkv"
PRIORITY = dict(directory=JOB, resource=VIDEO, is_priority=True)


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("MEDUSA_URL", "http://medusa.test")
    monkeypatch.setenv("MEDUSA_API_KEY", "test-key")
    monkeypatch.delenv("MEDUSA_WEB_ROOT", raising=False)
    requests = []
    replies = []

    def handle(request):
        requests.append((request.method, request.url.path,
                         json.loads(request.content) if request.content else None))
        assert request.headers["X-Api-Key"] == "test-key"
        if not replies:
            return httpx.Response(500)
        response = replies.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    client_cls = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_cls(
        transport=httpx.MockTransport(handle), **kwargs))

    def call(**args):
        async def invoke():
            async with Client(server.mcp) as client:
                return (await client.call_tool("postprocess", args)).data
        return asyncio.run(invoke())

    return call, requests, replies


def test_legacy_force_only(api):
    call, requests, replies = api
    replies.append(httpx.Response(201, json={"status": "success"}))
    assert call(force_replace=True) == {"status": "success"}
    assert requests == [("POST", PATH, dict(proc_dir="/data/medusa", proc_type="auto",
                                            force=True, process_method="copy"))]


@pytest.mark.parametrize("field", ["force_replace", "is_priority"])
@pytest.mark.parametrize("value", [0, 1, "true", "false", "1", "yes", None, [], {}])
def test_strict_fastmcp_flags(api, field, value):
    call, requests, _ = api
    with pytest.raises(ToolError):
        call(**((PRIORITY if field == "is_priority" else {}) | {field: value}))
    assert not requests


@pytest.mark.parametrize("changes", [
    {"directory": path} for path in ("", "/", "/data/medusa", "/data/medusa2/job",
                                    JOB + "/", JOB + "/../job", JOB + "//job", JOB + "/.hidden",
                                    JOB + "\\foo", JOB + "*", JOB + " ", JOB + "\n")
] + [{"resource": name} for name in (None, "", "/a.mkv", "../a.mkv", "a/b.mkv", "a\\b.mp4",
                                      "C:a.mkv", "a\x00.mkv", "a*.mkv", ".a.mkv", "a.srt",
                                      "a.rar", "mkv", "sample.mkv", "a.mkv ")] + [
    {"process_method": "move"}, {"process_method": "hardlink"}, {"process_type": "failed"},
    {"is_priority": False}, {"resource": "RARBG.mp4"},
])
def test_invalid_scope_never_contacts_medusa(api, changes):
    call, requests, _ = api
    with pytest.raises(ToolError):
        call(**(PRIORITY | changes))
    assert not requests


@pytest.mark.parametrize("response", [
    httpx.Response(200, json={KEY: v}) for v in (True, False, "1", 1.0, 2, None)
] + [httpx.Response(code, json={KEY: 1}, headers={"Location": PATH})
     for code in (201, 202, 307, 401, 404, 500)] + [
    httpx.Response(200, json={"data": {KEY: 1}}), httpx.Response(200, json=[]),
    httpx.Response(200, json={KEY: 1, "error": "unsupported"}),
    httpx.Response(200, text='{"singleResourcePriorityVersion":0,"singleResourcePriorityVersion":1}'),
    httpx.Response(200, text="not JSON"), httpx.ReadTimeout("timeout"),
])
def test_no_positive_capability_no_post(api, response):
    call, requests, replies = api
    replies.append(response)
    with pytest.raises(ToolError):
        call(**PRIORITY)
    assert requests == [("GET", V1, None)]


@pytest.mark.parametrize("code,status,outcome,force", [
    (201, "success", "queued", False), (202, "already_queued", "already_queued", True),
    (202, "already_running", "already_running", False),
])
def test_acceptance_is_not_completion(api, code, status, outcome, force):
    call, requests, replies = api
    item = {"identifier": "abc-123", "success": None, "config": {
        "path": JOB, "resource_name": VIDEO, "is_priority": True, "force": force,
        "proc_type": "manual", "process_method": "copy", "delete_on": False, "failed": False,
    }}
    replies.extend([httpx.Response(200, json={KEY: 1}),
                    httpx.Response(code, json={"status": status, "queueItem": item})])
    result = call(**PRIORITY, force_replace=force)
    assert result == {"outcome": outcome, "completed": False, "queueItem": item}
    assert requests == [("GET", V1, None), ("POST", V1, dict(
        proc_dir=JOB, resource=VIDEO, proc_type="manual", process_method="copy",
        is_priority=True, force=force))]


@pytest.mark.parametrize("code,status", [(201, "success"), (202, "already_running"), (202, "already_queued")])
@pytest.mark.parametrize("extra", [{"success": False}, {"completed": True}])
def test_contradictory_queue_response_is_unconfirmed(api, code, status, extra):
    call, requests, replies = api
    item = {"identifier": "abc-123", "success": None, "config": {
        "path": JOB, "resource_name": VIDEO, "is_priority": True, "force": False,
        "proc_type": "manual", "process_method": "copy", "delete_on": False, "failed": False,
    }}
    replies.extend([httpx.Response(200, json={KEY: 1}),
                    httpx.Response(code, json={"status": status, "queueItem": item, **extra})])
    with pytest.raises(ToolError, match="unconfirmed"):
        call(**PRIORITY)
    assert [(method, path) for method, path, _ in requests] == [("GET", V1), ("POST", V1)]


@pytest.mark.parametrize("response", [
    httpx.ReadTimeout("timeout"), httpx.Response(201, text="oops"),
    httpx.Response(307, headers={"Location": PATH}), httpx.Response(404), httpx.Response(500),
    httpx.Response(200, json={"status": "success"}), httpx.Response(202, json={"status": "success"}),
    httpx.Response(201, json={"status": "success", "queueItem": {"identifier": "abc"}}),
    httpx.Response(409, json={"error": "Conflicting postprocess job"}),
])
def test_no_replay_or_downgrade(api, response):
    call, requests, replies = api
    replies.extend([httpx.Response(200, json={KEY: 1}), response])
    conflict = isinstance(response, httpx.Response) and response.status_code == 409
    with pytest.raises(ToolError, match="409" if conflict else "[Dd]o not retry"):
        call(**PRIORITY)
    assert [(method, path) for method, path, _ in requests] == [("GET", V1), ("POST", V1)]
