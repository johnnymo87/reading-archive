---
name: operating-reading-archive
description: Use when the reading archive's sync fails (sync is manual until the T5 timer lands), `ra status` shows MISSING/GAP/DROPPED/GAVE UP lines, a parser change needs to reach existing documents, a new Substack source is to be added, or the archive's data or credentials need recovering.
---

# Operating the Reading Archive

```bash
cd ~/projects/reading-archive
RA="uv run ra"
$RA status                      # coverage per source; check the summary counts AND every extra line
$RA sync [--source zvi|acx|yglesias|email] [--limit N] [--retry-failed] [--reprocess-email]
$RA rederive                    # rebuild Substack docs from raw/ JSON with current parser (offline)
$RA reindex                     # rebuild index.sqlite3 from docs/ (full rebuild)
```

## How data flows

- **Substack (zvi, acx, yglesias):** `sitemap.xml` gives the list of posts that should exist;
  `/api/v1/posts/<slug>` fetches each one, at most 1 request a second. The raw JSON is kept in
  `raw/substack/<source>/<post_id>.json`. Paid posts come back empty (ACX) or as a ~5 KB
  **teaser** (Slow Boring); both are stored as `paywalled` and never overwrite text that
  arrived by email.
- **Email (levine, yglesias, acx):** my-podcasts' R2 `inbox/raw/*.eml`, classified by the
  ingest worker's `route_tag` metadata, plus `/persist/reading-archive/inbox-eml/*.eml`
  (Gmail downloads, keyed by content hash). Raw copies are in `raw/email/<source>/`.
  Substack emails share the API key `substack:<publication_id>:<post_id>`, so a paid email fills the
  paywalled document.
- **Truth order:** `raw/substack/` > `docs/` > `index.sqlite3`; `rederive` then `reindex`
  rebuild downstream. For email, the truth is R2 `inbox/raw` and `inbox-eml/` (what
  `--reprocess-email` re-reads); `raw/email/` is a backup copy that no command replays.

## Reading `ra status`

| Line | Meaning | Do |
|---|---|---|
| `N failing` (summary count) / `MISSING: slugs` | every slug whose fetch errored, including given-up ones | those not also under GAVE UP retry on the next sync |
| `GAVE UP after retries` | 3 failures; never retried automatically | check one by hand (`curl <base>/api/v1/posts/<slug>`), then `ra sync --retry-failed` |
| `N not yet fetched` (summary count) | sitemap slugs not attempted (a `--limit` run, or a run cut short) | `ra sync` |
| `DROPPED from sitemap` / `SITEMAP SHRANK` | posts deleted or unlisted upstream | look; the archived copy is kept |
| `GAP:` (levine only) | no issues for longer than usual | Levine takes breaks; check R2 before worrying |
| `sitemap never fetched` | source never synced | `ra sync --source <name>` |

A sync that is cut short by 429s or 5 consecutive failures prints `STOPPED EARLY (blocked)` and
charges no further retry attempts. Re-run it later.

## After changing a parser

- `substack.post_to_document`: run `ra rederive`.
- `substack.html_to_markdown` (shared by both paths): `ra rederive` **and**
  `ra sync --source email --reprocess-email`.
- `emails.py`: run `ra sync --source email --reprocess-email`. If an email now maps to a
  different key, the old key's document is deleted, but only if it came from email and no other
  email produces that key. An email that is now skipped deletes nothing.
- `sections.py`, `searchable_text` or the FTS schema/tokenizer: `ra reindex` (it drops and
  recreates the tables).

## Adding a Substack source

1. Add `SubstackSource("<name>", "https://<host>")` to `SOURCES` in `src/reading_archive/substack.py`.
2. For its paid emails in R2, add its route tag to `ROUTE_SOURCES` in `emails.py`. Only R2 emails
   carry a tag, and my-podcasts' ingest worker must already emit it. For Gmail drops into
   `inbox-eml/`, add its `publication_id` to `PUBLICATION_SOURCES` (and a sender hint to
   `SENDER_SOURCES`).
3. Add it to the source list in `searching-reading-archive`, update the test that pins
   `SOURCES`, open a PR, and after merge run `ra sync --source <name>`
   (a backfill runs at about 1.4 s per post).

## Safety

- Never create `/persist/reading-archive` or its `.archive-root` sentinel anywhere else. The
  sentinel is what stops a run against an unmounted `/persist`.
- One `ra sync` at a time (it takes `.sync.lock`; a second one exits 0 with a message).
- The R2 credentials (`secrets/r2ro_*`) are **read-only** for the `my-podcasts` bucket. Never
  swap in my-podcasts' read-write keys.
