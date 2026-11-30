"""Turn k6 raw JSON output (+ the run's plan.json) into summary.json - the data behind the
markdown report, the HTML dashboard and the run index.

Works for one run, or several raw files of the same test from different machines (combine).
Only the standard library is used.
"""
import gzip
import json
import math
import os
import re
from collections import Counter, defaultdict
from datetime import datetime

FRAC = re.compile(r"(\.\d{6})\d+")
HIST_EDGES = [25, 50, 75, 100, 150, 200, 300, 400, 500, 750, 1000, 1500, 2000, 3000, 5000, 10000, 30000]


def parse_time(s):
    return datetime.fromisoformat(FRAC.sub(r"\1", s.replace("Z", "+00:00"))).timestamp()


def pct(sorted_vals, p):
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def r1(x, nd=1):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else round(x, nd)


class Interner:
    def __init__(self):
        self.ix, self.vals = {}, []

    def __call__(self, v):
        i = self.ix.get(v)
        if i is None:
            i = self.ix[v] = len(self.vals)
            self.vals.append(v)
        return i


# row layout
T, MS, ST, OK, TG, RQ, US, SG, VA, AM, MA, EX = range(12)


def load_raw(files):
    I = {k: Interner() for k in ("target", "request", "user", "stage", "variant", "auth", "machine", "expect")}
    rows, auth_rows, preflight, dropped, vus = [], [], [], [], []
    checks = defaultdict(lambda: [0, 0])  # (target, check) -> [pass, fail]
    counters = defaultdict(float)  # (metric, target) -> sum
    data_bytes = {"received": 0, "sent": 0}
    starts = []
    for path in files:
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"Point"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue  # truncated last line of an interrupted run
                m = d.get("metric")
                data = d.get("data") or {}
                tags = data.get("tags") or {}
                if m == "http_req_duration":
                    kind = tags.get("kind")
                    t = parse_time(data["time"])
                    status = int(tags.get("status") or 0)
                    ok = tags.get("expected_response") == "true"
                    if kind == "api":
                        rows.append((
                            t, data["value"], status, ok, I["target"](tags.get("target", "?")),
                            I["request"](tags.get("request", tags.get("name", "?"))), I["user"](tags.get("user", "?")),
                            I["stage"](tags.get("stage", "?")), I["variant"](tags.get("variant", "")),
                            I["auth"](tags.get("auth_mode", "")), I["machine"](tags.get("machine", "")),
                            I["expect"](tags.get("expect", "allow")),
                        ))
                    elif kind == "auth":
                        auth_rows.append((t, data["value"], status, tags.get("target", "?"), tags.get("grant", ""), tags.get("user", "")))
                    elif kind == "preflight":
                        preflight.append({"t": t, "ms": r1(data["value"]), "status": status, "ok": ok,
                                          "target": tags.get("target"), "user": tags.get("user"), "request": tags.get("request")})
                elif m == "dropped_iterations":
                    dropped.append((parse_time(data["time"]), tags.get("scenario", ""), data.get("value", 1)))
                elif m == "vus":
                    vus.append((parse_time(data["time"]), data["value"]))
                elif m == "checks":
                    key = (tags.get("target", "?"), tags.get("check", "?"))
                    checks[key][0 if data["value"] else 1] += 1
                elif m in ("security_violations", "template_unresolved", "extract_failures", "auth_token_errors",
                           "resp_429", "resp_403", "resp_401", "resp_5xx", "resp_timeout", "auth_token_fetches"):
                    counters[(m, tags.get("target", "?"))] += data.get("value", 1)
                elif m == "ltk_scenario_start":
                    starts.append(data.get("value", 0) / 1000.0)
                elif m == "data_received":
                    data_bytes["received"] += data.get("value", 0)
                elif m == "data_sent":
                    data_bytes["sent"] += data.get("value", 0)
    rows.sort(key=lambda r: r[0])
    auth_rows.sort(key=lambda r: r[0])
    return {"rows": rows, "I": I, "auth": auth_rows, "preflight": preflight, "dropped": dropped, "vus": sorted(vus),
            "checks": checks, "counters": counters, "bytes": data_bytes,
            "start": min(starts) if starts else None}


def stats(rows, duration=None):
    n = len(rows)
    if not n:
        return {"n": 0, "ok": 0, "err": 0, "err_pct": 0.0, "rps": 0.0, "ok_rps": 0.0, "avg": None, "min": None,
                "p50": None, "p90": None, "p95": None, "p99": None, "max": None}
    lat = sorted(r[MS] for r in rows)
    ok = sum(1 for r in rows if r[OK])
    if duration is None:
        duration = max(rows[-1][T] - rows[0][T], 1.0)
    duration = max(duration, 1.0)
    return {
        "n": n, "ok": ok, "err": n - ok, "err_pct": r1((n - ok) / n * 100, 2),
        "rps": r1(n / duration, 2), "ok_rps": r1(ok / duration, 2),
        "avg": r1(sum(lat) / n), "min": r1(lat[0]), "p50": r1(pct(lat, 50)), "p90": r1(pct(lat, 90)),
        "p95": r1(pct(lat, 95)), "p99": r1(pct(lat, 99)), "max": r1(lat[-1]),
    }


def status_counts(rows):
    c = Counter(r[ST] for r in rows)
    return {str(k): v for k, v in sorted(c.items(), key=lambda kv: -kv[1])}


def hist(rows):
    counts = [0] * (len(HIST_EDGES) + 1)
    for r in rows:
        ms = r[MS]
        for i, e in enumerate(HIST_EDGES):
            if ms < e:
                counts[i] += 1
                break
        else:
            counts[-1] += 1
    labels = [f"<{HIST_EDGES[0]}"] + [f"{a}-{b}" for a, b in zip(HIST_EDGES, HIST_EDGES[1:])] + [f">={HIST_EDGES[-1]}"]
    return {"labels": labels, "counts": counts}


def slo_check(s, slo):
    reasons = []
    if s["n"] == 0:
        return ["no requests"]
    if slo.get("p95_ms") and s["p95"] is not None and s["p95"] > slo["p95_ms"]:
        reasons.append(f"p95 {s['p95']:.0f} ms > {slo['p95_ms']:g}")
    if slo.get("p99_ms") and s["p99"] is not None and s["p99"] > slo["p99_ms"]:
        reasons.append(f"p99 {s['p99']:.0f} ms > {slo['p99_ms']:g}")
    if slo.get("avg_ms") and s["avg"] is not None and s["avg"] > slo["avg_ms"]:
        reasons.append(f"avg {s['avg']:.0f} ms > {slo['avg_ms']:g}")
    if slo.get("error_rate") is not None and s["err_pct"] > slo["error_rate"] * 100:
        reasons.append(f"errors {s['err_pct']:.2f}% > {slo['error_rate'] * 100:g}%")
    return reasons


def hhmmss(t):
    return datetime.fromtimestamp(t).strftime("%H:%M:%S")


# ---------------------------------------------------------------- console log --
ERR_LINE = re.compile(r"\[(?P<target>[^/\]]+)/(?P<user>[^\]]+)\] (?P<req>.+?) HTTP (?P<status>\d{1,3}) \((?P<ms>\d+) ms\): (?P<body>.*?)(?:\"? source=console)?$")


def console_samples(run_dir, limit=5):
    """Error bodies logged by the engine (one per VU per status) - shows WHO rejected requests."""
    out = defaultdict(lambda: defaultdict(list))
    warnings = []
    p = os.path.join(run_dir, "k6-console.log")
    if not os.path.isfile(p):
        return {}, []
    with open(p, encoding="utf-8", errors="replace") as f:
        for line in f:
            if "msg=" not in line:
                continue
            msg = line.split('msg="', 1)[-1].rstrip().rstrip('"').replace('\\"', '"')
            m = ERR_LINE.search(msg)
            if m:
                lst = out[m.group("target")][m.group("status")]
                body = m.group("body").strip()
                if len(lst) < limit and body not in lst:
                    lst.append(body[:300])
            elif "level=error" in line or "level=warning" in line:
                if any(k in msg for k in ("Preflight", "could not log in", "SECURITY", "token request failed",
                                          "not defined", "unknown generator", "Preflight failed", "thresholds on metrics")):
                    if msg not in warnings and len(warnings) < 40:
                        warnings.append(msg[:400])
    return {t: dict(v) for t, v in out.items()}, warnings


# --------------------------------------------------------------------- analyze --
def analyze_run(run_dir, rcfg=None, raw_files=None):
    rcfg = rcfg or {}
    with open(os.path.join(run_dir, "plan.json"), encoding="utf-8") as f:
        plan = json.load(f)
    meta_run = {}
    if os.path.isfile(os.path.join(run_dir, "run.json")):
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as f:
            meta_run = json.load(f)
    files = raw_files or [os.path.join(run_dir, "raw.json.gz")]
    D = load_raw(files)
    summary = summarize(plan, D, rcfg, run_dir, meta_run)
    with open(os.path.join(run_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=1)
    return summary


def summarize(plan, D, rcfg, run_dir, meta_run):
    rows, I = D["rows"], D["I"]
    B = int(rcfg.get("bucket_seconds", 10))
    factor = float(rcfg.get("incident_factor", 5))
    inc_err = float(rcfg.get("incident_error_rate", 0.2))
    stages = plan["stages"]
    stage_by_label = {s["label"]: i for i, s in enumerate(stages)}
    samples, log_warnings = console_samples(run_dir)
    k6sum = _k6_thresholds(run_dir)

    t0 = rows[0][T] if rows else None
    if t0 is not None and D.get("start") and 0 <= t0 - D["start"] < 600:
        t0 = D["start"]  # scenario start, so the timeline lines up with the profile stages
    t1 = rows[-1][T] if rows else None
    summary = {
        "schema": 1,
        "meta": {
            "run_id": plan["run_id"], "profile": plan["profile"], "time_scale": plan.get("time_scale", 1),
            "stages": stages, "planned_seconds": plan["total_seconds"],
            "start": datetime.fromtimestamp(t0).isoformat(timespec="seconds") if t0 else None,
            "end": datetime.fromtimestamp(t1).isoformat(timespec="seconds") if t1 else None,
            "duration_s": r1((t1 - t0) if rows else 0), "k6_version": plan.get("k6_version"),
            "machine": plan.get("machine"), "exit_code": meta_run.get("exit_code"),
            "exit_meaning": meta_run.get("exit_meaning"), "warnings": plan.get("warnings", []),
            "log_warnings": log_warnings, "thresholds": k6sum, "bucket_s": B,
            "machines": [m for m in I["machine"].vals if m],
        },
        "overall": stats(rows),
        "status_codes": status_counts(rows),
        "bytes": D["bytes"],
        "targets": {},
    }
    planned = {t["name"]: t for t in plan["targets"]}
    names = list(planned) + [n for n in I["target"].vals if n not in planned]
    by_target = defaultdict(list)
    for r in rows:
        by_target[I["target"].vals[r[TG]]].append(r)
    scen_target = {s["key"]: t["name"] for t in plan["targets"] for s in t["scenarios"]}
    for name in names:
        pt = planned.get(name, {"name": name, "slo": {}, "stage_rps": [0] * len(stages), "requests": [], "scenarios": []})
        summary["targets"][name] = analyze_target(
            name, pt, by_target.get(name, []), D, I, stages, stage_by_label, plan, B, factor, inc_err,
            samples.get(name, {}), [d for d in D["dropped"] if scen_target.get(d[1]) == name], t0,
        )
    # overall timeline (all targets)
    summary["timeline"] = timeline(rows, t0, B, D, None, stages, None) if rows else []
    summary["verdict"] = overall_verdict(summary, plan)
    return summary


def _k6_thresholds(run_dir):
    p = os.path.join(run_dir, "k6-summary.json")
    if not os.path.isfile(p):
        return []
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []
    out = []
    for metric, m in (d.get("metrics") or {}).items():
        th = m.get("thresholds")
        if not th:
            continue
        for expr, failed in th.items():
            # --summary-export: true means the threshold was crossed (failed)
            ok = not failed if isinstance(failed, bool) else bool(failed.get("ok", True))
            out.append({"metric": metric, "threshold": expr, "ok": ok})
    return out


def timeline(rows, t0, B, D, target_rps, stages, dropped):
    buckets = defaultdict(list)
    for r in rows:
        buckets[int((r[T] - t0) // B)].append(r)
    vus_b = defaultdict(list)
    for t, v in D["vus"]:
        if t >= t0:
            vus_b[int((t - t0) // B)].append(v)
    drop_b = Counter()
    for t, _, v in dropped or []:
        if t >= t0:
            drop_b[int((t - t0) // B)] += v
    out = []
    last = max(buckets) if buckets else -1
    for b in range(0, last + 1):
        rs = buckets.get(b, [])
        lat = sorted(r[MS] for r in rs)
        n = len(rs)
        ok = sum(1 for r in rs if r[OK])
        sc = Counter(r[ST] for r in rs)
        entry = {
            "t": b * B, "n": n, "rps": r1(n / B, 2), "ok_rps": r1(ok / B, 2),
            "p50": r1(pct(lat, 50)), "p95": r1(pct(lat, 95)), "p99": r1(pct(lat, 99)), "max": r1(lat[-1]) if lat else None,
            "err_pct": r1((n - ok) / n * 100, 2) if n else 0,
            "s403": sc.get(403, 0), "s429": sc.get(429, 0), "s5xx": sum(v for k, v in sc.items() if k >= 500),
            "s0": sc.get(0, 0), "s401": sc.get(401, 0),
            "vus": max(vus_b[b]) if vus_b.get(b) else None, "dropped": drop_b.get(b, 0),
        }
        if target_rps is not None:
            si = _stage_at(stages, b * B + B / 2)
            entry["target_rps"] = target_rps[si] if si is not None else None
            entry["stage"] = stages[si]["label"] if si is not None else None
        out.append(entry)
    return out


def _stage_at(stages, elapsed):
    for i, s in enumerate(stages):
        if elapsed < s["end"]:
            return i
    return len(stages) - 1 if stages else None


def analyze_target(name, pt, rows, D, I, stages, stage_by_label, plan, B, factor, inc_err, err_samples, dropped, t_run0):
    slo = pt.get("slo") or {}
    tr = pt.get("stage_rps") or [0] * len(stages)
    res = {"name": name, "description": pt.get("description", ""), "base_url": pt.get("base_url", ""),
           "slo": slo, "rate_mode": pt.get("rate_mode"), "peak_rps": pt.get("peak_rps"),
           "auth": (pt.get("auth") or {}).get("type"), "mode": pt.get("mode"), "file": pt.get("file"),
           "stats": stats(rows), "status_codes": status_counts(rows), "findings": [], "error_samples": err_samples}
    pf = [p for p in D["preflight"] if p["target"] == name]
    res["preflight"] = pf
    auth = [a for a in D["auth"] if a[3] == name]
    res["auth_stats"] = {
        "fetches": len(auth), "errors": sum(1 for a in auth if not 200 <= a[2] < 300),
        "p95_ms": r1(pct(sorted(a[1] for a in auth), 95)) if auth else None,
        "by_grant": dict(Counter(a[4] for a in auth)),
    }
    cnt = lambda m: int(D["counters"].get((m, name), 0))
    res["counters"] = {k: cnt(k) for k in ("security_violations", "template_unresolved", "extract_failures",
                                           "auth_token_errors", "resp_429", "resp_403", "resp_401", "resp_5xx", "resp_timeout")}
    res["checks"] = [{"check": c, "pass": v[0], "fail": v[1]} for (tg, c), v in sorted(D["checks"].items()) if tg == name]
    res["dropped"] = int(sum(d[2] for d in dropped))
    if not rows:
        res["stages"], res["timeline"], res["requests"], res["users"] = [], [], [], []
        res["incidents"], res["overload"] = [], []
        res["verdict"] = {"status": "FAIL", "headline": "no load-test requests recorded",
                          "reasons": ["no requests - the run stopped before load started (see k6-console.log)"]
                          + [f"preflight {p['user']}: HTTP {p['status']}" for p in pf if not p["ok"]]}
        return res
    t0 = t_run0
    t_end = rows[-1][T]
    res["timeline"] = timeline(rows, t0, B, D, tr, stages, dropped)
    res["hist"] = hist(rows)

    # ---- incidents: 10 s windows far above typical latency, or error bursts
    SB = 10
    sb = defaultdict(list)
    for r in rows:
        sb[int((r[T] - t0) // SB)].append(r)
    sb_p95 = {k: pct(sorted(x[MS] for x in v), 95) for k, v in sb.items()}
    span = max(t_end - t0, 1)
    early = [v for k, v in sorted(sb_p95.items()) if k * SB <= 0.2 * span] or list(sb_p95.values())
    typical = sorted(early)[len(early) // 2]
    stall_limit = max(factor * typical, float(slo.get("p95_ms") or 0))
    sb_err = {k: sum(1 for x in v if not x[OK]) / len(v) for k, v in sb.items()}
    keys = {k for k, v in sb_p95.items() if v > stall_limit}
    keys |= {k for k, e in sb_err.items() if e > inc_err and sum(1 for x in sb[k] if not x[OK]) >= 5}
    events = []
    for k in sorted(keys):
        if events and k - events[-1][1] <= 2:
            events[-1][1] = k
        else:
            events.append([k, k])
    overload = [(a, b) for a, b in events if (b - a + 1) * SB > 120]
    events = [(a, b) for a, b in events if (b - a + 1) * SB <= 120]
    for a, b in overload:
        keys -= set(range(a, b + 1))
    stage_start = {}
    for r in rows:
        stage_start.setdefault(r[SG], r[T])
    auth_t = [a[0] for a in auth]
    incidents = []
    for a, b in events:
        rs = [r for k in range(a, b + 1) for r in sb.get(k, [])]
        slow = any(sb_p95.get(k, 0) > stall_limit for k in range(a, b + 1))
        errs = sum(1 for r in rs if not r[OK])
        st_ix = Counter(r[SG] for r in rs).most_common(1)[0][0]
        incidents.append({
            "kind": ("stall + errors" if errs else "stall") if slow else "error burst",
            "start": t0 + a * SB, "end": t0 + (b + 1) * SB, "from": hhmmss(t0 + a * SB), "to": hhmmss(t0 + (b + 1) * SB),
            "t_rel": a * SB, "n": len(rs), "max_ms": r1(max(r[MS] for r in rs)), "errors": errs,
            "token_fetches": sum(1 for x in auth_t if t0 + a * SB - 15 <= x <= t0 + (b + 1) * SB),
            "statuses": status_counts(rs), "stage": I["stage"].vals[st_ix],
            "into_stage_s": r1(max(0.0, (t0 + a * SB) - stage_start.get(st_ix, t0)), 0),
            "users_hit": len({r[US] for r in rs if not r[OK] or r[MS] > stall_limit}),
        })
    res["incidents"] = incidents
    res["incident_limit_ms"] = r1(stall_limit)
    res["typical_p95_ms"] = r1(typical)
    res["overload"] = []
    for a, b in overload:
        rs = [r for k in range(a, b + 1) for r in sb.get(k, [])]
        errs = sum(1 for r in rs if not r[OK])
        res["overload"].append({"from": hhmmss(t0 + a * SB), "to": hhmmss(t0 + (b + 1) * SB), "t_rel": a * SB,
                                "minutes": r1((b - a + 1) * SB / 60), "n": len(rs), "err_pct": r1(errs / len(rs) * 100)})
    in_inc = lambda r: int((r[T] - t0) // SB) in keys

    # ---- per stage
    by_stage = defaultdict(list)
    for r in rows:
        by_stage[r[SG]].append(r)
    drop_by_stage = Counter()
    for t, _, v in dropped:
        si = _stage_at(stages, t - t0)
        if si is not None:
            drop_by_stage[si] += v
    stage_rows = []
    for six, rs in by_stage.items():
        label = I["stage"].vals[six]
        si = stage_by_label.get(label)
        st = stages[si] if si is not None else {"kind": "?", "duration": max(rs[-1][T] - rs[0][T], 1), "steady": False}
        dur = st["duration"]
        s = stats(rs, dur)
        tgt = tr[si] if si is not None else None
        if si is not None and st.get("ramp"):
            prev = tr[si - 1] if si > 0 else 0
            tgt_avg = (prev + tgt) / 2
        else:
            tgt_avg = tgt
        reasons = slo_check(s, slo)
        steady = bool(st.get("steady"))
        is_closed = plan["profile"].get("model") == "closed"
        # rate not delivered (allow 10 % + 2 requests of slack, short stages are discrete)
        short = bool(steady and tgt_avg and not is_closed and s["n"] < 0.9 * tgt_avg * dur - 2)
        if short:
            reasons.append(f"only {s['rps']:.2f}/{tgt_avg:g} rps delivered")
        dr = drop_by_stage.get(si, 0)
        if steady and tgt_avg and dr > 0.01 * tgt_avg * dur:
            reasons.append(f"{int(dr)} dropped iterations (VU pool exhausted / server too slow)")
        clean = [r for r in rs if not in_inc(r)]
        cs = stats(clean, dur) if clean else s
        clean_reasons = slo_check(cs, slo)
        if short:
            clean_reasons.append("rate not delivered")
        verdict = "PASS" if not reasons else ("FAIL (incidents only)" if not clean_reasons and len(clean) < len(rs) else "FAIL")
        stage_rows.append({
            "index": si if si is not None else 99, "label": label, "kind": st.get("kind"), "steady": steady,
            "ramp": st.get("ramp"), "x": st.get("x"), "target_rps": r1(tgt, 2), "target_avg_rps": r1(tgt_avg, 2),
            "duration_s": dur, **s, "dropped": int(dr), "statuses": status_counts(rs),
            "clean": {k: cs[k] for k in ("n", "p50", "p95", "p99", "err_pct", "ok_rps")}, "clean_pass": not clean_reasons,
            "reasons": reasons, "verdict": verdict,
        })
    stage_rows.sort(key=lambda s: s["index"])
    res["stages"] = stage_rows

    # ---- breakdowns
    def group(col, interner, extra=None):
        g = defaultdict(list)
        for r in rows:
            g[r[col]].append(r)
        out = []
        for k, rs in g.items():
            s = stats(rs, span)
            s["name"] = interner.vals[k]
            s["statuses"] = status_counts(rs)
            if extra:
                extra(s, rs)
            out.append(s)
        return sorted(out, key=lambda s: -s["n"])

    req_slo = {r["name"]: r.get("slo") for r in pt.get("requests", [])}
    req_meta = {r["name"]: r for r in pt.get("requests", [])}

    def req_extra(s, rs):
        m = req_meta.get(s["name"], {})
        s["method"] = m.get("method")
        s["weight"] = m.get("weight")
        own = req_slo.get(s["name"]) or {}
        s["slo_reasons"] = slo_check(s, {**slo, **own})

    res["requests"] = group(RQ, I["request"], req_extra)
    deny = I["expect"].ix.get("deny")

    def user_extra(s, rs):
        s["expect"] = "deny" if deny is not None and rs[0][EX] == deny else "allow"
        s["s403"] = sum(1 for r in rs if r[ST] == 403)
        s["s401"] = sum(1 for r in rs if r[ST] == 401)
        s["violations"] = sum(1 for r in rs if s["expect"] == "deny" and 200 <= r[ST] < 300)

    res["users"] = group(US, I["user"], user_extra)
    if len({r[VA] for r in rows}) > 1 or I["variant"].vals[rows[0][VA]]:
        res["variants"] = _variant_groups(rows, I, span)
    if len({r[AM] for r in rows}) > 1:
        res["auth_modes"] = group(AM, I["auth"])
    if len({r[MA] for r in rows}) > 1:
        res["machines"] = group(MA, I["machine"])
    # per-user timeline (30 s: ok / 403 / other)
    if 1 < len(res["users"]) <= 30:
        ut = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
        for r in rows:
            c = ut[int((r[T] - t0) // 30)][I["user"].vals[r[US]]]
            c[0 if r[OK] else (1 if r[ST] == 403 else 2)] += 1
        res["user_timeline"] = [{"t": k * 30, "users": {u: v for u, v in ut[k].items()}} for k in sorted(ut)]

    # ---- capacity / knee / recovery / drift / rate limiting
    analyze_capacity(res, stage_rows, plan, slo)
    analyze_recovery(res, stage_rows, by_stage, I, slo)
    analyze_drift(res, rows, stage_rows, by_stage, stage_by_label, I, slo)
    analyze_limits(res, rows, stage_rows)
    res["verdict"] = target_verdict(res, plan, slo)
    return res


def _variant_groups(rows, I, span):
    g = defaultdict(list)
    for r in rows:
        for part in (I["variant"].vals[r[VA]] or "-").split(","):
            g[part].append(r)
    out = []
    for k, rs in g.items():
        s = stats(rs, span)
        s["name"] = k
        out.append(s)
    return sorted(out, key=lambda s: s["name"])


def analyze_capacity(res, stage_rows, plan, slo):
    steady = [s for s in stage_rows if s["steady"] and s["kind"] not in ("recovery", "baseline")]
    steady_sorted = sorted(steady, key=lambda s: (s["target_avg_rps"] or 0))
    sustained, first_fail = None, None
    for s in steady_sorted:
        if s["clean_pass"] and first_fail is None:
            sustained = s
        elif not s["clean_pass"] and first_fail is None:
            first_fail = s
    res["capacity"] = {
        "sustained_rps": sustained["rps"] if sustained else None,
        "sustained_stage": sustained["label"] if sustained else None,
        "degrades_at_rps": first_fail["target_avg_rps"] if first_fail else None,
        "degrades_stage": first_fail["label"] if first_fail else None,
        "degrade_reasons": first_fail["reasons"] if first_fail else [],
        "max_ok_rps": max((s["ok_rps"] for s in steady), default=None),
        "knee": [{"stage": s["label"], "rps": s["rps"], "target": s["target_avg_rps"], "p95": s["clean"]["p95"],
                  "p99": s["clean"]["p99"], "err_pct": s["err_pct"]} for s in steady_sorted],
    }
    best = max(steady, key=lambda x: x["ok_rps"]) if steady else None
    if best and any((h["target_avg_rps"] or 0) > (best["target_avg_rps"] or 0) and h["ok_rps"] < 0.9 * best["ok_rps"] for h in steady):
        res["capacity"]["collapse"] = True
        res["findings"].append(("bad", f"Congestion collapse: max successful throughput ≈ {best['ok_rps']:.1f} rps at "
                                f"{best['label']}; more load REDUCED successful throughput (no graceful load shedding)"))
    if sustained:
        res["findings"].append(("good", f"Sustained capacity within SLO: ~{sustained['rps']:.2f} rps "
                                f"({sustained['label']}: p95 {sustained['clean']['p95']} ms, p99 {sustained['clean']['p99']} ms)"))
    elif steady:
        res["findings"].append(("bad", "No steady stage met the SLOs - out of SLO even at the lowest tested load"))
    if first_fail:
        res["findings"].append(("warn", f"Degrades at ~{first_fail['target_avg_rps']:g} rps ({first_fail['label']}): "
                                + "; ".join(first_fail["reasons"])))
    elif len(steady) > 1:
        res["findings"].append(("good", "No steady stage failed - the breaking point is above the highest load tested"))


def analyze_recovery(res, stage_rows, by_stage, I, slo):
    rec = next((s for s in stage_rows if s["kind"] == "recovery"), None)
    base = next((s for s in stage_rows if s["kind"] in ("baseline", "warmup", "smoke", "hold") and s["n"]), None)
    if not rec or not base:
        return
    six = I["stage"].ix.get(rec["label"])
    rrows = by_stage.get(six, [])
    if not rrows:
        return
    rs0 = rrows[0][T]
    limit = max(1.5 * (base["p95"] or 0), float(slo.get("p95_ms") or 0))
    max_err = float(slo.get("error_rate") or 0.01) * 100
    wins = defaultdict(list)
    for r in rrows:
        wins[int((r[T] - rs0) // 30)].append(r)
    healthy = {k: (stats(v)["p95"] <= limit and stats(v)["err_pct"] <= max_err) for k, v in wins.items()}
    after = next((k for k in sorted(healthy) if all(healthy[j] for j in sorted(healthy) if j >= k)), None)
    ok = rec["err_pct"] <= max_err and (rec["p95"] or 0) <= limit
    res["recovery"] = {"stage": rec["label"], "recovered": ok, "seconds_to_recover": after * 30 if after is not None else None,
                       "p95": rec["p95"], "err_pct": rec["err_pct"], "baseline_p95": base["p95"]}
    if after is None:
        res["findings"].append(("bad", "Did NOT recover within the recovery phase"))
    else:
        res["findings"].append(("good" if ok else "warn", f"Recovery: healthy again after ~{after * 30 / 60:.1f} min "
                                f"(recovery p95 {rec['p95']} ms vs baseline {base['p95']} ms, errors {rec['err_pct']}%)"))


def analyze_drift(res, rows, stage_rows, by_stage, stage_by_label, I, slo):
    """Soak: is latency/error rate creeping up over time? (linear trend on 1-min p95)"""
    long_steady = [s for s in stage_rows if s["steady"] and s["duration_s"] >= 600]
    if not long_steady:
        return
    s = max(long_steady, key=lambda x: x["duration_s"])
    six = I["stage"].ix.get(s["label"])
    rs = by_stage.get(six, [])
    if len(rs) < 100:
        return
    a0 = rs[0][T]
    mins = defaultdict(list)
    for r in rs:
        mins[int((r[T] - a0) // 60)].append(r)
    pts = [(k, pct(sorted(x[MS] for x in v), 95), sum(1 for x in v if not x[OK]) / len(v) * 100) for k, v in sorted(mins.items()) if len(v) >= 5]
    if len(pts) < 6:
        return
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs) or 1
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den  # ms per minute
    q = max(1, len(pts) // 5)
    first = sorted(ys[:q])[len(ys[:q]) // 2]
    last = sorted(ys[-q:])[len(ys[-q:]) // 2]
    e_first = sum(p[2] for p in pts[:q]) / q
    e_last = sum(p[2] for p in pts[-q:]) / q
    drift = {"stage": s["label"], "p95_slope_ms_per_hour": r1(slope * 60), "p95_first": r1(first), "p95_last": r1(last),
             "err_first_pct": r1(e_first, 2), "err_last_pct": r1(e_last, 2),
             "series": [{"min": p[0], "p95": r1(p[1]), "err_pct": r1(p[2], 2)} for p in pts]}
    drift["degrading"] = (last > 1.3 * first and slope > 0) or (e_last > e_first + 1)
    res["drift"] = drift
    if drift["degrading"]:
        res["findings"].append(("warn", f"Slow degradation during {s['label']}: p95 {r1(first)} → {r1(last)} ms "
                                f"({drift['p95_slope_ms_per_hour']:+} ms/hour), errors {r1(e_first, 2)}% → {r1(e_last, 2)}% "
                                "- check for leaks / growing queues / GC"))
    else:
        res["findings"].append(("good", f"No drift over {s['duration_s'] / 60:.0f} min ({s['label']}): p95 {r1(first)} → {r1(last)} ms"))


def analyze_limits(res, rows, stage_rows):
    st = res["stats"]
    sc = Counter(r[ST] for r in rows)
    n = len(rows)
    for code, label in ((429, "429 Too Many Requests"), (403, "403 Forbidden")):
        c = sc.get(code, 0)
        if c and c / n > 0.005:
            first = next((s for s in stage_rows if s["statuses"].get(str(code))), None)
            ok_rps = [s["ok_rps"] for s in stage_rows if s["steady"]]
            plateau = ""
            if ok_rps and first:
                plateau = f"; successful rps tops out at ~{max(ok_rps):.2f} ({max(ok_rps) * 60:.0f}/min)"
            res["findings"].append(("warn", f"{c:,} × {label} ({c / n * 100:.1f}%), first in {first['label'] if first else '?'}"
                                    f"{plateau} - looks like rate limiting / gateway policy; check error bodies below"))
    if sc.get(0):
        res["findings"].append(("bad", f"{sc[0]:,} requests got no response (timeouts / connection errors)"))
    s5 = sum(v for k, v in sc.items() if k >= 500)
    if s5:
        res["findings"].append(("bad", f"{s5:,} server errors (5xx)"))
    if res["dropped"]:
        res["findings"].append(("warn", f"{res['dropped']:,} dropped iterations - k6 could not start requests on time "
                                "(server too slow for the rate, or max_vus too low)"))
    if res["incidents"]:
        lim = res["incident_limit_ms"]
        res["findings"].append(("warn", f"{len(res['incidents'])} incident(s): latency > {lim:.0f} ms (typical p95 "
                                f"{res['typical_p95_ms']:.0f} ms) or error bursts - times listed in the report"))
    for o in res["overload"]:
        res["findings"].append(("bad", f"Sustained overload {o['from']}–{o['to']} ({o['minutes']} min): {o['err_pct']:.0f}% of {o['n']:,} failed"))
    c = res["counters"]
    if c["security_violations"]:
        res["findings"].append(("bad", f"SECURITY: {c['security_violations']:,} requests SUCCEEDED for users that must be denied"))
    elif any(u.get("expect") == "deny" for u in res["users"]):
        res["findings"].append(("good", "Access control held: every request from deny-users was rejected"))
    if c["template_unresolved"]:
        res["findings"].append(("warn", f"{c['template_unresolved']:,} requests had undefined {{{{variables}}}} - see warnings"))
    if res["auth_stats"]["errors"]:
        res["findings"].append(("warn", f"{res['auth_stats']['errors']} token requests failed"))
    modes = res.get("auth_modes") or []
    if len(modes) == 2 and all(m["n"] > 50 for m in modes):
        a, b = modes
        if abs(a["err_pct"] - b["err_pct"]) > max(2.0, 0.5 * max(a["err_pct"], b["err_pct"])):
            res["findings"].append(("warn", f"Errors differ by token-renewal mode: {a['name']} {a['err_pct']}% vs "
                                    f"{b['name']} {b['err_pct']}% - sessions/logins are involved"))
    slow = [r for r in res["requests"] if r["slo_reasons"]]
    if slow and len(res["requests"]) > 1:
        res["findings"].append(("warn", "Requests outside SLO: " + ", ".join(f"{r['name']} (p95 {r['p95']} ms, err {r['err_pct']}%)" for r in slow[:5])))


def target_verdict(res, plan, slo):
    kind = plan["profile"].get("kind") or plan["profile"]["name"]
    reasons, warn = [], []
    bad_pf = [p for p in res["preflight"] if not p["ok"]]
    if bad_pf:
        reasons.append(f"preflight failed for {', '.join(sorted({p['user'] for p in bad_pf}))}")
    if res["counters"]["security_violations"]:
        reasons.append("security violations")
    st = res["stages"]
    steady = [s for s in st if s["steady"]]
    fails = [s for s in steady if not s["clean_pass"]]
    if kind in ("stress",):
        low = [s for s in fails if (s.get("x") or 0) <= 1]
        if low:
            reasons.append(f"fails at or below peak: {', '.join(s['label'] for s in low)}")
        elif fails:
            warn.append(f"breaks above peak at {res['capacity']['degrades_stage']} (expected for stress)")
        rec = res.get("recovery")
        if rec and not rec["recovered"]:
            reasons.append("did not recover after overload")
    elif kind == "spike":
        for s in fails:
            if s["kind"] in ("baseline", "recovery"):
                reasons.append(f"{s['label']}: " + "; ".join(s["reasons"]))
            else:
                warn.append(f"{s['label']}: " + "; ".join(s["reasons"]))
    elif kind == "breakpoint":
        cap = res["capacity"]
        if cap["degrades_stage"]:
            warn.append(f"breaking point ~{cap['degrades_at_rps']:g} rps ({cap['degrades_stage']}); "
                        f"last good ~{cap['sustained_rps'] or 0:g} rps")
    else:
        for s in fails:
            reasons.append(f"{s['label']}: " + "; ".join(s["reasons"]))
        if not steady:
            r = slo_check(res["stats"], slo)
            reasons += r
    if res["incidents"]:
        warn.append(f"{len(res['incidents'])} incident(s)")
    if res.get("drift", {}).get("degrading"):
        warn.append("latency/errors drift upwards")
    if res["dropped"] and not reasons:
        warn.append(f"{res['dropped']} dropped iterations")
    status = "FAIL" if reasons else ("WARN" if warn else "PASS")
    s = res["stats"]
    headline = f"{s['n']:,} requests, {s['ok_rps']} ok rps, p95 {s['p95']} ms, errors {s['err_pct']}%"
    return {"status": status, "headline": headline, "reasons": reasons + warn}


def overall_verdict(summary, plan):
    order = {"PASS": 0, "WARN": 1, "FAIL": 2}
    ts = list(summary["targets"].values())
    worst = max((t["verdict"]["status"] for t in ts), key=lambda s: order[s], default="FAIL")
    if summary["meta"]["exit_code"] in (108,) and worst == "PASS":
        worst = "FAIL"
    s = summary["overall"]
    head = f"{len(ts)} target(s), {s['n']:,} requests, p95 {s['p95']} ms, errors {s['err_pct']}%"
    if summary["meta"]["exit_code"] == 108:
        head += " — test aborted early"
    elif summary["meta"]["exit_code"] == -2:
        head += " — interrupted"
    return {"status": worst, "headline": head}
