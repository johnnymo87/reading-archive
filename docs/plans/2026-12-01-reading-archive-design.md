# Reading archive + paid-ACX audio — design

Status: reviewed 2026-12-01 (adversarial review: proceed with changes; changes applied below). Owner: Jonathan. Program tag: `podcasts`.

## Goal

1. A **permanent, searchable archive** of what Jonathan reads: Zvi (*Don't Worry About the
   Vase*), Astral Codex Ten, Matt Levine (*Money Stuff*), Yglesias (*Slow Boring*). Ranked
   concept search answers "that story where an AI with a budget cold-emailed people" in one
   query, and a `status` command makes a silent coverage gap impossible to miss.
2. **AI-read podcast episodes of paid ACX posts** (not open threads), because the free posts
   already reach Jonathan as a human-voiced podcast. Later, free ACX posts as one-offs.

Out of scope (Jonathan, 2026-12-01): Aaronson, Semafor, Antiwar, Silver, ChinaTalk in the archive.

## Why this exists (the failure it prevents)

Finding Zvi's iLands story (AI #185, 2026-09-10) took a long session on the Mac because:

- the local Zvi archive ran to 2026-11-25 and looked fresh but had a hole from 06-19 to 09-24,
  exactly where the story was;
- memory was fuzzy ("0–8 weeks" for ~12; "cold email / shut off" for "token budget / compute
  budget runs out / email from an AI agent"), so regex missed and BM25 would have hit;
- Substack's per-publication `/api/v1/post/search` returns `[]` and global search is SEO noise.
  `https://<pub>/sitemap.xml` (every `/p/<slug>`) and `/api/v1/posts/<slug>` (full `body_html`
  for free posts) are reliable.

## Measured facts (devbox, 2026-12-01)

- Sitemaps: Zvi 1,301 posts, ACX 1,519 posts. `/api/v1/posts/ai-185-preference-cascade`
  returned `audience=everyone`, 225 KB `body_html`.
- ACX archive API (`/api/v1/archive?sort=new`, cursor-paged via `nextCursor`; `offset` is
  rejected with 400): since 2024-12, 364 free and 92 paid posts. Of the paid, all but 21 are
  20-word "Hidden Open Thread"/"Open Thread N.5" stubs. Real paid essays: ~1/month,
  385–4,777 words.
- The Chrome on `127.0.0.1:9222` (Mac browser, forwarded) is **not** logged in to a paid ACX
  session: an in-page `fetch('/api/v1/posts/six-slightly-skew-boogeymen')` returns
  `only_paid`, `body_html` length 0; `substack.com/api/v1/user/settings` is 403.
- my-podcasts R2 `inbox/raw/`: 822 raw emails (109 MB, 2026-02-19 →). Levine and Yglesias are
  routed by `List-Id` in `workers/email-ingest/src/index.ts`; cleaned text is discarded after TTS.
- my-podcasts' Zvi cache is pruned at 180 days (oldest file = 2026-06-04 = today − 180).
- Estimated archive size: text ~150 MB + FTS index ~150 MB; growth ~50 MB/yr. No pruning.

## Decisions

### D1. Two repos, one narrow file contract

- **`~/projects/reading-archive`** (new, private GitHub repo `johnnymo87/reading-archive`):
  collects, stores, indexes, searches text. Never writes to my-podcasts' state, DB, R2 or feeds.
- **`my-podcasts`**: turns text into audio. Gains an `acx` feed.
- Coupling: the archive **reads** my-podcasts' R2 raw emails (read-only R2 credentials it
  already has on devbox) and imports nothing from my-podcasts at runtime. Email cleaning for
  Levine/Yglesias is re-implemented minimally (plaintext part + boilerplate strip) or vendored;
  it does not need TTS-grade cleaning — search tolerates noise.
- my-podcasts does **not** depend on the archive (see D3): the paid-ACX feed works if the
  archive is down or never built.

### D2. Archive storage and index

Root `/persist/reading-archive/` (created 2026-12-01, `dev:dev`; declared in workstation by T5).
`/persist` is a `nofail` volume, so **the archive never creates its root**: every command refuses
to run unless the sentinel `/persist/reading-archive/.archive-root` exists.

- `raw/<source>/...`: the **source of truth**: API JSON as fetched, `.eml` as stored. Markdown
  and the index are derived and can be regenerated from it.
- `docs/<source>/<YYYY>/<YYYY-MM-DD>-<slug>.md`: one markdown file per document, YAML front
  matter `key, source, url, title, author, published, audience, origin, fetched_at,
  content_sha256`. `docs/` is a git repo pushed to a private GitHub repo (backup + edit history).
- **Document key:** Substack → `substack:<publication_id>:<post_id>` (present in both the API
  and the email's `X-Mailgun-Variables`; stable across slug edits; joins email to API copy).
  Levine → its Bloomberg URL via a vendored `_extract_levine_source_url`. URL is an attribute.
- `index.sqlite3` (a cache; `ra reindex` rebuilds it from `docs/`):
  - `documents(key PRIMARY KEY, source, url, title, published, audience, path, content_sha256)`
  - `sections(rowid, doc_key, ord, heading, text)`: split on h1–h4, then oversized sections
    split into paragraph-aligned windows of ~400 words (headingless ACX essays, plaintext Levine).
  - `sections_fts`: a **plain** FTS5 table storing its own `title, heading, text`
    (`tokenize='porter unicode61'`), rowid = `sections.rowid`; replacing a document deletes its
    rows first. `bm25()` weights: heading 3, title 1, text 1 (title repeats on every section, so
    up-weighting it would boost every "AI #N" section for "AI").
- `state.sqlite3`: per-URL fetch outcome (`ok | paywalled | http_error | gone`), attempts,
  last error, sitemap counts per run.
- Idempotent: unchanged `content_sha256` is not rewritten.

### D3. Paid-ACX audio goes through my-podcasts' **email** path, not the archive

Jonathan: "listen to ACX email, but only act on paid." Subscribers receive the full paid post
by email, so no cookie, browser or archive dependency is needed.

**Gate (generic, from the email itself, no network):** every Substack post email carries
`X-Mailgun-Variables` JSON with `category`, `post_audience`
(`everyone|only_subscribers|only_paid|founding`), `post_type`, `post_id`, `publication_id`.
A preset gains `require_audience` config; for `acx` publish only if `category=post`,
`post_type=newsletter`, `post_audience ∈ {only_paid, founding}`, the HTML has **no**
`data-component-name="Paywall"` block (truncated free-tier preview; verified on 640 R2 emails:
16/16 previews have it, 329/329 full paid emails do not), and the cleaned body has ≥200 words
(open-thread stubs are 20; shortest real paid essay 385). `^(Hidden )?Open Thread` title regex
is a backstop. Header missing/unparseable → skip + one Telegram alert, never redeliver (the email
path has no failure counter). Every skip is logged with its reason; the raw `.eml` stays in R2.
The detector is one small function vendored by both repos.

**Spillover found by review:** ~16 truncated previews already shipped on `silver`/`chinatalk`
(e.g. "ChinaTalk - Xizus", 5 s). Enabling the paywall half of the gate on those feeds is
Jonathan's call (decision J3).

**Ingest plumbing:** `workers/email-ingest` drops any sender not in `DEFAULT_ALLOWED_SENDERS`
before writing R2 (add `astralcodexten@substack.com`), routes Yglesias by sender and Levine by
`+tag` (not List-Id), and forwards every message to Gmail first, so a Gmail filter forwarding
ACX back to ingest can loop. Route choice is decision J1.

Faithful read of the cleaned body via a `SubstackAdapter` entry for `astralcodexten.com`.

### D4. Archive sources (adapters)

1. **`substack`** (Zvi, ACX): sitemap → `/api/v1/posts/<slug>` for unseen slugs at ≤1 req/s,
   backoff on 429, a circuit breaker after 5 consecutive transient failures (charges no more
   attempts), resumable; `paywalled` when `body_html` is empty, and a paywalled API fetch never
   overwrites a body that arrived by email. Reconciliation is set-based (latest sitemap slug set
   vs fetch outcomes; slugs dropped from the sitemap are reported). Link targets are kept in
   `docs/` but not indexed. Edit refresh via sitemap `<lastmod>` is a follow-up bead.
   **Acceptance is multi-query, not one-query:** lexical BM25 cannot match words a passage
   does not contain ("cold", "emailed" are absent from AI #185's iLands section), so the
   search skill's 2-3 reworded queries are the contract; e.g. "AI agent emailed people token
   budget" ranks it first.
2. **`r2-email`** (Levine, Yglesias, ACX): classify by the worker's stored `route_tag` object
   metadata (no second classifier). A paywalled Substack document is filled from email only if
   the email passes the D3 paywall check. my-podcasts `AGENTS.md` gets a note that
   reading-archive reads `inbox/raw` + `route_tag`.
3. **`local-eml`** drop dir (`/persist/reading-archive/inbox-eml/`): for past paid ACX essays
   Jonathan downloads from Gmail ("Show original → Download"). The same files go through
   my-podcasts' local-`.eml` path with route tag `acx` for audio (T8).

### D5. CLI (`ra`)

- `ra status [--source S] [--check]`: per source: docs, coverage start, first/last published,
  newest age, **expected-but-missing** items reconciled against a list (Zvi/ACX sitemaps;
  Yglesias against `slowboring.com/sitemap.xml`), `paywalled` count, sitemap count trend; the
  calendar heuristic `max(3×median interval, 14d)` only for Levine, with acknowledgeable known
  gaps. `--check` exits non-zero and prints alert text when: newest doc too old, sitemap shrank,
  slugs still missing after 3 tries, a new gap, or last sync >3 days old.
- `ra sync [--source S] [--limit N]`, `ra search "<q>" [--source] [--after] [--before] [-n]
  [--json]` (plain query → OR of terms; FTS5 syntax passes through), `ra show <key|url>`,
  `ra reindex`.

### D6. Ops

- systemd **user** timer (home-manager), 05:00 and 21:00 ET, `Persistent=true`,
  `MemoryMax=1G`: `ra sync && ra status --check`; failure or check output → pigeon Telegram
  alert (direct HTTP, token at `/run/secrets/pigeon_daemon_auth_token`, readable by `dev`).
- R2: `r2_*` secrets are `dev`-readable (`workstation/hosts/devbox/configuration.nix:157-171`)
  but **read-write** for the bucket serving the feeds. Decision J2: mint a read-only token, or
  accept the risk with a client limited to list/get.
- `systemd.tmpfiles` for the root + sentinel; `projects.nix` registration; `docs/` git push.
- *As built (T5):* tmpfiles creates the **directory only**, never the sentinel (a tmpfiles
  sentinel would be created on the root fs when `/persist` is unmounted, defeating it). The
  job is `ra sync; ra backup; ra status --check --json` (workstation
  `users/dev/reading-archive.nix`), not `&&`: a sync exit of 1 (per-source errors) is left to
  `--check`, which reports events once and conditions every 3 days, so a persistent per-slug
  error cannot alert twice a day. Checking marks nothing; the job acknowledges ids
  (`ra status --ack`) only after pigeon accepted the alert. Alerts go through pigeon `/alert`
  (Slack on devbox, no longer Telegram).
  J2's read-only keys are sops secrets `reading_archive_r2ro_*`. `docs/` pushes to the private
  `johnnymo87/reading-archive-docs`. The search skill is system-wide (workstation), the
  operating skill stays repo-local.

### D7. Agent surface

- `AGENTS.md`: short intro (what, where data lives, CLI) + skills TOC.
- `.agents/skills/searching-reading-archive/SKILL.md`: `ra status` first, distrust a miss in a
  gap/stale window; widen remembered windows ~2×; 2–3 differently-worded concept queries;
  phrases only after a hit; grep `docs/` last; Substack API gotchas (per-pub search `[]`,
  archive API is cursor-only and rejects `offset`/`limit=50`).
- `.agents/skills/operating-reading-archive/SKILL.md`: sync failures, adding a source,
  reindex, backfill, the sentinel.

## Decisions for Jonathan

- **J1** ACX email route: (a) move the ACX subscription address to `newsletters@mohrbacher.dev`
  (the Slow Boring pattern), or (b) Gmail-forward to `newsletters+acx@` with loop protection.
- **J2** R2 read-only token for the archive, or accept read-write keys.
- **J3** Apply the paywall-preview refusal to `silver`/`chinatalk` too.
- **J4** Which past paid essays to backfill as audio (5 real paid essays since 2026-02, none
  since 07-16; 21 since 2024-12).

## Work breakdown (beads epic in my-podcasts' beads DB, tag `podcasts`)

| Task | Repo | Depends on |
|---|---|---|
| T0 Jonathan: one paid + one free ACX `.eml` (confirm header, sender, `f` flag) | — | — |
| T1 Archive core: doc model, raw+docs store, FTS5 index, `search/show/reindex/status` | reading-archive | — |
| T2 Substack adapter + Zvi/ACX backfill + sitemap reconciliation | reading-archive | T1 |
| T3 R2 email adapter (Levine, Yglesias, ACX) + local-eml drop dir | reading-archive | T1 |
| T4 Agent docs: AGENTS.md + 2 skills | reading-archive | T2, T3 |
| T5 Ops: user timer, tmpfiles+sentinel, projects.nix, status --check alert, docs/ backup | workstation + reading-archive | T2, T3, J2 |
| T6 ACX route + `acx` feed + generic audience/paywall gate | my-podcasts | T0, J1 |
| T7 Jonathan: switch ACX delivery per J1 | — | T6 deployed |
| T8 Backfill chosen paid essays from downloaded `.eml` | my-podcasts | T6, J4 |
| T9 Free ACX one-offs via `episode --mode read` | my-podcasts | T6 |
| T10 stall-watch program `podcasts` (devbox) | eng-agent-platform | — |

Two independent slices → two workers: **archive** (T1–T5, the launching session) and
**acx-feed** (T6, T8, T9). They share no files; the D3 detector is vendored, not imported.

## Risks / open questions

- Substack rate limiting or bot blocks on a 2,800-request backfill → ≤1 req/s, resumable,
  `User-Agent` set, stop on 429 with backoff.
- ACX email arriving before Jonathan's paid tier is confirmed on the account receiving the
  forward — if emails are free-tier previews the gate would publish a truncated body. Guard:
  refuse a paid-gated body under N words, or containing Substack's "subscribe to keep reading"
  marker.
- Archive email cleaning drifting from my-podcasts' — acceptable for search.
