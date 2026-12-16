# Changelog

## 0.7.0 (2026-12-12)

- Hosted mode, `patentref-mcp --http --hosted --config FILE`: the server PatentRef runs at https://patentref.io/mcp. Each request brings its own key, in the `X-Api-Key` header or as `Authorization: Bearer` followed by the key; the server holds no key of its own and will not start while `PATENTREF_API_KEY` is set. Without a key, check_patent_status, similar_patents and search_patents (10 rows at most) answer a few times a day on a small keyless allowance, counted per client address, and per MCP session for the addresses of the Claude and ChatGPT platforms, under a cap a day per platform and one for everyone; past a limit the tool's error says which limit and where to get a free key. The numbers are in the config file, which the server reads again when it changes. One address may open at most 20 new MCP sessions in 300 seconds (a platform's addresses excepted; 4,000 sessions in all), and a keyless call the API did not answer is given back at most 10 times a day per address or platform session. `GET /health` answers the version and the allowance in force.
- Every answer carries `data_version` (the API's `X-Data-Version` header, when the body does not name it) and, on each patent in it, `record_url`: its record page, https://patentref.io/p/<patent_id>/ (with `PATENTREF_BASE`, that host). search_patents adds `patent_id` to the fields it asks for when `f` leaves it out, so that each row names its patent. The instructions ask an agent to cite both.
- The server names its website (https://patentref.io/agents/) and its icon (https://patentref.io/brand/logo.png) in serverInfo, with an MCP SDK that takes them.
- server.json lists the hosted endpoint as a remote (streamable HTTP, https://patentref.io/mcp, an optional `X-Api-Key` header) beside the PyPI package.
- No tool or argument was renamed or removed, and each tool sends the same request to the API as in 0.6.1 (search_patents asks for `patent_id` too when `f` leaves it out).

## 0.6.1 (2026-12-01)

- The 19 tools send the key only in the `X-Api-Key` header: a call whose arguments hold the key, in any letter case (for example a patent number that is the key), is not sent, and an API error or answer that names the key has it replaced by `[API key]`, as run_plan does since 0.6.0.
- search_api's answer stops at 30,000 characters, counted as the text an MCP client gets (the MCP SDK's indented JSON). 0.6.0 counted compact JSON, so an answer could reach about 32,000 characters, and one operation with thousands of parameters was never cut. The matches at the bottom are dropped before the others, then the parameters of the last match left (`params_cut` says how many); `cut` says that the answer was cut. The tag list of an empty query is cut the same way.
- A damaged cache meta file (a fetch time that is not a number of seconds, such as NaN, 1e300, a whole number of hundreds of digits or a text, or an ETag or Last-Modified that is not one line of text) no longer makes search_api fail: the spec is fetched again, and an ETag or Last-Modified that cannot be sent is left out.
- run_plan's description names its limits, 40,000 characters of answer and 120 seconds, as the README does, and search_api's names its 30,000 characters. Counted with tiktoken (cl100k_base), the plan mode tool list went from 412 tokens to 436, so a plan mode session (tool list plus instructions) costs 623 tokens where 0.6.0 cost 599; the 19 tools and both sets of instructions are unchanged (4,756 and 199, 4,955 per session; 187 in plan mode).
- No tool or argument was renamed or removed, and each tool sends the same request to the API as in 0.6.0.

## 0.6.0 (2026-11-28)

- Plan mode, switched on by `PATENTREF_MCP_MODE=plan`: two tools in place of the 19. search_api finds operations in the PatentRef OpenAPI spec (https://patentref.io/openapi.json) and returns them compact: method, path, summary, each parameter with its type, and a short shape of the answer. run_plan sends up to 20 GET requests to `/api/v1/` paths, in order, with the key in the `X-Api-Key` header, and returns one compact result per step: its status, its rows cut to the fields asked for, the cursor of the next page, or the API's error as its problem details. A step can follow up to 5 pages (through `next_after`, or the values of the `s` sort fields of the last row) and cap its rows with `max_items`; run_plan's input schema gives the shape of a step. When rows are cut, `items_cut` says how many and `next` still gives a cursor where the list has one.
- run_plan sends only GET, only to the API's host and only under `/api/v1/`; it follows a redirect only to the same scheme, host and port and to a path that meets the rules of a step's path, refuses a step that is a URL or names a host, reads at most 5,000,000 bytes of one answer, cuts an API error over 2,000 characters to its main fields, stops a plan after 120 seconds or when its answer reaches 40,000 characters, and stops it on a 403 or 429. Each HTTP request it sends is one request of the key's allowance.
- The key goes only in the `X-Api-Key` header: run_plan refuses a step that holds the key anywhere (its path, a parameter name or value, `fields`) before any request, and puts `[API key]` in its place in any answer or error that names it. The plan tools check their own arguments, so that no refusal quotes the call back.
- search_api keeps a copy of the spec in the user's cache folder (`PATENTREF_MCP_CACHE` names another) and renews it after a day, with the ETag when the server sends one; when neither the cache nor the API can be read it uses the copy bundled in the package, the openapi.json of API 1.26.0.
- A shorter tool list in the default mode. The sentence on the key, its allowance and the errors passed on, which ended all 19 descriptions, is in the server's instructions once; each description keeps a short note on whether the tool needs `PATENTREF_API_KEY`. The lines naming the tool to use instead, the argument descriptions and the instructions are shorter, and the input and output schemas no longer carry the titles pydantic writes into them. Counted with tiktoken (cl100k_base), the tool list went from 7,129 tokens to 4,756 and the instructions from 423 to 199; in plan mode the tool list is 412 tokens and the instructions 187. The README gives the method and the o200k_base counts.
- No tool or argument was renamed or removed. Each of the 19 tools sends the same request to the API as in 0.5.0, and their input schemas are those of 0.5.0 apart from their text.
- README: plan mode, the token counts, and how to point Cloudflare's Code Mode SDK and goose at the spec.

## 0.5.0 (2026-11-24)

- Four new tools for S1-D, the structure layer of the PatentRef API (experimental): get_patent_units (GET /api/v1/structure/units/<patent_id>/: the parts a patent's claims name and the problem it states, each with a locator), get_same_part_links (GET /api/v1/structure/relations/<patent_id>/ with rel=names_same_part: the patents whose claims name the same parts, ranked, paged with after), locate_text (GET /api/v1/structure/locate/: the text at one locator) and search_units (GET /api/v1/structure/units/ with q, f, s and o: units across patents in the PatentsView grammar). Each strips a leading US from patent_id, as the other tools do; get_same_part_links moves size into 1 to 100 (20 by default) and search_units into 1 to 100 (25 by default).
- The server's instructions name the S1-D tools and how to read their answers: quote the text at the locator; a stated unit is the patent's own sentence or clause found by a named cue rule; a names_same_part link says only that both patents' claims name these part words; none_found means the rules found no such sentence, not that the patent has none.
- The S1-D endpoints answer from PatentRef API 1.24.0 on; against an earlier API the four tools pass on its 404.
- No tool or argument was renamed or removed, and each of the 15 tools of 0.4.1 sends the same request to the API as before.

## 0.4.1 (2026-11-11)

- Tool descriptions rewritten. Each one now starts with what the tool does, says when to use it and which tool to use instead, and ends with how it behaves: read only, whether it needs PATENTREF_API_KEY, the allowance of a free key (1,000 requests a month), and the API errors it passes on.
- Every argument has a description in the input schema. office, from_office and to_office list their codes (US, EP, CN, JP, KR, AU, PCT) and accept lower case; a code outside that list is refused before any request is sent, where 0.4.0 sent it and the API answered 400.
- Every tool has a title and the MCP annotations readOnlyHint, idempotentHint and openWorldHint (true) and destructiveHint (false).
- The server reports its own version (0.4.1) in serverInfo, where 0.4.0 reported the MCP SDK's version; `patentref-mcp --version` prints it.
- README: a plain opening, the Glama score badge, and how the server runs: on your own machine, over stdio by default, with `--http` serving streamable HTTP from that machine.
- The repository has tests, a CI workflow (lint, tests on Python 3.10 to 3.14, a build check), CodeQL code scanning and Dependabot updates for pip and GitHub Actions.
- pydantic is listed as a dependency; the server imports it, and mcp already required it.
- No tool or argument was renamed or removed, and each tool sends the same request to the API as in 0.4.0.

## 0.4.0 (2026-11-05)

- Published on PyPI and listed in the official MCP Registry as io.github.patentref/patentref-mcp: 15 tools over stdio or streamable HTTP (check_patent_status, search_patents, similar_patents, get_claim_tree, get_patent_brief, the eight rules tools, build_facts and search_disclosures), MIT license.
