# LUCID agent-search/1 API

The server listens at `127.0.0.1:8787` by default.

## POST /find

```json
{
  "contract": "agent-search/1",
  "query": "Cloudflare Workers security deadline",
  "role": "security",
  "freshness": "recent",
  "source": null,
  "account": null
}
```

Returns up to 10 results. Each result contains `url`, `title`, `date`, `trust`
(0-1), and `why` (maximum 300 characters).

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
their page order. Unheaded text remains page content rather than being
guessed to be a heading.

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
for `/open`. Normal upstream timeout is 20 seconds; large sources may use 60
seconds.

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
