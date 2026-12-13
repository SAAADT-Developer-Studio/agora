# News Scraper and Clusterer

- Fetches RSS feeds of multiple news providers
- Fetches their content
- Generates the embeddings for the articles
- Does HDBSCAN clustering on the window of last X articles
- Generates Cluster Titles with an LLM

Setup, tests, run, migrations, and scripts are documented in the [repo README](../README.md). Run them from the repo root (`make scraper`, `make test`, `make run`, `make migrate`, …).

### Wikimedia cluster images

`cluster_v2.wiki_image_urls` is positionally paired with
`cluster_v2.wiki_image_metadata`. A consumer that displays an image must also use the matching
metadata record. For CC BY and CC BY-SA images, render the stored `attribution` and link to both
`source_url` (Wikimedia Commons) and `license_url`; use `attribution_url` when it is present. If the
image is cropped or otherwise changed, the UI must also say so. Do not display an
attribution-required image from `wiki_image_urls` alone.

### Failed requests and blocked sources

Feed and article requests go through `app/providers/fetch_guard.py`, which keeps per-host state
for the life of the process:

- Timeouts, connection errors and 5xx are retried twice in the same cycle. A host that still
  fails logs a warning; three failed cycles in a row log an error.
- HTTP 429 pauses the host for its `Retry-After` (10 min to 2 h) and logs one warning.
- HTTP 401/403/451 usually means Cloudflare is blocking the server's datacenter IP (seen on
  `sta.si`, `primorske.si`, `nova24tv.si` articles). The host is paused for 30 min, doubling up to
  6 h, with one warning when it starts and one a day while it lasts. Articles whose page is blocked
  are still analyzed from their RSS title and summary.

Optional settings (all blank by default, comma-separated provider keys):

| Variable | Effect |
| --- | --- |
| `SCRAPER_DISABLED_PROVIDERS` | Skip these providers entirely. |
| `SCRAPER_PROXY_URL` | HTTP(S) proxy URL, may include credentials. Never logged. |
| `SCRAPER_PROXY_PROVIDERS` | Providers whose feed and article requests use the proxy. |

In production, set `SCRAPER_DISABLED_PROVIDERS` / `SCRAPER_PROXY_PROVIDERS` as GitHub Actions
variables and `SCRAPER_PROXY_URL` as a secret, then redeploy.

### Adding a new provider

Instructions for adding a new provider are [here](./app/providers/README.md)
