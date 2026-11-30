"""Live k6 dashboard through the results storage.

The run records k6's dashboard page and event stream into <results>/.live/<run_id>/; `ltk serve` replays
them. The two only need to share the results folder - same host, other container or other pod, no open
ports. k6 does not exit while a viewer is connected, so the recorder (its only viewer) leaves at the end.
"""
import glob
import http.client
import json
import os
import re
import shutil
import threading
import time

STALE_S = 120  # no heartbeat for this long = the run was killed
BEAT_S = 10


class Recorder:
    def __init__(self, results_root, meta, port):
        self.dir = os.path.join(results_root, ".live", meta["run_id"])
        self.port = port
        self._meta = os.path.join(self.dir, "meta.json")
        self._done = threading.Event()
        os.makedirs(os.path.join(self.dir, "ui", "assets"), exist_ok=True)
        _write(self._meta, json.dumps(meta).encode())
        for old in glob.glob(os.path.join(glob.escape(results_root), ".live", "*")):  # left by killed runs
            if _age(os.path.join(old, "meta.json")) > 3600:
                shutil.rmtree(old, ignore_errors=True)
        for fn in (self._beat, self._record):
            threading.Thread(target=fn, daemon=True).start()

    def close(self):
        self._done.set()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _beat(self):
        while not self._done.wait(BEAT_S):
            try:
                os.utime(self._meta)
            except OSError:
                pass

    def _get(self, url, timeout=20):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        c.request("GET", url)
        return c, c.getresponse()

    def _record(self):
        while not self._done.is_set():
            try:
                c, r = self._get("/ui/")
                page = r.read()
                c.close()
                break
            except (OSError, http.client.HTTPException):
                self._done.wait(0.5)
        else:
            return
        try:
            _write(os.path.join(self.dir, "ui", "index.html"), page)
            for a in set(re.findall(r'(?:src|href)="\./((?:assets/)?[\w.-]+)"', page.decode("utf-8", "replace"))):
                c, r = self._get("/ui/" + a)
                _write(os.path.join(self.dir, "ui", *a.split("/")), r.read())
                c.close()
            c, r = self._get("/events", timeout=None)
            with open(os.path.join(self.dir, "events"), "wb") as f:
                for line in r:
                    f.write(line)
                    if line == b"\n":
                        f.flush()
                    if line.strip() == b"event: stop":
                        f.write(b"\n")
                        break
            c.close()
        except (OSError, http.client.HTTPException):
            pass  # the live view is a convenience - never disturb the test


def _write(p, data):
    tmp = p + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, p)


def _age(p):
    try:
        return time.time() - os.path.getmtime(p)
    except OSError:
        return float("inf")


def live_runs(results):
    """Runs in progress whose live page is ready, newest first."""
    out = []
    for p in glob.glob(os.path.join(glob.escape(results), ".live", "*", "meta.json")):
        d = os.path.dirname(p)
        if _age(p) > STALE_S or not os.path.isfile(os.path.join(d, "events")):
            continue
        try:
            with open(p, encoding="utf-8") as f:
                out.append(json.load(f))
        except (OSError, ValueError):
            pass
    return sorted(out, key=lambda r: r["started"], reverse=True)


def tail_events(results, run_id, last_id=None):
    """Yields the recorded event stream, event by event, then follows it until the test ends."""
    d = os.path.join(results, ".live", run_id)
    pos, buf, quiet = 0, b"", 0
    while True:
        try:
            # reopened on every poll: network file systems only show new data to a fresh open
            with open(os.path.join(d, "events"), "rb") as f:
                f.seek(pos)
                chunk = f.read()
        except OSError:
            break
        pos += len(chunk)
        buf += chunk
        while b"\n\n" in buf:
            ev, buf = buf.split(b"\n\n", 1)
            m = re.search(rb"^id: (\d+)", ev, re.M)
            if not (last_id is not None and m and int(m[1]) <= last_id):
                yield ev + b"\n\n"
            if re.search(rb"^event: stop", ev, re.M):
                return
        quiet = 0 if chunk else quiet + 1
        if quiet and quiet % 15 == 0:
            yield b": keep-alive\n\n"
        if _age(os.path.join(d, "meta.json")) > STALE_S:
            break
        time.sleep(1)
    yield b"event: stop\ndata: []\n\n"
