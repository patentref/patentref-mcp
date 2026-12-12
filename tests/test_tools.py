"""The 19 tools of patentref-mcp (the default mode): their names and arguments as in 0.4.0 and the four S1-D tools of
0.5.0, their input schemas as in 0.5.0 apart from text, their descriptions and annotations, the request each one sends
(httpx is replaced by a fake: no network), the errors it passes on, and the files that state the version.

    python -m pytest -q
"""
import ast
import asyncio
import json
import re
import sys
from pathlib import Path

import pytest

ToolError = pytest.importorskip("mcp.server.fastmcp.exceptions").ToolError   # the MCP SDK (a skip where it is not installed)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from patentref_mcp import __version__, server  # noqa: E402

SERVER = server.build_server("tools")   # the default mode, whatever PATENTREF_MCP_MODE says in this environment

# The tools and their arguments as patentref-mcp 0.4.0 listed them (tools/list of the published 0.4.0 wheel):
# name -> (argument names in order, required arguments, defaults). Renaming or dropping any of them breaks users.
INTERFACE_0_4_0 = {
    "check_patent_status": (["patent_id"], ["patent_id"], {}),
    "search_patents": (["q", "f", "s", "size", "after"], ["q"], {"f": None, "s": None, "size": 25, "after": None}),
    "similar_patents": (["text", "n"], ["text"], {"n": 20}),
    "get_claim_tree": (["patent_id"], ["patent_id"], {}),
    "get_patent_brief": (["patent_id", "max_tokens"], ["patent_id"], {"max_tokens": 2000}),
    "rep_required": (["office", "act"], ["office"], {"act": None}),
    "fee_schedule": (["office", "as_of"], ["office"], {"as_of": None}),
    "route_windows": (["office"], ["office"], {}),
    "pph_routes": (["from_office", "to_office"], ["from_office", "to_office"], {}),
    "ai_use_statement_required": (["office"], ["office"], {}),
    "grace_period": (["office"], ["office"], {}),
    "rules_changelog": (["since"], [], {"since": None}),
    "rules_index": ([], [], {}),
    "build_facts": ([], [], {}),
    "search_disclosures": (["q"], ["q"], {}),
}
# The four S1-D tools of 0.5.0 (experimental): name -> (argument names in order, required arguments, defaults).
INTERFACE_0_5_0 = {
    "get_patent_units": (["patent_id", "types"], ["patent_id"], {"types": None}),
    "get_same_part_links": (["patent_id", "size", "after"], ["patent_id"], {"size": 20, "after": None}),
    "locate_text": (["patent_id", "field", "sequence", "start", "end"], ["patent_id", "field", "sequence", "start", "end"], {}),
    "search_units": (["q", "f", "s", "size", "after"], ["q"], {"f": None, "s": None, "size": 25, "after": None}),
}
INTERFACE = {**INTERFACE_0_4_0, **INTERFACE_0_5_0}
KEYLESS_TOOLS = {"build_facts", "search_disclosures"}
OFFICES = ["US", "EP", "CN", "JP", "KR", "AU", "PCT"]

# The input schemas of 0.5.0 (tools/list of the published 0.5.0 wheel) without their title and description texts:
# 0.6.0 changed text only, so every type, enum, default and required list stays as it was.
STR, INT = {"type": "string"}, {"type": "integer"}
OBJ = {"additionalProperties": True, "type": "object"}
OFFICE = {"enum": OFFICES, "type": "string"}
ANY_LIST = {"items": {}, "type": "array"}
STR_LIST = {"items": STR, "type": "array"}
SORT = {"items": {"additionalProperties": STR, "type": "object"}, "type": "array"}


def opt(t):
    return {"anyOf": [t, {"type": "null"}], "default": None}


def obj(props, required=()):
    return {"properties": props, **({"required": list(required)} if required else {}), "type": "object"}


SCHEMAS_0_5_0 = {
    "check_patent_status": obj({"patent_id": STR}, ["patent_id"]),
    "search_patents": obj({"q": OBJ, "f": opt(STR_LIST), "s": opt(SORT), "size": {"default": 25, **INT}, "after": opt(ANY_LIST)},
                          ["q"]),
    "similar_patents": obj({"text": STR, "n": {"default": 20, **INT}}, ["text"]),
    "get_claim_tree": obj({"patent_id": STR}, ["patent_id"]),
    "get_patent_brief": obj({"patent_id": STR, "max_tokens": {"default": 2000, **INT}}, ["patent_id"]),
    "get_patent_units": obj({"patent_id": STR, "types": opt({"items": {"enum": ["Component", "StatedProblem"], **STR},
                                                             "type": "array"})}, ["patent_id"]),
    "get_same_part_links": obj({"patent_id": STR, "size": {"default": 20, **INT}, "after": opt(ANY_LIST)}, ["patent_id"]),
    "locate_text": obj({"patent_id": STR, "field": {"enum": ["claims", "brief_summary", "detail_description"], **STR},
                        "sequence": INT, "start": INT, "end": INT}, ["patent_id", "field", "sequence", "start", "end"]),
    "search_units": obj({"q": OBJ, "f": opt(STR_LIST), "s": opt(SORT), "size": {"default": 25, **INT}, "after": opt(ANY_LIST)},
                        ["q"]),
    "rep_required": obj({"office": OFFICE, "act": opt(STR)}, ["office"]),
    "fee_schedule": obj({"office": OFFICE, "as_of": opt(STR)}, ["office"]),
    "route_windows": obj({"office": OFFICE}, ["office"]),
    "pph_routes": obj({"from_office": OFFICE, "to_office": OFFICE}, ["from_office", "to_office"]),
    "ai_use_statement_required": obj({"office": OFFICE}, ["office"]),
    "grace_period": obj({"office": OFFICE}, ["office"]),
    "rules_changelog": obj({"since": opt(STR)}),
    "rules_index": obj({}),
    "build_facts": obj({}),
    "search_disclosures": obj({"q": STR}, ["q"]),
}
# The project's wording rules for every word an agent or a reader is given: none of these words (whole words, any case,
# with their endings), no dashes of the em or en kind, plain ASCII.
BANNED = re.compile(
    r"\b(risk\w*|clear\w*|safe\w*|free to use|freedom to operate|invalid\w*|valid\w*|scope\w*|breadth\w*|strength\w*|"
    r"broad\w*|narrow\w*|infring\w*|no other|first\w*|cover\w*|reads? on|enforceab\w*|unenforceab\w*|the only|"
    r"we know of)\b", re.I)
VERBS = ("Get", "Search", "Rank", "List", "Describe")


def tools():
    return {t.name: t for t in asyncio.run(SERVER.list_tools())}


def wording_problems(text):
    out = [m.group(0) for m in BANNED.finditer(text)]
    if chr(0x2014) in text or chr(0x2013) in text:
        out.append("an em or en dash")
    if re.search(r"[^\x00-\x7f]", text):
        out.append("a character outside ASCII")
    return out


def text_free(schema):
    """A JSON schema without its title and description texts, and without "additionalProperties": true, the JSON Schema
    default (newer pydantic writes it for dict[str, Any]; pydantic 2.7, the declared floor, leaves it out)."""
    if isinstance(schema, dict):
        return {k: text_free(v) for k, v in schema.items()
                if not (k in ("title", "description") and isinstance(v, str))
                and not (k == "additionalProperties" and v is True)}
    if isinstance(schema, list):
        return [text_free(x) for x in schema]
    return schema


def titles_in(schema):
    if isinstance(schema, dict):
        return (1 if isinstance(schema.get("title"), str) else 0) + sum(titles_in(v) for v in schema.values())
    if isinstance(schema, list):
        return sum(titles_in(v) for v in schema)
    return 0


# ------------------------------------------------------------------ names, arguments, schemas, descriptions, annotations

def test_the_tool_and_argument_names_are_those_of_0_4_0_and_the_s1d_tools():
    listed = tools()
    assert set(listed) == set(INTERFACE)
    for name, (args, required, defaults) in INTERFACE.items():
        schema = listed[name].inputSchema
        props = schema.get("properties", {})
        assert list(props) == args, name
        assert sorted(schema.get("required", [])) == sorted(required), name
        assert {k: v["default"] for k, v in props.items() if "default" in v} == defaults, name


def test_the_input_schemas_are_those_of_0_5_0_apart_from_text():
    listed = tools()
    for name, want in SCHEMAS_0_5_0.items():
        assert text_free(listed[name].inputSchema) == text_free(want), name


def test_the_schemas_carry_no_generated_titles():
    for name, t in tools().items():
        assert titles_in(t.inputSchema) == 0, name
        assert titles_in(t.outputSchema or {}) == 0, name
        if t.outputSchema is not None:   # mcp versions that list an output schema list the 0.5.0 one
            assert text_free(t.outputSchema) == {"type": "object"}, name


def test_every_tool_has_a_description_that_starts_with_a_verb_and_ends_with_its_key_note():
    for name, t in tools().items():
        d = t.description or ""
        assert d.strip() and "\n" not in d, name
        assert d.split()[0] in VERBS, (name, d.split()[0])
        assert d == f"{server.summary(getattr(server, name))} {server.KEYLESS if name in KEYLESS_TOOLS else server.KEYED}", name


def test_the_instructions_say_once_how_the_tools_behave():
    text = server.INSTRUCTIONS
    for words in ("Every tool is read only.", "PATENTREF_API_KEY", "1,000 a month and 45 a minute", "answers 400 and 404 count",
                  "403 and 429 do not", "build_facts and search_disclosures send no key", "429 over the allowance", "no retry",
                  "cite them"):
        assert words in text, words
    for name, t in tools().items():
        assert "1,000 a month" not in t.description and "no retry" not in t.description, name


def test_every_description_names_a_sibling_to_use_instead():
    names = set(INTERFACE)
    for name, t in tools().items():
        others = {n for n in names - {name} if re.search(rf"\b{n}\b", t.description)}
        assert others, name


def test_search_patents_shows_field_names_and_the_part_links_and_similar_patents_name_each_other():
    listed = tools()
    props = listed["search_patents"].inputSchema["properties"]
    assert '{"_text_any": {"patent_title": "laser"}}' in props["q"]["description"]
    assert '["patent_id", "patent_title", "patent_date"]' in props["f"]["description"]
    assert re.search(r"\bsimilar_patents\b", listed["get_same_part_links"].description)
    assert re.search(r"\bget_same_part_links\b", listed["similar_patents"].description)


def test_every_argument_has_a_description_and_the_office_codes_are_listed():
    for name, t in tools().items():
        for arg, prop in t.inputSchema.get("properties", {}).items():
            assert prop.get("description"), (name, arg)
            if arg in ("office", "from_office", "to_office"):
                assert prop.get("enum") == OFFICES, (name, arg)
                assert all(code in prop["description"] for code in OFFICES), (name, arg)


def test_no_description_title_or_argument_text_uses_a_barred_word():
    for name, t in tools().items():
        texts = [t.description, t.title or ""] + [p.get("description", "") for p in t.inputSchema.get("properties", {}).values()]
        for text in texts:
            assert not wording_problems(text), (name, wording_problems(text), text[:80])
    assert not wording_problems(server.INSTRUCTIONS)


def test_every_tool_is_annotated_read_only_idempotent_and_open_world_with_a_title():
    for name, t in tools().items():
        a = t.annotations
        assert a is not None, name
        assert a.readOnlyHint is True and a.idempotentHint is True and a.openWorldHint is True, name
        assert a.destructiveHint is False, name
        assert t.title, name


# ------------------------------------------------------------------ the request each tool sends

class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = {"error": False} if body is None else body
        self.headers = headers or {}

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


@pytest.fixture
def calls(monkeypatch):
    seen = []
    answers = []

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        return answers.pop(0) if answers else FakeResponse()

    monkeypatch.setenv("PATENTREF_API_KEY", "test-key-not-real")
    monkeypatch.setattr(server.httpx, "get", fake_get)
    return seen, answers


@pytest.fixture
def no_key(monkeypatch):
    monkeypatch.delenv("PATENTREF_API_KEY", raising=False)


def call(name, args):
    """A tool call as an MCP host makes it: the arguments go through the input schema before the tool runs."""
    return asyncio.run(SERVER.call_tool(name, args))


REQUESTS = {
    "check_patent_status": ({"patent_id": "us10034028"}, "/api/v1/lapse/status/10034028/", None),
    "get_claim_tree": ({"patent_id": "US10034028"}, "/api/v1/structure/claims/10034028/", None),
    "get_patent_brief": ({"patent_id": "D872010"}, "/api/v1/structure/brief/D872010/", {"max_tokens": 2000}),
    "similar_patents": ({"text": "a laser"}, "/api/v1/lapse/similar", {"text": "a laser", "n": 20}),
    "rep_required": ({"office": "ep", "act": "prosecute"}, "/api/v1/rules/rep_required/", {"office": "EP", "act": "prosecute"}),
    "fee_schedule": ({"office": "JP"}, "/api/v1/rules/fee_schedule/", {"office": "JP"}),
    "route_windows": ({"office": " kr "}, "/api/v1/rules/route_windows/", {"office": "KR"}),
    "pph_routes": ({"from_office": "ep", "to_office": "us"}, "/api/v1/rules/pph_routes/",
                   {"from_office": "EP", "to_office": "US"}),
    "ai_use_statement_required": ({"office": "US"}, "/api/v1/rules/ai_use_statement_required/", {"office": "US"}),
    "grace_period": ({"office": "pct"}, "/api/v1/rules/grace_period/", {"office": "PCT"}),
    "rules_changelog": ({"since": "0.1.0"}, "/api/v1/rules/changelog/", {"since": "0.1.0"}),
    "rules_index": ({}, "/api/v1/rules/", {}),
    "build_facts": ({}, "/api/v1/meta/", None),
    "search_disclosures": ({"q": "  thermal fuse  "}, "/registry/search", {"q": "thermal fuse"}),
    "get_patent_units": ({"patent_id": "us10034028", "types": ["StatedProblem"]}, "/api/v1/structure/units/10034028/",
                         {"types": "StatedProblem"}),
    "get_same_part_links": ({"patent_id": "US7861317"}, "/api/v1/structure/relations/7861317/",
                            {"rel": "names_same_part", "o": '{"size": 20}'}),
    "locate_text": ({"patent_id": "US10034028", "field": "claims", "sequence": 1, "start": 0, "end": 12},
                    "/api/v1/structure/locate/",
                    {"patent_id": "10034028", "field": "claims", "sequence": 1, "start": 0, "end": 12}),
}


def test_every_tool_is_tested_for_its_request():
    assert set(REQUESTS) | {"search_patents", "search_units"} == set(INTERFACE)


@pytest.mark.parametrize("name", sorted(REQUESTS))
def test_each_tool_sends_one_get_to_its_path(calls, name):
    seen, _ = calls
    args, path, params = REQUESTS[name]
    call(name, args)
    assert len(seen) == 1
    assert seen[0]["url"] == server.BASE + path and seen[0]["params"] == params, seen[0]
    assert seen[0]["headers"]["User-Agent"] == f"patentref-mcp/{__version__}"
    assert ("X-Api-Key" in seen[0]["headers"]) == (name not in KEYLESS_TOOLS)
    if name not in KEYLESS_TOOLS:
        assert seen[0]["headers"]["X-Api-Key"] == "test-key-not-real"


def test_search_patents_sends_the_v1_grammar_as_json(calls):
    seen, _ = calls
    q = {"_and": [{"_gte": {"patent_date": "2015-01-01"}}, {"cpc_current.cpc_group_id": "H01S3/00"}]}
    call("search_patents", {"q": q, "f": ["patent_id", "lapse"], "s": [{"patent_date": "desc"}], "size": 5000,
                            "after": ["2020-01-01", "10000000"]})
    p = seen[0]["params"]
    assert seen[0]["url"] == server.BASE + "/api/v1/patent/"
    assert json.loads(p["q"]) == q and json.loads(p["f"]) == ["patent_id", "lapse"]
    assert json.loads(p["s"]) == [{"patent_date": "desc"}]
    assert json.loads(p["o"]) == {"size": 1000, "after": ["2020-01-01", "10000000"]}
    call("search_patents", {"q": {"patent_title": "laser"}})
    assert seen[1]["params"] == {"q": '{"patent_title": "laser"}', "o": '{"size": 25}'}


def test_the_s1d_tools_send_their_queries_and_pages(calls):
    seen, _ = calls
    q = {"_and": [{"type": "StatedProblem"}, {"patent_id": ["10034028", "7861317"]}]}
    call("search_units", {"q": q, "f": ["unit_id", "text"], "s": [{"patent_id": "asc"}], "size": 500,
                          "after": ["10034028", "U1"]})
    p = seen[0]["params"]
    assert seen[0]["url"] == server.BASE + "/api/v1/structure/units/"
    assert json.loads(p["q"]) == q and json.loads(p["f"]) == ["unit_id", "text"] and json.loads(p["s"]) == [{"patent_id": "asc"}]
    assert json.loads(p["o"]) == {"size": 100, "after": ["10034028", "U1"]}
    call("search_units", {"q": {"part": "drive motor"}})
    assert seen[1]["params"] == {"q": '{"part": "drive motor"}', "o": '{"size": 25}'}
    call("get_same_part_links", {"patent_id": "10034028", "size": 0, "after": [3, 41, "7861317", 20]})
    call("get_same_part_links", {"patent_id": "10034028", "size": 1000})
    assert json.loads(seen[2]["params"]["o"]) == {"size": 1, "after": [3, 41, "7861317", 20]}
    assert json.loads(seen[3]["params"]["o"]) == {"size": 100} and seen[3]["params"]["rel"] == "names_same_part"
    call("get_patent_units", {"patent_id": "RE31177"})
    assert seen[4]["url"] == server.BASE + "/api/v1/structure/units/RE31177/" and seen[4]["params"] is None


def test_a_unit_type_or_a_field_outside_the_list_is_refused_before_any_request(calls):
    seen, _ = calls
    for name, args in (("get_patent_units", {"patent_id": "10034028", "types": ["Advantage"]}),
                       ("locate_text", {"patent_id": "10034028", "field": "abstract", "sequence": 1, "start": 0, "end": 5})):
        with pytest.raises(ToolError):
            call(name, args)
    assert seen == []


def test_values_outside_their_range_are_moved_to_the_nearest_limit(calls):
    seen, _ = calls
    call("search_patents", {"q": {"patent_id": "1"}, "size": 0})
    call("similar_patents", {"text": "x" * 5000, "n": 99})
    call("similar_patents", {"text": "x", "n": 0})
    call("get_patent_brief", {"patent_id": "10034028", "max_tokens": 5})
    call("get_patent_brief", {"patent_id": "10034028", "max_tokens": 999999})
    call("search_disclosures", {"q": "y" * 300})
    assert json.loads(seen[0]["params"]["o"]) == {"size": 1}
    assert len(seen[1]["params"]["text"]) == 4000 and seen[1]["params"]["n"] == 20
    assert seen[2]["params"]["n"] == 1
    assert seen[3]["params"] == {"max_tokens": 300} and seen[4]["params"] == {"max_tokens": 32000}
    assert len(seen[5]["params"]["q"]) == 200


def test_unset_optional_arguments_are_not_sent(calls):
    seen, _ = calls
    call("fee_schedule", {"office": "EP"})
    call("rep_required", {"office": "US"})
    call("rules_changelog", {})
    assert [c["params"] for c in seen] == [{"office": "EP"}, {"office": "US"}, {}]


def test_an_office_outside_the_list_is_refused_before_any_request(calls):
    seen, _ = calls
    for name, args in (("route_windows", {"office": "EPO"}), ("pph_routes", {"from_office": "EP", "to_office": "XX"})):
        with pytest.raises(ToolError):
            call(name, args)
    assert seen == []


def test_the_answer_is_the_api_json_unchanged(calls):
    seen, answers = calls
    body = {"error": False, "rows": [{"office": "EP", "citation_url": "https://example.org/x"}], "rules_version": "0.2.0"}
    answers.append(FakeResponse(200, body))
    out = server.route_windows("EP")
    assert out == body   # no patent in it and no X-Data-Version header: nothing added


def test_0_7_0_adds_data_version_and_a_record_url_on_each_patent(calls):
    seen, answers = calls
    body = {"patents": [{"patent_id": "10034028", "patent_title": "x"}, {"patent_id": "D872010"}, {"patent_id": "RE31177"},
                        {"patent_id": "10000000", "record_url": "kept"}, {"patent_id": "not a number"}],
            "units": [{"patent_id": "7861317", "locator": {"patent_id": "7861317", "field": "claims", "start": 0, "end": 5}}]}
    answers.append(FakeResponse(200, body, {"X-Data-Version": "20261208.1"}))
    got = server.search_patents(q={"patent_id": "10034028"}, f=["patent_title"])
    assert json.loads(seen[0]["params"]["f"]) == ["patent_title", "patent_id"]   # each row names its patent
    assert got["data_version"] == "20261208.1"
    urls = [r.get("record_url") for r in got["patents"]]
    assert urls == ["https://patentref.io/p/10034028/", "https://patentref.io/p/D872010/", "https://patentref.io/p/RE31177/",
                    "kept", None]
    assert got["units"][0]["record_url"] == "https://patentref.io/p/7861317/"
    assert "record_url" not in got["units"][0]["locator"]   # a locator names a place in a text, not a patent
    answers.append(FakeResponse(200, {"data_version": "20261124.1", "patent_id": "10034028"}, {"X-Data-Version": "20261208.1"}))
    assert server.check_patent_status("10034028")["data_version"] == "20261124.1"   # the body's own version is kept


# ------------------------------------------------------------------ errors

def test_a_keyed_tool_without_a_key_sends_nothing_and_names_the_variable(monkeypatch, no_key):
    seen = []
    monkeypatch.setattr(server.httpx, "get", lambda *a, **k: seen.append(1))
    with pytest.raises(ToolError, match="PATENTREF_API_KEY is not set"):
        call("get_claim_tree", {"patent_id": "10034028"})
    assert seen == []


def test_the_keyless_tools_work_without_a_key(monkeypatch, no_key):
    seen = []

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.append(headers)
        return FakeResponse(200, {"data_version": "20261027.2"})

    monkeypatch.setattr(server.httpx, "get", fake_get)
    assert server.build_facts()["data_version"] == "20261027.2"
    server.search_disclosures("fuse")
    assert all("X-Api-Key" not in h for h in seen) and len(seen) == 2


@pytest.mark.parametrize("answer, text", [
    (FakeResponse(404, {"error": True}, {"X-Status-Reason-Code": "NOT_FOUND", "X-Status-Reason": "No such patent."}),
     "HTTP 404 NOT_FOUND: No such patent."),
    (FakeResponse(400, {"error": True}, {"X-Status-Reason-Code": "ERR_Q", "X-Status-Reason": "'office' must be one of"}),
     "HTTP 400 ERR_Q: 'office' must be one of"),
    (FakeResponse(429, {"detail": "Request was throttled."}, {"Retry-After": "30"}),
     'HTTP 429 (retry after 30 s): {"detail": "Request was throttled."}'),
    (FakeResponse(403, {"detail": "You do not have permission to perform this action."}),
     'HTTP 403: {"detail": "You do not have permission to perform this action."}'),
    (FakeResponse(200, ValueError("not json")), "the API answered with a non-JSON body"),
])
def test_an_api_error_comes_back_as_the_tool_error(calls, answer, text):
    seen, answers = calls
    answers.append(answer)
    with pytest.raises(ToolError) as e:
        call("get_claim_tree", {"patent_id": "10034028"})
    assert text in str(e.value)
    assert len(seen) == 1   # no retry


def test_a_network_failure_names_the_error_class_only(monkeypatch):
    def down(*a, **k):
        raise server.httpx.ConnectError("connection refused to a host")

    monkeypatch.setenv("PATENTREF_API_KEY", "test-key-not-real")
    monkeypatch.setattr(server.httpx, "get", down)
    with pytest.raises(server.ApiError, match="^request failed: ConnectError$"):
        server.check_patent_status("10034028")


# ------------------------------------------------------------------ versions and the files that state them

def test_the_version_is_the_same_everywhere():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    version = re.search(r'^version = "([^"]+)"$', pyproject, re.M).group(1)
    assert version == __version__ == server.USER_AGENT.split("/", 1)[1]
    sj = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert sj["version"] == version and [p["version"] for p in sj["packages"]] == [version]
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(r"^## ([0-9.]+) \(\d{4}-\d{2}-\d{2}\)$", changelog, re.M).group(1) == version
    for srv in (SERVER, server.build_server("plan")):
        init = srv._mcp_server.create_initialization_options()
        assert init.server_name == "patentref" and init.server_version == version


def test_the_registry_entry_lists_the_package_over_stdio():
    sj = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert sj["name"] == "io.github.patentref/patentref-mcp" and sj["title"] == "PatentRef"
    assert len(sj["description"]) <= 100 and not wording_problems(sj["description"])
    assert sj["repository"] == {"url": "https://github.com/patentref/patentref-mcp", "source": "github"}
    (pkg,) = sj["packages"]
    assert pkg["registryType"] == "pypi" and pkg["identifier"] == "patentref-mcp" and pkg["transport"] == {"type": "stdio"}
    env = {e["name"]: e for e in pkg["environmentVariables"]}
    assert env["PATENTREF_API_KEY"]["isRequired"] is True and env["PATENTREF_API_KEY"]["isSecret"] is True
    assert env["PATENTREF_MCP_MODE"]["isRequired"] is False and "plan" in env["PATENTREF_MCP_MODE"]["description"]
    for e in env.values():
        assert not wording_problems(e["description"]), e["name"]
    (remote,) = sj["remotes"]   # 0.7.0: the hosted endpoint
    assert remote["type"] == "streamable-http" and remote["url"] == "https://patentref.io/mcp"
    (h,) = remote["headers"]
    assert h["name"] == "X-Api-Key" and h["isRequired"] is False and h["isSecret"] is True
    assert not wording_problems(h["description"])


def test_the_readme_lists_every_tool_as_the_server_describes_it():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "<!-- mcp-name: io.github.patentref/patentref-mcp -->" in readme
    assert "https://glama.ai/mcp/servers/patentref/patentref-mcp/badges/score.svg" in readme
    lines = [ln for ln in readme.splitlines() if ln.startswith("- **")]
    listed = {re.match(r"- \*\*(\w+)\*\*: ", ln).group(1): ln for ln in lines}
    assert set(listed) == set(INTERFACE) | {"search_api", "run_plan"} and len(lines) == 21
    for name, ln in listed.items():
        assert ln == f"- **{name}**: {server.summary(getattr(server, name))}", name


def test_the_readme_says_where_the_server_runs():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "The server runs on your own machine." in readme
    assert "over stdio, the default" in readme and "patentref-mcp --http" in readme
    assert "There is no hosted MCP endpoint" not in readme   # 0.7.0: there is one
    assert "## Hosted endpoint" in readme and "https://patentref.io/mcp" in readme and "X-Api-Key" in readme
    for cmd in ("pip install patentref-mcp", "patentref-mcp                       # stdio",
                "patentref-mcp --http --port 8787    # streamable HTTP at http://127.0.0.1:8787/mcp",
                "PATENTREF_MCP_MODE=plan"):
        assert cmd in readme


@pytest.mark.parametrize("name", ["README.md", "CHANGELOG.md"])
def test_the_readme_and_the_changelog_use_no_barred_word(name):
    for n, ln in enumerate((ROOT / name).read_text(encoding="utf-8").splitlines(), 1):
        assert not wording_problems(ln), (name, n, wording_problems(ln))


def test_the_package_imports_only_the_standard_library_the_mcp_sdk_httpx_and_pydantic():
    allowed = {"argparse", "asyncio", "json", "logging", "os", "sys", "typing", "httpx", "mcp", "pydantic", "__future__",
               "pydantic_core",   # 0.6.1: pydantic's own core, to measure search_api's answer as the MCP SDK writes it
               "fnmatch", "gzip", "hashlib", "importlib", "math", "pathlib", "re", "tempfile", "time", "urllib",
               # 0.7.0, hosted mode: the standard library's, and the MCP SDK's own dependencies (its server runs on them)
               "collections", "contextvars", "dataclasses", "datetime", "functools", "inspect", "ipaddress", "sqlite3",
               "threading",
               "anyio", "starlette", "uvicorn"}
    for p in sorted((ROOT / "patentref_mcp").glob("*.py")):
        names = set()
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names.add(node.module.split(".")[0])
        assert names <= allowed, (p.name, sorted(names - allowed))


# ------------------------------------------------------------------ 0.6.1: the key never in a URL or an error

KEY = "test-key-not-real"


@pytest.mark.parametrize("name, args", [
    ("get_claim_tree", {"patent_id": KEY}),                                          # the key as the patent number
    ("check_patent_status", {"patent_id": "US" + KEY.upper()}),                      # upper case, as _pid sends it
    ("get_patent_brief", {"patent_id": f"10034028/{KEY}"}),
    ("search_patents", {"q": {"_text_any": {"patent_title": KEY}}}),                 # in a query value
    ("search_patents", {"q": {"_eq": {"patent_id": "10034028"}}, "f": [KEY.title()]}),
    ("search_units", {"q": {KEY: "x"}}),                                             # as a name
    ("similar_patents", {"text": f"a belt and {KEY} and a buckle"}),
    ("search_disclosures", {"q": KEY}),                                              # a keyless tool too
    ("locate_text", {"patent_id": KEY, "field": "claims", "sequence": 1, "start": 0, "end": 10}),
])
def test_a_tool_argument_that_holds_the_key_sends_nothing(calls, name, args):
    seen, _ = calls
    with pytest.raises(ToolError) as e:
        call(name, args)
    text = str(e.value)
    assert "holds the API key" in text and "X-Api-Key header" in text and KEY.lower() not in text.lower()
    assert seen == []


def test_an_error_or_answer_that_names_the_key_has_it_replaced(calls):
    seen, answers = calls
    answers.append(FakeResponse(404, {"error": True}, {"X-Status-Reason-Code": "NOT_FOUND",
                                                        "X-Status-Reason": f"no key {KEY.upper()} here"}))
    with pytest.raises(ToolError) as e:
        call("get_claim_tree", {"patent_id": "10034028"})
    assert "no key [API key] here" in str(e.value) and KEY.lower() not in str(e.value).lower()
    answers.append(FakeResponse(400, {"detail": f"bad {KEY}", KEY: 1}))
    with pytest.raises(ToolError) as e:
        call("get_claim_tree", {"patent_id": "10034028"})
    assert KEY not in str(e.value) and "[API key]" in str(e.value)
    answers.append(FakeResponse(200, {"patent_id": "10034028", "note": f"echo {KEY}", "rows": [{KEY: KEY}]}))
    out = server.get_claim_tree("10034028")
    assert out == {"patent_id": "10034028", "note": "echo [API key]", "rows": [{"[API key]": "[API key]"}],
                   "record_url": "https://patentref.io/p/10034028/"}
    assert seen[-1]["headers"]["X-Api-Key"] == KEY and len(seen) == 3


def test_a_key_that_is_not_set_guards_nothing_and_keyless_tools_still_run(monkeypatch, no_key):
    seen = []

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.append(url)
        return FakeResponse(200, {"rows": []})

    monkeypatch.setattr(server.httpx, "get", fake_get)
    server.search_disclosures("test-key-not-real")
    assert len(seen) == 1
