# cc-observe

A small, dynamic observability layer for your **local Claude Code** state.
It scans `~/.claude` on each load and shows it in a webpage styled like the
Claude Code terminal.

## What it shows

1. **Background agents** — every `claude agents` background job, combined and **pinned
   as the first row of the projects table** (accent bar + `AGENTS` flag, always first
   regardless of sort). Expand it for the job cards (state, name, your prompt, cwd, result).
2. **Every project** — all folders under `~/.claude/projects/` (real path read from
   each transcript's `cwd`, not lossy folder-name decoding).
3. **CLAUDE.md / CLAUDE.local.md** — a badge per project when present, plus totals.
4. **User plugins & agents** — from `installed_plugins.json` and `~/.claude/agents/`.
5. **Project plugins & agents** — click any project row to expand its
   `.claude/agents`, `.claude/skills`, `.claude/commands`, and enabled plugins.
6. **Per-project stats** — sessions, agent runs, transcript size, git, last active,
   background-job count, and **worktree count** (`active/total`). Oversized projects are
   flagged `⚠ large` and not deep-scanned (keeps a rescan ~1s even with a 396k-file
   runaway project).

**Worktrees** are nested under their parent project as sub-folders (`└─`), collapsed by
default — click the `▸` caret in the path to show them. The parent is matched by encoded
folder name (reliable), and each worktree's true path is rebuilt from the parent's path.
"Active" means the worktree folder still exists on disk.

**Layout** is an accordion: all top-level sections start collapsed; opening one closes the
others. The stat strip at the top is always visible.

**Pinned rows.** Two pseudo-projects are pinned to the top of the table, always first
regardless of sort: **background-agents** (terracotta) and **paperclip** (blue, groups every
`~/.paperclip/*` workspace). Expand either for its members.

**Background agents & job scratch.** `~/.claude/jobs/<id>/` is the control + scratch space
for one background agent (`state.json`, `timeline.jsonl`, a `tmp/` work dir). A session
whose cwd is inside `~/.claude/jobs/<id>/` is agent scratch (e.g. a turbo e2e test the agent
ran in its own tmp dir); it is removed from the main project list and shown under its owning
job card in the background-agents view.

**Last active / recent sessions.** "Last active" and the recent-sessions panel use the
**in-content `timestamp`** of the last transcript entry, read from the file tail — not the
file mtime, which gets bumped by copies, machine migration, and Claude's cleanup (that bug
made an idle project look active "5 min ago"). Expand any row for its last 4 sessions
(timestamp, first prompt, size), loaded on demand from `/api/sessions?enc=<enc>`. A project
with more than 50,000 top-level files is left unscanned (`(not scanned)` / `—`); its panel
reports the file count instead of statting all of them.

**Folder tree.** Projects are shown as a real directory tree (single-child dir chains are
collapsed, so names are short leaf segments). Every folder and every project that contains
sub-projects is collapsible. **All nodes start collapsed.** Expand/collapse state — plus the
open section, sort column, and which rows show their detail panel — is saved to
`localStorage` (`cc-observe-state-v1`) and restored on refresh.

**Memory.** Each project's file memory (`~/.claude/projects/<enc>/memory/*.md`) is counted and
shown as a green `MEM N` badge; expand the row to see the file list and the `MEMORY.md` index.
A project can have memory but zero sessions — it still shows up, with last-active taken from the
newest memory file. Totals appear in the `memory files` stat card.

**Path recovery.** Real paths come from the transcript `cwd`; for session-less projects the path
is recovered from `~/.claude.json` (authoritative — Claude encodes a folder name by replacing
`/` and `.` with `-`), so a memory-only project shows its true path, git status, and CLAUDE.md
instead of a lossy guess.

## Files

| File | Role |
|------|------|
| `collect.py` | Scans `~/.claude`, returns one JSON document. Run alone to dump JSON. |
| `server.py`  | Stdlib HTTP server: serves the page + `/api/data` (5s cache, `?refresh=1` forces). |
| `index.html` | Terminal-styled dashboard (vanilla JS, no build step). |

## Run

```bash
cd ~/projects/cc
python3 server.py --port 8912
```

Then open **https://cc-observe.test** (mapped via `devdomain`; the mapping persists,
only the Python server needs restarting).

Plain JSON, no server:

```bash
python3 collect.py | less
```

## Notes

- No dependencies — Python 3 stdlib only.
- Read-only. It never writes to `~/.claude`.
- Transcript contents stay private; this only reads file names, sizes, `cwd`, and
  job metadata.
