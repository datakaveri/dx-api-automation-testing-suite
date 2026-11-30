"""Run k6 for a compiled plan, keep everything in results/<run_id>/, then build the report."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime

from . import plan as planmod
from .live import Recorder
from .util import LtkError, color, path, rel

EXIT_MEANING = {
    0: "all thresholds passed",
    99: "some thresholds failed",
    105: "k6 internal error",
    107: "script error",
    108: "aborted by test (preflight failed or abort threshold hit)",
    110: "invalid config",
    -2: "interrupted (Ctrl+C)",
}


def k6_version(binary="k6"):
    try:
        out = subprocess.run([binary, "version"], capture_output=True, text=True, timeout=20).stdout
        return out.strip().splitlines()[0] if out else "unknown"
    except (OSError, subprocess.SubprocessError):
        return None


def _port_free(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", int(port))) != 0


def run_plan(cfg, plan, secrets, out_root=None, quiet=False, live_port=None, extra_env=None):
    """Runs k6 and the analysis. Returns dict(run_dir, exit_code, summary)."""
    kcfg = cfg.suite.get("k6") or {}
    binary = kcfg.get("binary", "k6")
    if not shutil.which(binary):
        raise LtkError(f"k6 not found ('{binary}'). Install it: see README section 'Install'")
    results = path(out_root or cfg.suite.get("results_dir", "results"))
    run_dir = os.path.join(results, plan["run_id"])
    os.makedirs(run_dir, exist_ok=True)

    # secrets never land in the results folder: the engine gets them from a private temp dir
    tmp = tempfile.mkdtemp(prefix="ltk-", dir=path(".ltk-tmp") if _mk(path(".ltk-tmp")) else None)
    os.chmod(tmp, 0o700)
    plan_file = os.path.join(tmp, "plan.json")
    sec_file = os.path.join(tmp, "users.json")
    old = os.umask(0o077)
    try:
        with open(plan_file, "w", encoding="utf-8") as f:
            json.dump(plan, f)
        with open(sec_file, "w", encoding="utf-8") as f:
            json.dump(secrets, f)
    finally:
        os.umask(old)

    pub = planmod.redact(plan)
    pub["users"] = planmod.public_users(secrets)
    pub["k6_version"] = k6_version(binary)
    pub["machine"] = socket.gethostname()
    with open(os.path.join(run_dir, "plan.json"), "w", encoding="utf-8") as f:
        json.dump(pub, f, indent=2)

    raw = os.path.join(run_dir, "raw.json.gz")
    cmd = [binary, "run", "--out", f"json={raw}", "--summary-export", os.path.join(run_dir, "k6-summary.json"),
           "--tag", f"machine={socket.gethostname()}", "--tag", f"run={plan['run_id']}",
           *[str(a) for a in kcfg.get("extra_args") or []], path("engine", "runner.js")]
    if quiet:
        cmd.insert(2, "--quiet")
    env = dict(os.environ)
    env.update({k: str(v) for k, v in (kcfg.get("env") or {}).items()})
    env.update(extra_env or {})
    env["LTK_PLAN"] = plan_file
    env["LTK_SECRETS"] = sec_file
    env.setdefault("K6_NO_USAGE_REPORT", "true")
    dash = None
    if kcfg.get("web_dashboard", True):
        port = int(live_port or kcfg.get("dashboard_port", 5665))
        env["K6_WEB_DASHBOARD"] = "true"
        env["K6_WEB_DASHBOARD_EXPORT"] = os.path.join(run_dir, "k6-dashboard.html")
        env["K6_WEB_DASHBOARD_PERIOD"] = "5s"
        port = next((p for p in range(port, port + 10) if _port_free(p)), None)  # several runs at once
        if port:
            env.setdefault("K6_WEB_DASHBOARD_HOST", "127.0.0.1")  # viewers come through `ltk serve` (live.py)
            env["K6_WEB_DASHBOARD_PORT"] = str(port)
            dash = f"http://localhost:{port}"
        else:
            env["K6_WEB_DASHBOARD_PORT"] = "-1"  # still exports the HTML at the end

    log_path = os.path.join(run_dir, "k6-console.log")
    print(color(f"\n▶ Running {plan['run_id']}", "bold"))
    print(f"  results  : {rel(run_dir)}/")
    if dash:
        print(f"  live view: {dash}  (or the LIVE link in ./ltk serve, while the test runs)")
    print(f"  duration : ~{plan['profile']['human_duration']} (+ setup)   Ctrl+C stops the test, the report is still built\n")
    started = datetime.now().isoformat(timespec="seconds")
    live = None
    if dash:
        try:
            live = Recorder(_results_root(cfg), {
                "run_id": plan["run_id"], "started": started, "profile": plan["profile"]["name"],
                "targets": [t["name"] for t in plan["targets"]]}, port)
        except OSError as e:
            print(f"  (no live view in the UI: {e})")
    t0 = time.time()
    interrupted = False
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                bufsize=1, cwd=path("."), start_new_session=True)
        try:
            for line in proc.stdout:
                log.write(line)
                sys.stdout.write(line)
            proc.wait()
        except KeyboardInterrupt:
            interrupted = True
            print(color("\n■ Stopping k6 (Ctrl+C again to kill)...", "yellow"))
            try:
                os.killpg(proc.pid, signal.SIGINT)
                for line in proc.stdout:
                    log.write(line)
                    sys.stdout.write(line)
                proc.wait(timeout=90)
            except (KeyboardInterrupt, subprocess.TimeoutExpired):
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        finally:
            if live:
                live.close()
    code = proc.returncode if not interrupted else -2
    shutil.rmtree(tmp, ignore_errors=True)
    meta = {
        "run_id": plan["run_id"], "started": started, "finished": datetime.now().isoformat(timespec="seconds"),
        "wall_seconds": round(time.time() - t0, 1), "exit_code": code,
        "exit_meaning": EXIT_MEANING.get(code, f"k6 exit code {code}"), "command": " ".join(cmd[:-1]) + " engine/runner.js",
    }
    with open(os.path.join(run_dir, "run.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

    summary = None
    if os.path.isfile(raw) and os.path.getsize(raw) > 0:
        from . import analyze, report

        try:
            summary = analyze.analyze_run(run_dir, cfg.suite.get("report") or {})
            root = path(cfg.suite.get("results_dir", "results"))  # real root, also for suite runs
            report.write_reports(run_dir, summary, root)
            report.write_index(root)
        except Exception as e:  # keep raw results even if the analysis has a problem
            import traceback

            traceback.print_exc()
            print(color(f"Report generation failed: {e} - raw results are in {rel(run_dir)}", "red"))
    _print_outcome(run_dir, code, summary)
    return {"run_dir": run_dir, "exit_code": code, "summary": summary}


def _results_root(cfg):
    return path(cfg.suite.get("results_dir", "results"))


def _mk(p):
    try:
        os.makedirs(p, exist_ok=True)
        os.chmod(p, 0o700)
        return True
    except OSError:
        return False


def _print_outcome(run_dir, code, summary):
    print()
    print(color("━" * 78, "dim"))
    if summary:
        v = summary["verdict"]
        c = {"PASS": "green", "WARN": "yellow", "FAIL": "red"}.get(v["status"], "bold")
        print(color(f" {v['status']}  {summary['meta']['profile']['name']}  —  {v['headline']}", c))
        for t in summary["targets"].values():
            tv = t["verdict"]
            st = t["stats"]
            print(f"   {tv['status']:<4} {t['name']:<28} reqs={st['n']:<7} ok_rps={st['ok_rps']:<7} "
                  f"p95={st['p95']}ms p99={st['p99']}ms err={st['err_pct']}%")
            for f in tv["reasons"][:4]:
                print(color(f"        · {f}", "dim"))
        print()
        print(f"   Report   : {rel(os.path.join(run_dir, 'report.md'))}")
        print(f"   Dashboard: {rel(os.path.join(run_dir, 'dashboard.html'))}   (or ./ltk serve → http://localhost:8090)")
    print(f"   k6 exit  : {code} ({EXIT_MEANING.get(code, 'see k6-console.log')})")
    print(color("━" * 78, "dim"))
