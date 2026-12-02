"""Plan mode (PATENTREF_MCP_MODE=plan): two tools in place of the 19.

search_api finds operations in the PatentRef OpenAPI spec and returns them compact (method, path, summary, parameters
with their types and a short response shape), never the whole spec. run_plan sends up to 20 GET requests to /api/v1/
paths of the API, in order, with the key in the X-Api-Key header, and returns one compact result per step. Neither tool
runs code, calls another host or sends a method other than GET.

The spec is read from a cache file, which is used for a day and then checked again (with its ETag when the server sent
one); from the API when the cache is missing or old; or from the copy bundled in this package (openapi_snapshot.json.gz,
the API's openapi.json of version 1.26.0, byte for byte) when neither can be read.
"""
import gzip
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from fnmatch import fnmatchcase
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
import pydantic_core

MAX_STEPS = 20            # steps in one plan
MAX_PAGES = 5             # pages one step follows at most
MAX_ITEMS = 1000          # the largest max_items
MAX_FIELDS = 50           # names in one step's fields
PLAN_SECONDS = 120.0      # the time limit of one plan
MAX_BODY = 5_000_000      # bytes read from one API answer
MAX_RESULT = 40_000       # characters of one run_plan answer, as compact JSON
MAX_URL = 8_000           # characters of one request's path and query
MAX_REDIRECTS = 3         # redirects followed per request, on the API's host and to /api/v1/ paths only
MAX_ERROR = 2_000         # characters of one step's error, as compact JSON; a longer one keeps its main fields
MAX_SEARCH = 30_000       # characters of one search_api answer, as the indented JSON text an MCP client gets
SPEC_TTL = 86_400         # seconds a fetched spec is used before it is checked again
SPEC_RETRY = 600          # seconds before a fetch that did not work is tried again
SPEC_MAX = 8_000_000      # bytes: a larger spec is not read
SNAPSHOT = "openapi_snapshot.json.gz"
SNAPSHOT_SHA256 = "6bb8a179c3345712679f2a87e200ead77e650d788e2150d2ac7a3b1f12ec3ae7"   # of the uncompressed bytes
ACCEPT = "application/json, application/problem+json"
STEP_KEYS = ("path", "params", "fields", "pages", "max_items", "method")
PAGE_KEYS = ("count", "total_hits", "next_after")   # what marks a list answer, a page of rows
ERROR_KEYS = ("status", "code", "title", "detail", "type", "instance", "retry_after")   # the main fields
REDIRECTS = (301, 302, 303, 307, 308)
PATH_RE = re.compile(r"/api/v1/[A-Za-z0-9._~/-]*")
PARAM_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
TRANSPORT: Any = None     # an httpx transport for both clients; tests set an httpx.MockTransport here
_SPEC: dict[str, Any] = {}


class PlanError(Exception):
    """A plan refused before any request is sent, or a spec that could not be read from any source."""


# ------------------------------------------------------------------ the spec: cache, API, bundled snapshot

def cache_dir() -> Path:
    """The folder of the cached spec: PATENTREF_MCP_CACHE, else this user's cache folder."""
    env = os.environ.get("PATENTREF_MCP_CACHE", "").strip()
    if env:
        return Path(env)
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "patentref-mcp" / "cache"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "patentref-mcp"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "patentref-mcp"


def _parse(raw: bytes) -> dict[str, Any]:
    spec = json.loads(raw)
    if not (isinstance(spec, dict) and str(spec.get("openapi", "")).startswith("3.") and isinstance(spec.get("paths"), dict)
            and spec["paths"]):
        raise ValueError("not an OpenAPI 3 document with paths")
    return spec


HEADER_VALUE = re.compile(r"[\x20-\x7e]{1,1024}")   # an ETag or Last-Modified sent back as it came: printable ASCII, one line


def _clean_meta(meta: Any, now: float) -> dict[str, Any] | None:
    """The cache's meta file as load uses it, or None when it is not an object. A damaged value never raises: a fetch
    time that is not a finite number of seconds from 1970 up to a day ahead (NaN, 1e300, a whole number of hundreds of
    digits, a text) counts as none (the spec is fetched again), and an ETag or Last-Modified that is not one line of
    printable ASCII is not sent back."""
    if not isinstance(meta, dict):
        return None
    out: dict[str, Any] = {k: meta.get(k) if isinstance(meta.get(k), str) else None for k in ("url", "sha256", "version")}
    for k in ("etag", "last_modified"):
        v = meta.get(k)
        out[k] = v if isinstance(v, str) and HEADER_VALUE.fullmatch(v) else None
    b, t = meta.get("bytes"), meta.get("fetched_at")
    out["bytes"] = b if isinstance(b, int) and not isinstance(b, bool) and b >= 0 else None
    try:   # a whole number is compared as it is: math.isfinite would turn one of 310 digits or more into a float and raise
        ok = (isinstance(t, (int, float)) and not isinstance(t, bool) and (isinstance(t, int) or math.isfinite(t))
              and 0 <= t <= now + 86_400)
    except (ArithmeticError, ValueError, TypeError):
        ok = False
    out["fetched_at"] = t if ok else None
    return out


def _stamp(t: Any) -> str | None:
    """A fetch time as UTC text, or None for none (or a time no clock can show)."""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else None
    except (OverflowError, OSError, ValueError, TypeError):
        return None


def _read_cache(d: Path, url: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        meta = _clean_meta(json.loads((d / "openapi.meta.json").read_text(encoding="utf-8")), time.time())
        raw = (d / "openapi.json").read_bytes()
        if meta is None or meta.get("url") != url or hashlib.sha256(raw).hexdigest() != meta.get("sha256"):
            return None, None
        return meta, _parse(raw)
    except (OSError, ValueError, RecursionError, ArithmeticError, TypeError):   # a damaged file counts as no cache
        return None, None


def _write(d: Path, name: str, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, d / name)
    except OSError:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _write_cache(d: Path, raw: bytes | None, meta: dict[str, Any]) -> None:
    """Writes the spec (when given) and its meta file; a folder that cannot be written only means a fetch next time."""
    try:
        d.mkdir(parents=True, exist_ok=True)
        if raw is not None:
            _write(d, "openapi.json", raw)
        _write(d, "openapi.meta.json", json.dumps(meta).encode("utf-8"))
    except OSError:
        pass


async def _fetch(url: str, meta: dict[str, Any] | None, timeout: float, user_agent: str):
    """GET the spec without a key and without following redirects: (status, bytes or None, headers). Status 0: no answer,
    or an answer over SPEC_MAX bytes."""
    headers = {"User-Agent": user_agent, "Accept": "application/json"}
    if meta and meta.get("etag"):
        headers["If-None-Match"] = meta["etag"]
    if meta and meta.get("last_modified"):
        headers["If-Modified-Since"] = meta["last_modified"]
    try:
        async with httpx.AsyncClient(transport=TRANSPORT, follow_redirects=False, timeout=timeout) as client:
            async with client.stream("GET", url, headers=headers) as r:
                if r.status_code != 200:
                    return r.status_code, None, r.headers
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    if len(buf) > SPEC_MAX:
                        return 0, None, r.headers
                return 200, bytes(buf), r.headers
    except httpx.HTTPError:
        return 0, None, {}


def _snapshot() -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        raw = gzip.decompress(resources.files("patentref_mcp").joinpath(SNAPSHOT).read_bytes())
        spec = _parse(raw)
    except (OSError, ValueError, EOFError) as e:
        raise PlanError(f"the bundled spec could not be read ({e.__class__.__name__})") from None
    return spec, {"sha256": hashlib.sha256(raw).hexdigest(), "fetched_at": None}


async def load(base: str, timeout: float, user_agent: str) -> dict[str, Any]:
    """The index of the spec and where it came from. The copy in memory is used until it is a day old (ten minutes when
    the last fetch did not work); then the cache file, the API and the bundled snapshot are tried in that order."""
    if _SPEC and time.monotonic() < _SPEC["until"]:
        return _SPEC
    url = base + "/openapi.json"
    d = cache_dir()
    now = time.time()
    meta, spec = _read_cache(d, url)
    age = now - meta["fetched_at"] if spec is not None and isinstance(meta.get("fetched_at"), (int, float)) else SPEC_TTL
    source, ttl = "cache", SPEC_TTL - age
    if age >= SPEC_TTL or age < 0:
        ttl = SPEC_TTL
        status, raw, hdrs = await _fetch(url, meta if spec is not None else None, timeout, user_agent)
        fresh = None
        if status == 200:
            try:
                fresh = _parse(raw)
            except ValueError:
                fresh = None
        if fresh is not None:
            spec, source = fresh, "api"
            meta = {"url": url, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw), "fetched_at": now,
                    "version": str((spec.get("info") or {}).get("version", "")), "etag": hdrs.get("etag"),
                    "last_modified": hdrs.get("last-modified")}
            _write_cache(d, raw, meta)
        elif status == 304 and spec is not None:
            meta["fetched_at"] = now
            _write_cache(d, None, meta)
        elif spec is not None:
            source, ttl = "cache, not renewed", SPEC_RETRY
        else:
            (spec, meta), source, ttl = _snapshot(), "bundled snapshot", SPEC_RETRY
    _SPEC.update(
        index=build_index(spec), until=time.monotonic() + ttl,
        info={"version": str((spec.get("info") or {}).get("version", "")), "from": source,
              "fetched": _stamp(meta.get("fetched_at"))})
    return _SPEC


# ------------------------------------------------------------------ the index and search_api

def _short(text: Any, n: int) -> str:
    t = " ".join(str(text or "").split())
    if len(t) <= n:
        return t
    cut = t[:n].rsplit(" ", 1)[0]
    return cut + " ..."


def _deref(obj: Any, spec: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """obj with its local $ref followed (up to 10 times), and the name of the last schema it named."""
    name = None
    for _ in range(10):
        ref = obj.get("$ref") if isinstance(obj, dict) else None
        if not (isinstance(ref, str) and ref.startswith("#/")):
            break
        name = ref.rsplit("/", 1)[-1]
        node: Any = spec
        for part in ref[2:].split("/"):
            node = node.get(part.replace("~1", "/").replace("~0", "~")) if isinstance(node, dict) else None
        obj = node
    return (obj if isinstance(obj, dict) else {}), name


def _type(schema: Any, spec: dict[str, Any]) -> str:
    s, name = _deref(schema, spec)
    if name and "enum" not in s:
        return name
    if isinstance(s.get("enum"), list):
        vals = [str(v) for v in s["enum"]]
        return "|".join(vals[:10]) + ("|..." if len(vals) > 10 else "")
    for k in ("anyOf", "oneOf"):
        if isinstance(s.get(k), list) and s[k]:
            return "|".join(dict.fromkeys(_type(x, spec) for x in s[k][:4]))
    t = s.get("type")
    t = "|".join(map(str, t)) if isinstance(t, list) else str(t or "any")
    if t == "array":
        return "array of " + _type(s.get("items") or {}, spec)
    if s.get("format"):
        t += " " + str(s["format"])
    lo, hi = s.get("minimum"), s.get("maximum")
    if lo is not None or hi is not None:
        t += f" {'' if lo is None else lo}..{'' if hi is None else hi}"
    if "default" in s:
        t += f", default {json.dumps(s['default'])}"
    return t


def _shape(schema: Any, spec: dict[str, Any], depth: int = 0, seen: frozenset = frozenset()) -> str:
    """A short response shape: the top-level fields with their types, nested objects by their field names."""
    s, name = _deref(schema, spec)
    if name and name in seen:
        return name
    if name:
        seen = seen | {name}
    for k in ("oneOf", "anyOf"):
        alts = s.get(k)
        if isinstance(alts, list) and alts:
            return " | ".join(_shape(x, spec, depth, seen) for x in alts[:2]) + (" | ..." if len(alts) > 2 else "")
    if s.get("type") == "array" or "items" in s:
        return "[" + _shape(s.get("items") or {}, spec, depth, seen) + "]"
    props = s.get("properties")
    if isinstance(props, dict) and props:
        keys = list(props)
        if depth == 0:
            body, more = ", ".join(f"{k}: {_shape(props[k], spec, 1, seen)}" for k in keys[:14]), len(keys) - 14
        elif depth == 1:
            body, more = ", ".join(keys[:10]), len(keys) - 10
        else:
            return name or "object"
        return (name or "") + "{" + body + (f", +{more} more" if more > 0 else "") + "}"
    if "const" in s:
        return json.dumps(s["const"])
    if isinstance(s.get("enum"), list) and s["enum"]:
        return "|".join(map(str, s["enum"][:5])) + ("|..." if len(s["enum"]) > 5 else "")
    t = s.get("type")
    return "|".join(map(str, t)) if isinstance(t, list) else str(t or name or "any")


def build_index(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """One compact entry per operation, with the lower-case text search_api matches words against."""
    ops = []
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method in ("get", "post", "put", "patch", "delete"):
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            plist: dict[tuple[str, str], dict[str, Any]] = {}
            for p in list(item.get("parameters") or []) + list(op.get("parameters") or []):
                p, _ = _deref(p, spec)
                if not p.get("name"):
                    continue
                if p.get("schema") is None and isinstance(p.get("content"), dict) and p["content"]:
                    kind = "json " + _type(next(iter(p["content"].values())).get("schema") or {}, spec)
                else:
                    kind = _type(p.get("schema") or {}, spec)
                e = {"name": p["name"], "in": p.get("in", "query"), "type": kind}
                if p.get("required"):
                    e["required"] = True
                if p.get("description"):
                    e["about"] = _short(p["description"], 160)
                plist[(e["name"], e["in"])] = e
            ok = next((c for c in (op.get("responses") or {}) if str(c).startswith("2")), None)
            returns = ""
            if ok is not None:
                resp, _ = _deref(op["responses"][ok], spec)
                content = resp.get("content") or {}
                js = content.get("application/json")
                if isinstance(js, dict):
                    returns = _short(_shape(js.get("schema") or {}, spec), 600)
                elif content:
                    returns = "not JSON: " + ", ".join(content)
            params = list(plist.values())
            tags = [str(t) for t in op.get("tags") or []]
            ops.append({
                "method": method.upper(), "path": path, "summary": _short(op.get("summary"), 200), "tags": tags,
                "params": params, "returns": returns,
                "_text": (f"{path} {op.get('operationId', '')} {op.get('summary', '')}".lower(),
                          " ".join(tags + [p["name"] for p in params]).lower(),
                          " ".join([str(op.get("description", ""))] + [p.get("about", "") for p in params]).lower())})
    return ops


def search(spec_info: dict[str, Any], text: str = "", path: str = "", tag: str = "", method: str = "GET",
           limit: int = 5) -> dict[str, Any]:
    """The operations that match, best match at the top; with no text, path or tag, the tags and their counts."""
    index, info = spec_info["index"], spec_info["info"]
    m = (method or "GET").strip().upper()
    ops = [op for op in index if m in ("ANY", "*") or op["method"] == m]
    text, path, tag = (text or "").strip(), (path or "").strip().lower(), (tag or "").strip().lower()
    if not (text or path or tag):
        tags: dict[str, int] = {}
        for op in ops:
            for t in op["tags"] or ["(none)"]:
                tags[t] = tags.get(t, 0) + 1
        return _fit_tags({"spec": info, "operations": len(ops), "tags": tags})
    words = re.findall(r"[a-z0-9_]{2,}", text.lower())
    hits = []
    for op in ops:
        if tag and tag not in (t.lower() for t in op["tags"]):
            continue
        p = op["path"].lower()
        if path and not (fnmatchcase(p, path) if any(c in path for c in "*?[") else path in p):
            continue
        score = 0
        if words:
            a, b, c = op["_text"]
            got = [3 if w in a else 2 if w in b else 1 if w in c else 0 for w in words]
            if not any(got):
                continue
            score = sum(got) + (2 if all(got) else 0)
        hits.append((-score, op["path"], op["method"], op))
    hits.sort(key=lambda h: h[:3])
    try:
        n = max(1, min(int(limit), 20))
    except (TypeError, ValueError, OverflowError):
        n = 5
    shown = [{k: v for k, v in h[3].items() if k != "_text"} for h in hits[:n]]
    return _fit_matches({"spec": info, "total": len(hits), "matches": shown})


CUT = f"cut to {MAX_SEARCH:,} characters: add words, path: or tag: to the query"


def _text_size(obj: Any) -> int:
    """The characters of obj as the text an MCP client gets for a tool's answer (the MCP SDK's indented JSON)."""
    return len(pydantic_core.to_json(obj, fallback=str, indent=2).decode())


def _most(n: int, fits) -> int:
    """The largest k in 0 to n for which fits(k) holds (fits(0) is taken to hold), in about log2(n) tries."""
    lo, hi = 0, n
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(mid):
            lo = mid
        else:
            hi = mid - 1
    return lo


def _bare(out: dict[str, Any]) -> dict[str, Any]:
    """The last resort of an answer over the cap: where the spec came from (each text cut to 100 characters) and the cut."""
    spec = {k: (_short(v, 100) if isinstance(v, str) else v) for k, v in (out.get("spec") or {}).items()}
    keep = {k: out[k] for k in ("total", "operations") if k in out}
    rest: dict[str, Any] = {"matches": []} if "matches" in out else {"tags": {}}
    return {"spec": spec, **keep, **rest, "cut": CUT}


def _fit_matches(out: dict[str, Any]) -> dict[str, Any]:
    """At most MAX_SEARCH characters: the matches at the bottom are dropped before the others, then the parameters of
    the one left, then all of them."""
    if _text_size(out) <= MAX_SEARCH:
        return out
    shown = out["matches"]
    if not shown:
        return _bare(out)
    k = max(1, _most(len(shown), lambda k: _text_size({**out, "matches": shown[:k], "cut": CUT}) <= MAX_SEARCH))
    out = {**out, "matches": shown[:k], "cut": CUT}
    if _text_size(out) <= MAX_SEARCH:
        return out
    m = dict(out["matches"][0])
    params = list(m.get("params") or [])

    def one(k):
        return {**out, "matches": [{**m, "params": params[:k], "params_cut": len(params) - k}]}
    out = one(_most(len(params), lambda k: _text_size(one(k)) <= MAX_SEARCH))
    return out if _text_size(out) <= MAX_SEARCH else _bare(out)


def _fit_tags(out: dict[str, Any]) -> dict[str, Any]:
    """At most MAX_SEARCH characters: the tags with the fewest operations are dropped before the others."""
    if _text_size(out) <= MAX_SEARCH:
        return out
    tags = sorted(out["tags"].items(), key=lambda kv: (-kv[1], kv[0]))
    k = _most(len(tags), lambda k: _text_size({**out, "tags": dict(tags[:k]), "cut": CUT}) <= MAX_SEARCH)
    out = {**out, "tags": dict(tags[:k]), "cut": CUT}
    return out if _text_size(out) <= MAX_SEARCH else _bare(out)


def search_query(spec_info: dict[str, Any], query: str = "", limit: int = 5) -> dict[str, Any]:
    """search with one query string: words, and path:<part or glob>, tag:<name>, method:<GET, POST or any> as needed."""
    words, filters = [], {"path": "", "tag": "", "method": "GET"}
    for tok in (query or "").split():
        name, colon, value = tok.partition(":")
        if colon and value and name.lower() in filters:
            filters[name.lower()] = value
        else:
            words.append(tok)
    return search(spec_info, " ".join(words), filters["path"], filters["tag"], filters["method"], limit)


# ------------------------------------------------------------------ run_plan

def _int(v: Any, where: str, name: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not math.isfinite(v)) \
            or v != int(v):
        raise PlanError(f"{where}: {name} must be a whole number")
    return max(lo, min(int(v), hi))


def _shown(v: Any, n: int) -> str:
    """v as a short quoted text for a refusal."""
    try:
        return repr(str(v)[:n])
    except RecursionError:
        return repr(type(v).__name__)


def _holds(obj: Any, key: str) -> bool:
    """Whether key is in a text, a name or a number anywhere in obj. A loop, not recursion: depth is no error here."""
    stack, seen = [obj], set()
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if key in node:
                return True
        elif isinstance(node, (dict, list, tuple)):
            if id(node) not in seen:
                seen.add(id(node))
                stack.extend([x for kv in node.items() for x in kv] if isinstance(node, dict) else node)
        elif isinstance(node, (int, float)) and key in str(node):
            return True
    return False


def _path_ok(path: Any) -> bool:
    """A path of the API: /api/v1/ and then letters, digits and . _ ~ - /, with no empty, . or .. segment."""
    return isinstance(path, str) and PATH_RE.fullmatch(path) is not None and "//" not in path \
        and not any(seg in (".", "..") for seg in path.split("/"))


def check_plan(steps: Any, key: str) -> list[dict[str, Any]]:
    """The plan as run_plan sends it, or PlanError before any request. A step that holds the key anywhere (its path,
    a parameter name or value, fields, any other part) is refused before the rest of it is read, so that no refusal
    repeats the key."""
    if not isinstance(steps, list) or not steps:
        raise PlanError(f"steps must be a list of 1 to {MAX_STEPS} steps")
    if len(steps) > MAX_STEPS:
        raise PlanError(f"a plan has at most {MAX_STEPS} steps; this one has {len(steps)}")
    plan = []
    for n, st in enumerate(steps, 1):
        where = f"step {n}"
        if key and _holds(st, key):
            raise PlanError(f"{where}: a step must not carry the API key; run_plan sends it in the X-Api-Key header")
        if not isinstance(st, dict):
            raise PlanError(f"{where}: a step is an object with path and, as needed, params, fields, pages and max_items")
        extra = sorted(str(k)[:40] for k in st if k not in STEP_KEYS)
        if extra:
            raise PlanError(f"{where}: unknown keys {extra[:5]}; a step takes path, params, fields, pages and max_items")
        method = st.get("method", "GET")
        if not isinstance(method, str) or method.strip().upper() != "GET":
            raise PlanError(f"{where}: run_plan sends GET only, not {_shown(method, 20)}")
        path = st.get("path")
        if not _path_ok(path) or len(path) > 300:
            raise PlanError(f"{where}: path must be a path of the API under /api/v1/ (letters, digits and . _ ~ - /, no "
                            f"URL, host, query or dot segment), not {_shown(path, 80)}")
        params = st.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise PlanError(f"{where}: params must be an object of query values")
        q: dict[str, str] = {}
        for k, v in params.items():
            if not isinstance(k, str) or not PARAM_RE.fullmatch(k):
                raise PlanError(f"{where}: {_shown(k, 40)} is not a query parameter name")
            if v is None:
                continue
            if isinstance(v, bool):
                q[k] = "true" if v else "false"
            elif isinstance(v, (int, float, dict, list)):
                try:
                    q[k] = json.dumps(v, allow_nan=False)
                except (TypeError, ValueError, RecursionError):
                    raise PlanError(f"{where}: the value of {k} cannot be sent as JSON (no NaN or Infinity, no nesting "
                                    "hundreds of levels deep)") from None
            elif isinstance(v, str):
                try:
                    v.encode("utf-8")
                except UnicodeEncodeError:
                    raise PlanError(f"{where}: the value of {k} holds characters that cannot be sent") from None
                q[k] = v
            else:
                raise PlanError(f"{where}: the value of {k} must be text, a number, true or false, an object or a list")
        if "o" in q:
            try:
                o_ok = isinstance(json.loads(q["o"]), dict)
            except (ValueError, RecursionError):
                o_ok = False
            if not o_ok:
                raise PlanError(f"{where}: o must be a JSON object, for example {{\"size\": 50}}")
        if len(path) + sum(len(k) + len(v) + 2 for k, v in q.items()) > MAX_URL:
            raise PlanError(f"{where}: the request would be over {MAX_URL:,} characters")
        fields = st.get("fields")
        if fields is not None and not (isinstance(fields, list) and len(fields) <= MAX_FIELDS
                                       and all(isinstance(f, str) and 0 < len(f) <= 100 for f in fields)):
            raise PlanError(f"{where}: fields must be a list of up to {MAX_FIELDS} field names")
        pages, mx = st.get("pages"), st.get("max_items")
        plan.append({"path": path, "params": q, "fields": fields or None,
                     "pages": 1 if pages is None else _int(pages, where, "pages", 1, MAX_PAGES),
                     "max_items": None if mx is None else _int(mx, where, "max_items", 1, MAX_ITEMS)})
    return plan


def _pick(obj: Any, fields: list[str]) -> Any:
    """obj cut to fields; a dotted name reaches into a nested object, or into each object of a nested list."""
    if not isinstance(obj, dict):
        return obj
    out: dict[str, Any] = {}
    for f in fields:
        head, _, rest = f.partition(".")
        if head not in obj:
            continue
        v = obj[head]
        if not rest:
            out[head] = v
            continue
        if isinstance(v, dict):
            sub: Any = _pick(v, [rest])
        elif isinstance(v, list):
            sub = [_pick(x, [rest]) for x in v]
        else:
            continue
        out[head] = _merge(out[head], sub) if head in out else sub
    return out


def _merge(a: Any, b: Any) -> Any:
    if isinstance(a, dict) and isinstance(b, dict):
        m = dict(a)
        for k, v in b.items():
            m[k] = _merge(m[k], v) if k in m else v
        return m
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [_merge(x, y) for x, y in zip(a, b, strict=True)]
    return a


def _split(body: Any) -> tuple[str | None, list | None, Any]:
    """(the key of the rows, the rows, the rest of the answer). A list answer, one that says count, total_hits or
    next_after, has rows: its earliest top-level list of objects (else its earliest empty list, an empty page). Any other
    answer is a single record, all of it the rest, even when it holds lists of its own (a status record's next_steps)."""
    if isinstance(body, list) and all(isinstance(x, dict) for x in body):
        return "", body, None
    if not isinstance(body, dict) or not any(k in body for k in PAGE_KEYS):
        return None, None, body
    key = next((k for k, v in body.items() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)), None)
    if key is None:
        key = next((k for k, v in body.items() if isinstance(v, list) and not v), None)
    if key is None:
        return None, None, body
    return key, body[key], {k: v for k, v in body.items() if k != key}


def _sort_cursor(row: Any, q: dict[str, str]) -> list | None:
    """The values of the s sort fields in row, the cursor PatentsView-style lists take in o.after."""
    if "s" not in q or not isinstance(row, dict):
        return None
    try:
        sort = json.loads(q["s"])
    except (ValueError, RecursionError):
        return None
    sort = [sort] if isinstance(sort, dict) else sort
    if not isinstance(sort, list) or not sort:
        return None
    vals = []
    for entry in sort:
        if not (isinstance(entry, dict) and len(entry) == 1) or next(iter(entry)) not in row:
            return None
        vals.append(row[next(iter(entry))])
    return vals


def _with_after(q: dict[str, str], cursor: Any) -> dict[str, str]:
    o = json.loads(q["o"]) if "o" in q else {}
    o["after"] = cursor
    return {**q, "o": json.dumps(o)}


def _text(v: Any, n: int) -> Any:
    """A number, true, false or null as it is; anything else as text of at most n characters."""
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if not isinstance(v, str):
        try:
            v = json.dumps(v, ensure_ascii=False)
        except (TypeError, ValueError, RecursionError):
            v = type(v).__name__
    return v if len(v) <= n else v[:n] + " ..."


def _problem(r: httpx.Response, data: bytes) -> dict[str, Any]:
    """The API's error: its problem details (or error body) as sent, with the status, code and retry time it named. An
    error over MAX_ERROR characters keeps only its main fields, each cut, so that no error fills the answer."""
    try:
        body = json.loads(data) if data else None
    except (ValueError, RecursionError):
        body = None
    err = dict(body) if isinstance(body, dict) else {}
    err.setdefault("status", r.status_code)
    if r.headers.get("X-Status-Reason-Code"):
        err.setdefault("code", _text(r.headers["X-Status-Reason-Code"], 100))
    if r.headers.get("X-Status-Reason"):
        err.setdefault("detail", _text(r.headers["X-Status-Reason"], 500))
    if not isinstance(body, dict) and "detail" not in err:
        err["detail"] = _short(data[:4000].decode("utf-8", "replace"), 200) if body is None else _text(body, 200)
    if r.headers.get("Retry-After"):
        err["retry_after"] = _text(r.headers["Retry-After"], 40)
    if _size(err) > MAX_ERROR:
        err = {k: _text(err[k], 300) for k in ERROR_KEYS if k in err}
        err["cut"] = f"the error was over {MAX_ERROR:,} characters; its main fields, each cut to 300"
    return err


async def _hold_location(response: httpx.Response) -> None:
    """A response hook: moves a redirect's Location from the headers to the extensions. httpx builds a request from the
    Location even when it follows no redirect, and raises on some values; run_plan reads it by its own rules (_target)."""
    if response.status_code in REDIRECTS and "location" in response.headers:
        response.extensions["location"] = response.headers["location"]
        del response.headers["location"]


def _target(r: httpx.Response, ctx: dict[str, Any]) -> tuple[Any, str]:
    """Where a redirect points, when run_plan may follow it (the API's own scheme and host, and a path of the API by the
    rules a step's path meets), else None; and how a refusal names it."""
    loc = str(r.extensions.get("location", r.headers.get("location", "")))
    shown = _text(loc, 200)
    try:
        given, to = urlsplit(loc), urlsplit(urljoin(str(r.url), loc))
    except ValueError:
        return None, shown
    root = ctx["root"]
    if (given.scheme and not given.netloc) or (to.scheme, to.netloc) != ctx["origin"] \
            or not to.path.startswith(root + "/api/v1/") or not _path_ok(to.path[len(root):]) or len(to.path) > MAX_URL:
        return None, shown
    return to, shown


async def _get(client: httpx.AsyncClient, url: str, q: dict[str, str] | None, ctx: dict[str, Any]):
    """One GET, with redirects followed only on the API's own scheme, host and /api/v1/ paths: (status, body, error, why
    it stops the plan). Every request it sends adds one to ctx["requests"]."""
    for _ in range(MAX_REDIRECTS + 1):
        left = ctx["deadline"] - time.monotonic()
        if left <= 0:
            why = f"the plan's time limit ({PLAN_SECONDS:g} s) was reached"
            return None, None, {"detail": why}, why
        try:
            req = client.build_request("GET", url, params=q, timeout=min(ctx["timeout"], left))
        except Exception:   # httpx will not build some URLs (a port that is not a number, a control character)
            return None, None, {"detail": "the request could not be built: httpx refused its URL"}, None
        ctx["requests"] += 1
        try:
            r = await client.send(req, stream=True)
            try:
                if r.status_code in REDIRECTS:
                    to, shown = _target(r, ctx)
                    if to is None:
                        return r.status_code, None, {"status": r.status_code, "detail": (
                            f"redirect to {shown} refused: run_plan calls only "
                            f"{ctx['origin'][0]}://{ctx['origin'][1]}{ctx['prefix']}")}, None
                    url, q = to.geturl(), (None if to.query else q)
                    continue
                data = bytearray()
                async for chunk in r.aiter_bytes():
                    data += chunk
                    if len(data) > MAX_BODY:
                        over = f"the answer is over {MAX_BODY:,} bytes; not read"
                        return r.status_code, None, {"status": r.status_code, "detail": over}, None
            finally:
                await r.aclose()
        except Exception as e:   # httpx.HTTPError (the network, a read) or another error httpx raises on an answer
            return None, None, {"detail": f"request failed: {e.__class__.__name__}"}, None
        if r.status_code >= 400:
            stop = None
            if r.status_code == 403:
                stop = "the API answered 403 (a missing or unknown key)"
            elif r.status_code == 429:
                retry = r.headers.get("Retry-After")
                stop = "the API answered 429 (over the key's limits)" + (f"; retry after {_text(retry, 40)} s" if retry else "")
            return r.status_code, None, _problem(r, bytes(data)), stop
        try:
            return r.status_code, json.loads(bytes(data)) if data else None, None, None
        except (ValueError, RecursionError):
            kind = _text(r.headers.get("content-type", "no content type"), 100)
            return r.status_code, None, {"status": r.status_code, "detail": f"the answer is not JSON ({kind})"}, None
    return None, None, {"detail": f"more than {MAX_REDIRECTS} redirects"}, None


def _size(obj: Any) -> int:
    return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=False, default=str))


def _scrub(obj: Any, key: str) -> Any:
    """obj with the API key, wherever it stands in a text or a name, replaced by [API key]; a container is changed in
    place. A loop, not recursion."""
    if not key:
        return obj
    if isinstance(obj, str):
        return obj.replace(key, "[API key]")
    stack, seen = [obj], set()
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, dict):
            for k in [k for k in node if isinstance(k, str) and key in k]:
                node[k.replace(key, "[API key]")] = node.pop(k)
            items = list(node.items())
        elif isinstance(node, list):
            items = list(enumerate(node))
        else:
            continue
        for k, v in items:
            if isinstance(v, str) and key in v:
                node[k] = v.replace(key, "[API key]")
            elif isinstance(v, (dict, list)):
                stack.append(v)
    return obj


async def _step(client: httpx.AsyncClient, n: int, st: dict[str, Any], ctx: dict[str, Any]):
    """One step: its result, why it stops the plan (or None), and resume(k), the cursor after rows 1 to k of it."""
    before = ctx["requests"]
    res: dict[str, Any] = {"step": n, "path": st["path"]}
    q, mx = st["params"], st["max_items"]
    raw: list = []
    ends: list[tuple[int, Any]] = []   # after each page of a list paged by next_after: (rows read so far, its next_after)
    key = rest = cursor = stop = None
    pages = 0
    for page in range(st["pages"]):
        if page and cursor is None:
            break
        status, body, err, stop = await _get(client, ctx["base"] + st["path"], _with_after(q, cursor) if page else q, ctx)
        res["status"] = status
        if err is not None:
            res["error"] = err
            break
        pages += 1
        k, got, other = _split(body)
        if page == 0:
            key, rest = k, other
        if got is None:
            break
        raw.extend(got)
        if isinstance(body, dict) and "next_after" in body:
            cursor = body.get("next_after") or None
            ends.append((len(raw), cursor))
        else:
            cursor = _sort_cursor(got[-1] if got else None, q)
        if mx is not None and len(raw) >= mx:
            break
        total = body.get("total_hits") if isinstance(body, dict) else None
        if not got or (isinstance(total, int) and len(raw) >= total):
            cursor = None
            break

    def resume(kept: int) -> Any:
        """The cursor after rows 1 to kept: the s values of the last of them; else, in a list paged by next_after, the
        next_after of the page that row came on, which passes over the rest of that page."""
        if kept >= len(raw):
            return cursor
        if kept <= 0:
            return None
        after = _sort_cursor(raw[kept - 1], q)
        if after is not None:
            return after
        return next((a for read, a in ends if read >= kept), None)

    rows = raw[:mx] if mx is not None else raw
    res["requests"] = ctx["requests"] - before
    if pages:
        res["pages"] = pages
    if key is not None:
        if key:
            res["items_key"] = key
        res["items"] = [_pick(r, st["fields"]) for r in rows] if st["fields"] else rows
        if len(rows) < len(raw):
            res["items_cut"] = len(raw) - len(rows)
        res["next"] = resume(len(rows))
        if rest:
            res["answer"] = rest
    elif rest is not None or (pages and "error" not in res):
        res["answer"] = _pick(rest, st["fields"]) if st["fields"] else rest
    return res, stop, resume


def _fit(out: dict[str, Any], res: dict[str, Any], resume) -> None:
    """Cuts res until the whole of out, in its final form, fits MAX_RESULT characters: its rows (next then resumes after
    the last row kept, as resume says), then its answer, then its error."""
    res["truncated"] = True
    rows = res.get("items")
    if rows:
        read = len(rows) + res.get("items_cut", 0)
        res["items"], res["items_cut"], res["next"] = [], read, None
        room, used, keep = MAX_RESULT - _size(out), 0, []
        for r in rows:
            n = _size(r) + 1
            if used + n > room:
                break
            keep.append(r)
            used += n
        while True:
            res["items"], res["items_cut"], res["next"] = keep, read - len(keep), resume(len(keep)) if keep else None
            if not keep or _size(out) <= MAX_RESULT:
                break
            keep = keep[:-1]   # a long cursor
    if _size(out) > MAX_RESULT and "answer" in res:
        res["answer"] = {"omitted": f"over the size cap of {MAX_RESULT:,} characters"}
    if _size(out) > MAX_RESULT and isinstance(res.get("error"), dict):
        e = res["error"]
        res["error"] = {**{k: _text(e[k], 100) for k in ("status", "code", "title") if k in e},
                        "omitted": f"the rest of the error: over the size cap of {MAX_RESULT:,} characters"}


async def run(steps: Any, base: str, key: str, timeout: float, user_agent: str) -> dict[str, Any]:
    """Runs the plan in order: one compact result per step, the requests sent, and why it stopped early if it did. The
    key never comes back: a step that holds it is refused, and an answer or error that names it has it replaced by
    [API key]."""
    try:
        plan = check_plan(steps, key)
    except PlanError as e:
        raise PlanError(_scrub(str(e), key)) from None
    if not key:
        raise PlanError("PATENTREF_API_KEY is not set; get a Free key at https://patentref.io/api/v1/meta/signup/")
    u = urlsplit(base)
    root = u.path.rstrip("/")
    ctx = {"base": base, "origin": (u.scheme, u.netloc), "root": root, "prefix": root + "/api/v1/", "requests": 0,
           "timeout": timeout, "deadline": time.monotonic() + PLAN_SECONDS}
    out: dict[str, Any] = {"steps": [], "requests": 0}
    stopped, over, resumes = None, None, {}
    headers = {"X-Api-Key": key, "Accept": ACCEPT, "User-Agent": user_agent}
    async with httpx.AsyncClient(transport=TRANSPORT, follow_redirects=False, headers=headers, timeout=timeout,
                                 event_hooks={"response": [_hold_location]}) as client:
        for n, st in enumerate(plan, 1):
            if stopped:
                out["steps"].append({"step": n, "path": st["path"], "skipped": stopped})
                continue
            res, stop, resumes[n] = await _step(client, n, st, ctx)
            res = _scrub(res, key)
            stop = _scrub(stop, key) if stop else None
            out["steps"].append(res)
            out["requests"] = ctx["requests"]
            if _size(out) > MAX_RESULT:   # this step makes the answer too long: it is cut below, and the plan stops here
                over = res
                stop = stop or f"the answer reached the size cap of {MAX_RESULT:,} characters"
            stopped = stop or stopped
    out["requests"] = ctx["requests"]
    if stopped:
        out["stopped"] = stopped
    if over is not None:
        out["truncated"] = True
        _fit(out, over, resumes[over["step"]])
    for res in reversed(out["steps"]):   # still over (the skipped steps' lines): the steps before it are cut too
        if _size(out) <= MAX_RESULT:
            break
        if "skipped" not in res:
            out["truncated"] = True
            _fit(out, res, resumes[res["step"]])
    return out
