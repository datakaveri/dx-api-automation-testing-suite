"""summary.json -> report.md + dashboard.html (self-contained) + results/index.html."""
import glob
import html
import json
import os
import threading
from datetime import datetime

from .util import fmt_duration, path

UI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
ICON = {"good": "✅", "warn": "⚠️", "bad": "❌"}


def _fmt(v, nd=0):
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:,.{nd}f}"
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


def markdown(s):
    m = s["meta"]
    L = []
    w = L.append
    pr = m["profile"]
    v = s["verdict"]
    w(f"# Load test report – {pr['name']} – {', '.join(s['targets'])}\n")
    w(f"**Verdict: {v['status']}** — {v['headline']}\n")
    w(f"- **Run:** `{m['run_id']}`  ·  {m['start']} → {m['end']} ({fmt_duration(m['duration_s'] or 0)})"
      f"{'  ·  time scale ' + str(m['time_scale']) if m['time_scale'] != 1 else ''}")
    w(f"- **Profile:** {pr['name']} – {pr.get('description') or pr.get('kind')}")
    w(f"- **k6:** {m.get('k6_version') or '?'} on `{m.get('machine') or '?'}` · exit {m.get('exit_code')} ({m.get('exit_meaning') or ''})")
    o = s["overall"]
    w(f"- **Requests:** {o['n']:,} · ok {o['ok']:,} · errors {o['err_pct']}% · p50 {_fmt(o['p50'])} · p95 {_fmt(o['p95'])} · "
      f"p99 {_fmt(o['p99'])} · max {_fmt(o['max'])} ms")
    w("- **Status codes:** " + ", ".join(f"`{k if k != '0' else 'no response'}`: {c:,}" for k, c in s["status_codes"].items()))
    if m.get("thresholds"):
        bad = [t for t in m["thresholds"] if not t["ok"]]
        w(f"- **k6 thresholds:** {len(m['thresholds']) - len(bad)}/{len(m['thresholds'])} passed"
          + (": failed " + ", ".join(f"`{t['metric']} {t['threshold']}`" for t in bad) if bad else ""))
    for x in m.get("warnings") or []:
        w(f"- ⚠️ {x}")
    w("")
    w("> Open `dashboard.html` (or `./ltk serve`) for interactive charts.\n")
    for t in s["targets"].values():
        markdown_target(w, t, m)
    if m.get("log_warnings"):
        w("## Messages from the run\n")
        w("```")
        for x in m["log_warnings"][:30]:
            w(x)
        w("```")
    return "\n".join(L) + "\n"


def markdown_target(w, t, m):
    v = t["verdict"]
    w(f"## {t['name']} — {v['status']}\n")
    if t.get("description"):
        w(f"_{t['description']}_  ")
    slo = t.get("slo") or {}
    w(f"{t.get('base_url') or ''} · auth `{t.get('auth')}` · rate mode `{t.get('rate_mode')}` · peak {t.get('peak_rps')} rps · "
      f"SLO p95 < {slo.get('p95_ms')} ms, p99 < {slo.get('p99_ms')} ms, errors < {(slo.get('error_rate') or 0) * 100:g}%\n")
    st = t["stats"]
    w(f"**{st['n']:,} requests** · {st['rps']} rps ({st['ok_rps']} ok) · p50 {_fmt(st['p50'])} · p95 {_fmt(st['p95'])} · "
      f"p99 {_fmt(st['p99'])} · max {_fmt(st['max'])} ms · errors {st['err_pct']}% · dropped {t.get('dropped', 0)}\n")
    if v["reasons"]:
        w("**Why:** " + " · ".join(v["reasons"]) + "\n")
    if t["findings"]:
        w("### Findings\n")
        for kind, text in t["findings"]:
            w(f"- {ICON.get(kind, '•')} {text}")
        w("")
    if t.get("preflight"):
        w("### Preflight\n")
        w("| User | Request | Status | ms | OK |")
        w("|---|---|---:|---:|---|")
        for p in t["preflight"]:
            w(f"| {p['user']} | {p['request']} | {p['status']} | {_fmt(p['ms'])} | {'✅' if p['ok'] else '❌'} |")
        w("")
    if t.get("incidents"):
        w("### Incidents (stalls and error bursts)\n")
        w(f"10-second windows where p95 exceeded {_fmt(t['incident_limit_ms'])} ms (typical p95 {_fmt(t['typical_p95_ms'])} ms) "
          "or >20% of requests failed. Check server logs/metrics at exactly these times.\n")
        w("| # | From | To | Type | Stage | Into stage | Requests | Max ms | Errors | Users hit | Token fetches | Status codes |")
        w("|---:|---|---|---|---|---:|---:|---:|---:|---:|---:|---|")
        for i, e in enumerate(t["incidents"], 1):
            into = e["into_stage_s"] or 0
            w(f"| {i} | {e['from']} | {e['to']} | {e['kind']} | `{e['stage']}` | {int(into // 60)}m{int(into % 60):02d}s | "
              f"{e['n']:,} | {_fmt(e['max_ms'])} | {e['errors']} | {e['users_hit']} | {e['token_fetches']} | "
              + ", ".join(f"{k}: {c}" for k, c in e["statuses"].items()) + " |")
        w("")
    if t.get("stages"):
        w("### Per-stage results\n")
        w("| Stage | Target rps | Achieved | OK rps | p50 | p95 | p99 | Max | Errors | Dropped | p95/p99 excl. incidents | Verdict |")
        w("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        for s in t["stages"]:
            verdict = s["verdict"] + (" – " + "; ".join(s["reasons"]) if s["reasons"] else "")
            if not s["steady"]:
                verdict = f"_(transition)_ {verdict}"
            w(f"| `{s['label']}` | {_fmt(s['target_avg_rps'], 2)} | {_fmt(s['rps'], 2)} | {_fmt(s['ok_rps'], 2)} | {_fmt(s['p50'])} | "
              f"{_fmt(s['p95'])} | {_fmt(s['p99'])} | {_fmt(s['max'])} | {s['err_pct']}% | {s['dropped']} | "
              f"{_fmt(s['clean']['p95'])} / {_fmt(s['clean']['p99'])} | {verdict} |")
        w("\n_Capacity is judged on steady stages; ramps are transitions._\n")
    if len(t.get("requests") or []) > 0:
        w("### Requests\n")
        w("| Request | Method | Weight | Count | rps | p50 | p95 | p99 | Max | Errors | Status codes |")
        w("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        for r in t["requests"]:
            w(f"| {r['name']}{' ⚠️' if r['slo_reasons'] else ''} | {r.get('method') or ''} | {_fmt(r.get('weight'))} | {r['n']:,} | "
              f"{r['rps']} | {_fmt(r['p50'])} | {_fmt(r['p95'])} | {_fmt(r['p99'])} | {_fmt(r['max'])} | {r['err_pct']}% | "
              + ", ".join(f"{k}: {c}" for k, c in list(r["statuses"].items())[:5]) + " |")
        w("")
    if len(t.get("users") or []) > 1 or any(u.get("expect") == "deny" for u in t.get("users") or []):
        w("### Results by user\n")
        w("| User | Expect | Requests | rps | OK rps | Errors | 403 | 401 | p50 | p95 | Security violations |")
        w("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for u in t["users"][:200]:
            w(f"| {u['name']} | {u['expect']} | {u['n']:,} | {u['rps']} | {u['ok_rps']} | {u['err_pct']}% | {u['s403']} | "
              f"{u['s401']} | {_fmt(u['p50'])} | {_fmt(u['p95'])} | {u['violations']} |")
        if len(t["users"]) > 200:
            w(f"| … {len(t['users']) - 200} more users (see dashboard) |||||||||||")
        w("")
    if t.get("user_timeline"):
        names = [u["name"] for u in t["users"]]
        w("#### Per-user timeline (30 s: ok / 403 / other errors)\n")
        w("| t (min) | " + " | ".join(names) + " |")
        w("|---:|" + "---:|" * len(names))
        for row in t["user_timeline"]:
            w(f"| {row['t'] / 60:.1f} | " + " | ".join("{} / {} / {}".format(*row["users"].get(n, [0, 0, 0])) for n in names) + " |")
        w("")
    for key, title in (("variants", "Latency by generated variant (e.g. query window)"),
                       ("auth_modes", "Errors by token-renewal mode"), ("machines", "Results by load machine")):
        if t.get(key):
            w(f"### {title}\n")
            if key == "auth_modes":
                w("`login` VUs log in again on every renewal (new session), `refresh` VUs reuse their session. "
                  "A big difference means the problem is tied to sessions/logins, not to the request rate.\n")
            w("| Name | Requests | p50 | p95 | p99 | Errors |")
            w("|---|---:|---:|---:|---:|---:|")
            for g in t[key]:
                w(f"| {g['name']} | {g['n']:,} | {_fmt(g['p50'])} | {_fmt(g['p95'])} | {_fmt(g['p99'])} | {g['err_pct']}% |")
            w("")
    if t.get("recovery"):
        r = t["recovery"]
        w(f"**Recovery** ({r['stage']}): {'recovered' if r['recovered'] else 'NOT recovered'}, "
          f"time to healthy: {fmt_duration(r['seconds_to_recover']) if r['seconds_to_recover'] is not None else 'never'}\n")
    if t.get("drift"):
        d = t["drift"]
        w(f"**Drift** ({d['stage']}): p95 {d['p95_first']} → {d['p95_last']} ms, slope {d['p95_slope_ms_per_hour']} ms/hour, "
          f"errors {d['err_first_pct']}% → {d['err_last_pct']}%{' — DEGRADING' if d['degrading'] else ''}\n")
    a = t.get("auth_stats") or {}
    if a.get("fetches"):
        w(f"**Tokens:** {a['fetches']} token requests ({', '.join(f'{k}: {v}' for k, v in a['by_grant'].items())}), "
          f"{a['errors']} failed, p95 {a['p95_ms']} ms\n")
    if t.get("checks"):
        w("### Checks\n")
        w("| Check | Pass | Fail |")
        w("|---|---:|---:|")
        for c in t["checks"]:
            w(f"| {c['check']} | {c['pass']:,} | {c['fail']:,} |")
        w("")
    if t.get("error_samples"):
        w("### Error responses (samples from k6-console.log)\n")
        for code, bodies in t["error_samples"].items():
            for b in bodies[:3]:
                w(f"- **HTTP {code}**: `{b[:220]}`")
        w("")
    if t.get("timeline"):
        w("<details><summary>Timeline (per bucket)</summary>\n")
        w(f"| t | Target rps | rps | OK rps | p50 | p95 | p99 | Errors | 403 | 429 | 5xx | no resp | VUs | Dropped |")
        w("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        tl = t["timeline"]
        step = max(1, len(tl) // 300)
        for b in tl[::step]:
            w(f"| {fmt_duration(b['t'])} | {_fmt(b.get('target_rps'), 2)} | {b['rps']} | {b['ok_rps']} | {_fmt(b['p50'])} | {_fmt(b['p95'])} | "
              f"{_fmt(b['p99'])} | {b['err_pct']}% | {b['s403']} | {b['s429']} | {b['s5xx']} | {b['s0']} | {_fmt(b['vus'])} | {b['dropped']} |")
        w("\n</details>\n")


def _charts_js():
    with open(os.path.join(UI, "charts.js"), encoding="utf-8") as f:
        return f.read()


def dashboard_html(summary, title=None, index_href="../index.html", has_k6=False):
    with open(os.path.join(UI, "dashboard.html"), encoding="utf-8") as f:
        tpl = f.read()
    data = json.dumps(summary, separators=(",", ":")).replace("</", "<\\/")
    t = title or f"{summary['meta']['profile']['name']} · {', '.join(summary['targets'])}"
    return (tpl.replace("/*__LTK_CHARTS__*/", _charts_js()).replace("__LTK_TITLE__", html.escape(t))
            .replace('href="../index.html" id="allruns"', f'href="{index_href}" id="allruns"')
            .replace("/*__LTK_HAS_K6__*/false", "true" if has_k6 else "false")
            .replace("/*__LTK_DATA__*/null", data))


def write_reports(run_dir, summary, results_root=None):
    root = results_root or path("results")
    try:
        index_href = os.path.relpath(os.path.join(root, "index.html"), run_dir).replace(os.sep, "/")
    except ValueError:
        index_href = "../index.html"
    with open(os.path.join(run_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write(markdown(summary))
    with open(os.path.join(run_dir, "dashboard.html"), "w", encoding="utf-8") as f:
        f.write(dashboard_html(summary, index_href=index_href,
                               has_k6=os.path.isfile(os.path.join(run_dir, "k6-dashboard.html"))))


def run_index(results_dir):
    runs = []
    for p in glob.glob(os.path.join(results_dir, "*", "summary.json")) + glob.glob(os.path.join(results_dir, "*", "*", "summary.json")):
        try:
            with open(p, encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        d = os.path.dirname(p)
        relp = os.path.relpath(d, results_dir)
        runs.append({
            "id": s["meta"]["run_id"], "path": relp.replace(os.sep, "/"), "profile": s["meta"]["profile"]["name"],
            "start": s["meta"]["start"], "duration_s": s["meta"]["duration_s"], "verdict": s["verdict"]["status"],
            "headline": s["verdict"]["headline"], "targets": list(s["targets"]),
            "n": s["overall"]["n"], "p95": s["overall"]["p95"], "p99": s["overall"]["p99"], "err_pct": s["overall"]["err_pct"],
            "ok_rps": round(sum(t["stats"]["ok_rps"] or 0 for t in s["targets"].values()), 2),
            "suite": relp.split("/")[0] if "/" in relp.replace(os.sep, "/") else None,
            "has_k6_dashboard": os.path.isfile(os.path.join(d, "k6-dashboard.html")),
        })
    runs.sort(key=lambda r: r["start"] or "", reverse=True)
    suites = []
    for p in glob.glob(os.path.join(results_dir, "*", "suite.json")):
        try:
            with open(p, encoding="utf-8") as f:
                suites.append(json.load(f))
        except (OSError, json.JSONDecodeError):
            pass
    suites.sort(key=lambda s: s.get("started", ""), reverse=True)
    return {"runs": runs, "suites": suites, "generated": datetime.now().isoformat(timespec="seconds")}


def index_html(results_dir, idx=None):
    idx = idx or run_index(results_dir)
    with open(os.path.join(UI, "index.html"), encoding="utf-8") as f:
        tpl = f.read()
    return (tpl.replace("/*__LTK_CHARTS__*/", _charts_js())
            .replace("/*__LTK_INDEX__*/null", json.dumps(idx).replace("</", "<\\/")))


def write_index(results_dir):
    idx = run_index(results_dir)
    # written aside and swapped in: `ltk serve` and runs may do this at the same time
    tmp = os.path.join(results_dir, f".index-{os.getpid()}-{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(index_html(results_dir, idx))
    os.replace(tmp, os.path.join(results_dir, "index.html"))
    return idx
