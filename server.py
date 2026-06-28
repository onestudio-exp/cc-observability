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
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import collect

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "index.html")

# brief in-memory cache so rapid loads don't trigger repeated full scans
_CACHE = {"data": None, "at": 0.0}
_CACHE_TTL = 5.0
_LOCK = threading.Lock()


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
