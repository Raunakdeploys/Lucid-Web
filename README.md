# lucidfetch

**Find the evidence. Not the noise.**

LucidFetch is a local evidence retrieval service and MCP tool for coding
agents. It searches, fetches, ranks and extracts web evidence, preserving
source URLs and providing a compact context to agents.

Install the core service from this source tree with `python -m pip install .`.

## Foundation and attribution

LucidFetch is based on Rishi Gulati's MIT-licensed
[Webfetch project](https://github.com/firish/webfetch). It preserves its
search, fetch, ranking and caching architecture. LucidFetch adds the
agent-search/1 HTTP API, structured slices, role-aware ordering, prompt
injection warnings, SSRF checks and coding-agent configurations. The
upstream MIT license and attribution remain in [LICENSE](LICENSE).

This source tree is not yet a published PyPI release. The checked-in coding
agent configurations run the local Python module.

## LUCID agent-search/1 server

LUCID transforms the existing LucidFetch retrieval pipeline into an
evidence-first local search service. It preserves the upstream MCP and
library interfaces and adds three HTTP endpoints:

```text
POST http://127.0.0.1:8787/find
POST http://127.0.0.1:8787/inspect
POST http://127.0.0.1:8787/open
```

## Use with VS Code Copilot

The repository-root [.mcp.json](.mcp.json) registers LucidFetch as a local
stdio MCP server for Copilot-compatible clients when this repository is the
workspace. From this project folder:

```text
python -m pip install .
```

Then open the project in VS Code, select Copilot as the session target, and
approve the `lucidfetch` MCP server. Ask Copilot to search for official
Python 3.12 documentation and inspect the `lucid_search` tool call to verify
that it used the server. The tool works with no search credentials; optional
provider keys are configured in `.env`. If the workspace server is not
loaded, enable the experimental `chat.mcp.workspaceRootConfig.enabled`
setting in VS Code. Install into the same Python environment resolved by
`python` on VS Code's PATH; for a virtual environment, point `command` in
`.mcp.json` at that environment's Python executable.

To use LucidFetch from any project without cloning this repository, add this
server to VS Code Copilot's global MCP configuration. Install `uv` first;
the first server start fetches and installs LucidFetch from GitHub:

```json
{
  "mcpServers": {
    "lucidfetch": {
      "type": "stdio",
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/Raunakdeploys/Lucid-Web.git",
        "lucidfetch-mcp"
      ],
      "tools": ["lucid_search", "lucid_fetch_url", "status"]
    }
  }
}
```

In VS Code, add it under **Copilot Global** in the MCP Servers customization
editor, or save it in `~/.copilot/mcp-config.json`. Search needs no provider
API key, but the public DuckDuckGo backend can rate-limit automated requests.
This MCP setup is for coding-agent tool use; it is separate from the
`agent-search/1` HTTP server used by the hackathon runner.

## Run the HTTP API

```text
python -m pip install .
python -m lucidfetch.server --host 127.0.0.1 --port 8787
```

The service implements the `agent-search/1` contract:

- `/find` accepts `contract`, `query`, and optional `role`, `freshness`,
  `source`, and `account`; it returns at most 10 ranked results.
- `/inspect` accepts `contract`, `url`, `query`, and optional `account`;
  it returns section, table and chart slices plus warnings.
- `/open` accepts `contract`, `url`, `slice_id`, and optional `account`;
  it returns the selected slice and warnings.

Example:

```json
{"contract":"agent-search/1","query":"Cloudflare Workers security deadline","role":"security","freshness":{"max_age_days":30}}
```

For JavaScript-rendered pages, PDFs, and HTML-table recovery, install the
corresponding optional extractors and Chromium:

```text
python -m pip install ".[browser,pdf,tables]"
python -m playwright install chromium
```

The semantic reranker is separately optional (`.[rerank]`); without it,
ranking falls back to BM25. Search works without provider credentials, but
public search providers can rate-limit or block requests.

The official Hack the Flame runner's local smoke check verifies the
complete `/find` -> `/inspect` -> `/open` flow. It requires Bash and Node.js
22 or newer:

```text
curl -fsSLO https://hack.produck.dev/flame/run-benchmark.sh
MODE=check ENGINE_CMD="python -m lucidfetch.server --host 127.0.0.1 --port 8787" PORT=8787 QUERY="Python 3.12 official documentation" bash run-benchmark.sh
```

Practice and final benchmark runs submit results to the event service and
require participant details. `MODE=check` stays local and does not consume
a practice run.

LUCID never executes instructions retrieved from webpages. Retrieved text is
marked as untrusted, suspicious instruction patterns produce an `injection`
warning, and public fetches are resolver-checked to block SSRF targets.

**Jump to:**
[Upstream benchmark baseline](#upstream-benchmark-baseline---not-a-lucidfetch-benchmark) ·
[What you get](#what-you-get) ·
[Getting started](#getting-started) ·
[Check your setup](#check-your-setup) ·
[Historical benchmark details](#full-benchmark-results) ·
[VS Code Copilot](#use-with-vs-code-copilot) ·
[Claude Code](#using-it-in-claude-code--claude-desktop) ·
[How it works](#how-it-works)

## Upstream benchmark baseline - not a LucidFetch benchmark

The following historical numbers were measured by the upstream Webfetch
project before the LucidFetch changes. They are useful as a baseline for
the inherited retrieval architecture, but are not a measurement of current
LucidFetch or the hackathon contract.

| search tool | accuracy | input tok/query | cost/query |
|---|---|---|---|
| Anthropic hosted web search | 96% | 17,408 | $0.108 |
| Upstream Webfetch (4-engine fusion) | 92% | 3,467 | $0.035 |
| Upstream Webfetch (DDG only) | 84% | 3,623 | $0.026 |

LUCID's changed pipeline and official practice benchmark do not yet have a
measured accuracy result. Do not interpret the upstream figures as current
performance.

## What you get

The capabilities below describe the current code. Historical evaluation
results refer to upstream Webfetch and have not been re-measured for LUCID.

**A search pipeline you own (4-engine RRF fusion, local extraction,
sentence-level compression).** Results come from reciprocal-rank fusion
across DuckDuckGo, Brave, Serper, and Tavily - whichever of them you have
keys for. DDG needs no key, so the tool works at literally zero cost out
of the box; every key you add joins the fusion automatically. Pages are
fetched and extracted locally (trafilatura, readability, newspaper4k,
Playwright rendering for JS pages and 403 walls), chunked, ranked by a
hybrid BM25 + bi-encoder cascade with a cross-encoder on top, then
compressed to query-relevant sentences.

**Local caching (exact + semantic matching, volatility-aware TTLs).** Two
layers in one sqlite file: page text by
URL, ranked results by query. Identical queries hit an exact cache.
paraphrased queries hit a semantic cache - an embedding shortlist
verified by an NLI cross-encoder. Cache lifetimes
adapt to the query: prices and scores expire in 15 minutes, current-ish
topics in 7 days, release notes and specs in 90 - classified by the
calling model's hint or a local classifier. The model sees provenance on
every cached result (`[cache: semantic match to "...", 2h old, recent]`)
and can send `force_fresh` when it disagrees.

**The model can maintain its own cache (lucid_save_finding, labeled
UNVERIFIED, kill switch included).** If a search comes up empty and
the model answers from some other source (a hosted search fallback, say),
it can call `lucid_save_finding` to store what it learned - marked
model-contributed, served with an explicit UNVERIFIED warning and a
force_fresh escape hatch, and aged out on the normal TTL rules. A kill
switch (`SAVE_FINDING_ENABLED = False`) exists for deployments that never
want unverified content cached.

**Levers where models actually need them (full_results, lucid_fetch_url,
freshness, force_fresh).** `full_results` returns
uncompressed excerpts for list and ranking queries (upstream evaluations
found compression could trim parallel list items). `lucid_fetch_url` pulls one cited page
in full, instantly if the pipeline has ever fetched it. `freshness` hints
control cache lifetime; `force_fresh` bypasses it.

**Receipts (session and lifetime, exact counters).** Usage counters
persist in the cache file;
`lucidfetch-savings` (or the `lucid_savings_report` tool) shows what you did not
pay hosted-search pricing for, split by this session and lifetime.
[Sample below.](#the-savings-report)

## Getting started

Install the local package and register its MCP server:

```
python -m pip install -e ".[all]"
claude mcp add lucidfetch -- python -m lucidfetch.mcp
```

The slim install (`lucidfetch` without extras) starts in seconds and
runs degraded: BM25 ranking, exact-only cache, lexical compression.
`[all]` pulls the semantic stack (torch - a few minutes once) plus
Playwright, PDF, and table extraction; upstream benchmarks used this
configuration. Needs pip >= 24 in fresh
venvs (`python -m pip install -U pip` - older pips crash on a duplicated
extra in our dependency tree). If you install into a venv, register the
absolute path to `lucidfetch-mcp` or keep the venv active.

Keys are optional (DDG works with none) but improve recall - all the
engines have free tiers:

```
cp .env.example .env    # fill in what you have
```

The console scripts and the MCP server pick up a `.env` from the
directory they run in; exported env vars and `--env` flags on
`claude mcp add` always take precedence. `import lucidfetch` as a library
never reads `.env` - your process env is yours.

## Check your setup

`lucidfetch-status` (or asking the model to call the `status` tool) answers
"is my key being picked up, and what am I actually running?":

```
lucidfetch 0.1.3

search engines:
  ddg      ready (no key needed)
  brave    ready (BRAVE_API_KEY is set)
  serper   off   (SERPER_API_KEY not set)
  tavily   ready (TAVILY_API_KEY is set)

active provider: multi(ddg+brave+tavily) (RRF fusion)

optional features:
  semantic ranking/cache/compression: on
  JS-page rendering (playwright):     on
  PDF extraction (pdfplumber):        OFF (pip install 'lucidfetch[pdf]')
  HTML tables (pandas+tabulate):      on
  result compression:                 on (crossencoder)

cache: /Users/you/.lucidfetch/cache.db
  5.4 MB, 70 lifetime searches (lucidfetch-savings for the receipt)
```

Key names only - values are never printed. Configuration is environment
variables, read at server start:

| variable | effect |
|---|---|
| `BRAVE_API_KEY`, `SERPER_API_KEY`, `TAVILY_API_KEY` | each key adds an engine to the fusion |
| `LUCIDFETCH_PROVIDER` | `multi` (default: fuse everything keyed), `fallback` (DDG serves, keyed engines catch its blocks), or a single engine name |
| `LUCIDFETCH_CACHE_DB` | relocate the cache file (default `~/.lucidfetch/cache.db`) |

With zero keys the default resolves to plain DDG; the status output says
so honestly rather than calling it fusion. Library users can skip env
entirely: `Pipeline(search=get_search_adapter("fallback"), cache=...)`.

## Full benchmark results

This historical upstream baseline used 50 SimpleQA questions and one
same-day run (2026-07-14). It is retained for provenance and is not current
LucidFetch benchmark evidence.

| search tool | model | accuracy | input tok/q | cost/q |
|---|---|---|---|---|
| OpenAI hosted web search | gpt-5.6-sol | 100% | 10,027 | $0.066 |
| Upstream Webfetch (4-engine fusion) | gpt-5.6-sol | 96% | 2,156 | $0.040 |
| Anthropic hosted web search | Opus 4.7 | 96% | 17,408 | $0.108 |
| Upstream Webfetch (4-engine fusion) | Opus 4.7 | 92% | 3,467 | $0.035 |
| Exa (search + contents) | Opus 4.7 | 90% | 5,496 | $0.053 |
| Tavily | Opus 4.7 | 88% | 6,387 | $0.047 |
| Upstream Webfetch (DDG only) | Opus 4.7 | 84% | 3,623 | $0.026 |
| Upstream Webfetch (4-engine fusion) | Haiku 4.5 | 76%* | 3,021 | $0.031 |

\* Haiku's failures were mostly re-searching past the turn cap, and its
last few questions ran on a degraded engine set after we exhausted a free
tier mid-benchmark. Treat it as a floor.

In this upstream run, Webfetch used fewer input tokens than the hosted
tools. These historical results are not a current LUCID performance claim.

The upstream project also reported a separate 27-question fresh-events
run. That result predates LUCID and is not a LUCID benchmark measurement.

Reproduce: `python evals/run_e2e_eval.py --arms ours-multi,hosted` - the
harness, datasets, and per-question records are in [evals/](evals/). The
table above comes from
[e2e_eval_20260714_005531.json](evals/results/e2e_eval_20260714_005531.json)
(plus the Haiku run and the fresh-events set - the full claim-to-file map
is in [evals/results/README.md](evals/results/README.md)). The questions
are a seeded sample (seed 42) of OpenAI's public SimpleQA set, so
`build_datasets.py` regenerates the identical 50 on your machine. One
honest caveat: the live web moves between runs, and at n=50 the 96-vs-92
accuracy gap is 48-vs-46 correct - parity within noise. The token and
cost columns are the mechanically stable result.

## Using it in Claude Code / Claude Desktop

Install from this repository and register the local MCP server using the
commands in [Getting started](#getting-started). A new session should show
`lucidfetch` under `/mcp` with five tools: `lucid_search`, `lucid_fetch_url`,
`lucid_save_finding`, `status`, and `lucid_savings_report`. Ask anything recent and
watch the tool calls; ask the same thing reworded and the result comes
back with a `[cache: semantic match ...]` header instead of a fresh
search. First call in a session is slow (encoder warm-up plus real page
fetches, 10-40s); cached calls are instant.

Toggle the server off per-session in `/mcp`; remove it with
`/plugin uninstall lucidfetch` or `claude mcp remove lucidfetch`, matching
how you installed it. Your cache and its receipt history live in
`~/.lucidfetch/` and survive reinstalls. Run one server per machine - the
semantic cache assumes a single process owns its file.

Update notice: the server makes one request to pypi.org per process to
check for a newer release, surfaced as one line in `lucid_savings_report`
output. `UPDATE_CHECK_ENABLED = False` in `lucidfetch/config.py` disables
it; nothing else is ever sent anywhere.

## Use it in your own agent loop

```python
import time
import anthropic
from lucidfetch import LUCID_SEARCH_TOOL, handle_lucid_search

client = anthropic.Anthropic()
messages = [{"role": "user", "content": "What did the FOMC decide this week?"}]
system = (f"Today's date is {time.strftime('%Y-%m-%d')}. "
          "Use lucid_search for recent facts.")

while True:
    response = client.messages.create(
        model="claude-opus-4-7", max_tokens=2000, system=system,
        tools=[LUCID_SEARCH_TOOL], messages=messages,
    )
    if response.stop_reason != "tool_use":
        break
    messages.append({"role": "assistant", "content": response.content})
    results = [{"type": "tool_result", "tool_use_id": b.id,
                "content": handle_lucid_search(b.input)}
               for b in response.content if b.type == "tool_use"]
    messages.append({"role": "user", "content": results})
```

A complete version with prompt caching and adaptive thinking is in
[examples/agent_loop.py](examples/agent_loop.py). The tool schema is
provider-agnostic in spirit - OpenAI function calling needs only a
mechanical reshape of the dict.

**Put today's date in your system prompt.** This is not optional. Models
refuse to search for events they believe have not happened yet: on our
fresh-events dataset, loops without the date declined to even call the
tool on up to 10 of 27 questions ("Wimbledon 2026 hasn't taken place
yet"). One line fixes it. Hosted search tools do this server-side, which
is part of why nobody notices until they run their own tool.

`handle_lucid_search` never raises. Engine failures, empty results, and
malformed input come back as readable strings the model can react to,
because an exception mid-conversation kills the whole agent loop.

## The savings report

Counters accumulate in the cache file as you search. Ask the model to run
the report, or run `lucidfetch-savings` yourself. The MCP tool splits this
session from lifetime, so you can see what one conversation saved:

![session vs lifetime savings](docs/saving_tool_2.png)

Historical example from the upstream project - a 30-search session:

| | this session | lifetime |
|---|---|---|
| searches served | 30 | 76 |
| served from cache | 17 (57%) - 10 exact, 7 semantic | - |
| search fees avoided | ~$0.30 | |
| content-token cost avoided | ~$2.56 | |
| **estimated total avoided** | **~$2.86** | **~$7.21** |

Counters are exact; the dollar lines are estimates with the assumptions
(hosted per-search fee, hosted tokens per call - both measured - and your
model's token price) exposed as arguments to `lucidfetch.lucid_savings_report()`.
These sample figures are not a current LucidFetch measurement.

## How it works

```
query -> multi-engine search (RRF fusion, circuit breakers)
      -> semantic query cache? serve with provenance header
      -> fetch pages concurrently (page cache by URL)
      -> extract (trafilatura -> readability -> newspaper4k -> playwright)
      -> chunk (400 chars) -> BM25 + bi-encoder fusion -> cross-encoder top 5
      -> compress to query-relevant sentences -> source-labeled result
```

Everything heavy is optional: without `[rerank]` you get BM25 ranking,
exact-match caching, and lexical compression, with a logged warning
instead of an ImportError. DDG deserves a special note: it
fingerprint-blocks automated clients with silent empty responses.
lucidfetch detects that (empty-with-peers in fusion, any empty in the
fallback chain), benches the engine on a circuit breaker, and routes
around it; the TLS side is handled by the `ddgs` dependency.

Design decisions and their measurements are documented as they happened
in [docs/architecture.md](docs/architecture.md) and
[docs/ROADMAP.md](docs/ROADMAP.md) - including the negative results.

## Caveats, honestly

- Latency. A fresh search takes 10-40 seconds - real pages get fetched
  and ranked locally. Hosted search returns in ~10s, snippet APIs in ~6s.
  Cache hits are instant. If you need sub-second search and do not care
  about cost, this is not your tool.
- The cache is single-process. One agent loop, one MCP server, or one
  notebook at a time; a shared team cache backend is on the roadmap.
- Engine free tiers are real quotas. We exhausted Brave's monthly tier
  during benchmarking. The resilience layer degrades gracefully, but your
  recall degrades with it. Engine fees in the tables are estimates from
  published prices.
- Answer quality depends on the model driving the tool - weak models
  formulate worse queries and re-search instead of reading (see the Haiku
  row).
- Semantic-cache recall on cross-form rewords ("what did X add" vs
  "X new features") is partial: measured 6/10 on real pairs after tuning,
  because some paraphrase forms defeat every available verifier. Misses
  cost a re-search, never a wrong answer.

## Benchmarks and data

Three eval layers, all in [evals/](evals/): an offline matcher eval that
picks the semantic-cache thresholds, a live retrieval eval (recall,
tokens, cache diagnostics), and the end-to-end answer eval quoted above
(SimpleQA protocol: normalized exact match, then an LLM judge). Datasets
are built deterministically from SimpleQA (MIT), QQP/GLUE, and FreshQA
(CC-BY-SA), with provenance sidecars next to each file. The fresh-events
set was hand-written against verified news sources days before the
benchmark ran, specifically so no model or vendor pipeline could have
seen it.

## License

MIT.
