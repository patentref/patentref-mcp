"""Plan mode (PATENTREF_MCP_MODE=plan): the two tools, search_api over the OpenAPI spec (the cache, the API, the bundled
snapshot) and run_plan with its limits: steps off the API refused, GET only, at most 20 steps, at most 5 pages, the
size cap, the key in a header and never in a URL, redirects off the API refused, the API's errors passed on. httpx goes
through an httpx.MockTransport: no network.

    python -m pytest -q tests/test_plan.py
"""
import asyncio
import gzip
import hashlib
import json
import re
import sys
import time
from pathlib import Path

import httpx
import pytest

ToolError = pytest.importorskip("mcp.server.fastmcp.exceptions").ToolError   # the MCP SDK (a skip where it is not installed)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from patentref_mcp import plan, server  # noqa: E402

PLAN = server.build_server("plan")
KEY = "test-key-not-real-0123456789"
BANNED = re.compile(
    r"\b(risk\w*|clear\w*|safe\w*|free to use|freedom to operate|invalid\w*|valid\w*|scope\w*|breadth\w*|strength\w*|"
    r"broad\w*|narrow\w*|infring\w*|no other|first\w*|cover\w*|reads? on|enforceab\w*|unenforceab\w*|the only|"
    r"we know of)\b", re.I)

# A small OpenAPI 3.1 document in the shape of patentref.io's.
SPEC = {
    "openapi": "3.1.0",
    "info": {"title": "PatentRef API (test)", "version": "9.9.9"},
    "paths": {
        "/api/v1/patent/": {
            "get": {"operationId": "PatentList", "summary": "List: patents", "tags": ["patents"],
                    "description": "Default sort (s): patent_id asc.",
                    "parameters": [
                        {"name": "q", "in": "query", "required": True, "description": "The query, a JSON object.",
                         "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Query"}}}},
                        {"name": "f", "in": "query", "description": "Fields to return.",
                         "content": {"application/json": {"schema": {"type": "array", "items": {"type": "string"}}}}},
                        {"$ref": "#/components/parameters/o"}],
                    "responses": {"200": {"description": "Rows", "content": {"application/json": {
                        "schema": {"$ref": "#/components/schemas/PatentResponse"}}}}}},
            "post": {"operationId": "PatentListPost", "summary": "List: patents (POST)", "tags": ["patents"],
                     "responses": {"200": {"description": "Rows"}}}},
        "/api/v1/rules/fee_schedule/": {
            "get": {"operationId": "RulesFeeSchedule", "summary": "Official fees of an office in force on a date",
                    "tags": ["rules"], "parameters": [
                        {"name": "office", "in": "query", "required": True, "description": "The office.",
                         "schema": {"type": "string", "enum": ["US", "EP", "CN", "JP", "KR", "AU", "PCT"]}},
                        {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date"}}],
                    "responses": {"200": {"$ref": "#/components/responses/Rules"}}}},
        "/api/v1/structure/units/{patent_id}/": {
            "get": {"operationId": "StructureUnits", "summary": "S1-D (experimental): one patent's parts and stated problems",
                    "tags": ["structure"], "parameters": [
                        {"name": "patent_id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "size", "in": "query", "schema": {"type": "integer", "minimum": 1, "maximum": 100,
                                                                   "default": 25}}],
                    "responses": {"200": {"description": "Units", "content": {"application/json": {"schema": {
                        "type": "object", "properties": {"patent_id": {"type": "string"},
                                                         "units": {"type": "array", "items": {"type": "object"}},
                                                         "next_after": {"type": ["array", "null"]}}}}}}}}},
        "/api/v1/meta/": {"get": {"operationId": "Meta", "summary": "Build facts", "tags": ["meta"],
                                  "responses": {"200": {"description": "Facts", "content": {"application/json": {
                                      "schema": {"type": "object", "properties": {"data_version": {"type": "string"}}}}}}}}},
        "/p/{patent_id}": {"get": {"operationId": "Record", "summary": "Record page", "tags": ["pages"],
                                   "responses": {"200": {"description": "HTML", "content": {"text/html": {}}}}}},
    },
    "components": {
        "parameters": {"o": {"name": "o", "in": "query", "description": "JSON object: size, after.",
                             "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Options"}}}}},
        "responses": {"Rules": {"description": "Rows", "content": {"application/json": {"schema": {
            "type": "object", "properties": {"rules_version": {"type": "string"}, "rows": {"type": "array"}}}}}}},
        "schemas": {
            "Query": {"type": "object"},
            "Options": {"type": "object", "properties": {"size": {"type": "integer"}, "after": {}}},
            "PatentRecord": {"type": "object", "properties": {"patent_id": {"type": "string"}, "patent_title": {"type": "string"},
                                                             "patent_date": {"type": "string"}}},
            "PatentResponse": {"type": "object", "properties": {
                "error": {"type": "boolean"}, "count": {"type": "integer"}, "total_hits": {"type": "integer"},
                "patents": {"type": "array", "items": {"$ref": "#/components/schemas/PatentRecord"}}}},
        },
    },
}
SPEC_BYTES = json.dumps(SPEC).encode("utf-8")


class Api:
    """The fake API: a handler per request, every request recorded."""

    def __init__(self):
        self.seen = []
        self.routes = {}
        self.default = None

    def __call__(self, request):
        self.seen.append(request)
        h = self.routes.get(request.url.path, self.default)
        if h is None:
            return httpx.Response(404, json={"error": True})
        return h(request) if callable(h) else h


@pytest.fixture
def api(monkeypatch, tmp_path):
    a = Api()
    monkeypatch.setattr(plan, "TRANSPORT", httpx.MockTransport(a))
    monkeypatch.setenv("PATENTREF_API_KEY", KEY)
    monkeypatch.setenv("PATENTREF_MCP_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "BASE", "https://patentref.io")
    plan._SPEC.update(until=0.0)
    yield a
    plan._SPEC.update(until=0.0)


def run(steps):
    return asyncio.run(server.run_plan(steps))


def tool_call(name, args):
    return asyncio.run(PLAN.call_tool(name, args))


def search(query="", limit=5):
    return asyncio.run(server.search_api(query, limit))


# ------------------------------------------------------------------ the two tools

def test_plan_mode_lists_two_tools_with_titles_annotations_and_described_arguments():
    listed = {t.name: t for t in asyncio.run(PLAN.list_tools())}
    assert set(listed) == {"search_api", "run_plan"}
    for name, t in listed.items():
        a = t.annotations
        assert t.title and a.readOnlyHint is True and a.destructiveHint is False and a.idempotentHint is True, name
        assert t.description == server.summary(getattr(server, name)), name
        assert all(p.get("description") for p in t.inputSchema["properties"].values()), name
        assert "title" not in json.dumps(t.inputSchema), name
    assert listed["run_plan"].inputSchema["properties"]["steps"]["maxItems"] == 20
    assert listed["run_plan"].inputSchema["required"] == ["steps"]
    assert list(listed["search_api"].inputSchema["properties"]) == ["query", "limit"]
    assert "required" not in listed["search_api"].inputSchema
    d = listed["run_plan"].description
    for words in ("up to 20 GET requests", "/api/v1/", "Needs PATENTREF_API_KEY", "each HTTP request, pages included, counts",
                  "Calls only the API's host; runs no code"):
        assert words in d, words
    assert "needs no API key" in listed["search_api"].description


def descriptions(schema):
    """Every description in a JSON schema, at any depth."""
    if isinstance(schema, list):
        return [d for v in schema for d in descriptions(v)]
    if not isinstance(schema, dict):
        return []
    own = [schema["description"]] if isinstance(schema.get("description"), str) else []
    return own + [d for v in schema.values() for d in descriptions(v)]


def test_plan_texts_use_no_barred_word():
    texts = [server.PLAN_INSTRUCTIONS]
    for t in asyncio.run(PLAN.list_tools()):
        texts += [t.description, t.title] + descriptions(t.inputSchema)
    assert len(texts) == 1 + 2 * 2 + 2 + 1
    for text in texts:
        assert not BANNED.findall(text) and not re.search(r"[^\x00-\x7f]", text), text[:80]
    for words in ("search_api", "run_plan", "PATENTREF_API_KEY", "1,000 a month", "no retry", "cite them"):
        assert words in server.PLAN_INSTRUCTIONS, words


def test_the_mode_switch(monkeypatch, capsys):
    for value, want in (("plan", "plan"), (" PLAN ", "plan"), ("", "tools"), ("tools", "tools")):
        monkeypatch.setenv("PATENTREF_MCP_MODE", value)
        assert server._mode() == want, value
    monkeypatch.setenv("PATENTREF_MCP_MODE", "codemode")
    assert server._mode() == "tools" and "neither tools nor plan" in capsys.readouterr().err
    assert len(asyncio.run(server.build_server("tools").list_tools())) == 19


# ------------------------------------------------------------------ search_api: matching

INDEX = {"index": plan.build_index(SPEC), "info": {"version": "9.9.9", "from": "test", "fetched": None}}


def test_search_finds_operations_by_words_path_tag_and_method():
    assert plan.search(INDEX, text="fee schedule")["matches"][0]["path"] == "/api/v1/rules/fee_schedule/"
    assert plan.search(INDEX, text="stated problems parts")["matches"][0]["path"] == "/api/v1/structure/units/{patent_id}/"
    assert [m["path"] for m in plan.search(INDEX, path="/api/v1/rules/*")["matches"]] == ["/api/v1/rules/fee_schedule/"]
    assert [m["path"] for m in plan.search(INDEX, path="structure")["matches"]] == ["/api/v1/structure/units/{patent_id}/"]
    assert [(m["method"], m["path"]) for m in plan.search(INDEX, tag="patents")["matches"]] == [("GET", "/api/v1/patent/")]
    assert [m["method"] for m in plan.search(INDEX, tag="PATENTS", method="post")["matches"]] == ["POST"]
    assert sorted(m["method"] for m in plan.search(INDEX, tag="patents", method="any")["matches"]) == ["GET", "POST"]
    assert plan.search(INDEX, text="nothing matches zzz")["matches"] == []


def test_one_query_string_carries_the_words_and_the_filters():
    q = plan.search_query
    assert q(INDEX, "fee schedule")["matches"][0]["path"] == "/api/v1/rules/fee_schedule/"
    assert [m["path"] for m in q(INDEX, "path:/api/v1/rules/*")["matches"]] == ["/api/v1/rules/fee_schedule/"]
    assert [m["method"] for m in q(INDEX, "tag:patents method:POST")["matches"]] == ["POST"]
    assert sorted(m["method"] for m in q(INDEX, "TAG:patents Method:any list")["matches"]) == ["GET", "POST"]
    assert q(INDEX, "stated path:structure")["matches"][0]["path"] == "/api/v1/structure/units/{patent_id}/"
    assert q(INDEX, "path:/api/v1/patent/ limit")["matches"] == []    # a word found nowhere matches nothing
    assert q(INDEX, "")["tags"]["rules"] == 1 and q(INDEX, "method:POST")["tags"] == {"patents": 1}
    assert len(q(INDEX, "tag:patents method:any", limit=1)["matches"]) == 1


def test_with_no_filter_search_lists_the_tags():
    out = plan.search(INDEX)
    assert out["tags"] == {"patents": 1, "rules": 1, "structure": 1, "meta": 1, "pages": 1} and out["operations"] == 5
    assert "matches" not in out and out["spec"]["version"] == "9.9.9"


def test_a_match_is_compact_with_parameter_types_and_a_response_shape():
    (m,) = plan.search(INDEX, path="/api/v1/patent/", limit=1)["matches"]
    assert set(m) == {"method", "path", "summary", "tags", "params", "returns"}
    params = {p["name"]: p for p in m["params"]}
    assert params["q"] == {"name": "q", "in": "query", "type": "json Query", "required": True,
                           "about": "The query, a JSON object."}
    assert params["f"]["type"] == "json array of string" and params["o"]["type"] == "json Options"
    assert m["returns"] == ("PatentResponse{error: boolean, count: integer, total_hits: integer, "
                            "patents: [PatentRecord{patent_id, patent_title, patent_date}]}")
    (r,) = plan.search(INDEX, text="fee schedule", limit=1)["matches"]
    office = {p["name"]: p for p in r["params"]}["office"]
    assert office["type"] == "US|EP|CN|JP|KR|AU|PCT" and office["required"] is True
    assert {p["name"]: p for p in r["params"]}["as_of"]["type"] == "string date"
    assert r["returns"] == "{rules_version: string, rows: [any]}"
    (u,) = plan.search(INDEX, path="units", limit=1)["matches"]
    assert {p["name"]: p["type"] for p in u["params"]} == {"patent_id": "string", "size": "integer 1..100, default 25"}
    (h,) = plan.search(INDEX, path="/p/", limit=1)["matches"]
    assert h["returns"] == "not JSON: text/html"


def test_the_response_shape_names_constants_value_lists_and_nested_rows():
    spec = {"components": {"schemas": {
        "R": {"type": "object", "properties": {"error": {"const": False}, "tool": {"enum": ["a", "b", "c", "d", "e", "f"]},
                                               "rows": {"type": "array", "items": {"$ref": "#/components/schemas/Row"}},
                                               "self": {"$ref": "#/components/schemas/R"}}},
        "Row": {"type": "object", "properties": {f"k{i}": {"type": "string"} for i in range(12)}}}}}
    keys = ", ".join(f"k{i}" for i in range(10))
    assert plan._shape({"$ref": "#/components/schemas/R"}, spec) == (
        f"R{{error: false, tool: a|b|c|d|e|..., rows: [Row{{{keys}, +2 more}}], self: R}}")


def test_the_limit_is_moved_into_1_to_20():
    many = {"index": INDEX["index"] * 10, "info": INDEX["info"]}
    assert len(plan.search(many, text="patents", method="any", limit=999)["matches"]) == 20
    assert len(plan.search(many, text="patents", method="any", limit=0)["matches"]) == 1


def test_the_bundled_snapshot_is_the_api_spec_it_names():
    raw = gzip.decompress((ROOT / "patentref_mcp" / plan.SNAPSHOT).read_bytes())
    assert hashlib.sha256(raw).hexdigest() == plan.SNAPSHOT_SHA256
    spec = json.loads(raw)
    assert spec["info"]["version"] == "1.26.0" and "/api/v1/structure/units/{patent_id}/" in spec["paths"]
    idx = {"index": plan.build_index(spec), "info": {}}
    top = plan.search(idx, text="claim tree")["matches"][0]
    assert top["path"] == "/api/v1/structure/claims/{patent_id}/" and top["returns"]
    assert len(json.dumps(plan.search(idx, text="patent", limit=20))) < 30_000


# ------------------------------------------------------------------ search_api: where the spec comes from

def spec_answer(etag=None):
    return lambda request: httpx.Response(200, content=SPEC_BYTES, headers={"content-type": "application/json",
                                                                           **({"ETag": etag} if etag else {})})


def test_the_spec_is_fetched_once_without_a_key_then_cached(api, tmp_path):
    api.routes["/openapi.json"] = spec_answer(etag='"v1"')
    out = search("fee schedule")
    assert out["spec"]["version"] == "9.9.9" and out["spec"]["from"] == "api" and out["spec"]["fetched"]
    assert [str(r.url) for r in api.seen] == ["https://patentref.io/openapi.json"]
    assert "x-api-key" not in api.seen[0].headers
    meta = json.loads((tmp_path / "cache" / "openapi.meta.json").read_text(encoding="utf-8"))
    assert meta["sha256"] == hashlib.sha256(SPEC_BYTES).hexdigest() and meta["etag"] == '"v1"' and meta["version"] == "9.9.9"
    search("units")
    assert len(api.seen) == 1                       # the copy in memory
    plan._SPEC.update(until=0.0)                    # a new process: the cache file, still fresh
    assert search("units")["spec"]["from"] == "cache" and len(api.seen) == 1


def test_an_old_cache_is_checked_with_its_etag(api, tmp_path):
    api.routes["/openapi.json"] = spec_answer(etag='"v1"')
    search("x")
    meta_path = tmp_path / "cache" / "openapi.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["fetched_at"] = time.time() - plan.SPEC_TTL - 5
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    plan._SPEC.update(until=0.0)
    api.routes["/openapi.json"] = httpx.Response(304)
    out = search("fee")
    assert out["spec"]["from"] == "cache" and api.seen[-1].headers["if-none-match"] == '"v1"'
    assert json.loads(meta_path.read_text(encoding="utf-8"))["fetched_at"] > meta["fetched_at"]


@pytest.mark.parametrize("answer", [
    httpx.Response(500, text="server error"),
    httpx.Response(302, headers={"Location": "https://elsewhere.example/openapi.json"}),
    httpx.Response(200, content=b"<html>not json</html>"),
    httpx.Response(200, json={"not": "a spec"}),
    "down",
])
def test_the_bundled_snapshot_answers_when_the_api_spec_cannot_be_read(api, answer):
    def h(request):
        if answer == "down":
            raise httpx.ConnectError("down", request=request)
        return answer
    api.routes["/openapi.json"] = h
    out = search("claim tree")
    assert out["spec"]["from"] == "bundled snapshot" and out["spec"]["version"] == "1.26.0" and out["spec"]["fetched"] is None
    assert out["matches"][0]["path"] == "/api/v1/structure/claims/{patent_id}/"
    assert all(r.url.host == "patentref.io" for r in api.seen)


def test_a_spec_over_the_size_cap_is_not_read(api, monkeypatch):
    monkeypatch.setattr(plan, "SPEC_MAX", 100)
    api.routes["/openapi.json"] = spec_answer()
    assert search("x")["spec"]["from"] == "bundled snapshot"


def test_a_stale_cache_answers_when_the_api_does_not(api, tmp_path):
    api.routes["/openapi.json"] = spec_answer()
    search("x")
    meta_path = tmp_path / "cache" / "openapi.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["fetched_at"] = 0
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    plan._SPEC.update(until=0.0)
    api.routes["/openapi.json"] = httpx.Response(503)
    out = search("fee")
    assert out["spec"]["from"] == "cache, not renewed" and out["spec"]["version"] == "9.9.9"


def test_a_damaged_cache_is_fetched_again(api, tmp_path):
    api.routes["/openapi.json"] = spec_answer()
    search("x")
    (tmp_path / "cache" / "openapi.json").write_bytes(b"{damaged")
    plan._SPEC.update(until=0.0)
    assert search("x")["spec"]["from"] == "api" and len(api.seen) == 2


# ------------------------------------------------------------------ run_plan: requests and results

def page(rows, **extra):
    return httpx.Response(200, json={"error": False, "count": len(rows), **extra, "patents": rows})


def test_each_step_is_one_get_with_the_key_in_a_header_and_never_in_the_url(api):
    api.routes["/api/v1/patent/"] = page([{"patent_id": "1", "patent_title": "A"}], total_hits=1)
    api.routes["/api/v1/rules/fee_schedule/"] = httpx.Response(200, json={"rules_version": "1", "count": 1,
                                                                          "rows": [{"office": "EP"}]})
    out = run([{"path": "/api/v1/patent/", "params": {"q": {"patent_id": "1"}, "f": ["patent_id"], "o": {"size": 5}}},
               {"path": "/api/v1/rules/fee_schedule/", "params": {"office": "EP", "flag": True, "n": 3, "skip": None}}])
    assert out["requests"] == 2 and "stopped" not in out and "truncated" not in out
    r1, r2 = api.seen
    assert r1.method == "GET" and r1.url.host == "patentref.io" and r1.url.scheme == "https"
    assert r1.url.path == "/api/v1/patent/" and dict(r1.url.params) == {"q": '{"patent_id": "1"}', "f": '["patent_id"]',
                                                                         "o": '{"size": 5}'}
    assert dict(r2.url.params) == {"office": "EP", "flag": "true", "n": "3"}
    for r in api.seen:
        assert r.headers["x-api-key"] == KEY and KEY not in str(r.url)
        assert "application/problem+json" in r.headers["accept"] and r.headers["user-agent"] == server.USER_AGENT
    s1, s2 = out["steps"]
    assert s1 == {"step": 1, "path": "/api/v1/patent/", "status": 200, "requests": 1, "pages": 1, "items_key": "patents",
                  "items": [{"patent_id": "1", "patent_title": "A"}], "next": None,
                  "answer": {"error": False, "count": 1, "total_hits": 1}}
    assert s2["items_key"] == "rows" and s2["items"] == [{"office": "EP"}] and s2["answer"] == {"rules_version": "1", "count": 1}


@pytest.mark.parametrize("path", [
    "https://evil.example/api/v1/patent/", "//evil.example/api/v1/patent/", "/api/v1//evil.example/x",
    "/api/v1/../../etc/passwd", "/api/v1/./patent/", "/api/v1/patent/@evil.example", "/api/v1/patent/%2e%2e/",
    "/api/v1/patent\\evil", "/api/v2/patent/", "/p/10000000", "api/v1/patent/", "/api/v1/patent/?q=1",
    "/api/v1/patent/#x", "/api/v1/structure/units/{patent_id}/", "/api/v1/pat ent/", "/api/v1/patent/\n", None, 5,
])
def test_a_step_off_the_api_is_refused_before_any_request(api, path):
    with pytest.raises(ToolError, match="path must be a path of the API under /api/v1/"):
        tool_call("run_plan", {"steps": [{"path": "/api/v1/meta/"}, {"path": path}]})
    assert api.seen == []


@pytest.mark.parametrize("method", ["POST", "DELETE", "PUT", "patch", "HEAD", 1])
def test_a_method_other_than_get_is_refused_before_any_request(api, method):
    with pytest.raises(ToolError, match="GET only"):
        tool_call("run_plan", {"steps": [{"path": "/api/v1/patent/", "method": method}]})
    assert api.seen == []


def test_get_written_out_is_accepted(api):
    api.default = httpx.Response(200, json={"data_version": "1"})
    assert run([{"path": "/api/v1/meta/", "method": "get"}])["steps"][0]["status"] == 200


@pytest.mark.parametrize("steps, words", [
    ([{"path": "/api/v1/meta/"}] * 21, "at most 20"),
    ([], "1 to 20 steps"),
    ([{"path": "/api/v1/meta/", "page": 2}], "unknown keys ['page']"),
    (["/api/v1/meta/"], "a step is an object"),
    ([{"path": "/api/v1/meta/", "params": ["q"]}], "params must be an object"),
    ([{"path": "/api/v1/meta/", "params": {"bad name": 1}}], "is not a query parameter name"),
    ([{"path": "/api/v1/meta/", "params": {"o": "[1]"}}], "o must be a JSON object"),
    ([{"path": "/api/v1/meta/", "params": {"q": "x" * 9000}}], "over 8,000 characters"),
    ([{"path": "/api/v1/meta/", "fields": "patent_id"}], "fields must be a list"),
    ([{"path": "/api/v1/meta/", "pages": "2"}], "pages must be a whole number"),
    ([{"path": "/api/v1/meta/", "max_items": 2.5}], "max_items must be a whole number"),
])
def test_a_plan_outside_the_rules_is_refused_before_any_request(api, steps, words):
    with pytest.raises(server.ApiError) as e:
        run(steps)
    assert words in str(e.value)
    assert api.seen == []


@pytest.mark.parametrize("steps", [[{"path": "/api/v1/meta/"}] * 21, ["/api/v1/meta/"], [{"path": "/api/v1/meta/"}] * 20 + [3]])
def test_the_input_schema_refuses_such_plans_too(api, steps):
    with pytest.raises(ToolError):
        tool_call("run_plan", {"steps": steps})
    assert api.seen == []


def test_a_step_that_carries_the_key_is_refused(api):
    for step in ({"path": "/api/v1/meta/", "params": {"key": KEY}}, {"path": f"/api/v1/meta/{KEY}/"},
                 {"path": "/api/v1/patent/", "params": {"q": {"x": KEY}}}):
        with pytest.raises(ToolError, match="must not carry the API key"):
            tool_call("run_plan", {"steps": [step]})
    assert api.seen == []


def test_run_plan_without_a_key_sends_nothing(api, monkeypatch):
    monkeypatch.delenv("PATENTREF_API_KEY")
    with pytest.raises(ToolError, match="PATENTREF_API_KEY is not set"):
        tool_call("run_plan", {"steps": [{"path": "/api/v1/meta/"}]})
    assert api.seen == []


# ------------------------------------------------------------------ run_plan: pages, cursors, caps

def test_pages_follow_next_after_and_stop_at_five(api):
    n = {"i": 0}

    def units(request):
        n["i"] += 1
        return httpx.Response(200, json={"patent_id": "1", "units": [{"unit_id": f"U{n['i']}"}], "next_after": [n["i"]]})
    api.routes["/api/v1/structure/units/1/"] = units
    out = run([{"path": "/api/v1/structure/units/1/", "pages": 9, "params": {"o": {"size": 1}}}])
    (s,) = out["steps"]
    assert len(api.seen) == 5 and s["pages"] == 5 and s["requests"] == 5 and out["requests"] == 5
    assert [u["unit_id"] for u in s["items"]] == ["U1", "U2", "U3", "U4", "U5"] and s["next"] == [5]
    assert json.loads(api.seen[0].url.params["o"]) == {"size": 1}
    assert [json.loads(r.url.params["o"]) for r in api.seen[1:]] == [{"size": 1, "after": [i]} for i in range(1, 5)]


def test_pages_stop_when_next_after_is_null(api):
    api.routes["/api/v1/structure/units/1/"] = httpx.Response(200, json={"units": [{"unit_id": "U1"}], "next_after": None})
    (s,) = run([{"path": "/api/v1/structure/units/1/", "pages": 5}])["steps"]
    assert len(api.seen) == 1 and s["next"] is None and s["pages"] == 1


def test_pages_of_a_patentsview_list_follow_the_s_sort_and_stop_at_total_hits(api):
    rows = [{"patent_id": str(i), "patent_date": f"2020-01-0{i}"} for i in range(1, 6)]

    def lists(request):
        after = json.loads(request.url.params.get("o", "{}")).get("after")
        start = 0 if after is None else next(i for i, r in enumerate(rows) if r["patent_id"] == after[1]) + 1
        return page(rows[start:start + 2], total_hits=5)
    api.routes["/api/v1/patent/"] = lists
    out = run([{"path": "/api/v1/patent/", "pages": 5,
                "params": {"q": {"_gte": {"patent_date": "2020-01-01"}}, "s": [{"patent_date": "asc"}, {"patent_id": "asc"}],
                           "o": {"size": 2}}}])
    (s,) = out["steps"]
    assert [r["patent_id"] for r in s["items"]] == ["1", "2", "3", "4", "5"] and len(api.seen) == 3 and s["next"] is None
    assert json.loads(api.seen[1].url.params["o"]) == {"size": 2, "after": ["2020-01-02", "2"]}


def test_a_list_without_next_after_or_s_gives_no_cursor(api):
    api.routes["/api/v1/patent/"] = page([{"patent_id": "1"}, {"patent_id": "2"}], total_hits=50)
    (s,) = run([{"path": "/api/v1/patent/", "pages": 3, "params": {"q": {"patent_id": "1"}}}])["steps"]
    assert len(api.seen) == 1 and s["next"] is None and len(s["items"]) == 2


def test_max_items_caps_the_rows_and_the_requests(api):
    n = {"i": 0}

    def two(request):
        n["i"] += 1
        return httpx.Response(200, json={"units": [{"unit_id": f"{n['i']}a"}, {"unit_id": f"{n['i']}b"}], "next_after": [n["i"]]})
    api.routes["/api/v1/structure/units/1/"] = two
    (s,) = run([{"path": "/api/v1/structure/units/1/", "pages": 5, "max_items": 3}])["steps"]
    assert [u["unit_id"] for u in s["items"]] == ["1a", "1b", "2a"] and len(api.seen) == 2
    assert s["items_cut"] == 1 and s["next"] == [2]   # the next_after of 2a's page: it passes over 2b


def test_fields_cut_each_row_and_reach_nested_values(api):
    row = {"patent_id": "1", "title": "A", "locator": {"field": "claims", "start": 3, "end": 9},
           "assignees": [{"name": "X", "city": "Y"}, {"name": "Z", "city": "W"}], "big": "b" * 100}
    api.routes["/api/v1/patent/"] = page([row])
    fields = ["patent_id", "locator.start", "assignees.name", "missing", "title.x"]
    (s,) = run([{"path": "/api/v1/patent/", "fields": fields}])["steps"]
    assert s["items"] == [{"patent_id": "1", "locator": {"start": 3}, "assignees": [{"name": "X"}, {"name": "Z"}]}]


def test_a_single_record_comes_back_whole_and_fields_cut_its_keys(api):
    body = {"patent_id": "10034028", "status": "expired_fee_nonpayment", "as_of": "2026-11-17", "data_version": "1",
            "next_steps": [{"step": "a", "url": "u1"}, {"step": "b", "url": "u2"}]}   # a record's own list stays in the record
    api.routes["/api/v1/lapse/status/10034028/"] = httpx.Response(200, json=body)
    out = run([{"path": "/api/v1/lapse/status/10034028/", "pages": 3, "max_items": 1},
               {"path": "/api/v1/lapse/status/10034028/", "fields": ["status", "next_steps.step"]}])
    s1, s2 = out["steps"]
    assert s1["answer"] == body and "items" not in s1 and "next" not in s1 and s1["requests"] == 1
    assert s2["answer"] == {"status": "expired_fee_nonpayment", "next_steps": [{"step": "a"}, {"step": "b"}]}


@pytest.mark.parametrize("marker", ["count", "total_hits", "next_after"])
def test_count_total_hits_or_next_after_marks_a_list_answer(api, marker):
    api.routes["/api/v1/rules/"] = httpx.Response(200, json={"tool": "rules_index", marker: 2, "rows": [{"a": 1}, {"a": 2}]})
    (s,) = run([{"path": "/api/v1/rules/", "fields": ["a"]}])["steps"]
    assert s["items_key"] == "rows" and s["items"] == [{"a": 1}, {"a": 2}] and s["answer"] == {"tool": "rules_index", marker: 2}


def test_the_size_cap_cuts_rows_and_stops_the_plan(api, monkeypatch):
    monkeypatch.setattr(plan, "MAX_RESULT", 3_000)
    api.routes["/api/v1/patent/"] = page([{"patent_id": str(i), "text": "x" * 200} for i in range(40)], total_hits=40)
    out = run([{"path": "/api/v1/patent/"}, {"path": "/api/v1/patent/"}, {"path": "/api/v1/meta/"}])
    s1, s2, s3 = out["steps"]
    assert out["truncated"] is True and "size cap" in out["stopped"]
    assert s1["truncated"] is True and 0 < len(s1["items"]) < 40 and s1["next"] is None
    assert s1["items_cut"] == 40 - len(s1["items"])
    assert s2 == {"step": 2, "path": "/api/v1/patent/", "skipped": out["stopped"]} and s3["skipped"] == out["stopped"]
    assert len(api.seen) == 1 and len(json.dumps(out, separators=(",", ":"))) <= 3_000


def test_an_answer_over_the_body_cap_is_not_read(api, monkeypatch):
    monkeypatch.setattr(plan, "MAX_BODY", 100)
    api.routes["/api/v1/patent/"] = page([{"patent_id": "1", "text": "y" * 500}])
    (s,) = run([{"path": "/api/v1/patent/"}])["steps"]
    assert s["error"]["detail"] == "the answer is over 100 bytes; not read" and "items" not in s


def test_the_time_limit_stops_the_plan(api, monkeypatch):
    monkeypatch.setattr(plan, "PLAN_SECONDS", 0.0)
    out = run([{"path": "/api/v1/meta/"}, {"path": "/api/v1/meta/"}])
    assert api.seen == [] and out["requests"] == 0 and "time limit" in out["stopped"]
    assert "time limit" in out["steps"][0]["error"]["detail"] and out["steps"][1]["skipped"] == out["stopped"]


# ------------------------------------------------------------------ run_plan: redirects and errors

def test_a_redirect_on_the_api_is_followed_and_counted(api):
    api.routes["/api/v1/meta"] = httpx.Response(301, headers={"Location": "/api/v1/meta/"})
    api.routes["/api/v1/meta/"] = httpx.Response(200, json={"data_version": "1"})
    out = run([{"path": "/api/v1/meta"}])
    (s,) = out["steps"]
    assert s["status"] == 200 and s["answer"] == {"data_version": "1"} and s["requests"] == 2 and out["requests"] == 2
    assert [r.url.path for r in api.seen] == ["/api/v1/meta", "/api/v1/meta/"]
    assert all(r.headers["x-api-key"] == KEY for r in api.seen)


@pytest.mark.parametrize("location", ["https://evil.example/api/v1/meta/", "//evil.example/api/v1/meta/",
                                      "http://patentref.io/api/v1/meta/", "https://patentref.io:8443/api/v1/meta/",
                                      "/p/10034028", "https://patentref.io.evil.example/api/v1/meta/"])
def test_a_redirect_off_the_api_is_refused(api, location):
    api.routes["/api/v1/meta/"] = httpx.Response(302, headers={"Location": location})
    api.routes["/api/v1/rules/"] = httpx.Response(200, json={"rows": []})
    out = run([{"path": "/api/v1/meta/"}, {"path": "/api/v1/rules/"}])
    s1, s2 = out["steps"]
    assert s1["status"] == 302 and "refused: run_plan calls only https://patentref.io/api/v1/" in s1["error"]["detail"]
    assert [str(r.url) for r in api.seen] == ["https://patentref.io/api/v1/meta/", "https://patentref.io/api/v1/rules/"]
    assert s2["status"] == 200 and "stopped" not in out


def test_api_errors_come_back_as_their_problem_details(api):
    problem = {"type": "https://patentref.io/docs/errors/NOT_FOUND", "title": "Not Found", "status": 404,
               "instance": "/api/v1/structure/claims/1/", "code": "NOT_FOUND"}
    api.routes["/api/v1/structure/claims/1/"] = httpx.Response(404, content=json.dumps(problem).encode(),
                                                               headers={"content-type": "application/problem+json"})
    api.routes["/api/v1/rules/fee_schedule/"] = httpx.Response(400, json={"error": True}, headers={
        "X-Status-Reason-Code": "ERR_Q", "X-Status-Reason": "'office' must be one of US, EP"})
    api.routes["/api/v1/meta/"] = httpx.Response(500, text="<html>oops</html>", headers={"content-type": "text/html"})
    api.routes["/api/v1/rules/"] = httpx.Response(200, json={"rows": [{"office": "US"}]})
    out = run([{"path": "/api/v1/structure/claims/1/"}, {"path": "/api/v1/rules/fee_schedule/", "params": {"office": "XX"}},
               {"path": "/api/v1/meta/"}, {"path": "/api/v1/rules/"}])
    s1, s2, s3, s4 = out["steps"]
    assert s1["status"] == 404 and s1["error"] == problem and s1["requests"] == 1
    assert s2["error"] == {"error": True, "status": 400, "code": "ERR_Q", "detail": "'office' must be one of US, EP"}
    assert s3["error"] == {"status": 500, "detail": "<html>oops</html>"}
    assert s4["status"] == 200 and "stopped" not in out and out["requests"] == 4


@pytest.mark.parametrize("status, headers, words", [
    (429, {"Retry-After": "30"}, "429 (over the key's limits); retry after 30 s"),
    (403, {}, "403 (a missing or unknown key)"),
])
def test_a_403_or_429_stops_the_plan(api, status, headers, words):
    api.routes["/api/v1/meta/"] = httpx.Response(status, json={"detail": "no"}, headers=headers)
    out = run([{"path": "/api/v1/meta/"}, {"path": "/api/v1/rules/"}, {"path": "/api/v1/patent/"}])
    s1, s2, s3 = out["steps"]
    assert s1["error"]["status"] == status and s1["error"]["detail"] == "no" and words in out["stopped"]
    if status == 429:
        assert s1["error"]["retry_after"] == "30"
    assert s2["skipped"] == out["stopped"] and s3["skipped"] == out["stopped"] and len(api.seen) == 1


def test_a_network_failure_is_named_and_the_plan_goes_on(api):
    def down(request):
        raise httpx.ConnectError("refused by a host", request=request)
    api.routes["/api/v1/meta/"] = down
    api.routes["/api/v1/rules/"] = httpx.Response(200, json={"rows": []})
    s1, s2 = run([{"path": "/api/v1/meta/"}, {"path": "/api/v1/rules/"}])["steps"]
    assert s1["error"] == {"detail": "request failed: ConnectError"} and s1["status"] is None and s2["status"] == 200


def test_a_non_json_answer_is_reported(api):
    api.routes["/api/v1/meta/status/"] = httpx.Response(200, text="<html></html>", headers={"content-type": "text/html"})
    (s,) = run([{"path": "/api/v1/meta/status/"}])["steps"]
    assert s["status"] == 200 and s["error"]["detail"] == "the answer is not JSON (text/html)"


# ------------------------------------------------------------------ the 0.6.0 audit: errors under the size cap

def test_an_error_body_of_a_megabyte_and_a_long_list_body_are_cut(api):
    problem = {"type": "https://patentref.io/docs/errors/ERR_Q", "title": "Bad Request", "status": 400, "code": "ERR_Q",
               "detail": "d" * 1_000_000, "errors": ["e" * 1000] * 50}
    api.routes["/api/v1/patent/"] = httpx.Response(400, json=problem)
    api.routes["/api/v1/meta/"] = httpx.Response(404, json=[{"row": "r" * 1000}] * 800)   # a JSON list, about 800 KB
    out = run([{"path": "/api/v1/patent/"}, {"path": "/api/v1/meta/"}, {"path": "/api/v1/rules/"}])
    s1, s2, s3 = out["steps"]
    assert len(json.dumps(out, separators=(",", ":"))) < 3_000 and "truncated" not in out and "stopped" not in out
    e1 = s1["error"]
    assert set(e1) == {"type", "title", "status", "code", "detail", "cut"} and e1["status"] == 400 and e1["code"] == "ERR_Q"
    assert e1["detail"] == "d" * 300 + " ..." and "over 2,000 characters" in e1["cut"]
    e2 = s2["error"]
    assert e2["status"] == 404 and e2["detail"].startswith('[{"row": "rrr') and len(e2["detail"]) == 204
    assert s3["status"] == 404


def test_long_headers_of_an_error_are_cut(api):
    api.routes["/api/v1/meta/"] = httpx.Response(429, json={"detail": "slow down"}, headers={
        "Retry-After": "9" * 5000, "X-Status-Reason": "r" * 5000, "X-Status-Reason-Code": "c" * 5000,
        "content-type": "application/problem+json"})
    out = run([{"path": "/api/v1/meta/"}, {"path": "/api/v1/rules/"}])
    e = out["steps"][0]["error"]
    assert e["retry_after"] == "9" * 40 + " ..." and e["code"] == "c" * 100 + " ..." and e["detail"] == "slow down"
    assert out["stopped"] == f"the API answered 429 (over the key's limits); retry after {'9' * 40} ... s"
    assert len(json.dumps(out)) < 1_000


def test_twenty_long_errors_stay_under_the_size_cap(api):
    api.default = httpx.Response(400, json={"title": "Bad Request", "status": 400, "hint": "h" * 1_900})
    out = run([{"path": f"/api/v1/meta/{i}/"} for i in range(20)])
    assert len(json.dumps(out, separators=(",", ":"), ensure_ascii=False)) <= plan.MAX_RESULT
    assert out["truncated"] is True and "size cap" in out["stopped"] and len(api.seen) == 20
    last = out["steps"][-1]
    assert last["error"] == {"status": 400, "title": "Bad Request",
                             "omitted": "the rest of the error: over the size cap of 40,000 characters"}
    assert out["steps"][0]["error"]["hint"] == "h" * 1_900


def test_the_steps_before_the_cap_are_cut_too_when_the_skipped_lines_need_room(api, monkeypatch):
    monkeypatch.setattr(plan, "MAX_RESULT", 3_000)
    api.routes["/api/v1/patent/"] = page([{"patent_id": str(i), "text": "x" * 100} for i in range(20)], total_hits=20)
    api.routes["/api/v1/meta/"] = httpx.Response(200, json={"data_version": "v" * 500})
    out = run([{"path": "/api/v1/patent/"}, {"path": "/api/v1/meta/"}] + [{"path": "/api/v1/rules/" + "r" * 60}] * 10)
    s1, s2 = out["steps"][:2]
    assert len(json.dumps(out, separators=(",", ":"), ensure_ascii=False)) <= 3_000 and len(api.seen) == 2
    assert out["truncated"] is True and s1["truncated"] is True and 0 < s1["items_cut"] < 20
    assert s2["answer"] == {"omitted": "over the size cap of 3,000 characters"}
    assert all(s["skipped"] == out["stopped"] for s in out["steps"][2:])


# ------------------------------------------------------------------ the 0.6.0 audit: the key

@pytest.mark.parametrize("step", [
    {"path": "/api/v1/meta/", "params": {KEY: "1"}},                 # a parameter named with the key
    {"path": f"/api/v1/meta/{KEY}/"},                                 # the key in the path
    {"path": "/api/v1/meta/", "params": {"key": KEY}},
    {"path": "/api/v1/patent/", "params": {"q": {"_and": [{"x": [1, {"y": f"a{KEY}b"}]}]}}},
    {"path": "/api/v1/patent/", "params": {"f": ["patent_id", KEY]}},
    {"path": "/api/v1/patent/", "fields": ["patent_id", KEY]},
    {"path": "/api/v1/meta/", KEY: 1},                               # an unknown step key
    {"path": "/api/v1/meta/", "method": KEY},
    {"path": "/api/v1/meta/", "pages": KEY},
    {"path": "/api/v1/meta/", "max_items": f"x{KEY}x"},
    {KEY: "/api/v1/meta/"},
])
def test_a_step_that_holds_the_key_anywhere_is_refused_without_repeating_it(api, step):
    with pytest.raises(ToolError) as e:
        tool_call("run_plan", {"steps": [{"path": "/api/v1/meta/"}, step]})
    assert "step 2: a step must not carry the API key" in str(e.value) and KEY not in str(e.value)
    assert api.seen == []


@pytest.mark.parametrize("args", [{"steps": KEY}, {"steps": [KEY]}, {"steps": {"path": KEY}}, {"steps": None},
                                  {"steps": [{"path": "/api/v1/meta/"}] * 20 + [{"path": KEY}]}, {"stepz": [KEY]}, {}])
def test_a_plan_of_the_wrong_shape_is_refused_without_repeating_it(api, args):
    with pytest.raises(ToolError) as e:
        tool_call("run_plan", args)
    assert KEY not in str(e.value) and api.seen == []


def test_the_key_is_replaced_in_every_answer_and_error_that_names_it(api):
    api.routes["/api/v1/meta/"] = httpx.Response(200, json={"note": f"key {KEY} seen", KEY: [KEY, {"k": KEY}]})
    api.routes["/api/v1/patent/"] = httpx.Response(400, json={"detail": f"bad key {KEY}"}, headers={"X-Status-Reason-Code": KEY})
    api.routes["/api/v1/rules/"] = httpx.Response(302, headers={"Location": f"https://evil.example/{KEY}"})
    api.routes["/api/v1/lapse/status/1/"] = httpx.Response(403, json={"detail": f"unknown key {KEY}"})
    out = run([{"path": "/api/v1/meta/"}, {"path": "/api/v1/patent/"}, {"path": "/api/v1/rules/"},
               {"path": "/api/v1/lapse/status/1/"}, {"path": "/api/v1/meta/"}])
    assert KEY not in json.dumps(out)
    s1, s2, s3, s4, s5 = out["steps"]
    assert s1["answer"] == {"note": "key [API key] seen", "[API key]": ["[API key]", {"k": "[API key]"}]}
    assert s2["error"]["detail"] == "bad key [API key]" and s2["error"]["code"] == "[API key]"
    assert s3["error"]["detail"].startswith("redirect to https://evil.example/[API key] refused")
    assert s4["error"]["detail"] == "unknown key [API key]" and "403" in out["stopped"] and "skipped" in s5
    assert all(r.headers["x-api-key"] == KEY and KEY not in str(r.url) for r in api.seen) and len(api.seen) == 4


def test_a_retry_time_naming_the_key_is_replaced_in_the_stop_reason(api):
    api.routes["/api/v1/meta/"] = httpx.Response(429, json={}, headers={"Retry-After": KEY})
    out = run([{"path": "/api/v1/meta/"}, {"path": "/api/v1/rules/"}])
    assert KEY not in json.dumps(out) and out["steps"][0]["error"]["retry_after"] == "[API key]"
    assert out["stopped"].endswith("retry after [API key] s") and out["steps"][1]["skipped"] == out["stopped"]


def test_an_unexpected_failure_is_named_by_its_class_alone(api, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError(f"boom {KEY}")
    monkeypatch.setattr(plan, "run", boom)
    with pytest.raises(ToolError) as e:
        tool_call("run_plan", {"steps": [{"path": "/api/v1/meta/"}]})
    assert "run_plan failed: RuntimeError" in str(e.value) and KEY not in str(e.value)


# ------------------------------------------------------------------ the 0.6.0 audit: cursors, odd input, redirects

def test_a_max_items_cut_inside_a_page_gives_a_next_that_goes_on(api):
    api.routes["/api/v1/structure/relations/1/"] = httpx.Response(200, json={
        "total_hits": 50, "links": [{"patent_id": "a"}, {"patent_id": "b"}, {"patent_id": "c"}], "next_after": [3, 1, "c", 3]})
    (s,) = run([{"path": "/api/v1/structure/relations/1/", "max_items": 2}])["steps"]
    assert [r["patent_id"] for r in s["items"]] == ["a", "b"] and s["items_cut"] == 1 and s["next"] == [3, 1, "c", 3]


def test_a_max_items_cut_with_an_s_sort_resumes_right_after_the_last_row(api):
    api.routes["/api/v1/patent/"] = page([{"patent_id": str(i), "patent_date": "2020-01-01"} for i in range(1, 6)],
                                         total_hits=5)
    (s,) = run([{"path": "/api/v1/patent/", "max_items": 2, "fields": ["patent_id"],
                 "params": {"q": {"patent_id": "1"}, "s": [{"patent_date": "asc"}, {"patent_id": "asc"}]}}])["steps"]
    assert s["items"] == [{"patent_id": "1"}, {"patent_id": "2"}] and s["items_cut"] == 3
    assert s["next"] == ["2020-01-01", "2"]   # from the whole row, though fields keep patent_id alone


def test_the_size_cap_keeps_a_next_when_the_s_sort_gives_one(api, monkeypatch):
    monkeypatch.setattr(plan, "MAX_RESULT", 3_000)
    api.routes["/api/v1/patent/"] = page([{"patent_id": str(i), "text": "x" * 200} for i in range(40)], total_hits=40)
    (s,) = run([{"path": "/api/v1/patent/", "params": {"q": {}, "s": [{"patent_id": "asc"}]}}])["steps"]
    k = len(s["items"])
    assert 0 < k < 40 and s["items_cut"] == 40 - k and s["next"] == [str(k - 1)]


@pytest.mark.parametrize("name, value", [("pages", float("inf")), ("pages", float("nan")), ("max_items", float("-inf")),
                                         ("max_items", float("nan"))])
def test_infinity_and_nan_are_refused_as_pages_or_max_items(api, name, value):
    with pytest.raises(server.ApiError, match=f"{name} must be a whole number"):
        run([{"path": "/api/v1/meta/", name: value}])
    assert api.seen == []


def test_null_pages_and_max_items_take_their_defaults(api):
    api.default = httpx.Response(200, json={"data_version": "1"})
    (s,) = run([{"path": "/api/v1/meta/", "pages": None, "max_items": None}])["steps"]
    assert s["status"] == 200 and len(api.seen) == 1


def test_params_nested_thousands_deep_are_refused_and_nothing_breaks(api):
    deep = 1
    for _ in range(3000):
        deep = {"a": deep}
    with pytest.raises(server.ApiError, match="cannot be sent as JSON|over 8,000 characters"):
        run([{"path": "/api/v1/patent/", "params": {"q": deep}}])
    for bad in ({"q": float("nan")}, {"q": [float("inf")]}, {"q": "\ud800"}):
        with pytest.raises(server.ApiError, match="cannot be sent"):
            run([{"path": "/api/v1/patent/", "params": bad}])
    assert api.seen == []


@pytest.mark.parametrize("location", ["/api/v1/%2e%2e/admin", "/api/v1/meta/%2E%2E/%2e%2e/x", "/api/v1/a/../../admin",
                                      "/api/v1//evil.example/x", "/api/v1/x\x01y", "https://[::1/api/v1/x",
                                      "https://patentref.io:abc/api/v1/x", "/api/v1/x?a=\x01", "/api/v1/" + "a" * 9000])
def test_a_redirect_to_a_path_outside_the_api_rules_is_refused_and_the_plan_goes_on(api, location):
    api.routes["/api/v1/meta/"] = httpx.Response(302, headers={"Location": location})
    api.routes["/api/v1/rules/"] = httpx.Response(200, json={"rows": []})
    out = run([{"path": "/api/v1/meta/"}, {"path": "/api/v1/rules/"}])
    s1, s2 = out["steps"]
    assert "redirect to" in s1["error"]["detail"] or s1["error"]["detail"].startswith("the request could not be built")
    assert len(s1["error"]["detail"]) < 400 and s2["status"] == 200 and "stopped" not in out
    assert [r.url.path for r in api.seen] == ["/api/v1/meta/", "/api/v1/rules/"]


def test_a_location_with_a_scheme_and_no_host_is_refused(api):
    api.routes["/api/v1/meta/"] = httpx.Response(302, headers={"Location": "https:evil.example/api/v1/x"})
    out = run([{"path": "/api/v1/meta/"}])
    assert out["steps"][0]["error"]["detail"].startswith("redirect to https:evil.example/api/v1/x refused")
    assert [str(r.url) for r in api.seen] == ["https://patentref.io/api/v1/meta/"] and out["requests"] == 1


def test_run_plan_lists_the_step_format_as_a_schema():
    t = {t.name: t for t in asyncio.run(PLAN.list_tools())}["run_plan"]
    steps = t.inputSchema["properties"]["steps"]
    item = steps["items"]
    assert steps["type"] == "array" and steps["maxItems"] == 20 and item["type"] == "object" and item["required"] == ["path"]
    assert {k: p["type"] for k, p in item["properties"].items()} == {
        "path": "string", "params": "object", "fields": "array", "pages": "integer", "max_items": "integer"}
    props = item["properties"]
    assert props["fields"]["items"] == {"type": "string"}
    assert props["pages"]["maximum"] == plan.MAX_PAGES and props["max_items"]["maximum"] == plan.MAX_ITEMS
    assert "a paged s sort ends with a unique field" in steps["description"]
    for words in ("found with search_api", "a 403 or 429 stops the plan"):
        assert words in t.description, words
    assert "run_plan cuts an answer at 40,000 characters" in server.PLAN_INSTRUCTIONS
    assert plan.check_plan([{k: v for k, v in zip(item["properties"], ("/api/v1/meta/", {}, ["a"], 2, 3), strict=True)}],
                           KEY) == [{"path": "/api/v1/meta/", "params": {}, "fields": ["a"], "pages": 2, "max_items": 3}]


@pytest.mark.parametrize("args", [{"query": ["fee", "schedule"]}, {"query": 5}, {"query": None}, {"limit": KEY},
                                  {"limit": float("nan")}, {"limit": "3"}, {"limit": True}])
def test_search_api_answers_any_argument_without_an_error_that_quotes_it(api, args):
    api.routes["/openapi.json"] = spec_answer()
    result = tool_call("search_api", args)
    assert KEY not in str(result) and len(api.seen) == 1


# ------------------------------------------------------------------ 0.6.1: search_api's size cap and a damaged cache meta file

def client_text(result):
    """The text content of a call_tool result (a list of content blocks, or with a structured part beside it)."""
    blocks = result[0] if isinstance(result, tuple) else result
    return "".join(b.text for b in blocks if getattr(b, "type", "") == "text")


def big_spec(ops=40, params=12, tags=1, name_len=40, version="9.9.9"):
    paths = {}
    for i in range(ops):
        paths[f"/api/v1/thing{i:04d}/" + "x" * name_len + "/"] = {"get": {
            "operationId": f"Thing{i}", "summary": f"List: patents of kind {i} " + "word " * 30,
            "tags": [f"tag{(i % tags):05d}" + "t" * 40 for _ in range(1)],
            "parameters": [{"name": f"param_{j:05d}", "in": "query", "description": "A parameter. " * 20,
                            "schema": {"type": "string"}} for j in range(params)],
            "responses": {"200": {"description": "Rows", "content": {"application/json": {"schema": {
                "type": "object", "properties": {f"field_{k}": {"type": "string"} for k in range(40)}}}}}}}}
    return {"openapi": "3.1.0", "info": {"title": "big", "version": version}, "paths": paths}


def index_of(spec):
    return {"index": plan.build_index(spec), "info": {"version": str(spec["info"]["version"]), "from": "test", "fetched": None}}


def test_an_answer_is_cut_to_the_cap_as_the_client_gets_it():
    idx = index_of(big_spec())
    out = plan.search(idx, text="patents", limit=20)
    assert plan._text_size(out) <= plan.MAX_SEARCH
    assert out["total"] == 40 and 1 <= len(out["matches"]) < 20 and out["cut"] == plan.CUT
    small = plan.search(idx, text="patents", limit=2)
    assert "cut" not in small and len(small["matches"]) == 2        # under the cap: the answer of 0.6.0, as it was


def test_one_operation_with_thousands_of_parameters_is_cut_to_the_cap():
    idx = index_of(big_spec(ops=1, params=2000))
    out = plan.search(idx, text="patents", limit=20)
    (m,) = out["matches"]
    assert plan._text_size(out) <= plan.MAX_SEARCH and 0 < len(m["params"]) < 2000
    assert m["params_cut"] == 2000 - len(m["params"]) and out["cut"] == plan.CUT
    top = plan.build_index(big_spec(ops=1, params=2000))[0]["params"]
    assert m["params"] == top[:len(m["params"])]   # the top ones, in order


def test_a_tag_list_over_the_cap_keeps_the_tags_of_most_operations():
    spec = big_spec(ops=3000, params=0, tags=3000)
    spec["paths"]["/api/v1/thing0000/" + "x" * 40 + "/"]["get"]["tags"] = ["popular"]
    spec["paths"]["/api/v1/thing0001/" + "x" * 40 + "/"]["get"]["tags"] = ["popular"]
    out = plan.search(index_of(spec))
    assert plan._text_size(out) <= plan.MAX_SEARCH and out["operations"] == 3000 and out["cut"] == plan.CUT
    assert next(iter(out["tags"])) == "popular" and out["tags"]["popular"] == 2 and len(out["tags"]) < 2999


def test_an_answer_that_cannot_be_cut_to_the_cap_says_where_the_spec_came_from():
    idx = index_of(big_spec(ops=1, params=1, version="v" * 50_000))
    out = plan.search(idx, text="patents")
    assert plan._text_size(out) <= plan.MAX_SEARCH and out["matches"] == [] and out["total"] == 1 and out["cut"] == plan.CUT
    assert len(out["spec"]["version"]) <= 104
    tags = plan.search(idx)
    assert plan._text_size(tags) <= plan.MAX_SEARCH and tags["tags"] == {} and tags["cut"] == plan.CUT


def test_the_tool_answer_text_stays_under_the_cap(api, monkeypatch):
    big = json.dumps(big_spec()).encode("utf-8")
    api.routes["/openapi.json"] = lambda request: httpx.Response(200, content=big, headers={"content-type": "application/json"})
    text = client_text(asyncio.run(PLAN.call_tool("search_api", {"query": "patents", "limit": 20})))
    assert len(text) <= plan.MAX_SEARCH and '"cut"' in text and len(json.loads(text)["matches"]) >= 1


def test_the_descriptions_and_the_readme_name_the_same_limits():
    listed = {t.name: t for t in asyncio.run(PLAN.list_tools())}
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    search_d, run_d, secs = listed["search_api"].description, listed["run_plan"].description, int(plan.PLAN_SECONDS)
    assert f"{plan.MAX_SEARCH:,} characters" in search_d and f"stops at {plan.MAX_SEARCH:,} characters" in readme
    assert f"{plan.MAX_RESULT:,} characters" in run_d and f"{secs} seconds" in run_d
    assert f"when its answer reaches {plan.MAX_RESULT:,} characters" in readme and f"stops after {secs} seconds" in readme
    assert f"{plan.MAX_RESULT:,} characters" in server.PLAN_INSTRUCTIONS


def cached(api, tmp_path):
    api.routes["/openapi.json"] = spec_answer(etag='"v1"')
    search("x")
    plan._SPEC.update(until=0.0)
    return tmp_path / "cache" / "openapi.meta.json"


@pytest.mark.parametrize("change", [
    {"fetched_at": float("nan")}, {"fetched_at": float("inf")}, {"fetched_at": 1e300}, {"fetched_at": -1e300},
    {"fetched_at": "2026-11-28"}, {"fetched_at": True}, {"fetched_at": [1]}, {"fetched_at": None},
    {"etag": 5}, {"etag": "a\nb"}, {"etag": "été"}, {"last_modified": {"x": 1}}, {"bytes": "many"},
    {"url": 5}, {"sha256": None}, "not an object", [1, 2], "NaN",
    {"fetched_at": 10 ** 400}, {"fetched_at": -(10 ** 400)}, {"bytes": 10 ** 400},   # 400 digits (the 0.6.1 audit's M2)
    "huge",                                                                          # 5,000 digits, written as text
])
@pytest.mark.parametrize("api_answers", [True, False])
def test_a_damaged_cache_meta_file_never_raises(api, tmp_path, change, api_answers):
    meta_path = cached(api, tmp_path)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if isinstance(change, dict):
        meta.update(change)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")   # json writes NaN, Infinity and 1e+300 as Python reads them
    elif change == "huge":
        text = json.dumps(meta)
        meta_path.write_text(re.sub(r'"fetched_at": [^,}]+', '"fetched_at": ' + "9" * 5000, text), encoding="utf-8")
    else:
        meta_path.write_text(change if change == "NaN" else json.dumps(change), encoding="utf-8")
    api.routes["/openapi.json"] = spec_answer(etag='"v2"') if api_answers else httpx.Response(503)
    out = search("fee schedule")
    assert out["matches"][0]["path"] == "/api/v1/rules/fee_schedule/"
    assert out["spec"]["from"] in ("api", "cache", "cache, not renewed", "bundled snapshot")
    assert all(isinstance(v, str) and "\n" not in v for r in api.seen for k, v in r.headers.items())
    if api_answers and out["spec"]["from"] == "api":
        assert json.loads(meta_path.read_text(encoding="utf-8"))["etag"] == '"v2"'   # the cache written again, whole


def test_a_good_cache_meta_file_is_read_as_it_was(api, tmp_path):
    meta_path = cached(api, tmp_path)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert plan._clean_meta(meta, time.time()) == {k: meta[k] for k in ("url", "sha256", "version", "etag", "last_modified",
                                                                         "bytes", "fetched_at")}
    out = search("units")
    assert out["spec"]["from"] == "cache" and out["spec"]["fetched"] == plan._stamp(meta["fetched_at"])
    assert [plan._stamp(t) for t in (float("nan"), 1e300, "x", 0, 10 ** 400)] == [None, None, None, None, None]
    for t in (10 ** 400, -(10 ** 400), 10 ** 20, float("nan"), float("-inf"), True, "1"):
        assert plan._clean_meta({**meta, "fetched_at": t}, time.time())["fetched_at"] is None, t
    assert plan._clean_meta({**meta, "fetched_at": 1_700_000_000}, time.time())["fetched_at"] == 1_700_000_000
