"""Stateful intercepted-HTTP tests for the series quality tools.

MCP-02: `preferred_qualities=[]` must clear the preferred list instead of
being swallowed into an omitted PATCH field.  Omission (keep) must stay
distinct from an explicit clear, `allowed` must never be accidentally
changed, and the resulting profile must stay usable.

The fake API below mirrors the real Medusa wire shapes:
- GET  /api/v2/series/{slug}  -> {..., "config": {"qualities": {...}}}
- PATCH /api/v2/series/{slug} -> flat dotted keys (config.qualities.*),
  ListField accepts any list (incl. empty, base.py PatchField.patch),
  response contains nested accepted fields.
"""

import asyncio
import copy
import json
from typing import Any

import httpx
import pytest
from fastmcp import Client

from mcp_medusa import server

SLUG = "tvdb1234"
PATH = f"/api/v2/series/{SLUG}"
ORIGINAL_ALLOWED = [2, 4, 32]
ORIGINAL_PREFERRED = [512]


class FakeSeriesApi:
    """Minimal stateful stand-in for the Medusa series quality endpoints."""

    #: attached by the fixture
    call: Any
    fresh_get: Any

    def __init__(self) -> None:
        self.qualities: dict[str, list[int]] = {
            "allowed": list(ORIGINAL_ALLOWED),
            "preferred": list(ORIGINAL_PREFERRED),
        }
        self.patches: list[dict[str, Any]] = []
        self.gets = 0
        self.ignore_patch = False
        self.fail_next_patch: int | None = None

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.url.host == "medusa.test"
        assert req.headers["X-Api-Key"] == "test-key"

        if req.method == "GET" and req.url.path == PATH:
            self.gets += 1
            return httpx.Response(200, json={
                "slug": SLUG,
                "config": {"qualities": copy.deepcopy(self.qualities)},
            })

        if req.method == "PATCH" and req.url.path == PATH:
            body = json.loads(req.content)
            self.patches.append(body)
            if self.fail_next_patch is not None:
                status, self.fail_next_patch = self.fail_next_patch, None
                return httpx.Response(status, json={"error": "Invalid release policy"})

            if self.ignore_patch:
                return httpx.Response(200, json={})
            accepted: dict[str, Any] = {}
            for key, value in body.items():
                # PatchField.patch: ListField accepts any list, empty included.
                if key in ("config.qualities.allowed", "config.qualities.preferred") \
                        and isinstance(value, list):
                    self.qualities[key.rsplit(".", 1)[-1]] = value
                    accepted[key.rsplit(".", 1)[-1]] = value
            return httpx.Response(200, json={"config": {"qualities": accepted}})

        return httpx.Response(404, json={"error": "not found"})


@pytest.fixture
def medusa(monkeypatch):
    """Route the real MCP tools through a stateful intercepted transport."""
    monkeypatch.setenv("MEDUSA_URL", "http://medusa.test")
    monkeypatch.delenv("MEDUSA_WEB_ROOT", raising=False)
    monkeypatch.setenv("MEDUSA_API_KEY", "test-key")

    api = FakeSeriesApi()
    async_client = httpx.AsyncClient

    def call(tool: str, args: dict[str, Any]) -> Any:
        async def run():
            async with Client(server.mcp) as client:
                result = await client.call_tool(tool, args)
                return result.data

        monkeypatch.setattr(server.httpx, "AsyncClient", lambda **kw: async_client(
            transport=httpx.MockTransport(api.handle), **kw,
        ))
        return asyncio.run(run())

    def fresh_get() -> dict[str, Any]:
        async def run():
            # Use the pristine AsyncClient: server.httpx.AsyncClient is
            # wrapped with the transport only while a tool call runs.
            async with async_client(transport=httpx.MockTransport(api.handle)) as client:
                response = await client.get(
                    f"http://medusa.test{PATH}", headers={"X-Api-Key": "test-key"},
                )
                return response.json()
        return asyncio.run(run())

    api.call = call
    api.fresh_get = fresh_get
    return api


def update(medusa, **args):
    return medusa.call("update_series_quality", {"series_slug": SLUG, **args})


# ---------------------------------------------------------------- parsing --

def test_parse_quality_names_distinguishes_empty_from_none():
    assert server._parse_quality_names(None, label="preferred") is None
    assert server._parse_quality_names([], label="preferred") == []
    assert server._parse_quality_names(["SDTV"], label="allowed") == [2]


def test_parse_quality_names_rejects_malformed_input():
    bad_str: Any = "1080p BluRay"
    bad_items: Any = [512]
    with pytest.raises(server.MedusaError, match="list of quality names"):
        server._parse_quality_names(bad_str, label="preferred")
    with pytest.raises(server.MedusaError, match="strings"):
        server._parse_quality_names(bad_items, label="preferred")
    with pytest.raises(server.MedusaError, match="Unknown quality name"):
        server._parse_quality_names(["Nope"], label="preferred")


# ------------------------------------------------------------- clear path --

def test_explicit_empty_preferred_sends_explicit_clear(medusa):
    """MCP-02: preferred_qualities=[] must PATCH an explicit empty list."""
    update(medusa, preferred_qualities=[])

    assert medusa.patches == [{"config.qualities.preferred": []}]

    fresh = medusa.fresh_get()["config"]["qualities"]
    assert fresh["preferred"] == []
    assert fresh["allowed"] == ORIGINAL_ALLOWED
    # Usable profile: at least one allowed quality remains.
    assert fresh["allowed"]


@pytest.mark.parametrize("allowed", [[], [0], [True], [3], None, ["SDTV"]])
def test_clear_rejects_unusable_existing_allowed(medusa, allowed):
    medusa.qualities["allowed"] = allowed
    with pytest.raises(Exception, match="usable allowed"):
        update(medusa, preferred_qualities=[])
    assert medusa.patches == []


def test_clear_rejects_zero_mask(medusa):
    with pytest.raises(Exception, match="N/A"):
        update(medusa, allowed_qualities=["N/A"], preferred_qualities=[])
    assert medusa.patches == []


def test_clear_checks_fresh_server_state(medusa):
    medusa.ignore_patch = True
    with pytest.raises(Exception, match="not confirmed"):
        update(medusa, preferred_qualities=[])
    assert medusa.gets == 2
    assert len(medusa.patches) == 1


def test_clear_is_distinct_from_omission(medusa):
    """Omitting preferred keeps it; passing [] clears it. Bodies must differ."""
    update(medusa, allowed_qualities=["SDTV"])
    update(medusa, preferred_qualities=[])

    assert medusa.patches[0] == {"config.qualities.allowed": [2]}
    assert "config.qualities.preferred" not in medusa.patches[0]
    assert "config.qualities.allowed" not in medusa.patches[1]
    assert medusa.patches[1] == {"config.qualities.preferred": []}

    fresh = medusa.fresh_get()["config"]["qualities"]
    assert fresh["allowed"] == [2]
    assert fresh["preferred"] == []


def test_clear_preferred_never_touches_allowed(medusa):
    update(medusa, preferred_qualities=[])
    fresh = medusa.fresh_get()["config"]["qualities"]
    assert fresh["allowed"] == ORIGINAL_ALLOWED
    assert ORIGINAL_ALLOWED == medusa.qualities["allowed"]
    assert medusa.patches and "config.qualities.allowed" not in medusa.patches[-1]


def test_explicit_empty_allowed_is_rejected_without_request(medusa):
    """An empty allowed list would combine to an unusable (Nothing) profile."""
    with pytest.raises(Exception, match="allowed_qualities cannot be cleared"):
        update(medusa, allowed_qualities=[])

    with pytest.raises(Exception, match="allowed_qualities cannot be cleared"):
        update(medusa, allowed_qualities=[], preferred_qualities=["1080p HDTV"])

    assert medusa.patches == []
    fresh = medusa.fresh_get()["config"]["qualities"]
    assert fresh == {"allowed": ORIGINAL_ALLOWED, "preferred": ORIGINAL_PREFERRED}


# ---------------------------------------------------------------- happy --

def test_update_both_fields_wire_shape(medusa):
    update(medusa,
           allowed_qualities=["SDTV", "1080p BluRay"],
           preferred_qualities=["1080p HDTV"])

    assert medusa.patches == [{
        "config.qualities.allowed": [2, 512],
        "config.qualities.preferred": [32],
    }]
    fresh = medusa.fresh_get()["config"]["qualities"]
    assert fresh == {"allowed": [2, 512], "preferred": [32]}


def test_update_allowed_only_keeps_preferred(medusa):
    update(medusa, allowed_qualities=["SDTV"])
    fresh = medusa.fresh_get()["config"]["qualities"]
    assert fresh == {"allowed": [2], "preferred": ORIGINAL_PREFERRED}


# --------------------------------------------------------------- failures --

def test_missing_both_arguments_rejected_without_request(medusa):
    with pytest.raises(Exception, match="[Aa]t least one"):
        update(medusa)
    assert medusa.patches == []


def test_unknown_quality_name_rejected_without_request(medusa):
    with pytest.raises(Exception, match="Unknown quality name"):
        update(medusa, preferred_qualities=["8K LaserDisc"])
    assert medusa.patches == []
    fresh = medusa.fresh_get()["config"]["qualities"]
    assert fresh == {"allowed": ORIGINAL_ALLOWED, "preferred": ORIGINAL_PREFERRED}


def test_backend_patch_failure_surfaces_and_keeps_state(medusa):
    medusa.fail_next_patch = 400
    with pytest.raises(Exception, match="Invalid release policy"):
        update(medusa, preferred_qualities=[])
    # Fake API did not apply the failed patch; profile stays usable.
    fresh = medusa.fresh_get()["config"]["qualities"]
    assert fresh == {"allowed": ORIGINAL_ALLOWED, "preferred": ORIGINAL_PREFERRED}
