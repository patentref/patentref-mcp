"""Hosted mode (0.7.0): the config, who is asking, the keyless allowance and its counts, and the server end to end over
streamable HTTP (uvicorn on a local port) against a fake API that records what it is sent. No request leaves this machine.

    python -m pytest -q tests/test_hosted.py
"""
import asyncio
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("mcp.server.fastmcp")   # the MCP SDK (a skip where it is not installed)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from patentref_mcp import __version__, hosted, server  # noqa: E402

KEY = "abcd1234.not-a-real-key-value"


def cfg_of(**over):
    raw = {"keyless": {"per_session_day": 2, "per_address_day": 3, "per_platform_day": 4, "all_day": 100},
           "platforms": {"claude": ["160.79.104.0/21"], "testplat": ["198.51.100.128/25"]}, "state_dir": "/nonexistent"}
    for k, v in over.items():
        if k == "keyless":
            raw["keyless"].update(v)
        else:
            raw[k] = v
    return hosted.parse(raw)


# ------------------------------------------------------------------ the config

def test_the_defaults_and_the_numbers_in_force():
    c = hosted.parse({})
    assert (c.per_session_day, c.per_address_day, c.per_platform_day, c.all_day) == (5, 5, 300, 1000)
    assert c.tools == ("check_patent_status", "similar_patents", "search_patents")
    assert (c.search_size_max, c.similar_n_max) == (10, 10)
    assert c.api_base == "http://127.0.0.1:8765" and c.site == "https://patentref.io"
    assert [str(n) for n in c.platforms["claude"]] == ["160.79.104.0/21", "153.61.208.0/20"]
    pub = c.public()
    assert pub["per_address_day"] == 5 and pub["platforms"] == ["chatgpt", "claude"] and "trusted" not in json.dumps(pub)


@pytest.mark.parametrize("raw, words", [
    ({"keyless": {"per_address_day": -1}}, "keyless.per_address_day"),
    ({"keyless": {"all_day": "10"}}, "keyless.all_day"),
    ({"keyless": {"all_day": True}}, "keyless.all_day"),
    ({"keyless": {"search_size_max": 0}}, "search_size_max"),
    ({"keyless": {"tools": ["get_claim_tree"]}}, "keyless.tools"),
    ({"platforms": {"claude": ["not a net"]}}, "platforms.claude"),
    ({"trusted_proxies": "127.0.0.1"}, "trusted_proxies"),
    ({"site": "http://patentref.io"}, "site an https"),
    ({"max_sessions": 0}, "max_sessions"),
    ([], "not a JSON object"),
])
def test_a_bad_config_is_refused_with_its_reason(raw, words):
    with pytest.raises(hosted.ConfigError, match=words):
        hosted.parse(raw)


def test_the_config_is_read_again_when_it_changes_and_a_bad_file_keeps_the_old(tmp_path):
    f = tmp_path / "hosted.json"
    f.write_text(json.dumps({"keyless": {"per_address_day": 3}}))
    clock = [0.0]
    h = hosted.Holder(str(f), clock=lambda: clock[0])
    assert h.get().per_address_day == 3
    f.write_text(json.dumps({"keyless": {"per_address_day": 7}}))
    assert h.get().per_address_day == 3          # not before RELOAD_SECONDS
    clock[0] += hosted.RELOAD_SECONDS + 1
    assert h.get().per_address_day == 7 and h.error == ""
    f.write_text("{not json")
    clock[0] += hosted.RELOAD_SECONDS + 1
    assert h.get().per_address_day == 7 and "not JSON" in h.error
    f.write_text(json.dumps({"keyless": {"per_address_day": 9}, "api_base": "http://10.0.0.1:1"}))
    clock[0] += hosted.RELOAD_SECONDS + 1
    c = h.get()
    assert c.per_address_day == 9 and c.api_base == "http://127.0.0.1:8765" and "next start" in h.error


# ------------------------------------------------------------------ who is asking

def test_the_client_address_is_the_last_forwarded_entry_only_from_a_trusted_proxy():
    c = hosted.parse({})
    assert hosted.client_address("172.18.0.2", "203.0.113.9", c) == "203.0.113.9"        # the web server's container
    assert hosted.client_address("127.0.0.1", "1.2.3.4, 203.0.113.9", c) == "203.0.113.9"
    assert hosted.client_address("198.51.100.7", "203.0.113.9", c) == "198.51.100.7"     # not a proxy: its own address
    assert hosted.client_address("172.18.0.2", "", c) == "172.18.0.2"
    assert hosted.client_address("172.18.0.2", "garbage", c) == "unknown"
    assert hosted.client_address("", None, c) == "unknown"


def test_the_platforms_and_the_checks_are_told_apart():
    c = hosted.parse({})
    assert hosted.platform_of("160.79.105.4", c) == "claude" and hosted.platform_of("153.61.210.1", c) == "claude"
    assert hosted.platform_of("8.8.8.8", c) is None and hosted.platform_of("unknown", c) is None
    assert hosted.is_check("192.0.2.44") and not hosted.is_check("192.0.3.1")


def test_the_key_comes_from_x_api_key_or_a_bearer_token():
    assert hosted.key_from({"x-api-key": f"  {KEY} "}) == KEY
    assert hosted.key_from({"authorization": f"Bearer {KEY}"}) == KEY
    assert hosted.key_from({"authorization": f"bearer   {KEY}"}) == KEY
    assert hosted.key_from({"authorization": f"Basic {KEY}"}) == ""
    assert hosted.key_from({"x-api-key": KEY, "authorization": "Bearer other.key"}) == KEY
    assert hosted.key_from({}) == ""


# ------------------------------------------------------------------ the counts

def test_take_admits_below_every_limit_and_counts_nothing_when_one_is_used_up(tmp_path):
    s = hosted.Store(str(tmp_path / "k.sqlite3"))
    subj = [("a:x", 2), ("all", 3)]
    assert s.take("2026-12-12", subj) == (None, 1)
    assert s.take("2026-12-12", subj) == (None, 0)
    assert s.take("2026-12-12", subj) == ("a:x", 0)                 # the address is used up
    assert s.take("2026-12-12", [("a:y", 2), ("all", 3)]) == (None, 0)
    assert s.take("2026-12-12", [("a:z", 2), ("all", 3)]) == ("all", 0)
    rows = dict(s._con.execute("SELECT subject, n FROM keyless_counts").fetchall())
    assert rows == {"a:x": 2, "a:y": 1, "all": 3}                 # a refused call counted nowhere
    s.refund("2026-12-12", [("a:y", 2), ("all", 3)])
    assert dict(s._con.execute("SELECT subject, n FROM keyless_counts").fetchall()) == {"a:x": 2, "a:y": 0, "all": 2}
    assert s.take("2026-12-13", subj) == (None, 1)                  # a new UTC day


def test_old_days_are_deleted_and_an_address_is_kept_only_as_a_hash(tmp_path):
    s = hosted.Store(str(tmp_path / "k.sqlite3"))
    s.take("2026-12-01", [(hosted.address_subject("2026-12-01", "203.0.113.9"), 5)])
    s.note("2026-12-01", "check_patent_status", "other")
    s.take("2026-12-12", [(hosted.address_subject("2026-12-12", "203.0.113.9"), 5)])
    days = {r[0] for r in s._con.execute("SELECT day FROM keyless_counts")}
    assert days == {"2026-12-12"}
    dump = "\n".join(s._con.iterdump())
    assert "203.0.113.9" not in dump
    assert s.day_counts("2026-12-01") == {"check_patent_status": {"other": 1}}   # the daily answer counts stay 30 days


def test_plan_call_keyed_keyless_platform_and_refusals(tmp_path):
    c = cfg_of()
    s = hosted.Store(str(tmp_path / "k.sqlite3"))
    ts = 1797000000.0
    call = hosted.plan_call(c, s, "get_claim_tree", True, KEY, "203.0.113.9", "sess", ts)
    assert call.key == KEY and not call.lane
    with pytest.raises(hosted.Refused, match="get_claim_tree needs a PatentRef key"):
        hosted.plan_call(c, s, "get_claim_tree", True, "", "203.0.113.9", "sess", ts)
    call = hosted.plan_call(c, s, "build_facts", False, "", "203.0.113.9", "sess", ts)
    assert not call.lane and not call.key
    for left in (2, 1, 0):   # per address: 3 a day
        call = hosted.plan_call(c, s, "check_patent_status", True, "", "203.0.113.9", "sess", ts)
        assert call.lane and call.per == "address" and call.left == left and call.kind == "other"
    with pytest.raises(hosted.Refused) as e:
        hosted.plan_call(c, s, "check_patent_status", True, "", "203.0.113.9", "other-session", ts)
    text = str(e.value)
    assert "your address had 3 keyless answers today (UTC)" in text and hosted.SIGNUP in text and "X-Api-Key" in text
    assert not server_wording(text)
    # a platform: per session, under the platform's cap
    for sess in ("s1", "s1", "s2", "s2"):
        call = hosted.plan_call(c, s, "similar_patents", True, "", "198.51.100.200", sess, ts)
        assert call.per == "session" and call.kind == "testplat"
    with pytest.raises(hosted.Refused, match="this MCP session had 2 keyless answers"):
        hosted.plan_call(c, s, "similar_patents", True, "", "198.51.100.200", "s1", ts)
    with pytest.raises(hosted.Refused, match="calls from testplat had 4 keyless answers"):
        hosted.plan_call(c, s, "similar_patents", True, "", "198.51.100.201", "s3", ts)
    call = hosted.plan_call(c, s, "search_patents", True, "", "192.0.2.5", "", ts)
    assert call.kind == "check" and call.per == "address"


def test_finish_counts_an_answer_and_gives_back_a_call_the_api_did_not_answer(tmp_path):
    c = cfg_of()
    s = hosted.Store(str(tmp_path / "k.sqlite3"))
    ts = time.time()
    call = hosted.plan_call(c, s, "check_patent_status", True, "", "203.0.113.20", "", ts)
    hosted.finish(s, call, answered=False)
    for _ in range(3):
        call = hosted.plan_call(c, s, "check_patent_status", True, "", "203.0.113.20", "", ts)
        hosted.finish(s, call, answered=True)
    assert s.day_counts(hosted.utc_day(ts)) == {"check_patent_status": {"other": 3}}


def server_wording(text):
    import test_tools   # the project's word rules

    return test_tools.wording_problems(text)


# ------------------------------------------------------------------ end to end

class FakeApi(BaseHTTPRequestHandler):
    seen: list = []
    status = 200

    def do_GET(self):   # noqa: N802
        u = urlsplit(self.path)
        FakeApi.seen.append({"path": u.path, "q": {k: v[0] for k, v in parse_qs(u.query).items()},
                             "h": {k.lower(): v for k, v in self.headers.items()}})
        if u.path.startswith("/api/v1/lapse/status/"):
            body = {"patent_id": u.path.rstrip("/").rsplit("/", 1)[1], "status": "active", "data_version": "20261208.1"}
        elif u.path == "/api/v1/patent/":
            body = {"patents": [{"patent_id": "10000364", "patent_title": "t"}], "count": 1, "total_hits": 1}
        else:
            body = {"rows": [], "echo": self.headers.get("X-Api-Key", "")}
        data = json.dumps(body).encode()
        self.send_response(FakeApi.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Data-Version", "20261208.1")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def free_port():
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return so.getsockname()[1]


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    import uvicorn

    api = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    d = tmp_path_factory.mktemp("hosted")
    port = free_port()
    conf = {"keyless": {"per_address_day": 3, "per_session_day": 2, "per_platform_day": 50, "all_day": 100},
            "platforms": {"testplat": ["198.51.100.128/25"]}, "api_base": f"http://127.0.0.1:{api.server_port}",
            "allowed_hosts": [f"127.0.0.1:{port}", "patentref.io"], "state_dir": str(d / "state")}
    (d / "hosted.json").write_text(json.dumps(conf))
    holder = hosted.Holder(str(d / "hosted.json"))
    store = hosted.Store(str(d / "state" / "keyless.sqlite3"))
    from mcp.server.transport_security import TransportSecuritySettings

    sec = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=list(holder.get().allowed_hosts),
                                    allowed_origins=["https://patentref.io"])
    try:
        srv = server.build_server("hosted", holder, store, host="127.0.0.1", port=port, json_response=True,
                                  max_sessions=50, session_idle_timeout=600, transport_security=sec)
    except RuntimeError as e:   # an MCP SDK older than hosted mode needs
        api.shutdown()
        pytest.skip(str(e))
    config = uvicorn.Config(srv.streamable_http_app(), host="127.0.0.1", port=port, log_level="warning", access_log=False)
    userver = uvicorn.Server(config)
    th = threading.Thread(target=userver.run, daemon=True)
    th.start()
    for _ in range(100):
        if userver.started:
            break
        time.sleep(0.05)
    yield {"url": f"http://127.0.0.1:{port}/mcp", "port": port, "store": store}
    userver.should_exit = True
    th.join(5)
    api.shutdown()


async def session_do(url, headers, fn):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            return await fn(session, init)


def text_of(res):
    return " ".join(getattr(c, "text", "") or "" for c in res.content)


def test_initialize_and_tools_list_over_http(stack):
    async def go(session, init):
        tools = (await session.list_tools()).tools
        return init, tools

    init, tools = asyncio.run(session_do(stack["url"], {"X-Forwarded-For": "203.0.113.50"}, go))
    assert init.serverInfo.name == "patentref" and init.serverInfo.version == __version__
    assert "X-Api-Key" in init.instructions and "record_url" in init.instructions and not server_wording(init.instructions)
    if getattr(init.serverInfo, "websiteUrl", None) is not None:
        assert init.serverInfo.websiteUrl == "https://patentref.io/agents/"
        assert init.serverInfo.icons[0].src == "https://patentref.io/brand/logo.png"
    names = [t.name for t in tools]
    assert len(names) == 19 and len(set(names)) == 19
    for t in tools:
        a = t.annotations
        assert t.title and a.readOnlyHint is True and a.destructiveHint is False and a.idempotentHint is True, t.name
        assert not server_wording(t.description), t.name
    by = {t.name: t for t in tools}
    assert by["check_patent_status"].description.endswith(server.HOSTED_ALLOWANCE)
    assert by["get_claim_tree"].description.endswith(server.HOSTED_KEYED)
    assert by["build_facts"].description.endswith(server.KEYLESS)
    assert "patent_id" in by["check_patent_status"].inputSchema["properties"]   # the schemas of the local tools


def test_a_keyless_call_goes_by_the_lane_and_carries_the_allowance_record_url_and_version(stack):
    FakeApi.seen.clear()

    async def go(session, init):
        out = []
        for _ in range(4):
            out.append(await session.call_tool("check_patent_status", {"patent_id": "US10000364"}))
        return out

    res = asyncio.run(session_do(stack["url"], {"X-Forwarded-For": "203.0.113.60"}, go))
    assert [r.isError for r in res] == [False, False, False, True]
    body = json.loads(text_of(res[0]))
    assert body["record_url"] == "https://patentref.io/p/10000364/" and body["data_version"] == "20261208.1"
    assert body["keyless"]["answers_left_today"] == 2 and body["keyless"]["counted_per"] == "address"
    assert json.loads(text_of(res[2]))["keyless"]["answers_left_today"] == 0
    assert "your address had 3 keyless answers today" in text_of(res[3]) and hosted.SIGNUP in text_of(res[3])
    assert len(FakeApi.seen) == 3   # the refused call sent nothing
    h = FakeApi.seen[0]["h"]
    assert h["x-patentref-keyless"] == "mcp" and "x-api-key" not in h and h["x-forwarded-for"] == "203.0.113.60"
    assert h["host"] == "patentref.io" and h["x-forwarded-proto"] == "https"
    assert h["user-agent"].startswith(f"patentref-mcp/{__version__}")


def test_keyless_search_is_cut_to_the_small_page_and_keyed_tools_need_a_key(stack):
    FakeApi.seen.clear()

    async def go(session, init):
        a = await session.call_tool("search_patents", {"q": {"patent_id": "10000364"}, "size": 500})
        b = await session.call_tool("get_claim_tree", {"patent_id": "10000364"})
        c = await session.call_tool("build_facts", {})
        return a, b, c

    a, b, c = asyncio.run(session_do(stack["url"], {"X-Forwarded-For": "203.0.113.61"}, go))
    assert not a.isError and json.loads(FakeApi.seen[0]["q"]["o"]) == {"size": 10}
    assert json.loads(text_of(a))["patents"][0]["record_url"] == "https://patentref.io/p/10000364/"
    assert b.isError and "get_claim_tree needs a PatentRef key" in text_of(b)
    assert not c.isError and "x-patentref-keyless" not in FakeApi.seen[-1]["h"] and "x-api-key" not in FakeApi.seen[-1]["h"]
    assert len(FakeApi.seen) == 2   # the claim tree sent nothing


def test_a_keyed_call_passes_the_callers_key_and_never_names_it(stack):
    FakeApi.seen.clear()

    async def go(session, init):
        return [await session.call_tool("get_claim_tree", {"patent_id": "10000364"}) for _ in range(5)]

    for headers in ({"X-Api-Key": KEY}, {"Authorization": f"Bearer {KEY}"}):
        res = asyncio.run(session_do(stack["url"], {**headers, "X-Forwarded-For": "203.0.113.62"}, go))
        assert not any(r.isError for r in res)   # a key: no keyless limit
        assert KEY not in "".join(text_of(r) for r in res) and "[API key]" in text_of(res[0])   # the fake API echoes it
    assert all(s["h"].get("x-api-key") == KEY and "x-patentref-keyless" not in s["h"] for s in FakeApi.seen)
    assert len(FakeApi.seen) == 10


def test_platform_calls_count_per_session(stack):
    async def go(session, init):
        return [await session.call_tool("check_patent_status", {"patent_id": "10000364"}) for _ in range(3)]

    for _ in range(2):   # two sessions from one platform address: 2 each
        res = asyncio.run(session_do(stack["url"], {"X-Forwarded-For": "198.51.100.200"}, go))
        assert [r.isError for r in res] == [False, False, True]
        assert "this MCP session had 2 keyless answers" in text_of(res[2])
        assert json.loads(text_of(res[0]))["keyless"]["counted_per"] == "session"


def test_an_api_failure_gives_the_answer_back(stack):
    FakeApi.status = 500
    try:
        async def go(session, init):
            return await session.call_tool("check_patent_status", {"patent_id": "10000364"})

        r = asyncio.run(session_do(stack["url"], {"X-Forwarded-For": "203.0.113.63"}, go))
        assert r.isError and "HTTP 500" in text_of(r)
    finally:
        FakeApi.status = 200

    async def go2(session, init):
        return await session.call_tool("check_patent_status", {"patent_id": "10000364"})

    r = asyncio.run(session_do(stack["url"], {"X-Forwarded-For": "203.0.113.63"}, go2))
    assert json.loads(text_of(r))["keyless"]["answers_left_today"] == 2   # the failed call was given back


def test_health_and_the_host_check(stack):
    import httpx

    r = httpx.get(f"http://127.0.0.1:{stack['port']}/health")
    j = r.json()
    assert r.status_code == 200 and j["version"] == __version__ and j["mode"] == "hosted"
    assert j["keyless"]["per_address_day"] == 3 and j["config_error"] is None
    bad = httpx.post(stack["url"], headers={"Host": "evil.example", "Content-Type": "application/json",
                                            "Accept": "application/json, text/event-stream"},
                     content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}))
    assert bad.status_code in (400, 403, 421)


def test_hosted_mode_will_not_start_with_a_key_in_the_environment(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("PATENTREF_API_KEY", KEY)
    assert server.main(["--http", "--hosted", "--config", str(tmp_path / "none.json")]) == 2
    err = capsys.readouterr().err
    assert "unset PATENTREF_API_KEY" in err and KEY not in err
    monkeypatch.delenv("PATENTREF_API_KEY")
    assert server.main(["--http", "--hosted", "--config", str(tmp_path / "none.json")]) == 2
    assert "cannot read" in capsys.readouterr().err
    assert server.main(["--hosted"]) == 2


def test_new_sessions_are_capped_per_address_and_a_platform_is_not(tmp_path):
    """SessionCap: a POST to /mcp with no Mcp-Session-Id opens a session; one address may open max_new_sessions_per_address
    in session_idle_seconds, then 429; a request in a session, another address and a platform's address go on."""
    import asyncio

    (tmp_path / "h.json").write_text(json.dumps({"max_new_sessions_per_address": 2, "session_idle_seconds": 300,
                                                 "platforms": {"testplat": ["198.51.100.128/25"]},
                                                 "trusted_proxies": ["127.0.0.1/32"], "state_dir": str(tmp_path / "s")}))
    holder = hosted.Holder(str(tmp_path / "h.json"))
    seen, now = [], [1000.0]

    async def inner(scope, receive, send):
        seen.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    cap = server.SessionCap(inner, holder, clock=lambda: now[0])

    def post(xff, sid=None, path="/mcp", method="POST"):
        headers = [(b"x-forwarded-for", xff.encode())] + ([(b"mcp-session-id", sid.encode())] if sid else [])
        out = {}

        async def send(m):
            if m["type"] == "http.response.start":
                out["status"] = m["status"]
                out["headers"] = dict(m["headers"])
            else:
                out["body"] = m.get("body", b"")

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        scope = {"type": "http", "method": method, "path": path, "client": ("127.0.0.1", 5000), "headers": headers}
        asyncio.run(cap(scope, receive, send))
        return out

    a = "203.0.113.7"
    assert [post(a)["status"] for _ in range(2)] == [200, 200]
    third = post(a)
    assert third["status"] == 429 and third["headers"][b"retry-after"] == b"300"
    assert "Too many new MCP sessions from this address" in json.loads(third["body"])["error"]["message"]
    assert post(a, sid="abc")["status"] == 200   # a request in an open session is not a new session
    assert post(a, method="GET")["status"] == 200 and post(a, path="/health")["status"] == 200
    assert post("203.0.113.8")["status"] == 200   # another address
    assert [post("198.51.100.200")["status"] for _ in range(5)] == [200] * 5   # a platform's address: max_sessions alone
    now[0] += 301
    assert post(a)["status"] == 200   # the window has passed


def test_refunds_are_capped_per_subject_and_for_everyone(tmp_path):
    store = hosted.Store(str(tmp_path / "k.sqlite3"))
    day, subj = "2026-12-12", [("a:x", 5), ("all", 1000)]
    for _ in range(3):
        assert store.take(day, subj)[0] is None
    assert store.refund(day, subj, cap=2, all_cap=1000) is True
    assert store.refund(day, subj, cap=2, all_cap=1000) is True
    assert store.refund(day, subj, cap=2, all_cap=1000) is False   # the third refund of the day: the answer stays spent
    n = store._con.execute("SELECT n FROM keyless_counts WHERE day = ? AND subject = 'a:x'", (day,)).fetchone()[0]
    assert n == 1   # three taken, two given back
    other = [("a:y", 5), ("all", 1000)]
    assert store.take(day, other)[0] is None
    assert store.refund(day, other, cap=2, all_cap=2) is False   # every caller's refunds (r:all) at its cap
    assert store.refund(day, other) is True   # no cap: as before


def test_finish_counts_an_unanswered_call_once_its_refunds_are_used_up(tmp_path):
    cfg = cfg_of(keyless={"per_address_day": 9, "refunds_per_day": 1})
    store = hosted.Store(str(tmp_path / "k.sqlite3"))
    c1 = hosted.plan_call(cfg, store, "check_patent_status", True, "", "203.0.113.9", "", ts=1_765_500_000)
    hosted.finish(store, c1, answered=False)   # given back
    c2 = hosted.plan_call(cfg, store, "check_patent_status", True, "", "203.0.113.9", "", ts=1_765_500_000)
    assert c2.left == 8 and c1.refund_cap == 1
    hosted.finish(store, c2, answered=False)   # the refund of the day is used: spent, noted as unanswered
    c3 = hosted.plan_call(cfg, store, "check_patent_status", True, "", "203.0.113.9", "", ts=1_765_500_000)
    assert c3.left == 7   # c1 given back, c2 spent, c3 taken: 2 of 9
    assert store.day_counts(c1.day)["check_patent_status"] == {"unanswered": 1}


def test_the_defaults_of_the_session_and_refund_limits():
    c = hosted.parse({})
    got = (c.max_sessions, c.session_idle_seconds, c.max_new_sessions_per_address, c.refunds_per_day)
    assert got == (4000, 300.0, 20, 10)
    assert [str(n) for n in c.trusted] == ["127.0.0.1/32", "::1/128", "172.17.0.1/32", "172.18.0.0/16"]
    for bad in ({"max_new_sessions_per_address": 0}, {"keyless": {"refunds_per_day": -1}}):
        with pytest.raises(hosted.ConfigError):
            hosted.parse(bad)
