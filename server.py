#!/usr/bin/env python3
"""
cc-observe server.

A tiny stdlib HTTP server that serves the terminal-styled dashboard and a
live JSON endpoint backed by collect.collect().

  python3 server.py [--port N] [--host H]

Endpoints:
  GET /              -> index.html (the dashboard)
  GET /api/data      -> fresh JSON (cached briefly; ?refresh=1 forces a rescan)
  GET /api/usage     -> skill/model usage index stats
  GET /api/limits    -> account rate-limit usage (5-hour + 7-day caps)
"""

import argparse
import datetime
import heapq
import json
import os
import subprocess
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import collect

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "index.html")
HOME = os.path.expanduser("~")
INDEX_PATH = os.path.join(HOME, ".claude", "cc-observe-index.json")

# Claude account rate-limit usage (5-hour session + 7-day caps). Read the
# OAuth token from the macOS Keychain and query the undocumented usage endpoint
# that Claude Code's /usage uses. The token is never logged or returned.
OAUTH_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
KEYCHAIN_SERVICE = "Claude Code-credentials"


def _keychain_token():
    """Return the current Claude Code OAuth access token, or None."""
    try:
        raw = subprocess.check_output(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return None
    try:
        creds = json.loads(raw)
    except Exception:
        return None
    oauth = creds.get("claudeAiOauth", creds)
    return oauth.get("accessToken") or None


def _fetch_limits():
    """Fetch account usage limits from the OAuth usage endpoint."""
    tok = _keychain_token()
    if not tok:
        return {"ok": False, "error": "no Claude Code token in Keychain"}
    req = urllib.request.Request(
        OAUTH_USAGE_URL,
        headers={
            "Authorization": "Bearer " + tok,
            "User-Agent": "claude-code/1.0 (cc-observe)",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = json.load(r)
    except urllib.error.HTTPError as e:
        code = e.code
        hint = "token missing user:profile scope" if code == 403 else "request failed"
        return {"ok": False, "error": "HTTP %d — %s" % (code, hint)}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    def _slim(x):
        if not isinstance(x, dict):
            return None
        return {
            "utilization": x.get("utilization"),
            "resetsAt": x.get("resets_at"),
        }

    limits = []
    for lim in raw.get("limits") or []:
        if not isinstance(lim, dict):
            continue
        scope = lim.get("scope") or {}
        model = (scope.get("model") or {}).get("display_name") if isinstance(scope, dict) else None
        limits.append({
            "kind": lim.get("kind"),
            "group": lim.get("group"),
            "percent": lim.get("percent"),
            "severity": lim.get("severity"),
            "resetsAt": lim.get("resets_at"),
            "isActive": lim.get("is_active"),
            "model": model,
        })

    return {
        "ok": True,
        "fetchedAt": time.time(),
        "fiveHour": _slim(raw.get("five_hour")),
        "sevenDay": _slim(raw.get("seven_day")),
        "limits": limits,
    }

def _week_key(ts_str):
    try:
        dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        return dt.strftime("%G-W%V")
    except Exception:
        return "unknown"


def _day_key(ts_str):
    """Local calendar day (YYYY-MM-DD) for a timestamp, for time-series graphs."""
    try:
        dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%d")
    except Exception:
        return None


# Per-million-token USD pricing (input, output). Cache read = 0.1x input,
# cache write = 1.25x (5-min TTL) or 2x (1-hour TTL). Prices from the claude-api
# reference. Matched by model-family prefix so date/[1m] suffixes still resolve.
def _model_price(model):
    m = model or ""
    if m.startswith("claude-fable") or m.startswith("claude-mythos"):
        return (10.0, 50.0)
    if m.startswith("claude-opus"):
        return (5.0, 25.0)
    if m.startswith("claude-sonnet"):
        return (3.0, 15.0)
    if m.startswith("claude-haiku"):
        return (1.0, 5.0)
    return None  # unknown model (e.g. claude-native-ui) — not priced


def _entry_cost(u, price):
    """USD cost of one model usage entry, respecting weak vs strong pricing."""
    pin, pout = price
    cw1 = u.get("cw1", 0) or 0
    cw5 = u.get("cw5", 0) or 0
    # if the 1h/5m split is missing, treat the total cache-creation as 5-min
    if not cw1 and not cw5:
        cw5 = u.get("cw", 0) or 0
    dollars = (
        (u.get("in", 0) or 0) * pin
        + (u.get("out", 0) or 0) * pout
        + (u.get("cr", 0) or 0) * pin * 0.1
        + cw5 * pin * 1.25
        + cw1 * pin * 2.0
    ) / 1_000_000.0
    tokens = (u.get("in", 0) or 0) + (u.get("out", 0) or 0) + (u.get("cr", 0) or 0) + cw1 + cw5 + (0 if (cw1 or cw5) else (u.get("cw", 0) or 0))
    return dollars, tokens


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
    skill_by_day = {}
    skill_proj_day = {}  # project -> skill -> day -> count (drill-down + sparklines)
    for u in skill_usages:
        s = u.get("skill", "")
        skill_counts[s] = skill_counts.get(s, 0) + 1
        wk = _week_key(u.get("ts", ""))
        skill_by_week.setdefault(wk, {})
        skill_by_week[wk][s] = skill_by_week[wk].get(s, 0) + 1
        proj = u.get("project", "")
        skill_by_project.setdefault(proj, {})
        skill_by_project[proj][s] = skill_by_project[proj].get(s, 0) + 1
        dk = _day_key(u.get("ts", ""))
        if dk:
            skill_by_day.setdefault(dk, {})
            skill_by_day[dk][s] = skill_by_day[dk].get(s, 0) + 1
            skill_proj_day.setdefault(proj, {}).setdefault(s, {})
            skill_proj_day[proj][s][dk] = skill_proj_day[proj][s].get(dk, 0) + 1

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
    skill_by_day_list = sorted(
        [{"day": k, "bySkill": v} for k, v in skill_by_day.items()],
        key=lambda x: x["day"],
    )
    recent_skills = heapq.nlargest(50, skill_usages, key=lambda u: u.get("ts", ""))

    # model stats
    model_counts = {}
    model_by_week = {}
    model_by_project = {}
    model_by_day = {}
    model_proj_day = {}  # project -> model -> day -> count (drill-down + sparklines)
    cost_by_project = {}  # project -> {cost, tokens, byModel:{model:{cost,tokens}}} (all-time)
    # project -> model -> day -> {c: cost, t: tokens}. The frontend sums this over
    # the selected date window so project cost/tokens respect the range toggle.
    cost_proj_model_day = {}
    for u in model_usages:
        m = u.get("model", "")
        # Skip placeholder models like "<synthetic>" — harness-generated
        # messages, not real model responses. They swamp the real data.
        if not m or m.startswith("<"):
            continue
        proj = u.get("project", "")
        price = _model_price(m)
        if price is not None:
            dollars, tokens = _entry_cost(u, price)
            agg = cost_by_project.setdefault(proj, {"cost": 0.0, "tokens": 0, "byModel": {}})
            agg["cost"] += dollars
            agg["tokens"] += tokens
            bm = agg["byModel"].setdefault(m, {"cost": 0.0, "tokens": 0})
            bm["cost"] += dollars
            bm["tokens"] += tokens
            cdk = _day_key(u.get("ts", ""))
            if cdk:
                cell = cost_proj_model_day.setdefault(proj, {}).setdefault(m, {}).setdefault(cdk, {"c": 0.0, "t": 0})
                cell["c"] += dollars
                cell["t"] += tokens
        model_counts[m] = model_counts.get(m, 0) + 1
        wk = _week_key(u.get("ts", ""))
        model_by_week.setdefault(wk, {})
        model_by_week[wk][m] = model_by_week[wk].get(m, 0) + 1
        proj = u.get("project", "")
        model_by_project.setdefault(proj, {})
        model_by_project[proj][m] = model_by_project[proj].get(m, 0) + 1
        dk = _day_key(u.get("ts", ""))
        if dk:
            model_by_day.setdefault(dk, {})
            model_by_day[dk][m] = model_by_day[dk].get(m, 0) + 1
            model_proj_day.setdefault(proj, {}).setdefault(m, {})
            model_proj_day[proj][m][dk] = model_proj_day[proj][m].get(dk, 0) + 1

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
    model_by_day_list = sorted(
        [{"day": k, "byModel": v} for k, v in model_by_day.items()],
        key=lambda x: x["day"],
    )

    cost_total = sum(v["cost"] for v in cost_by_project.values())
    tokens_total = sum(v["tokens"] for v in cost_by_project.values())

    return {
        "indexExists": True,
        "indexAge": age,
        "indexGeneratedAt": idx.get("generatedAt"),
        "costByProject": cost_by_project,
        "costByProjectModelDay": cost_proj_model_day,
        "costTotal": cost_total,
        "tokensTotal": tokens_total,
        "skillStats": {
            "total": len(skill_usages),
            "unique": len(skill_counts),
            "topSkill": top,
            "bySkill": by_skill,
            "byWeek": by_week_list,
            "byProject": by_proj_list,
            "byDay": skill_by_day_list,
            "byProjectDay": skill_proj_day,
            "recent": recent_skills,
        },
        "modelStats": {
            "total": sum(model_counts.values()),  # real responses only (synthetic filtered)
            "unique": len(model_counts),
            "topModel": max(model_counts, key=model_counts.get) if model_counts else None,
            "byModel": by_model,
            "byWeek": model_by_week_list,
            "byProject": model_by_proj_list,
            "byDay": model_by_day_list,
            "byProjectDay": model_proj_day,
        },
    }


# brief in-memory cache so rapid loads don't trigger repeated full scans
_CACHE = {"data": None, "at": 0.0}
_USAGE_CACHE = {"data": None, "at": 0.0}
_LIMITS_CACHE = {"data": None, "at": 0.0}
_CACHE_TTL = 5.0
_LIMITS_TTL = 60.0  # limits move slowly; avoid hammering the endpoint
_LOCK = threading.Lock()
_USAGE_LOCK = threading.Lock()
_LIMITS_LOCK = threading.Lock()


def _get_limits(force=False):
    now = time.time()
    with _LIMITS_LOCK:
        fresh = _LIMITS_CACHE["data"] is not None and (now - _LIMITS_CACHE["at"]) < _LIMITS_TTL
        if force or not fresh:
            _LIMITS_CACHE["data"] = _fetch_limits()
            _LIMITS_CACHE["at"] = time.time()
        return _LIMITS_CACHE["data"]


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
        if path == "/api/limits":
            force = "refresh=1" in self.path
            self._send(200, json.dumps(_get_limits(force=force)), "application/json")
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
