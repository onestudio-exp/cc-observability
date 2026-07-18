#!/usr/bin/env python3
"""
Background Transcript Indexer for Claude Code observability.

Scans ~/.claude/projects/ for session transcript files (.jsonl),
extracts skill invocations and model usages, writes an incremental
cache to ~/.claude/cc-observe-index.json.
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


def _extract_text(content):
    """Extract plain text from a user message content field."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                return blk["text"].strip()
    return ""


def _ts_from_entry(entry):
    """Return an ISO-8601 timestamp string from a transcript entry."""
    ts_raw = entry.get("timestamp") or entry.get("ts") or ""
    if ts_raw:
        # Already ISO string
        return ts_raw
    # Fallback: current time (shouldn't happen for real transcripts)
    return datetime.now(timezone.utc).isoformat()


def scan_file(filepath, project_name, session_name):
    """
    Scan a single .jsonl transcript file.

    Returns:
        (skill_usages, model_usages)  — two lists of dicts
    """
    skill_usages = []
    model_usages = []
    last_user_text = ""

    try:
        with open(filepath, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                # Fast path: skip lines that are clearly not assistant or user entries
                if '"type":"assistant"' not in raw_line and '"type": "assistant"' not in raw_line:
                    # Still need user messages to capture promptPreview
                    if '"type":"user"' not in raw_line and '"type": "user"' not in raw_line:
                        continue
                    # Parse user entry to capture last user text
                    try:
                        entry = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("type") == "user":
                        msg = entry.get("message", {})
                        content = msg.get("content", "") if isinstance(msg, dict) else ""
                        text = _extract_text(content)
                        if text:
                            last_user_text = text
                    continue

                # Parse assistant entry
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue

                if entry.get("type") != "assistant":
                    continue

                msg = entry.get("message", {})
                if not isinstance(msg, dict):
                    continue

                ts = _ts_from_entry(entry)

                # Extract model usage. Skip placeholder models like "<synthetic>"
                # (harness-generated messages, not real model responses).
                model = msg.get("model")
                if model and not model.startswith("<"):
                    usage = msg.get("usage") or {}
                    cc = usage.get("cache_creation") or {}
                    model_usages.append({
                        "model": model,
                        "ts": ts,
                        "project": project_name,
                        "session": session_name,
                        # token counts for cost computation
                        "in": usage.get("input_tokens", 0) or 0,
                        "out": usage.get("output_tokens", 0) or 0,
                        "cr": usage.get("cache_read_input_tokens", 0) or 0,
                        "cw1": cc.get("ephemeral_1h_input_tokens", 0) or 0,
                        "cw5": cc.get("ephemeral_5m_input_tokens", 0) or 0,
                        # fallback: total cache-creation when the 1h/5m split is absent
                        "cw": usage.get("cache_creation_input_tokens", 0) or 0,
                    })

                # Extract Skill tool invocations from content blocks
                content = msg.get("content", [])
                if isinstance(content, list):
                    for blk in content:
                        if (
                            isinstance(blk, dict)
                            and blk.get("type") == "tool_use"
                            and blk.get("name") == "Skill"
                        ):
                            inp = blk.get("input", {}) or {}
                            skill_name = inp.get("skill", "")
                            args_val = inp.get("args", None)
                            # args_val may be empty string; normalise to None
                            if args_val == "" or args_val is None:
                                args_val = None

                            preview = last_user_text[:120] if last_user_text else ""

                            skill_usages.append({
                                "skill": skill_name,
                                "args": args_val,
                                "ts": ts,
                                "project": project_name,
                                "session": session_name,
                                "promptPreview": preview,
                            })

    except OSError:
        # Unreadable file — skip silently
        pass

    return skill_usages, model_usages


def collect_session_files(projects_dir):
    """
    Walk ~/.claude/projects/ and collect ALL transcript .jsonl files, including
    agent-*.jsonl and nested sub-agent/workflow transcripts. Every file under a
    project's enc dir is that project's activity — counting only the top-level
    main-session transcripts undercounts real model usage (and cost), because a
    huge share of work happens inside sub-agents.

    Returns a list of (absolute_path_str, project_name, session_name).
    """
    results = []
    projects_path = Path(projects_dir)
    if not projects_path.is_dir():
        return results

    for project_dir in sorted(projects_path.iterdir()):
        if not project_dir.is_dir():
            continue
        project_name = project_dir.name
        for fpath in project_dir.rglob("*.jsonl"):
            # session key unique per file within the project (avoids cache
            # collisions between a nested transcript and a top-level one)
            try:
                session_name = str(fpath.relative_to(project_dir))
            except ValueError:
                session_name = fpath.stem
            results.append((str(fpath), project_name, session_name))

    return results


def load_old_index(output_path):
    """Load the existing cache file. Returns empty structure if missing/corrupt."""
    empty = {
        "generatedAt": 0.0,
        "fileIndex": {},
        "skillUsages": [],
        "modelUsages": [],
    }
    try:
        with open(output_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        # Validate basic shape
        if not isinstance(data, dict):
            return empty
        data.setdefault("fileIndex", {})
        data.setdefault("skillUsages", [])
        data.setdefault("modelUsages", [])
        return data
    except (OSError, json.JSONDecodeError):
        return empty


def write_index(output_path, index_data):
    """Write the index to disk. Exits 1 on failure."""
    try:
        tmp_path = output_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(index_data, fh, ensure_ascii=False, separators=(',', ':'))
        os.replace(tmp_path, output_path)
    except OSError as exc:
        print(f"ERROR: cannot write output file {output_path}: {exc}", file=sys.stderr)
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(
        description="Scan Claude Code transcripts and build a skill/model usage index.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python3 index.py
  python3 index.py --output /tmp/my-index.json
  python3 index.py --force --quiet
""",
    )
    parser.add_argument(
        "--output",
        default=str(Path.home() / ".claude" / "cc-observe-index.json"),
        help="Path to cache file (default: ~/.claude/cc-observe-index.json)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-scan all files regardless of mtime",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress progress output",
    )
    args = parser.parse_args()

    output_path = os.path.expanduser(args.output)
    projects_dir = str(Path.home() / ".claude" / "projects")

    # 1. Load old index
    old_index = load_old_index(output_path)
    old_file_index = old_index["fileIndex"]

    # Build lookup: (project, session) -> list of skill/model usages from old index
    old_skills_by_session = {}
    old_models_by_session = {}
    for su in old_index["skillUsages"]:
        key = (su.get("project", ""), su.get("session", ""))
        old_skills_by_session.setdefault(key, []).append(su)
    for mu in old_index["modelUsages"]:
        key = (mu.get("project", ""), mu.get("session", ""))
        old_models_by_session.setdefault(key, []).append(mu)

    # 2. Collect all session files
    session_files = collect_session_files(projects_dir)
    total = len(session_files)

    new_file_index = {}
    all_skill_usages = []
    all_model_usages = []
    scanned_count = 0
    unchanged_count = 0

    # 3. Process each file
    for idx, (fpath, project_name, session_name) in enumerate(session_files, start=1):
        try:
            mtime = os.path.getmtime(fpath)
        except OSError:
            continue

        new_file_index[fpath] = mtime
        key = (project_name, session_name)

        old_mtime = old_file_index.get(fpath)
        if not args.force and old_mtime is not None and abs(old_mtime - mtime) < 0.001:
            # File unchanged — reuse cached usages
            all_skill_usages.extend(old_skills_by_session.get(key, []))
            all_model_usages.extend(old_models_by_session.get(key, []))
            unchanged_count += 1
            continue

        # File changed or new — scan it
        if not args.quiet and (idx == 1 or idx % 500 == 0 or idx == total):
            print(f"Scanning... {idx}/{total} files ({scanned_count} changed)", flush=True)

        skills, models = scan_file(fpath, project_name, session_name)
        all_skill_usages.extend(skills)
        all_model_usages.extend(models)
        scanned_count += 1

    # 4. Build new index
    new_index = {
        "generatedAt": time.time(),
        "fileIndex": new_file_index,
        "skillUsages": all_skill_usages,
        "modelUsages": all_model_usages,
    }

    # 5. Write
    write_index(output_path, new_index)

    if not args.quiet:
        print(
            f"Done. {scanned_count} files scanned, "
            f"{len(all_skill_usages)} skills, "
            f"{len(all_model_usages)} models recorded."
        )


if __name__ == "__main__":
    main()
