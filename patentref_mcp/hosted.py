"""Hosted mode (patentref-mcp 0.7.0): the server PatentRef runs for everyone at https://patentref.io/mcp, behind its web
server, over streamable HTTP.

  patentref-mcp --http --hosted --config /etc/patentref-mcp/hosted.json --host 172.17.0.1 --port 8790

What differs from the two local modes (stdio and --http on your own machine):

- The key is each request's own: the X-Api-Key header, or Authorization: Bearer <key>. The server holds no key: it will
  not start in hosted mode while PATENTREF_API_KEY is set. A key is sent on to the API in its X-Api-Key header and is
  never logged, stored or written into an answer or an error.
- The keyless allowance. A request with no key may call the tools the config names (check_patent_status, similar_patents
  and search_patents, at most search_size_max rows) a few times a UTC day: counted per MCP session for the addresses of
  the platforms the config lists (Claude and ChatGPT send many people's calls from a few addresses), and per client
  address for everyone else, under a cap per platform and a cap for everyone together. Past a limit the tool answers an
  error that says which limit and where to get a free key. A keyless call the API did not answer (a network error, a
  timeout, a 5xx, a 403 or a 429) is given back, at most refunds_per_day times a day for its address (or its platform
  session) and all_day times for everyone; past that it stays spent. The counts live in a small SQLite file in the state folder;
  an address is kept only as a hash with the day, and a day's rows are deleted two days later. The same file keeps the
  number of keyless answers a day per tool (counts only) for PatentRef's daily counts.
- The API is reached at its own address on the server (api_base), with the client's address in X-Forwarded-For so the
  API's per-address limits see the client. A keyless call also carries X-PatentRef-Keyless: mcp; the API honours it only
  from the server itself (its keyless lane: three read-only paths, small pages, not counted in usage figures), and the
  web server removes the header from every request it passes on.
- Sessions: at most max_sessions open, each dropped after session_idle_seconds without a request; one client address may
  open at most max_new_sessions_per_address new sessions in any session_idle_seconds (server.SessionCap; a platform's
  addresses, shared by many users, are bounded by max_sessions alone).
- GET /health answers the server's version, its mode and the numbers of the allowance in force (the web server does not
  route it; it is for checks on the server itself).

Every number is in the config file (JSON); the server reads it again when it changes (checked at most every 10 seconds),
so an allowance changes without a restart. The address, port, hosts, origins and session limits are read at start.
"""
from __future__ import annotations

import contextvars
import hashlib
import ipaddress
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

SIGNUP = "https://patentref.io/api/v1/meta/signup/"
LANE_HEADER = "X-PatentRef-Keyless"
LANE_VALUE = "mcp"
TEST_NET = ipaddress.ip_network("192.0.2.0/24")   # TEST-NET-1 (RFC 5737): the operator's checks name it; counted apart
RELOAD_SECONDS = 10.0
KEEP_DAYS = 2

DEFAULTS: dict[str, Any] = {
    "keyless": {"per_session_day": 5, "per_address_day": 5, "per_platform_day": 300, "all_day": 1000,
                "tools": ["check_patent_status", "similar_patents", "search_patents"],
                "search_size_max": 10, "similar_n_max": 10, "refunds_per_day": 10},
    "platforms": {"claude": ["160.79.104.0/21", "153.61.208.0/20"], "chatgpt": []},
    "trusted_proxies": ["127.0.0.1/32", "::1/128", "172.17.0.1/32", "172.18.0.0/16"],
    "api_base": "http://127.0.0.1:8765",
    "site": "https://patentref.io",
    "allowed_hosts": ["patentref.io", "127.0.0.1:*", "172.17.0.1:*"],
    "allowed_origins": ["https://patentref.io"],
    "max_sessions": 4000,
    "session_idle_seconds": 300,
    "max_new_sessions_per_address": 20,
    "state_dir": "/var/lib/patentref-mcp",
}
LIMITS = ("per_session_day", "per_address_day", "per_platform_day", "all_day", "search_size_max", "similar_n_max",
          "refunds_per_day")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    per_session_day: int
    per_address_day: int
    per_platform_day: int
    all_day: int
    tools: tuple[str, ...]
    search_size_max: int
    similar_n_max: int
    refunds_per_day: int
    platforms: dict[str, tuple[Any, ...]]
    trusted: tuple[Any, ...]
    api_base: str
    site: str
    allowed_hosts: tuple[str, ...]
    allowed_origins: tuple[str, ...]
    max_sessions: int
    session_idle_seconds: float
    max_new_sessions_per_address: int
    state_dir: str
    path: str = ""
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    def public(self) -> dict[str, Any]:
        """The numbers of the allowance in force, for /health and the answers (no address, no path)."""
        return {"per_session_day": self.per_session_day, "per_address_day": self.per_address_day,
                "per_platform_day": self.per_platform_day, "all_day": self.all_day, "tools": list(self.tools),
                "search_size_max": self.search_size_max, "similar_n_max": self.similar_n_max,
                "refunds_per_day": self.refunds_per_day, "platforms": sorted(self.platforms)}


def _nets(items: Any, what: str) -> tuple[Any, ...]:
    if not isinstance(items, list):
        raise ConfigError(f"{what} must be a list of networks")
    out = []
    for it in items:
        try:
            out.append(ipaddress.ip_network(str(it), strict=False))
        except ValueError:
            raise ConfigError(f"{what}: {it!r} is not a network") from None
    return tuple(out)


def parse(raw: dict[str, Any], path: str = "") -> Config:
    """A Config from the file's JSON over DEFAULTS; a number out of its range or a wrong type is a ConfigError."""
    if not isinstance(raw, dict):
        raise ConfigError("the config is not a JSON object")
    kl = dict(DEFAULTS["keyless"])
    kl.update(raw.get("keyless") or {})
    for name in LIMITS:
        v = kl.get(name)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 10_000_000:
            raise ConfigError(f"keyless.{name} must be a whole number from 0 to 10,000,000")
    if kl["search_size_max"] < 1 or kl["similar_n_max"] < 1:
        raise ConfigError("keyless.search_size_max and keyless.similar_n_max must be at least 1")
    tools = kl.get("tools")
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        raise ConfigError("keyless.tools must be a list of tool names")
    known = {"check_patent_status", "similar_patents", "search_patents"}
    if not set(tools) <= known:
        raise ConfigError(f"keyless.tools may name only {sorted(known)}")
    plats = raw.get("platforms", DEFAULTS["platforms"])
    if not isinstance(plats, dict):
        raise ConfigError("platforms must be an object of name: [networks]")
    platforms = {str(k): _nets(v, f"platforms.{k}") for k, v in plats.items()}
    trusted = _nets(raw.get("trusted_proxies", DEFAULTS["trusted_proxies"]), "trusted_proxies")

    def text(name: str) -> str:
        v = raw.get(name, DEFAULTS[name])
        if not isinstance(v, str) or not v.strip():
            raise ConfigError(f"{name} must be a text")
        return v.strip().rstrip("/")

    def texts(name: str) -> tuple[str, ...]:
        v = raw.get(name, DEFAULTS[name])
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ConfigError(f"{name} must be a list of texts")
        return tuple(v)

    api_base, site = text("api_base"), text("site")
    if not api_base.startswith(("http://", "https://")) or not site.startswith("https://"):
        raise ConfigError("api_base must be an http(s) address and site an https address")
    ms = raw.get("max_sessions", DEFAULTS["max_sessions"])
    idle = raw.get("session_idle_seconds", DEFAULTS["session_idle_seconds"])
    if isinstance(ms, bool) or not isinstance(ms, int) or ms < 1:
        raise ConfigError("max_sessions must be a whole number of at least 1")
    if isinstance(idle, bool) or not isinstance(idle, (int, float)) or not 1 <= idle <= 86400:
        raise ConfigError("session_idle_seconds must be from 1 to 86,400")
    nsa = raw.get("max_new_sessions_per_address", DEFAULTS["max_new_sessions_per_address"])
    if isinstance(nsa, bool) or not isinstance(nsa, int) or nsa < 1:
        raise ConfigError("max_new_sessions_per_address must be a whole number of at least 1")
    return Config(per_session_day=kl["per_session_day"], per_address_day=kl["per_address_day"],
                  per_platform_day=kl["per_platform_day"], all_day=kl["all_day"], tools=tuple(tools),
                  search_size_max=kl["search_size_max"], similar_n_max=kl["similar_n_max"],
                  refunds_per_day=kl["refunds_per_day"], platforms=platforms,
                  trusted=trusted, api_base=api_base, site=site, allowed_hosts=texts("allowed_hosts"),
                  allowed_origins=texts("allowed_origins"), max_sessions=ms, session_idle_seconds=float(idle),
                  max_new_sessions_per_address=nsa,
                  state_dir=text("state_dir"), path=path, raw=raw)


def load(path: str) -> Config:
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.__class__.__name__}") from None
    except ValueError:
        raise ConfigError(f"{path} is not JSON") from None
    return parse(raw, path)


class Holder:
    """The config in force: read again when the file's time or size changes (at most every RELOAD_SECONDS). A file that
    no longer parses keeps the config in force (the error is kept for /health)."""

    def __init__(self, path: str, clock=time.monotonic):
        self.path, self.clock = path, clock
        self.cfg = load(path)
        self.error = ""
        self._sig = self._stat()
        self._checked = clock()
        self._lock = threading.Lock()

    def _stat(self):
        try:
            st = os.stat(self.path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def get(self) -> Config:
        now = self.clock()
        if now - self._checked < RELOAD_SECONDS:
            return self.cfg
        with self._lock:
            self._checked = now
            sig = self._stat()
            if sig != self._sig:
                self._sig = sig
                try:
                    new = load(self.path)
                except ConfigError as e:
                    self.error = str(e)
                else:
                    if (new.api_base, new.state_dir) != (self.cfg.api_base, self.cfg.state_dir):
                        self.error = "api_base and state_dir change at the next start only"
                        new = parse({**new.raw, "api_base": self.cfg.api_base, "state_dir": self.cfg.state_dir}, self.path)
                    else:
                        self.error = ""
                    self.cfg = new
        return self.cfg


# ------------------------------------------------------------------ who is asking

def client_address(remote: str | None, forwarded_for: str | None, cfg: Config) -> str:
    """The client's address: the LAST X-Forwarded-For entry when the connecting address is a trusted proxy (the web server
    sets that entry to the address it saw), else the connecting address."""
    remote = (remote or "").strip()
    try:
        ip = ipaddress.ip_address(remote)
    except ValueError:
        return remote or "unknown"
    if forwarded_for and any(ip in n for n in cfg.trusted):
        hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
        if hops:
            try:
                return str(ipaddress.ip_address(hops[-1]))
            except ValueError:
                return "unknown"
    return str(ip)


def platform_of(addr: str, cfg: Config) -> str | None:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return None
    for name, nets in cfg.platforms.items():
        if any(ip.version == n.version and ip in n for n in nets):
            return name
    return None


def is_check(addr: str) -> bool:
    try:
        return ipaddress.ip_address(addr) in TEST_NET
    except ValueError:
        return False


def key_from(headers: Any) -> str:
    """The caller's key: X-Api-Key, else the token of Authorization: Bearer <token>; '' when neither is sent."""
    k = (headers.get("x-api-key") or "").strip()
    if k:
        return k
    auth = (headers.get("authorization") or "").strip()
    scheme, _, token = auth.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return ""


# ------------------------------------------------------------------ the counts

def utc_day(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, tz=timezone.utc).strftime("%Y-%m-%d")


def seconds_to_midnight(ts: float | None = None) -> int:
    t = time.time() if ts is None else ts
    return max(1, 86400 - int(t) % 86400)


def address_subject(day: str, addr: str) -> str:
    return "a:" + hashlib.sha256(f"{day}|{addr}".encode()).hexdigest()[:24]


SCHEMA = ("CREATE TABLE IF NOT EXISTS keyless_counts(day TEXT NOT NULL, subject TEXT NOT NULL, n INTEGER NOT NULL, "
          "PRIMARY KEY (day, subject));"
          "CREATE TABLE IF NOT EXISTS keyless_answers(day TEXT NOT NULL, tool TEXT NOT NULL, kind TEXT NOT NULL, "
          "n INTEGER NOT NULL, PRIMARY KEY (day, tool, kind));")


class Store:
    """The allowance's counts in SQLite: one row per (UTC day, subject); take() admits a call only when every subject is
    below its limit and then adds one to each, in one transaction."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        self._con = sqlite3.connect(path, timeout=10, check_same_thread=False, isolation_level=None)
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.executescript(SCHEMA)
        self._purged = ""

    def _purge(self, day: str) -> None:
        if self._purged == day:
            return
        cut = datetime.strptime(day, "%Y-%m-%d").timestamp() - KEEP_DAYS * 86400
        self._con.execute("DELETE FROM keyless_counts WHERE day < ?", (utc_day(cut),))
        self._con.execute("DELETE FROM keyless_answers WHERE day < ?", (utc_day(cut - 28 * 86400),))
        self._purged = day

    def take(self, day: str, subjects: list[tuple[str, int]]) -> tuple[str | None, int]:
        """(None, left) when admitted (left: the fewest answers any subject has left after this one), else (the subject
        that is used up, 0)."""
        with self._lock:
            self._con.execute("BEGIN IMMEDIATE")
            try:
                self._purge(day)
                left = None
                for subj, limit in subjects:
                    row = self._con.execute("SELECT n FROM keyless_counts WHERE day = ? AND subject = ?", (day, subj)).fetchone()
                    n = row[0] if row else 0
                    if n >= limit:
                        self._con.execute("ROLLBACK")
                        return subj, 0
                    left = limit - n - 1 if left is None else min(left, limit - n - 1)
                for subj, _ in subjects:
                    self._con.execute("INSERT INTO keyless_counts(day, subject, n) VALUES (?, ?, 1) "
                                      "ON CONFLICT(day, subject) DO UPDATE SET n = n + 1", (day, subj))
                self._con.execute("COMMIT")
                return None, (left or 0)
            except Exception:
                self._con.execute("ROLLBACK")
                raise

    def refund(self, day: str, subjects: list[tuple[str, int]], cap: int | None = None, all_cap: int | None = None) -> bool:
        """The answer taken for a call the API did not answer, given back to each subject; with cap, at most cap a day for
        the call's own subject (its address, or its session for a platform's calls) and at most all_cap a day for every
        caller together, counted under "r:<subject>" and "r:all". False when a cap is reached: the answer stays spent."""
        with self._lock:
            self._con.execute("BEGIN IMMEDIATE")
            try:
                if cap is not None and subjects:
                    for rs, lim in (("r:" + subjects[0][0], cap), ("r:all", all_cap)):
                        if lim is None:
                            continue
                        row = self._con.execute("SELECT n FROM keyless_counts WHERE day = ? AND subject = ?",
                                                (day, rs)).fetchone()
                        if (row[0] if row else 0) >= lim:
                            self._con.execute("ROLLBACK")
                            return False
                    for rs in ("r:" + subjects[0][0], "r:all"):
                        self._con.execute("INSERT INTO keyless_counts(day, subject, n) VALUES (?, ?, 1) "
                                          "ON CONFLICT(day, subject) DO UPDATE SET n = n + 1", (day, rs))
                for subj, _ in subjects:
                    self._con.execute("UPDATE keyless_counts SET n = MAX(0, n - 1) WHERE day = ? AND subject = ?", (day, subj))
                self._con.execute("COMMIT")
                return True
            except Exception:
                self._con.execute("ROLLBACK")
                raise

    def note(self, day: str, tool: str, kind: str) -> None:
        with self._lock:
            self._con.execute("INSERT INTO keyless_answers(day, tool, kind, n) VALUES (?, ?, ?, 1) "
                              "ON CONFLICT(day, tool, kind) DO UPDATE SET n = n + 1", (day, tool, kind))

    def day_counts(self, day: str) -> dict[str, dict[str, int]]:
        with self._lock:
            rows = self._con.execute("SELECT tool, kind, n FROM keyless_answers WHERE day = ? ORDER BY tool, kind",
                                     (day,)).fetchall()
        out: dict[str, dict[str, int]] = {}
        for tool, kind, n in rows:
            out.setdefault(tool, {})[kind] = n
        return out


# ------------------------------------------------------------------ one call

@dataclass
class Call:
    """What one tool call of hosted mode sends: the API's address, the caller's key or the keyless lane, the client's
    address, and the allowance taken (given back when the API could not answer)."""
    api_base: str
    site: str
    key: str = ""
    lane: bool = False
    client: str = ""
    day: str = ""
    subjects: list[tuple[str, int]] = field(default_factory=list)
    left: int | None = None
    per: str = ""
    tool: str = ""
    kind: str = ""
    refund_cap: int | None = None   # the refunds a day for the call's own subject (keyless.refunds_per_day)
    refund_all: int | None = None   # and for every caller together (keyless.all_day)


CALL: contextvars.ContextVar[Call | None] = contextvars.ContextVar("patentref_mcp_call", default=None)


class Refused(Exception):
    pass


WHO = {"s": "this MCP session", "a": "your address", "p": "{platform}", "all": "all keyless callers together"}


def refusal(cfg: Config, which: str, platform: str | None, ts: float | None = None) -> str:
    kind = which.split(":", 1)[0] if which != "all" else "all"
    limit = {"s": cfg.per_session_day, "a": cfg.per_address_day, "p": cfg.per_platform_day, "all": cfg.all_day}[kind]
    who = WHO[kind].format(platform=f"calls from {platform}" if platform else "this platform")
    hours = max(1, round(seconds_to_midnight(ts) / 3600))
    return (f"The keyless allowance is used up: {who} had {limit} keyless answers today (UTC); it starts again at midnight "
            f"UTC, in about {hours} hours. A free PatentRef key gives 1,000 requests a month: {SIGNUP} . Send it in the "
            "X-Api-Key header, or as Authorization: Bearer followed by the key.")


def needs_key(tool: str) -> str:
    return (f"{tool} needs a PatentRef key. A free key gives 1,000 requests a month: {SIGNUP} . Send it in the X-Api-Key "
            "header, or as Authorization: Bearer followed by the key. Without a key, check_patent_status, similar_patents and "
            "search_patents answer a few times a day.")


def plan_call(cfg: Config, store: Store | None, tool: str, keyed_tool: bool, key: str, client: str, session: str,
              ts: float | None = None) -> Call:
    """The Call for one tool call, or Refused with the text the caller gets. A keyed request passes its key on; a
    keyless one takes one answer from the allowance (keyless tools of the API's own, build_facts and search_disclosures,
    take none)."""
    call = Call(api_base=cfg.api_base, site=cfg.site, client=client, tool=tool)
    if key:
        call.key = key
        return call
    if not keyed_tool:
        return call
    if tool not in cfg.tools or store is None:
        raise Refused(needs_key(tool))
    day = utc_day(ts)
    platform = platform_of(client, cfg)
    if platform and session:
        subjects = [("s:" + session[:128], cfg.per_session_day), ("p:" + platform, cfg.per_platform_day),
                    ("all", cfg.all_day)]
        call.per = "session"
    else:
        subjects = [(address_subject(day, client), cfg.per_address_day)]
        if platform:
            subjects.append(("p:" + platform, cfg.per_platform_day))
        subjects.append(("all", cfg.all_day))
        call.per = "address"
    used, left = store.take(day, subjects)
    kind = "check" if is_check(client) else (platform or "other")
    if used:
        store.note(day, tool, "refused")
        raise Refused(refusal(cfg, used, platform, ts))
    call.lane, call.day, call.subjects, call.left, call.kind = True, day, subjects, left, kind
    call.refund_cap, call.refund_all = cfg.refunds_per_day, cfg.all_day
    return call


def finish(store: Store | None, call: Call, answered: bool) -> None:
    """After the API call: a keyless call that got no answer (a network error, a timeout, a 5xx, a 403 or a 429) gives its
    answer back, at most keyless.refunds_per_day times a day for its address (or its session, for a platform's calls) and
    all_day times for everyone; past that, the answer stays spent and is noted as refused."""
    if store is None or not call.lane:
        return
    if answered:
        store.note(call.day, call.tool, call.kind)
    elif not store.refund(call.day, call.subjects, call.refund_cap, call.refund_all):
        store.note(call.day, call.tool, "unanswered")
