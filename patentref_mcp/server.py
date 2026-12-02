"""PatentRef MCP server: the public API as tools. It runs on the user's own machine, over stdio (default) or
streamable HTTP served from that machine.

  patentref-mcp                       stdio
  patentref-mcp --http --port 8787    streamable HTTP at http://127.0.0.1:8787/mcp, on this machine

Env: PATENTREF_API_KEY (the X-Api-Key value; never logged), PATENTREF_BASE (default https://patentref.io),
PATENTREF_TIMEOUT (seconds, default 30), PATENTREF_MCP_MODE (plan: the two tools search_api and run_plan in place of
the 19 tools; see plan.py), PATENTREF_MCP_CACHE (the folder of plan mode's cached API spec). The server is a thin
client: every tool returns the API's own JSON (run_plan cuts it to the rows and fields a step asks for) and states
nothing of its own (PatentRef never-regress item 8).
"""
import argparse
import json
import logging
import os
import re
import sys
from typing import Annotated, Any, Literal, get_args

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BeforeValidator, Field

from . import __version__, plan

BASE = os.environ.get("PATENTREF_BASE", "https://patentref.io").rstrip("/")
TIMEOUT = float(os.environ.get("PATENTREF_TIMEOUT", "30"))
USER_AGENT = "patentref-mcp/0.6.1"
MODES = ("tools", "plan")

# What every tool shares, said once; what one tool does is in its own description.
INSTRUCTIONS = (
    "PatentRef serves the USPTO PatentsView granted-patent corpus with the PatentSearch v1 grammar, plus expiry records, "
    "claim structure, S1-D (experimental) and patent office rules. Every answer carries data_version and as_of: cite "
    "them. Quote text, offsets and locators as given rather than paraphrasing; the answers are record facts, never legal "
    "conclusions. Every tool is read only. A tool that needs PATENTREF_API_KEY sends it as X-Api-Key, and each call is one "
    "request of the key's allowance: 1,000 a month and 45 a minute on a free key; answers 400 and 404 count, 403 and 429 "
    "do not. build_facts and search_disclosures send no key. An API error (400 bad argument, 403 missing or unknown key, "
    "404 not found, 429 over the allowance) comes back as the tool error with the HTTP status and reason, with no retry."
)
PLAN_INSTRUCTIONS = (
    "PatentRef serves US patent data at https://patentref.io/api/v1/: the PatentsView grammar, claim trees, expiry "
    "records, S1-D (experimental) and patent office rules. Find operations with search_api, then send the GET requests "
    "you need with run_plan, several steps in one plan. Every answer carries data_version and as_of: cite them. Quote "
    "text as given; the answers are record facts, never legal conclusions. run_plan sends PATENTREF_API_KEY as X-Api-Key; "
    "each HTTP request it sends is one request of the key's allowance: 1,000 a month and 45 a minute on a free key; "
    "answers 400 and 404 count, 403 and 429 do not. An API error comes back in its step as the API's problem details, "
    "with no retry. run_plan cuts an answer at 40,000 characters and stops the plan there."
)

# Each tool's description is its docstring as one paragraph and one of these notes; the instructions say the rest once
# (the allowance of a key, what counts, the errors passed on). Key and allowance: https://patentref.io/llms.txt
KEYED = "Needs PATENTREF_API_KEY; one request per call."
KEYLESS = "Needs no API key."
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
logging.getLogger("httpx").setLevel(logging.WARNING)
_TOOLS: list[tuple[Any, str, bool]] = []   # (function, title, needs the key), in the order tools/list gives them


def summary(fn) -> str:
    """A tool's docstring as one paragraph: the part of its description that says what it does and when to use it."""
    return " ".join((fn.__doc__ or "").split())


def _tool(title: str, keyed: bool = True):
    """Record a read-only tool of the default mode, with its title and whether it needs the key."""
    def record(fn):
        _TOOLS.append((fn, title, keyed))
        return fn
    return record


OfficeCode = Literal["US", "EP", "CN", "JP", "KR", "AU", "PCT"]
OFFICES = get_args(OfficeCode)


def _upper(v: Any) -> Any:
    return v.strip().upper() if isinstance(v, str) else v


PatentId = Annotated[str, Field(description=(
    "A granted US patent number such as 10000000, D872010 or RE31177; a US prefix is accepted, commas are not."))]
Office = Annotated[OfficeCode, BeforeValidator(_upper), Field(description=(
    "The office: US, EP, CN, JP, KR, AU or PCT; lower case is accepted."))]
CURSOR = "The paging cursor: next_after of the previous page. Omitted: the top of the list."


class ApiError(Exception):
    pass


def _key():
    return os.environ.get("PATENTREF_API_KEY", "").strip()


def _carries(obj: Any, key: str) -> bool:
    """Whether the key, in any letter case, stands in a text, a name or a number anywhere in obj. A loop, not recursion."""
    k, stack = key.lower(), [obj]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if k in node.lower():
                return True
        elif isinstance(node, dict):
            stack.extend(node.keys())
            stack.extend(node.values())
        elif isinstance(node, (list, tuple, set, frozenset)):
            stack.extend(node)
        elif isinstance(node, (int, float)) and k in str(node).lower():
            return True
    return False


def _no_key(text: str, key: str) -> str:
    """text with the key, in any letter case, replaced by [API key]."""
    return re.sub(re.escape(key), "[API key]", text, flags=re.I) if key else text


def _call(path: str, params: dict[str, Any] | None = None, keyed: bool = True) -> dict[str, Any]:
    """GET one API path. The key goes only in the X-Api-Key header: a request whose path or query holds it (in any letter
    case, as when a tool argument is the key) is not sent, and an error or answer that names it has it replaced by
    [API key], as run_plan does."""
    key = _key()
    if key and (_carries(path, key) or _carries(params, key)):
        raise ApiError("a tool argument holds the API key; the key goes only in the X-Api-Key header, never in a URL, "
                       "so the request was not sent")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if keyed:
        if not key:
            raise ApiError("PATENTREF_API_KEY is not set; get a Free key at https://patentref.io/api/v1/meta/signup/")
        headers["X-Api-Key"] = key
    try:
        r = httpx.get(BASE + path, params=params, headers=headers, timeout=TIMEOUT)
    except httpx.HTTPError as e:
        raise ApiError(f"request failed: {e.__class__.__name__}") from None
    if r.status_code >= 400:
        reason = r.headers.get("X-Status-Reason") or ""
        code = r.headers.get("X-Status-Reason-Code") or ""
        retry = r.headers.get("Retry-After")
        text = f"HTTP {r.status_code}"
        if code:
            text += f" {code}"
        if reason:
            text += f": {reason}"
        if retry:
            text += f" (retry after {retry} s)"
        if not code and not reason:
            try:
                text += ": " + json.dumps(r.json())[:300]
            except ValueError:
                pass
        raise ApiError(_no_key(text, key))
    try:
        body = r.json()
    except ValueError:
        raise ApiError("the API answered with a non-JSON body") from None
    return plan._scrub(body, key)


def _pid(patent_id: str) -> str:
    pid = patent_id.strip().upper()
    return pid[2:] if pid.startswith("US") else pid


@_tool("Patent status record")
def check_patent_status(patent_id: PatentId) -> dict[str, Any]:
    """Get the expiry and maintenance-fee status record of one granted US patent: status (active, expired_term,
    expired_fee_nonpayment, withdrawn or unknown), basis, reinstatement_possible, as_of, data_version, permalink, a
    one-sentence `plain` statement to quote, and next_steps; record facts, not a legal opinion. For many patents use
    search_patents with the "lapse" fields; with the claims, get_patent_brief."""
    return _call(f"/api/v1/lapse/status/{_pid(patent_id)}/")


@_tool("Search US patents")
def search_patents(
    q: Annotated[dict[str, Any], Field(description=(
        'The query: one JSON object with one key, for example {"_text_any": {"patent_title": "laser"}} or '
        '{"_gte": {"patent_date": "2015-01-01"}}.'))],
    f: Annotated[list[str] | None, Field(description=(
        'Fields to return, for example ["patent_id", "patent_title", "patent_date"]; "lapse" adds the expiry fields. '
        "Omitted: the default fields."))] = None,
    s: Annotated[list[dict[str, str]] | None, Field(description=(
        'The sort, for example [{"patent_date": "desc"}]. Omitted: the default order.'))] = None,
    size: Annotated[int, Field(description="Rows per page, 1 to 1000 (moved into range).")] = 25,
    after: Annotated[list[Any] | None, Field(description=(
        "The paging cursor: the last row's sort values. Omitted: the top of the list."))] = None,
) -> dict[str, Any]:
    """Search granted US patents by field values with the PatentSearch v1 grammar and return matching rows a page at a
    time: by title words, dates, CPC class, assignee, inventor or other fields. Operators: _eq, _neq, _gt, _gte, _lt, _lte,
    _begins, _contains, _text_all, _text_any, _text_phrase, _and, _or, _not; dotted names reach nested fields; the "lapse"
    field group adds expiry_status, expiry_date_estimated, expiry_basis, reinstatement_possible, fee_status and
    lapse_date. Fields and grammar: https://patentref.io/llms-full.txt. To rank by a passage of text use similar_patents;
    for one number, check_patent_status."""
    params = {"q": json.dumps(q), "o": json.dumps({"size": max(1, min(int(size), 1000)), **({"after": after} if after else {})})}
    if f:
        params["f"] = json.dumps(f)
    if s:
        params["s"] = json.dumps(s)
    return _call("/api/v1/patent/", params)


@_tool("Patents similar to a text")
def similar_patents(
    text: Annotated[str, Field(description=(
        "The passage to match, such as a title and abstract or a claim; up to 4,000 characters, the rest is cut."))],
    n: Annotated[int, Field(description="How many patents to return, 1 to 20 (moved into range).")] = 20,
) -> dict[str, Any]:
    """Rank granted US patents by how close their title and abstract are to a passage of text (full-text bm25, searched
    with the text's rarest words) and return the n nearest with data_version and as_of: a record of what the data holds,
    not a search opinion. For exact filters such as dates, classes or names use search_patents; for patents whose claims
    name the same parts, get_same_part_links."""
    return _call("/api/v1/lapse/similar", {"text": text[:4000], "n": max(1, min(int(n), 20))})


@_tool("Claim tree of a patent")
def get_claim_tree(patent_id: PatentId) -> dict[str, Any]:
    """Get every claim of one granted US patent as a tree parsed from the published claim text: per claim its number,
    category, dependency, preamble, transition, elements, term mentions (each "the" or "said" phrase linked to its earlier
    mention), claim references and flags, with structure_version, data_version, text_data_version and as_of; every part
    has start and end offsets into its claim's text. Flags are notes on the text, not conclusions about the claims; no
    claim text answers 404. For a shorter answer within a token budget use get_patent_brief."""
    return _call(f"/api/v1/structure/claims/{_pid(patent_id)}/")


@_tool("Patent brief within a token budget")
def get_patent_brief(
    patent_id: PatentId,
    max_tokens: Annotated[int, Field(description=(
        "The token budget, 300 to 32000 (moved into range), counted as the answer's UTF-8 bytes / 3."))] = 2000,
) -> dict[str, Any]:
    """Get a brief of one granted US patent cut to fit a token budget, in a fixed order: identity and dates, the status
    record, each independent claim as its elements with offsets, one line per dependent claim, and the claim term keys.
    truncated and omitted say what was left out; tokens gives its size, never over max_tokens. Every claim and element has
    an anchor: page + "#" + anchor opens it on the record page. For all claims in full use get_claim_tree."""
    return _call(f"/api/v1/structure/brief/{_pid(patent_id)}/", {"max_tokens": max(300, min(int(max_tokens), 32000))})


UnitType = Literal["Component", "StatedProblem"]
TextField = Literal["claims", "brief_summary", "detail_description"]


@_tool("Problems and parts of a patent (S1-D, experimental)")
def get_patent_units(
    patent_id: PatentId,
    types: Annotated[list[UnitType] | None, Field(description="The unit types to return. Omitted: both.")] = None,
) -> dict[str, Any]:
    """Get the S1-D units of one granted US patent (experimental): the parts its claims name (Component, the part in
    normal form) and the problem it states (StatedProblem, its own sentence or clause found by a named cue rule), each with
    a locator {patent_id, field, sequence, start, end}. none_found means the rules found no such sentence, not that the
    patent has none; answers say experimental true and name s1d_version. For patents naming the same parts use
    get_same_part_links; to read a locator, locate_text."""
    return _call(f"/api/v1/structure/units/{_pid(patent_id)}/", {"types": ",".join(types)} if types else None)


@_tool("Patents naming the same parts (S1-D, experimental)")
def get_same_part_links(
    patent_id: PatentId,
    size: Annotated[int, Field(description="Links per page, 1 to 100 (moved into range).")] = 20,
    after: Annotated[list[Any] | None, Field(description=CURSOR)] = None,
) -> dict[str, Any]:
    """Get the granted US patents whose claims name the same parts as one patent (S1-D names_same_part, experimental),
    ranked by shared parts, then by fewer patents naming those parts, then by patent number, a page at a time; each link
    lists up to 10 shared parts with their quotes and locators in both patents. A link says only that both patents' claims
    name these part words. For one patent's own parts use get_patent_units; to rank patents by a passage of text,
    similar_patents."""
    o: dict[str, Any] = {"size": max(1, min(int(size), 100))}
    if after:
        o["after"] = after
    return _call(f"/api/v1/structure/relations/{_pid(patent_id)}/", {"rel": "names_same_part", "o": json.dumps(o)})


@_tool("Text at a locator (S1-D, experimental)")
def locate_text(
    patent_id: PatentId,
    field: Annotated[TextField, Field(description="The text the locator points into.")],
    sequence: Annotated[int, Field(description="The locator's sequence: the claim_sequence, or the row of the text.")],
    start: Annotated[int, Field(description="The locator's start offset.")],
    end: Annotated[int, Field(description="The locator's end offset, at most 2,000 characters after start.")],
) -> dict[str, Any]:
    """Get the text at one S1-D locator (experimental): the field of one granted US patent at sequence, from start to end,
    up to 2,000 characters. Use it to quote or check a unit or shared part from get_patent_units, get_same_part_links or
    search_units; for whole claims use get_claim_tree."""
    return _call("/api/v1/structure/locate/", {"patent_id": _pid(patent_id), "field": field, "sequence": int(sequence),
                                               "start": int(start), "end": int(end)})


@_tool("Search problems and parts (S1-D, experimental)")
def search_units(
    q: Annotated[dict[str, Any], Field(description=(
        'The query, for example {"part": "drive motor"} or {"_and": [{"type": "StatedProblem"}, {"patent_id": "1"}]}.'))],
    f: Annotated[list[str] | None, Field(description="The unit fields to return. Omitted: the default fields.")] = None,
    s: Annotated[list[dict[str, str]] | None, Field(description=(
        'The sort, [{field: "asc" or "desc"}], patent_id before the others. Omitted: the default order.'))] = None,
    size: Annotated[int, Field(description="Rows per page, 1 to 100 (moved into range).")] = 25,
    after: Annotated[list[Any] | None, Field(description=CURSOR)] = None,
) -> dict[str, Any]:
    """Search S1-D units across granted US patents (experimental) in the PatentsView grammar: q names patent_id (a value or
    a list of up to 100) or part (in normal form), and type, cue and section filter it; plain values, _eq, and _and or _or
    on one field. Each row is a unit with its text and locator; total_hits_exact and budget_reached say how far the count
    goes. For one patent use get_patent_units; for ranked links between patents, get_same_part_links."""
    params = {"q": json.dumps(q), "o": json.dumps({"size": max(1, min(int(size), 100)), **({"after": after} if after else {})})}
    if f:
        params["f"] = json.dumps(f)
    if s:
        params["s"] = json.dumps(s)
    return _call("/api/v1/structure/units/", params)


def _rules(tool_path: str, **params: str | None) -> dict[str, Any]:
    return _call("/api/v1/rules/" + tool_path, {k: v for k, v in params.items() if v})


@_tool("Office representation rules")
def rep_required(
    office: Office,
    act: Annotated[str | None, Field(description="One act of the vocabulary rules_index lists. Omitted: every act.")] = None,
) -> dict[str, Any]:
    """List the representation rules of a patent office: whether and when an applicant must act through a registered
    agent, each row with its official source URL and a verbatim quote. For fees use fee_schedule; for time limits,
    route_windows; for the offices and acts, rules_index."""
    return _rules("rep_required/", office=office, act=act)


@_tool("Office fee schedule")
def fee_schedule(
    office: Office,
    as_of: Annotated[str | None, Field(description="The date the fees apply on, YYYY-MM-DD. Omitted: today (UTC).")] = None,
) -> dict[str, Any]:
    """List the official fees of a patent office in force on a date: filing, search, examination, grant, renewal and other
    fees with amounts, currency and entity tiers as the cited schedule prints them, each row with its official source URL
    and a verbatim quote; a row is in force when effective_from <= as_of < effective_to. For agent rules use rep_required;
    for time limits, route_windows."""
    return _rules("fee_schedule/", office=office, as_of=as_of)


@_tool("Office time windows")
def route_windows(office: Office) -> dict[str, Any]:
    """List the generic time windows of a patent office, such as the PCT national phase time limit in months from the
    priority date, each row with its official source URL and a verbatim quote. It never computes a last day for an
    application and takes no application number or date. For fees use fee_schedule; for PPH routes, pph_routes."""
    return _rules("route_windows/", office=office)


@_tool("Patent Prosecution Highway routes")
def pph_routes(
    from_office: Annotated[OfficeCode, BeforeValidator(_upper), Field(description=(
        "The office whose work the request relies on: US, EP, CN, JP, KR, AU or PCT; lower case is accepted."))],
    to_office: Annotated[OfficeCode, BeforeValidator(_upper), Field(description=(
        "The office the request is filed with: US, EP, CN, JP, KR, AU or PCT; lower case is accepted."))],
) -> dict[str, Any]:
    """List the Patent Prosecution Highway (PPH) rows of to_office whose cited source names from_office as a partner
    office, each with its official source URL and a verbatim quote, and to_office_pph_rows, the number of PPH rows held for
    to_office; an empty list means no PPH row of to_office names from_office. For time limits use route_windows."""
    return _rules("pph_routes/", from_office=from_office, to_office=to_office)


@_tool("Office AI-use statement rules")
def ai_use_statement_required(office: Office) -> dict[str, Any]:
    """List the rows on whether a patent office requires a statement on the use of AI, each with its official source URL
    and a verbatim quote; an empty answer means the data holds no cited rule for that office, and nothing follows from its
    absence. For the other rules of an office use rep_required, fee_schedule or grace_period."""
    return _rules("ai_use_statement_required/", office=office)


@_tool("Office grace period law")
def grace_period(office: Office) -> dict[str, Any]:
    """List what the cited law of a patent office says about disclosures made before filing (the grace period), each row
    with its official source URL and a verbatim quote; citations only, it does not say whether a disclosure falls inside
    the period. For dated public disclosures in the PatentRef registry use search_disclosures; for other time limits,
    route_windows."""
    return _rules("grace_period/", office=office)


@_tool("Rules data changelog")
def rules_changelog(
    since: Annotated[str | None, Field(description=(
        "A version x.y.z or a date YYYY-MM-DD; only later releases are listed. Omitted: every release."))] = None,
) -> dict[str, Any]:
    """List the releases of the patent office rules data from newest to oldest, each with its version, date and the rows
    it added, closed, changed or removed. For the current version, the offices and the vocabulary use rules_index."""
    return _rules("changelog/", since=since)


@_tool("Rules data index")
def rules_index() -> dict[str, Any]:
    """Describe the patent office rules data: its version and as_of date, the offices it holds with their row counts by
    rule kind, each rules tool with its parameters, and the act vocabulary. Call it before the other rules tools to learn
    the offices and acts; for the history of changes use rules_changelog. Takes no arguments."""
    return _rules("")


@_tool("Data build facts", keyed=False)
def build_facts() -> dict[str, Any]:
    """Get the facts of the patent data build the API serves now: data_version, as_of, refreshed_at, the snapshot hash,
    superseded versions and the table delta. Use it to cite or check which data an answer came from; for patents use
    search_patents, for rules rules_index. Takes no arguments."""
    return _call("/api/v1/meta/", keyed=False)


@_tool("Search registry disclosures", keyed=False)
def search_disclosures(
    q: Annotated[str, Field(description=(
        'Web search syntax: words, "a phrase", -word to leave a word out, or between alternatives; up to 200 characters.'))],
) -> dict[str, Any]:
    """Search the public records of the PatentRef registry (dated technical disclosures) whose title or abstract match q,
    newest to oldest, up to 20; each carries its permalink (https://patentref.io/r/ and the record's id), server_time,
    bundle_hash and proof_status, with the submitter's text inside user_content as entered. A record shows what was
    published and when, not a patent or an opinion. To find patents use search_patents or similar_patents."""
    return _call("/registry/search", {"q": q.strip()[:200]}, keyed=False)


# ------------------------------------------------------------------ plan mode (PATENTREF_MCP_MODE=plan)

def _as_text(v: Any) -> Any:
    """search_api's query as text, whatever was sent, so that no refusal of the call quotes it back."""
    if v is None or isinstance(v, str):
        return v or ""
    try:
        return str(v)[:1000]
    except RecursionError:
        return ""


def _as_limit(v: Any) -> int:
    """search_api's limit as a whole number; one that is not a whole number counts as the default, 5."""
    if isinstance(v, str) and v.strip().lstrip("+-").isdigit() and len(v.strip()) < 10:
        v = int(v.strip())
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        return 5
    return max(1, min(int(v), 20))


async def search_api(
    query: Annotated[str, BeforeValidator(_as_text), Field(description="Words and filters.")] = "",
    limit: Annotated[int, BeforeValidator(_as_limit), Field(description="1 to 20.")] = 5,
) -> dict[str, Any]:
    """Search the PatentRef OpenAPI spec and get compact matches (method, path, summary, typed parameters, response shape)
    to use with run_plan. query: words plus path:<part or glob>, tag:<name>, method:<GET|POST|any> (default GET); an empty
    query lists the tags. An answer stops at 30,000 characters. Reads a cached copy, renewed daily; needs no API key."""
    try:
        spec = await plan.load(BASE, TIMEOUT, USER_AGENT)
    except plan.PlanError as e:
        raise ApiError(str(e)) from None
    return plan.search_query(spec, query, limit)


# run_plan's input schema, written out: run_plan takes steps as sent and plan.check_plan checks them, so that no refusal
# quotes the call back (pydantic's own errors repeat the input, which could hold the key).
RUN_PLAN_INPUT = {
    "properties": {"steps": {
        "description": "In order; a paged s sort ends with a unique field.",
        "items": {
            "properties": {"path": {"type": "string"}, "params": {"type": "object"},
                           "fields": {"items": {"type": "string"}, "type": "array"},
                           "pages": {"maximum": plan.MAX_PAGES, "type": "integer"},
                           "max_items": {"maximum": plan.MAX_ITEMS, "type": "integer"}},
            "required": ["path"], "type": "object"},
        "maxItems": plan.MAX_STEPS, "type": "array"}},
    "required": ["steps"], "type": "object"}


async def run_plan(steps: object = None) -> dict[str, Any]:   # object, not Any: MCP SDK 1.10 runs issubclass on it
    """Run up to 20 GET requests to PatentRef paths under /api/v1/ found with search_api, in order; each step returns its
    status, items cut to fields, the next cursor or the API's error. Needs PATENTREF_API_KEY; each HTTP request, pages
    included, counts against the key's limits; a 403 or 429 stops the plan, as do 40,000 characters of answer and 120
    seconds. Calls only the API's host; runs no code."""
    try:
        return await plan.run(steps, BASE, _key(), TIMEOUT, USER_AGENT)
    except plan.PlanError as e:
        raise ApiError(str(e)) from None
    except Exception as e:   # named by its class alone, so that no text of the call or the key comes back
        raise ApiError(f"run_plan failed: {e.__class__.__name__}") from None


def _plain(schema: Any) -> None:
    """Drops, in place, the "title" keys pydantic writes into a JSON schema (Patent Id, search_patentsArguments)."""
    if isinstance(schema, dict):
        if isinstance(schema.get("title"), str):
            del schema["title"]
        for v in schema.values():
            _plain(v)
    elif isinstance(schema, list):
        for v in schema:
            _plain(v)


def build_server(mode: str = "tools") -> FastMCP:
    """The server of one mode: tools, the 19 tools; plan, search_api and run_plan."""
    server = FastMCP("patentref", instructions=PLAN_INSTRUCTIONS if mode == "plan" else INSTRUCTIONS, log_level="WARNING")
    if hasattr(getattr(server, "_mcp_server", None), "version"):
        server._mcp_server.version = __version__   # serverInfo.version: this package's version, not the MCP SDK's
    if mode == "plan":
        for fn, title in ((search_api, "Search the API spec"), (run_plan, "Run GET requests")):
            server.tool(title=title, description=summary(fn), annotations=READ_ONLY)(fn)
    else:
        for fn, title, keyed in _TOOLS:
            server.tool(title=title, description=f"{summary(fn)} {KEYED if keyed else KEYLESS}", annotations=READ_ONLY)(fn)
    manager = getattr(server, "_tool_manager", None)
    for t in (manager.list_tools() if manager is not None else []):
        if t.name == "run_plan":
            t.parameters = json.loads(json.dumps(RUN_PLAN_INPUT))
        _plain(t.parameters)
        _plain(getattr(t, "output_schema", None))
    return server


def _mode() -> str:
    m = os.environ.get("PATENTREF_MCP_MODE", "").strip().lower() or "tools"
    if m not in MODES:
        print(f"patentref-mcp: PATENTREF_MCP_MODE={m!r} is neither tools nor plan; serving the 19 tools", file=sys.stderr)
        return "tools"
    return m


MODE = _mode()
mcp = build_server(MODE)


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="patentref-mcp",
        description="PatentRef MCP server. It runs on this machine and sends each tool call to the PatentRef API over "
                    "HTTPS. stdio by default; --http serves streamable HTTP from this machine instead. "
                    "PATENTREF_MCP_MODE=plan serves two tools, search_api and run_plan, in place of the 19.")
    ap.add_argument("--http", action="store_true",
                    help="serve streamable HTTP at http://HOST:PORT/mcp from this machine instead of stdio")
    ap.add_argument("--host", default="127.0.0.1", help="the address to listen on with --http (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8787, help="the port to listen on with --http (default 8787)")
    ap.add_argument("--version", action="version", version=f"patentref-mcp {__version__}")
    a = ap.parse_args(argv)
    if not _key():
        print("patentref-mcp: PATENTREF_API_KEY is not set; keyed tools will answer an error", file=sys.stderr)
    if a.http:
        mcp.settings.host, mcp.settings.port = a.host, a.port
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
