"""`ltk serve` - a small local web UI over the results folder.

  /                      list of all runs and suites (filter, compare runs side by side)
  /<run>/dashboard.html  interactive dashboard of one run
  /<run>/k6-dashboard.html  k6's own HTML report of the run
  /api/runs              JSON index (used by the page to refresh)
  /live/<run>/           k6's live dashboard of a run in progress (recorded in the results folder by the run)

View only: there is no endpoint that starts, changes or deletes a run.
"""
import http.server
import json
import os
import re
import socketserver
import threading
import urllib.parse
import webbrowser
from functools import partial

from . import report
from .live import live_runs, tail_events


class Handler(http.server.SimpleHTTPRequestHandler):
    results = "."
    base = ""

    def log_message(self, fmt, *args):  # quiet
        pass

    def do_GET(self):
        # behind a proxy that keeps the prefix (/loadtest/...); prefix-stripping proxies need no setting
        if self.base and (self.path == self.base or self.path.startswith((self.base + "/", self.base + "?"))):
            self.path = self.path[len(self.base):]
            if not self.path.startswith("/"):
                self.send_response(302)
                self.send_header("Location", self.base + "/")
                self.end_headers()
                return None
        p = self.path.split("?", 1)[0]
        if p == "/healthz":
            return self._body(b"ok\n", "text/plain")
        if p in ("/", "/index.html"):
            return self._body(report.index_html(self.results).encode(), "text/html; charset=utf-8")
        if p.endswith("/index.html") or (p.endswith("/") and os.path.isfile(os.path.join(self.results, p.strip("/"), "index.html"))):
            self.send_response(302)  # stale per-suite copies build wrong links - always show the real list
            self.send_header("Location", "../" * (p.count("/") - 1))  # relative: works under any prefix
            self.end_headers()
            return None
        if p.startswith("/live/"):
            return self._live(p[len("/live/"):])
        if any(seg.startswith(".") for seg in urllib.parse.unquote(p).split("/")):
            self.send_error(404)
            return None
        if p == "/api/runs":
            return self._body(json.dumps({**report.run_index(self.results), "live": live_runs(self.results)}).encode(),
                              "application/json")
        if p.endswith(".md"):
            # show markdown as plain text in the browser
            full = os.path.normpath(os.path.join(self.results, p.lstrip("/")))
            if full.startswith(os.path.abspath(self.results)) and os.path.isfile(full):
                return self._file(full, "text/plain; charset=utf-8")
        if p.endswith("raw.json.gz"):
            self.send_error(403, "raw results are not served")
            return None
        return super().do_HEAD() if self.command == "HEAD" else super().do_GET()

    def _live(self, rest):
        """The live k6 dashboard of a run in progress, as recorded in the results storage (live.py)."""
        rid, _, sub = rest.partition("/")
        if not any(r["run_id"] == rid for r in live_runs(self.results)):
            if sub == "events":
                self.send_response(204)  # tells the browser not to reconnect
                self.end_headers()
                return None
            self.send_error(404, "this run is not in progress any more")
            return None
        if sub in ("", "ui"):
            self.send_response(302)
            self.send_header("Location", ("ui/" if rest.endswith("/") or sub else f"{rid}/ui/") + "?endpoint=../")
            self.end_headers()
            return None
        if sub == "events":
            last = self.headers.get("Last-Event-ID", "")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")  # nginx: pass events through at once
            self.end_headers()
            try:
                for ev in tail_events(self.results, rid, int(last) if last.isdigit() else None):
                    self.wfile.write(ev)
                    self.wfile.flush()
            except OSError:
                pass  # viewer left
            return None
        m = re.fullmatch(r"ui/((?:assets/)?[\w-][\w.-]*)?", sub)
        full = m and os.path.join(self.results, ".live", rid, "ui", m[1] or "index.html")
        if not full or not os.path.isfile(full):
            self.send_error(404)
            return None
        return self._file(full, self.guess_type(full))

    def do_HEAD(self):
        self.do_GET()  # same checks; the body is dropped in _body / by the base class

    def _file(self, full, ctype):
        with open(full, "rb") as f:
            return self._body(f.read(), ctype)

    def _body(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(results_dir, host="127.0.0.1", port=8090, open_browser=False):
    results_dir = os.path.abspath(results_dir)
    os.makedirs(results_dir, exist_ok=True)
    Handler.results = results_dir
    Handler.base = ("/" + os.environ.get("LTK_BASE_PATH", "").strip("/")).rstrip("/")
    handler = partial(Handler, directory=results_dir)
    httpd = Server((host, port), handler)
    url = f"http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}/"
    print(f"ltk UI: {url}   (serving {results_dir}, Ctrl+C to stop)")
    if host == "0.0.0.0":
        print("  listening on all interfaces - anyone on your network can see the results")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()
