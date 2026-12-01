---
name: operating-reading-archive
description: Use when a reading-archive alert arrives ("reading-archive (devbox): ..." or "reading-archive needs attention"), the scheduled sync (`reading-archive-sync` user timer on devbox) fails, `ra status` shows MISSING/GAP/DROPPED/GAVE UP lines, a parser change needs to reach existing documents, a new Substack source is to be added, or the archive's data or credentials need recovering.
---

# Operating the Reading Archive

```bash
cd ~/projects/reading-archive
RA="uv run ra"
$RA status                      # coverage per source; check the summary counts AND every extra line
$RA sync [--source zvi|acx|yglesias|email] [--limit N] [--retry-failed] [--reprocess-email]
$RA rederive                    # rebuild Substack docs from raw/ JSON with current parser (offline)
$RA reindex                     # rebuild index.sqlite3 from docs/ (full rebuild)
$RA status --check [--json]     # problems due for an alert; exit 1 if any (marks nothing)
$RA status --ack ID...          # mark problems reported (the timer does this after delivery)
$RA backup [--no-push]          # commit docs/ and push it to johnnymo87/reading-archive-docs
```

## The scheduled job

`reading-archive-sync.timer` (home-manager user unit, defined in workstation
`users/dev/reading-archive.nix`) fires at 05:00 and 21:00 America/New_York (`Persistent=true`,
`MemoryMax=1G`). It runs from the `main` checkout at `~/projects/reading-archive`, so **merging
to main and `git pull` there is the deploy**. Each run:

1. `ra sync`. Exit 0 or 1 is normal (1 = some source had errors, which `--check` reports once
   they matter); 2 (refused) or 3 (crashed) alerts at once with the output tail.
2. `ra backup`. A failing push is not alerted here; `--check` reports `backup: docs/ has not
   been pushed` after 3 days.
3. `ra status --check --json`: the due problems become one pigeon alert, and only once pigeon
   accepted it does the job run `ra status --ack <ids>`. A missing sentinel alerts and stops
   the run; a killed run or an undelivered alert fails the unit, whose `OnFailure` sends one
   more alert.

`ra status --check` by hand is safe: it marks nothing as reported. Don't `--ack` by hand
unless you have dealt with the problem.

```bash
systemctl --user list-timers reading-archive-sync.timer
journalctl --user -u reading-archive-sync --since -2d
systemctl --user start reading-archive-sync      # run now
```

`--check` reports **events** once (a slug given up, a slug dropped from a sitemap, a sitemap
that shrank, a Levine gap that just closed) and **conditions** when first seen and then every
3 days while they last (`stale:` newest doc older than 10 d for zvi/yglesias, 14 d for acx,
21 d for levine; `syncstale:` no clean run of a source for 3 days, where `email` is the
listing, `email-items` per-message parse errors and `backup` the docs push; `empty:`,
`nositemap:`, `nosync:`). Given-up and dropped slugs are one line per source, listing the
first 8. The state is the `check_alerts` table in `state.sqlite3`; a problem that clears is
forgotten, so it alerts again if it returns. `ra status` always shows everything.

## How data flows

- **Substack (zvi, acx, yglesias):** `sitemap.xml` gives the list of posts that should exist;
  `/api/v1/posts/<slug>` fetches each one, at most 1 request a second. The raw JSON is kept in
  `raw/substack/<source>/<post_id>.json`. Paid posts come back empty (ACX) or as a ~5 KB
  **teaser** (Slow Boring); both are stored as `paywalled` and never overwrite text that
  arrived by email. A source's `paid_since` (Slow Boring: 2026-02-19, when Jonathan's paid
  subscription began) drops paid posts published before it entirely: they stay `paywalled` in
  the fetch state (never refetched, counted in the sitemap summary) but have no document.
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
3. Add it to `EXPECTED_SOURCES`/`STALE_DAYS` in `check.py`, to the source list in the
   system-wide `searching-reading-archive` skill (workstation
   `assets/opencode/skills/searching-reading-archive/SKILL.md`), update the test that pins
   `SOURCES`, open a PR, and after merge run `ra sync --source <name>`
   (a backfill runs at about 1.4 s per post).

## Safety

- Never create `/persist/reading-archive` or its `.archive-root` sentinel anywhere else. The
  sentinel is what stops a run against an unmounted `/persist`.
- One `ra sync` at a time (it takes `.sync.lock`; a second one exits 0 with a message).
- Nothing creates the sentinel automatically: workstation's tmpfiles rule creates the
  directory only. If `/persist` is not mounted, tmpfiles makes an empty directory on the root
  filesystem, and the missing sentinel makes every `ra` command exit 2 (which alerts).
- The R2 credentials (sops secrets `/run/secrets/reading_archive_r2ro_*`, plus the shared
  `r2_account_id`) are **read-only** for the `my-podcasts` bucket. Never swap in my-podcasts'
  read-write keys.

## docs/ backup

`/persist/reading-archive/docs` is a git repo pushed to the private
`git@github.com:johnnymo87/reading-archive-docs.git` by `ra backup`. To recreate it:

```bash
cd /persist/reading-archive/docs && git init -b main
git remote add origin git@github.com:johnnymo87/reading-archive-docs.git
git fetch origin && git reset --soft origin/main   # only when re-attaching to existing history
```
