#!/usr/bin/env python3
"""
cc-observe server.

A tiny stdlib HTTP server that serves the terminal-styled dashboard and a
live JSON endpoint backed by collect.collect().

  python3 server.py [--port N] [--host H]

Endpoints:
  GET /              -> index.html (the dashboard)
  GET /api/data      -> fresh JSON (cached briefly; ?refresh=1 forces a rescan)
"""

import argparse
import datetime
import heapq
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import collect

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "index.html")
HOME = os.path.expanduser("~")
INDEX_PATH = os.path.join(HOME, ".claude", "cc-observe-index.json")

def _week_key(ts_str):
    try:
        dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        return dt.strftime("%G-W%V")
    except Exception:
        return "unknown"


def _compute_usage():
    try:
        with open(INDEX_PATH) as f:
            idx = json.load(f)
    except FileNotFoundError:
        return {"indexExists": False}
    except Exception as e:
        return {"indexExists": False, "error": str(e)}

    age = time.time() - idx.get("generatedAt", 0)
    skill_usages = idx.get("skillUsages", [])
    model_usages = idx.get("modelUsages", [])

    # skill stats
    skill_counts = {}
    skill_by_week = {}
    skill_by_project = {}
    for u in skill_usages:
        s = u.get("skill", "")
        skill_counts[s] = skill_counts.get(s, 0) + 1
        wk = _week_key(u.get("ts", ""))
        skill_by_week.setdefault(wk, {})
        skill_by_week[wk][s] = skill_by_week[wk].get(s, 0) + 1
        proj = u.get("project", "")
        skill_by_project.setdefault(proj, {})
        skill_by_project[proj][s] = skill_by_project[proj].get(s, 0) + 1

    top = max(skill_counts, key=skill_counts.get) if skill_counts else None
    by_skill = sorted(
        [{"skill": k, "count": v} for k, v in skill_counts.items()],
        key=lambda x: -x["count"],
    )
    by_week_list = sorted(
        [{"week": k, "bySkill": v, "count": sum(v.values())} for k, v in skill_by_week.items()],
        key=lambda x: x["week"],
    )
    by_proj_list = sorted(
        [{"project": k, "bySkill": v} for k, v in skill_by_project.items()],
        key=lambda x: -sum(x["bySkill"].values()),
    )[:20]
    recent_skills = heapq.nlargest(50, skill_usages, key=lambda u: u.get("ts", ""))

    # model stats
    model_counts = {}
    model_by_week = {}
    model_by_project = {}
    for u in model_usages:
        m = u.get("model", "")
        model_counts[m] = model_counts.get(m, 0) + 1
        wk = _week_key(u.get("ts", ""))
        model_by_week.setdefault(wk, {})
        model_by_week[wk][m] = model_by_week[wk].get(m, 0) + 1
        proj = u.get("project", "")
        model_by_project.setdefault(proj, {})
        model_by_project[proj][m] = model_by_project[proj].get(m, 0) + 1

    by_model = sorted(
        [{"model": k, "count": v} for k, v in model_counts.items()],
        key=lambda x: -x["count"],
    )
    model_by_week_list = sorted(
        [
            {
                "week": k,
                "byModel": v,
                "count": sum(v.values()),
                "topModel": max(v, key=v.get) if v else None,
            }
            for k, v in model_by_week.items()
        ],
        key=lambda x: x["week"],
    )
    model_by_proj_list = [
        {"project": k, "byModel": v, "total": sum(v.values())}
        for k, v in model_by_project.items()
    ]
    model_by_proj_list.sort(key=lambda x: -x["total"])
    model_by_proj_list = model_by_proj_list[:20]

    return {
        "indexExists": True,
        "indexAge": age,
        "indexGeneratedAt": idx.get("generatedAt"),
        "skillStats": {
            "total": len(skill_usages),
            "unique": len(skill_counts),
            "topSkill": top,
            "bySkill": by_skill,
            "byWeek": by_week_list,
            "byProject": by_proj_list,
            "recent": recent_skills,
        },
        "modelStats": {
            "total": len(model_usages),
            "unique": len(model_counts),
            "topModel": max(model_counts, key=model_counts.get) if model_counts else None,
            "byModel": by_model,
            "byWeek": model_by_week_list,
            "byProject": model_by_proj_list,
        },
    }


# brief in-memory cache so rapid loads don't trigger repeated full scans
_CACHE = {"data": None, "at": 0.0}
_USAGE_CACHE = {"data": None, "at": 0.0}
_CACHE_TTL = 5.0
_LOCK = threading.Lock()
_USAGE_LOCK = threading.Lock()


def _get_usage(force=False):
    now = time.time()
    with _USAGE_LOCK:
        fresh = _USAGE_CACHE["data"] is not None and (now - _USAGE_CACHE["at"]) < _CACHE_TTL
        if force or not fresh:
            _USAGE_CACHE["data"] = _compute_usage()
            _USAGE_CACHE["at"] = time.time()
        return _USAGE_CACHE["data"]


def _get_data(force=False):
    now = time.time()
    with _LOCK:
        fresh = _CACHE["data"] is not None and (now - _CACHE["at"]) < _CACHE_TTL
        if force or not fresh:
            _CACHE["data"] = collect.collect()
            _CACHE["at"] = time.time()
        return _CACHE["data"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # quiet

    def _send(self, code, body, ctype):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            try:
                with open(INDEX, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except Exception as e:
                self._send(500, "index.html not found: %s" % e, "text/plain")
            return
        if path == "/api/data":
            force = "refresh=1" in self.path
            t0 = time.time()
            data = _get_data(force=force)
            data = dict(data)
            data["scanMillis"] = int((time.time() - t0) * 1000)
            self._send(200, json.dumps(data), "application/json")
            return
        if path == "/api/sessions":
            q = parse_qs(urlparse(self.path).query)
            enc = (q.get("enc") or [""])[0]
            try:
                n = int((q.get("n") or ["4"])[0])
            except ValueError:
                n = 4
            if not enc or "/" in enc or enc.startswith("."):
                self._send(400, json.dumps({"error": "bad enc"}), "application/json")
                return
            self._send(200, json.dumps(collect.recent_sessions(enc, n)), "application/json")
            return
        if path == "/api/usage":
            force = "refresh=1" in self.path
            self._send(200, json.dumps(_get_usage(force=force)), "application/json")
            return
        self._send(404, "not found", "text/plain")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print("cc-observe serving on http://%s:%d  (Ctrl-C to stop)" % (args.host, args.port))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
