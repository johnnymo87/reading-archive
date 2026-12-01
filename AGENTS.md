# reading-archive

A permanent archive of what Jonathan reads, searchable by concept: Zvi Mowshowitz (*Don't Worry
About the Vase*), Astral Codex Ten, Matt Levine (*Money Stuff*) and Matt Yglesias (*Slow
Boring*). It runs on **devbox**. Text is kept for good (no pruning), and `ra status` reports
any hole in it.

- **Data:** `/persist/reading-archive/` (`docs/` markdown, `raw/` source of truth,
  `index.sqlite3` search index, `state.sqlite3` sync state). Commands refuse to run unless
  the sentinel `/persist/reading-archive/.archive-root` exists.
- **CLI:** `uv run --project ~/projects/reading-archive ra <search|show|status|sync|reindex|rederive|backup>`
- **Design:** `docs/plans/2026-12-01-reading-archive-design.md`. Work tracking: epic
  `my-podcasts-ad4` in `~/projects/my-podcasts`' beads.
- **Schedule:** user timer `reading-archive-sync` (05:00 and 21:00 ET; workstation
  `users/dev/reading-archive.nix`) runs `ra sync`, `ra backup`, `ra status --check` from this
  checkout's `main`, sending pigeon alerts. Merging to main and pulling here is the deploy.
- **Tests:** `uv run pytest -q`; CI runs the same on every PR.

## Skills

| Skill | Use when |
|---|---|
| `searching-reading-archive` (system-wide, from workstation `assets/opencode/skills/`) | finding something Jonathan read ("that Zvi post where...") |
| `.agents/skills/operating-reading-archive/SKILL.md` | sync failures, gaps in `ra status`, adding a source, rebuilding |

## Related

- `~/projects/my-podcasts` turns some of the same writing into audio. This repo only **reads**
  its R2 `inbox/raw/*.eml` (read-only token) and never writes there.
