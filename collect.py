#!/usr/bin/env python3
"""
cc-observe collector.

Scans the local Claude Code state under ~/.claude and produces one JSON
document describing every project, the background-agent jobs, user-level and
project-level plugins/agents, and per-project stats.

Run standalone to print the JSON:  python3 collect.py
Import and call collect() from the server for live data.
"""

import datetime
import json
import os
import re
import time

HOME = os.path.expanduser("~")
CLAUDE_DIR = os.path.join(HOME, ".claude")
PROJECTS_DIR = os.path.join(CLAUDE_DIR, "projects")
JOBS_DIR = os.path.join(CLAUDE_DIR, "jobs")
USER_AGENTS_DIR = os.path.join(CLAUDE_DIR, "agents")
INSTALLED_PLUGINS = os.path.join(CLAUDE_DIR, "plugins", "installed_plugins.json")
KNOWN_MARKETPLACES = os.path.join(CLAUDE_DIR, "plugins", "known_marketplaces.json")
CLAUDE_JSON = os.path.join(HOME, ".claude.json")

# A project folder with more top-level files than this is treated as an anomaly:
# we skip statting every file (which costs ~30s for a 396k-file runaway) and
# record only name-based counts. Set high enough that normal-large projects
# (a few thousand files, ~0.5s to stat) still get accurate file times.
LARGE_PROJECT_TOPLEVEL = 50000


# ---------- small helpers ----------

def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return json.load(f)
    except Exception:
        return None


def _first_cwd(jsonl_path):
    """Read the real project cwd from the first lines of a transcript."""
    try:
        with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
            for _ in range(8):
                line = f.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                cwd = obj.get("cwd")
                if cwd:
                    return cwd
    except Exception:
        pass
    return None


def _decode_dir_name(name):
    """Fallback path guess from an encoded project dir name (lossy)."""
    if name.startswith("-"):
        return "/" + name[1:].replace("-", "/")
    return name.replace("-", "/")


def _claude_json_real_paths():
    """enc -> real path, from ~/.claude.json (authoritative; Claude encodes a
    path to a folder name by replacing '/' and '.' with '-')."""
    data = _read_json(CLAUDE_JSON)
    out = {}
    if isinstance(data, dict) and isinstance(data.get("projects"), dict):
        for rp in data["projects"]:
            out[rp.replace("/", "-").replace(".", "-")] = rp
    return out


# A worktree storage dir is encoded as <parent-enc>--claude-worktrees-<name>
# or <parent-enc>--worktrees-<name>. The encoder maps both "/" and "." to "-",
# so the real path is lossy — but the enc PREFIX still identifies the parent
# project reliably. Split on the marker to recover (parent_enc, name, layout).
_WT_RE = re.compile(r"-+(?:claude-+)?worktrees-+")


def _worktree_split(enc):
    m = _WT_RE.search(enc)
    if not m:
        return None, None, False
    parent_enc = enc[:m.start()]
    wt_name = enc[m.end():]
    has_claude = "claude" in m.group(0)
    return parent_enc, wt_name, has_claude


def _parent_path_from_child(child):
    """The parent project path = a worktree's real path minus the worktree tail."""
    rp = child.get("realPath") or ""
    for marker in ("/.claude/worktrees/", "/worktrees/"):
        i = rp.find(marker)
        if i > 0:
            return rp[:i]
    return None


def _human_bytes(n):
    units = ["B", "KB", "MB", "GB", "TB"]
    f = float(n)
    for u in units:
        if f < 1024 or u == units[-1]:
            return ("%.0f %s" % (f, u)) if u == "B" else ("%.1f %s" % (f, u))
        f /= 1024


def _list_names(path):
    """List basenames of entries in a dir (files and subdirs), sorted."""
    try:
        return sorted(e.name for e in os.scandir(path) if not e.name.startswith("."))
    except Exception:
        return []


def _count_md_agents(agents_dir):
    """Count agent definitions: .md files plus per-agent subdirectories."""
    names = []
    try:
        for e in os.scandir(agents_dir):
            if e.name.startswith("."):
                continue
            if e.is_dir():
                names.append(e.name)
            elif e.name.endswith(".md"):
                names.append(e.name[:-3])
    except Exception:
        pass
    return sorted(names)


def _extract_text(content):
    """Pull readable text out of a transcript message 'content' field."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                parts.append(blk["text"])
        return " ".join(parts).strip()
    return ""


def _iso_to_epoch(s):
    """ISO-8601 (with trailing Z) -> epoch seconds, or None."""
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _last_content_ts(path):
    """The 'timestamp' of the last transcript entry — the true last-message time.

    Reads only the tail of the file (entries carry their own UTC timestamp), so
    it is immune to file-mtime bumps from copies, machine migration, or cleanup.
    """
    try:
        size = os.path.getsize(path)
        if not size:
            return None
        for chunk in (65536, 1048576):
            with open(path, "rb") as f:
                start = max(0, size - chunk)
                f.seek(start)
                data = f.read().decode("utf-8", "replace")
            for line in reversed(data.splitlines()):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                ts = obj.get("timestamp")
                if ts:
                    e = _iso_to_epoch(ts)
                    if e:
                        return e
            if start == 0:
                break
    except Exception:
        pass
    return None


def _content_last_activity(session_paths, cand=30):
    """Max in-content timestamp over the newest `cand` sessions (by the tuples'
    sort order). Returns (epoch_or_None). Cheap: at most `cand` tail reads."""
    best = None
    for _, path in session_paths[:cand]:
        c = _last_content_ts(path)
        if c and (best is None or c > best):
            best = c
    return best


def _session_label(path, maxlen=110):
    """A short human label for a session: its summary, else first user message."""
    first_user = ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for _ in range(60):
                line = f.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("type") == "summary" and obj.get("summary"):
                    return str(obj["summary"])[:maxlen]
                if not first_user and obj.get("type") == "user":
                    msg = obj.get("message") or {}
                    txt = _extract_text(msg.get("content"))
                    # skip command/meta noise, keep the first real prompt
                    if txt and not txt.startswith("<") and "tool_result" not in txt:
                        first_user = txt
    except Exception:
        pass
    return first_user[:maxlen]


def recent_sessions(enc, n=4, limit=LARGE_PROJECT_TOPLEVEL):
    """The most recent N top-level sessions for one project (lazy / on demand)."""
    storage = os.path.join(PROJECTS_DIR, enc)
    files = []
    try:
        for e in os.scandir(storage):
            if e.name.endswith(".jsonl") and not e.name.startswith("agent-"):
                files.append(e)
    except Exception:
        return {"enc": enc, "fileCount": 0, "tooLarge": False, "sessions": []}

    dir_mtime = None
    try:
        dir_mtime = os.stat(storage).st_mtime
    except Exception:
        pass

    if len(files) > limit:
        return {"enc": enc, "fileCount": len(files), "tooLarge": True,
                "dirMtime": dir_mtime, "sessions": []}

    stamped = []
    for e in files:
        try:
            st = e.stat()
        except Exception:
            continue
        stamped.append((st.st_mtime, st.st_size, e.name, e.path))
    stamped.sort(reverse=True)

    # resolve the true (in-content) time for the newest candidates, then re-rank
    pool = stamped[:max(n, 60)]
    resolved = []
    for mt, sz, name, path in pool:
        cts = _last_content_ts(path)
        resolved.append((cts if cts is not None else mt, cts is not None, mt, sz, name, path))
    resolved.sort(key=lambda r: r[0], reverse=True)

    out = []
    for ts, has_content, mt, sz, name, path in resolved[:n]:
        out.append({
            "sessionId": name[:-6],  # strip ".jsonl"
            "mtime": ts,                       # the time we display (content if known)
            "tsSource": "content" if has_content else "mtime",
            "fileMtime": mt,
            "size": sz,
            "sizeHuman": _human_bytes(sz),
            "label": _session_label(path),
        })
    return {"enc": enc, "fileCount": len(files), "tooLarge": False,
            "dirMtime": dir_mtime, "sessions": out}


def _scan_memory(storage):
    """Per-project file memory: ~/.claude/projects/<enc>/memory/*.md."""
    mem_dir = os.path.join(storage, "memory")
    files = []
    total = 0
    newest = 0
    index = ""
    try:
        for e in os.scandir(mem_dir):
            if not e.name.endswith(".md"):
                continue
            try:
                st = e.stat()
            except Exception:
                continue
            files.append({"name": e.name, "size": st.st_size, "sizeHuman": _human_bytes(st.st_size)})
            total += st.st_size
            if st.st_mtime > newest:
                newest = st.st_mtime
            if e.name == "MEMORY.md":
                try:
                    with open(e.path, "r", encoding="utf-8", errors="replace") as f:
                        index = f.read()[:1000]
                except Exception:
                    pass
    except Exception:
        pass
    files.sort(key=lambda x: (x["name"] != "MEMORY.md", x["name"]))
    return {"count": len(files), "bytes": total, "human": _human_bytes(total),
            "files": files, "index": index, "newest": newest}


def _nested_cwd(subdirs, max_files=60):
    """Find a real cwd in nested transcripts (for bridge-session/turbo dirs
    whose top-level session file is a stub with no cwd)."""
    seen = 0
    stack = list(subdirs)
    while stack:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except Exception:
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                    continue
            except Exception:
                continue
            if not e.name.endswith(".jsonl"):
                continue
            seen += 1
            c = _first_cwd(e.path)
            if c:
                return c
            if seen >= max_files:
                return None
    return None


# ---------- per-project scan ----------

def _scan_subdir_agents(path, acc):
    """Iteratively scandir-walk a subtree, tallying nested transcripts."""
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except Exception:
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                    continue
            except Exception:
                continue
            if not e.name.endswith(".jsonl"):
                continue
            try:
                st = e.stat()
            except Exception:
                continue
            acc["bytes"] += st.st_size
            if st.st_mtime > acc["newest"]:
                acc["newest"] = st.st_mtime
            if e.name.startswith("agent-"):
                acc["agents"] += 1


def _scan_project_storage(enc_name):
    """Scan one ~/.claude/projects/<enc> folder for transcripts + stats.

    Top-level *.jsonl are the main sessions; agent-*.jsonl (top-level or nested
    in per-session subfolders) are subagent runs.
    """
    storage = os.path.join(PROJECTS_DIR, enc_name)

    # Pass 1: classify by NAME only (no stat) so a runaway project is cheap.
    top_files = []        # (name, DirEntry) for top-level *.jsonl
    subdirs = []
    try:
        for e in os.scandir(storage):
            name = e.name
            if name.endswith(".jsonl"):
                top_files.append(e)
            elif name not in ("memory",):
                try:
                    if e.is_dir(follow_symlinks=False):
                        subdirs.append(e.path)
                except Exception:
                    pass
    except Exception:
        pass

    top_count = len(top_files)
    session_files = [e for e in top_files if not e.name.startswith("agent-")]
    sessions = len(session_files)
    agent_transcripts = sum(1 for e in top_files if e.name.startswith("agent-"))
    deep_skipped = top_count > LARGE_PROJECT_TOPLEVEL

    total_bytes = 0
    last_activity = 0
    bytes_known = True
    dir_mtime = None
    newest_session = None
    last_activity_source = "none"

    if deep_skipped:
        # Huge project: don't stat every file (too slow). Leave size and last
        # activity UNMEASURED rather than using the dir mtime, which is
        # misleading (Claude's cleanup touches the folder without a new session).
        bytes_known = False
        last_activity = None
        try:
            dir_mtime = os.stat(storage).st_mtime
        except Exception:
            dir_mtime = None
        if session_files:
            newest_session = session_files[0].path
    else:
        sess_by_mtime = []  # (mtime, path) for non-agent sessions
        for e in top_files:
            try:
                st = e.stat()
            except Exception:
                continue
            total_bytes += st.st_size
            if st.st_mtime > last_activity:
                last_activity = st.st_mtime
            if not e.name.startswith("agent-"):
                sess_by_mtime.append((st.st_mtime, e.path))
        acc = {"agents": 0, "bytes": 0, "newest": last_activity}
        for sd in subdirs:
            _scan_subdir_agents(sd, acc)
        agent_transcripts += acc["agents"]
        total_bytes += acc["bytes"]
        last_activity = acc["newest"]  # file-mtime fallback

        # prefer the true last-message time from transcript content (immune to
        # mtime bumps); pick newest-by-mtime candidates, read their content ts
        sess_by_mtime.sort(reverse=True)
        if sess_by_mtime:
            newest_session = sess_by_mtime[0][1]
        content_ts = _content_last_activity(sess_by_mtime)
        if content_ts is not None:
            last_activity = content_ts
            last_activity_source = "content"
        else:
            last_activity_source = "mtime"

    mem = _scan_memory(storage)
    if (not last_activity) and mem["newest"]:
        last_activity = mem["newest"]
        last_activity_source = "memory"

    real = _first_cwd(newest_session) if newest_session else None
    if not real and not deep_skipped:
        # top-level session is a stub (e.g. turbo bridge-session); the true cwd
        # lives in a nested agent transcript
        real = _nested_cwd(subdirs)
    approx = False
    if not real:
        real = _decode_dir_name(enc_name)
        approx = True

    return {
        "enc": enc_name,
        "realPath": real,
        "approxPath": approx,
        "sessions": sessions,
        "agentTranscripts": agent_transcripts,
        "topLevelFiles": top_count,
        "deepScanSkipped": deep_skipped,
        "transcriptBytes": total_bytes if bytes_known else None,
        "transcriptHuman": _human_bytes(total_bytes) if bytes_known else "(not scanned)",
        "lastActivity": last_activity,
        "lastActivitySource": last_activity_source,
        "dirMtime": dir_mtime,
        "memoryCount": mem["count"],
        "memoryBytes": mem["bytes"],
        "memoryHuman": mem["human"],
        "memoryFiles": mem["files"],
        "memoryIndex": mem["index"],
    }


def _augment_project(p):
    """Add on-disk facts: existence, git, CLAUDE.md, project agents/plugins."""
    real = p["realPath"]
    exists = os.path.isdir(real)
    p["exists"] = exists
    p["isGit"] = os.path.isdir(os.path.join(real, ".git")) if exists else False
    p["claudeMd"] = os.path.isfile(os.path.join(real, "CLAUDE.md")) if exists else False
    p["claudeLocalMd"] = os.path.isfile(os.path.join(real, "CLAUDE.local.md")) if exists else False

    dot = os.path.join(real, ".claude")
    p["projectAgents"] = _count_md_agents(os.path.join(dot, "agents")) if exists else []
    p["projectSkills"] = _list_names(os.path.join(dot, "skills")) if exists else []
    p["projectCommands"] = _list_names(os.path.join(dot, "commands")) if exists else []

    # project-level enabled plugins, if declared in settings
    plugins = []
    for fn in ("settings.json", "settings.local.json"):
        data = _read_json(os.path.join(dot, fn))
        if isinstance(data, dict):
            ep = data.get("enabledPlugins")
            if isinstance(ep, list):
                plugins.extend(ep)
            elif isinstance(ep, dict):
                plugins.extend(k for k, v in ep.items() if v)
    p["projectPlugins"] = sorted(set(plugins))
    return p


# ---------- background jobs ----------

def collect_background_jobs():
    jobs = []
    try:
        entries = sorted(os.scandir(JOBS_DIR), key=lambda e: e.name)
    except Exception:
        entries = []
    for e in entries:
        if not e.is_dir():
            continue
        state = _read_json(os.path.join(e.path, "state.json"))
        if not isinstance(state, dict):
            continue
        sid = state.get("sessionId", "")
        out = state.get("output") or {}
        result = out.get("result") if isinstance(out, dict) else None
        jobs.append({
            "id": e.name,
            "name": state.get("name") or "(unnamed)",
            "nameSource": state.get("nameSource"),
            "intent": state.get("intent"),
            "state": state.get("state") or "unknown",
            "detail": state.get("detail"),
            "result": result,
            "cwd": state.get("cwd"),
            "sessionId": sid,
            "template": state.get("template"),
        })
    # newest first by job dir mtime is unreliable; keep stable name order then
    # group state for display: order done/blocked/failed mixed as-is.
    return jobs


# ---------- plugins / agents ----------

def collect_user_plugins():
    data = _read_json(INSTALLED_PLUGINS)
    result = []
    if isinstance(data, dict):
        for key, installs in (data.get("plugins") or {}).items():
            if not isinstance(installs, list) or not installs:
                continue
            inst = installs[0]
            path = inst.get("installPath", "")
            result.append({
                "key": key,
                "name": key.split("@")[0],
                "marketplace": key.split("@")[1] if "@" in key else "",
                "version": inst.get("version"),
                "scope": inst.get("scope"),
                "lastUpdated": inst.get("lastUpdated"),
                "installPath": path,
                "agents": _count_md_agents(os.path.join(path, "agents")),
                "skills": _list_names(os.path.join(path, "skills")),
                "commands": _list_names(os.path.join(path, "commands")),
            })
    return sorted(result, key=lambda x: x["name"])


def collect_user_agents():
    return _count_md_agents(USER_AGENTS_DIR)


def collect_marketplaces():
    data = _read_json(KNOWN_MARKETPLACES)
    out = []
    if isinstance(data, dict):
        src = data.get("marketplaces", data)
        if isinstance(src, dict):
            for name, meta in src.items():
                entry = {"name": name}
                if isinstance(meta, dict):
                    entry["url"] = meta.get("url") or meta.get("source") or meta.get("repo")
                out.append(entry)
    return out


# ---------- worktree grouping ----------

def _blank_parent(enc):
    """A placeholder main-project node for a parent that has no own sessions."""
    p = {
        "enc": enc,
        "realPath": _decode_dir_name(enc),
        "approxPath": True,
        "sessions": 0,
        "agentTranscripts": 0,
        "topLevelFiles": 0,
        "deepScanSkipped": False,
        "transcriptBytes": 0,
        "transcriptHuman": "0 B",
        "lastActivity": 0,
        "synthetic": True,
    }
    return _augment_project(p)


def _group_worktrees(projects):
    """Tag worktrees, fix their real paths from the parent, add parent counts."""
    index = {p["enc"]: p for p in projects}

    # tag + resolve real paths
    for p in projects:
        parent_enc, wt_name, has_claude = _worktree_split(p["enc"])
        p["isWorktree"] = parent_enc is not None
        p["parentEnc"] = parent_enc
        p["worktreeName"] = wt_name
        if not p["isWorktree"]:
            continue
        parent = index.get(parent_enc)
        if parent and not parent.get("approxPath"):
            sub = ".claude/worktrees" if has_claude else "worktrees"
            p["realPath"] = parent["realPath"].rstrip("/") + "/" + sub + "/" + (wt_name or "")
            p["approxPath"] = False
            _augment_project(p)  # refresh exists/git/CLAUDE.md/agents for true path

    # create placeholder parents for orphan worktrees
    for p in list(projects):
        pe = p.get("parentEnc")
        if p.get("isWorktree") and pe and pe not in index:
            sp = _blank_parent(pe)
            sp["isWorktree"] = False
            sp["parentEnc"] = None
            projects.append(sp)
            index[pe] = sp

    # per-parent worktree counts (active = folder exists on disk)
    for p in projects:
        if p.get("isWorktree"):
            continue
        kids = [c for c in projects if c.get("isWorktree") and c.get("parentEnc") == p["enc"]]
        p["worktreeCount"] = len(kids)
        p["activeWorktreeCount"] = sum(1 for c in kids if c.get("exists"))

        # a synthetic parent has no own sessions: derive its real path from a
        # child and roll up the children's stats so the row isn't all zeros
        if p.get("synthetic") and kids:
            derived = _parent_path_from_child(kids[0])
            if derived:
                p["realPath"] = derived
                p["approxPath"] = kids[0].get("approxPath", True)
                _augment_project(p)
            p["sessions"] = sum(c["sessions"] for c in kids)
            p["agentTranscripts"] = sum(c["agentTranscripts"] for c in kids)
            tb = sum((c["transcriptBytes"] or 0) for c in kids)
            p["transcriptBytes"] = tb
            p["transcriptHuman"] = _human_bytes(tb)
            la = [c["lastActivity"] for c in kids if c.get("lastActivity")]
            p["lastActivity"] = max(la) if la else None
            p["rolledUp"] = True


# ---------- top level ----------

def collect():
    try:
        enc_names = sorted(e.name for e in os.scandir(PROJECTS_DIR) if e.is_dir())
    except Exception:
        enc_names = []

    projects = [_augment_project(_scan_project_storage(n)) for n in enc_names]
    # recover accurate paths for session-less projects from ~/.claude.json
    real_map = _claude_json_real_paths()
    for p in projects:
        if p.get("approxPath") and p["enc"] in real_map:
            p["realPath"] = real_map[p["enc"]]
            p["approxPath"] = False
            _augment_project(p)
    _group_worktrees(projects)
    for p in projects:
        rp = p.get("realPath") or ""
        p["isPaperclip"] = ("/.paperclip/" in rp) or rp.endswith("/.paperclip") or ("--paperclip" in p["enc"])

    jobs = collect_background_jobs()
    # attach background job count per project realPath
    job_cwds = {}
    for j in jobs:
        if j.get("cwd"):
            job_cwds[j["cwd"]] = job_cwds.get(j["cwd"], 0) + 1
    for p in projects:
        p["backgroundJobCount"] = job_cwds.get(p["realPath"], 0)

    # link sessions that live inside ~/.claude/jobs/<id>/ to the owning job
    # (agent scratch — e.g. a turbo e2e test the agent ran in its own tmp dir)
    job_ids = {j["id"] for j in jobs}
    for p in projects:
        m = re.search(r"/\.claude/jobs/([0-9a-f]+)/", p.get("realPath") or "")
        if not m:
            m = re.search(r"--claude-jobs-([0-9a-f]+)-", p["enc"])
        jid = m.group(1) if m else None
        p["isJobScratch"] = bool(jid and jid in job_ids)
        p["jobId"] = jid if p["isJobScratch"] else None
    by_job = {}
    for p in projects:
        if p.get("isJobScratch"):
            by_job.setdefault(p["jobId"], []).append(p)
    for j in jobs:
        j["scratch"] = [{
            "realPath": p["realPath"], "enc": p["enc"], "sessions": p["sessions"],
            "agentTranscripts": p["agentTranscripts"], "lastActivity": p["lastActivity"],
            "transcriptHuman": p["transcriptHuman"],
        } for p in by_job.get(j["id"], [])]

    user_plugins = collect_user_plugins()
    job_states = {}
    for j in jobs:
        job_states[j["state"]] = job_states.get(j["state"], 0) + 1

    mains = [p for p in projects if not p.get("isWorktree") and not p.get("isPaperclip") and not p.get("isJobScratch")]
    wts = [p for p in projects if p.get("isWorktree")]
    pcs = [p for p in projects if p.get("isPaperclip")]
    summary = {
        "projectCount": sum(1 for p in projects if not p.get("synthetic")),
        "existingProjectCount": sum(1 for p in projects if p["exists"]),
        "mainProjectCount": len(mains),
        "mainExistingCount": sum(1 for p in mains if p["exists"]),
        "worktreeTotal": len(wts),
        "worktreeActive": sum(1 for p in wts if p["exists"]),
        "paperclipCount": len(pcs),
        "paperclipActive": sum(1 for p in pcs if p["exists"]),
        "sessionCount": sum(p["sessions"] for p in projects),
        "agentTranscriptCount": sum(p["agentTranscripts"] for p in projects),
        "totalTranscriptBytes": sum((p["transcriptBytes"] or 0) for p in projects),
        "totalTranscriptHuman": _human_bytes(sum((p["transcriptBytes"] or 0) for p in projects)),
        "backgroundJobCount": len(jobs),
        "backgroundJobStates": job_states,
        "userPluginCount": len(user_plugins),
        "claudeMdCount": sum(1 for p in projects if p["claudeMd"]),
        "claudeLocalMdCount": sum(1 for p in projects if p["claudeLocalMd"]),
        "memoryFileCount": sum(p.get("memoryCount", 0) for p in projects),
        "projectsWithMemory": sum(1 for p in projects if p.get("memoryCount", 0)),
    }

    return {
        "generatedAt": time.time(),
        "home": HOME,
        "claudeDir": CLAUDE_DIR,
        "summary": summary,
        "backgroundAgents": {"label": "Background Agents", "jobs": jobs},
        "projects": projects,
        "userPlugins": user_plugins,
        "userAgents": collect_user_agents(),
        "marketplaces": collect_marketplaces(),
    }


if __name__ == "__main__":
    print(json.dumps(collect(), indent=2))
