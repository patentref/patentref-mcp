"""End-to-end smoke test over stdio: starts the server as a child process, speaks MCP to it (initialize,
tools/list, check_patent_status, similar_patents; in plan mode search_api and run_plan) and prints the
transcript. The key comes from the environment and never appears in the output; with --http it goes in the X-Api-Key
header (https://patentref.io/mcp with no key answers on its keyless allowance).

  python3 -m patentref_mcp.smoke 10000364 [--http http://127.0.0.1:8787/mcp]
"""
import asyncio
import json
import os
import sys


def _trim(obj, n=1200):
    s = json.dumps(obj, indent=1, default=str)
    return s if len(s) <= n else s[:n] + f"\n... ({len(s)} chars)"


async def run_stdio(pid):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "patentref_mcp.server"], env=dict(os.environ))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await _drive(session, pid, "stdio")


async def run_http(pid, url):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    key = os.environ.get("PATENTREF_API_KEY", "").strip()   # a hosted endpoint takes it in X-Api-Key; none: the keyless allowance
    async with streamablehttp_client(url, headers={"X-Api-Key": key} if key else None) as (read, write, _):
        async with ClientSession(read, write) as session:
            await _drive(session, pid, "streamable-http " + url)


async def _drive(session, pid, transport):
    init = await session.initialize()
    print(f"[{transport}] initialize -> server {init.serverInfo.name} {init.serverInfo.version}, protocol {init.protocolVersion}")
    tools = await session.list_tools()
    names = [t.name for t in tools.tools]
    print(f"[{transport}] tools/list -> {names}")
    calls = (("check_patent_status", {"patent_id": pid}),
             ("similar_patents", {"text": "coherent ladar using intra-pixel quadrature detection", "n": 3}))
    if "run_plan" in names:   # plan mode (PATENTREF_MCP_MODE=plan)
        calls = (("search_api", {"query": "patent status", "limit": 2}),
                 ("run_plan", {"steps": [{"path": f"/api/v1/lapse/status/{pid}/"}]}))
    for name, args in calls:
        res = await session.call_tool(name, args)
        print(f"[{transport}] tools/call {name} {json.dumps(args)} -> isError={res.isError}")
        for c in res.content:
            text = getattr(c, "text", None)
            if text:
                try:
                    print(_trim(json.loads(text)))
                except ValueError:
                    print(text[:1200])


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    pid = "10000364"
    url = None
    while argv:
        a = argv.pop(0)
        if a == "--http":
            url = argv.pop(0)
        else:
            pid = a
    if url:
        asyncio.run(run_http(pid, url))
    else:
        asyncio.run(run_stdio(pid))


if __name__ == "__main__":
    main()
