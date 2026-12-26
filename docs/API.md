# LUCID agent-search/1 API

The server listens at `127.0.0.1:8787` by default.

## POST /find

```json
{
  "contract": "agent-search/1",
  "query": "Cloudflare Workers security deadline",
  "role": "security",
  "freshness": { "max_age_days": 30 },
  "account": null
}
```

Returns up to 10 results. Each result contains `url`, `title`, `date`, `trust`
(0-1), and `why` (maximum 300 characters).
The response contains a `results` array. `freshness` may be `null` or an
object with a positive integer `max_age_days`. An optional `source` object
may provide a public `search_url`; LUCID adds the query as a `q` parameter,
or substitutes it into a `{query}`, `{q}`, `{search}`, or `%s` placeholder.
It reads HTML, JSON, RSS, or Atom results and follows bounded same-host
pagination before running the results through the retrieval pipeline.
`role` is a string or `null`; it adds role-relevant search terms and provides
a small ranking adjustment, but does not change the truth of a claim.

The HTTP endpoint uses BM25 for its bounded ranking stage rather than loading
optional semantic models during a request. If that stage exceeds the internal
12-second `/find` deadline after the search provider has returned candidates,
the endpoint returns the candidates it has already received. This deadline
fallback cannot help if the search provider itself has not returned.

`account` may be omitted or set to `null`; otherwise it must contain exactly
four string fields: `username`, `password`, `login_url`, and `cookie`.
Credentials and cookies are used only for `*.sites.hack.produck.dev` test-site
HTTPS hosts, are never logged, and cause shared page/query caches to be bypassed.
Credentials are not sent to ordinary search or result hosts. Account-backed
inspections receive unique slice IDs so separate account responses cannot
overwrite one another in the local slice store.

`date` is `null` unless the retrieved evidence explicitly labels a source
date such as a publication or modification date. The API does not
substitute a crawl time or an effective date. `trust` is a transparent
domain heuristic, not a calibrated probability.

## POST /inspect

```json
{
  "contract": "agent-search/1",
  "url": "https://example.com/page",
  "query": "security deadline",
  "account": null
}
```

Returns `outline` and `warnings`. The outline contains at most 200 slices,
each with `slice_id`, `kind`, `title`, and `tokens`.
Slices with stronger lexical matches to `query` are listed first; ties keep
their page order. Each slice's opened content is a query-focused extractive
passage: relevant sentences or table rows, with table headers retained.
Unheaded text remains page content rather than being guessed to be a heading.
Slice IDs include the query so IDs from different inspections do not collide.

## POST /open

```json
{
  "contract": "agent-search/1",
  "url": "https://example.com/page",
  "slice_id": "section-0123456789abcdef",
  "account": null
}
```

Returns `slice_id`, `kind`, `content`, `date`, and `warnings`.

Successful responses contain only the fields listed for that endpoint; the
contract identifier is required on requests, not repeated in responses.

## Warning codes

- `login_required`
- `not_found`
- `outdated`
- `injection`
- `partial`
- `other`

## Error codes

- `unsupported`
- `blocked`
- `not_found`
- `internal`

Response limits are 64 KiB for `/find`, 64 KiB for `/inspect`, and 256 KiB
for `/open`. The current server uses a 16-second `/inspect` timeout for
ordinary pages and 60 seconds for direct PDF sources, both within the
contract's 20- and 60-second ceilings. `/find` has a 12-second internal
deadline.

## Install and run

From a source checkout, `python -m pip install .` installs the core API and
keyless search provider. Start it with:

```text
python -m lucidfetch.server --host 127.0.0.1 --port 8787
```

JavaScript rendering, PDF extraction, and HTML-table recovery require
`python -m pip install ".[browser,pdf,tables]"` and
`python -m playwright install chromium`. The optional semantic ranker is
installed separately with `python -m pip install ".[rerank]"`.
