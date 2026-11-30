"""ltk command line.  ./ltk --help   ·   ./ltk <command> --help"""
import argparse
import json
import os
import shutil
import signal
import sys
import time
from datetime import datetime

from . import __version__
from .util import LtkError, color, fmt_duration, parse_kv, path, rel, slug, to_seconds

EPILOG = """
examples:
  ./ltk list                                     targets, profiles and recent runs
  ./ltk plan -t dataplane-uat -p load            show exactly what would run (no traffic)
  ./ltk check -t dataplane-uat                   log every user in once (no load)
  ./ltk run  -t dataplane-uat -p smoke           one target, one profile
  ./ltk run  --all -p load                       every enabled target at the same time
  ./ltk run  --tag uat -p load --sequential      targets tagged uat, one after another
  ./ltk run  -t dataplane-uat -p soak --param minutes=60 --peak 8
  ./ltk run  -t dataplane-uat -p stress --time-scale 0.1 --yes    quick dry run (1/10 duration)
  ./ltk run  -t dataplane-uat -p smoke --curl "curl 'https://uat.iudx.io/...'"   only this curl,
                                                 with the target's auth + users
  ./ltk run  --curl-file my.curl --auth-from dataplane-uat -p smoke   ad-hoc curls
  ./ltk run  --postman c.json --env e.json --auth-from dataplane-uat -p smoke
  ./ltk run  -t server3 -p load --request "Orders/*" --users "user1,user2"
  ./ltk suite -t dataplane-uat --yes             smoke → load → stress → spike → soak → step → breakpoint
  ./ltk import postman c.json --env e.json --name server3
  ./ltk serve                                    web UI with all runs: http://localhost:8090
"""


def _cfg():
    from .config import Config

    return Config()


# ---------------------------------------------------------------- helpers ---
def _add_selection(p):
    g = p.add_argument_group("what to run")
    g.add_argument("-t", "--target", action="append", default=[], help="target name or glob (repeat or comma-separate)")
    g.add_argument("--tag", action="append", default=[], help="all targets with this tag")
    g.add_argument("--all", action="store_true", help="all enabled targets")
    g.add_argument("--request", action="append", default=[], help="only requests matching this glob (name or folder/name)")
    g.add_argument("--exclude", action="append", default=[], help="skip requests matching this glob")
    g.add_argument("--users", action="append", default=[], help="only these users (names/globs)")
    g.add_argument("--user-limit", type=int, help="use only the first N users")
    src = p.add_argument_group("ad-hoc requests (replace the target's requests, keep its auth/users)")
    src.add_argument("--curl", action="append", default=[], help="a curl command (repeatable)")
    src.add_argument("--curl-file", action="append", default=[], help="file with one or more curl commands")
    src.add_argument("--postman", help="Postman collection file")
    src.add_argument("--env", action="append", default=[], help="Postman environment file (repeatable)")
    src.add_argument("--folder", action="append", default=[], help="Postman folder(s) to include")
    src.add_argument("--auth-from", help="ad-hoc run without -t: take auth, users, traffic and SLOs from this target")
    src.add_argument("--name", help="name of the ad-hoc target (default: adhoc)")
    src.add_argument("--base-url", help="base URL for relative URLs / rebase")
    src.add_argument("--token", help="ad-hoc static bearer token (short smoke tests only)")


def _add_tuning(p):
    g = p.add_argument_group("tuning")
    g.add_argument("-P", "--param", action="append", default=[], help="profile param key=value (e.g. minutes=60, levels=0.5,1)")
    g.add_argument("--peak", type=float, help="override the target peak rps (per_user: users scaled to this total)")
    g.add_argument("--rate-mode", choices=["per_user", "shared"], help="override traffic.rate_mode")
    g.add_argument("--max-vus", type=int, help="cap VUs per target")
    g.add_argument("--time-scale", type=float, default=1.0, help="multiply all stage durations (0.1 = quick dry run)")
    g.add_argument("--slo-p95", type=float)
    g.add_argument("--slo-p99", type=float)
    g.add_argument("--slo-err", type=float, help="max error rate, e.g. 0.01")
    g.add_argument("--grant-mode", choices=["refresh", "login", "mixed"], help="override auth.grant_mode")
    g.add_argument("--renew", choices=["jitter", "sync"], help="override auth.renew")
    g.add_argument("--log-errors", type=int, default=1, help="error bodies logged per VU per status (0 = off)")
    g.add_argument("--no-preflight-abort", action="store_true", help="keep going even if the preflight fails")


def _split(vals):
    out = []
    for v in vals or []:
        out += [x.strip() for x in str(v).split(",") if x.strip()]
    return out


def _opts(a):
    slo = {}
    if a.slo_p95:
        slo["p95_ms"] = a.slo_p95
    if a.slo_p99:
        slo["p99_ms"] = a.slo_p99
    if a.slo_err is not None:
        slo["error_rate"] = a.slo_err
    params = parse_kv(a.param)
    auth_over = {}
    if a.grant_mode:
        auth_over["grant_mode"] = a.grant_mode
    if a.renew:
        auth_over["renew"] = a.renew
    o = {
        "params": params, "peak": a.peak, "rate_mode": a.rate_mode, "max_vus": a.max_vus, "time_scale": a.time_scale,
        "slo": slo or None, "requests": _split(a.request), "exclude": _split(a.exclude), "users": _split(a.users),
        "user_limit": a.user_limit, "log_errors": a.log_errors, "no_preflight_abort": a.no_preflight_abort,
        "auth_over": auth_over,
    }
    srcs = []
    if a.curl:
        srcs.append({"curl": a.curl})
    if a.curl_file:
        srcs.append({"curl_file": [os.path.abspath(f) for f in a.curl_file]})
    if a.postman:
        s = {"postman": os.path.abspath(a.postman)}
        if a.env:
            s["env"] = [os.path.abspath(e) for e in a.env]
        if a.folder:
            s["folders"] = a.folder
        srcs.append(s)
    if srcs:
        o["replace_sources"] = srcs
    return o


def _select(cfg, a, opts):
    names = _split(a.target)
    if names or a.tag or a.all:
        ts = cfg.select_targets(names, _split(a.tag), a.all)
        if not ts:
            raise LtkError(f"No targets matched ({', '.join(names + _split(a.tag)) or '--all'}). "
                           f"Available: {', '.join(cfg.targets) or '(none)'}")
        missing = [n for n in names if "*" not in n and n not in cfg.targets]
        if missing:
            raise LtkError(f"Unknown target(s): {', '.join(missing)}. Available: {', '.join(cfg.targets)}")
        if a.base_url:
            for t in ts:
                t["base_url"] = a.base_url
                t["rebase"] = True
        return ts
    # ad-hoc target from --curl/--postman
    if not opts.get("replace_sources"):
        raise LtkError("Say what to run: -t <target>, --tag <tag>, --all, or --curl/--curl-file/--postman")
    over = {}
    if a.auth_from:
        base = cfg.target(a.auth_from)
        over = {k: base[k] for k in ("auth", "users", "traffic", "slo", "timeout", "insecure", "vars", "preflight") if k in base}
        over["base_url"] = a.base_url or base.get("base_url")
    elif a.token:
        over = {"auth": {"type": "static", "token": a.token}}
    if a.base_url:
        over["base_url"] = a.base_url
    t = cfg.new_target(a.name or "adhoc", **over)
    t["sources"] = opts.pop("replace_sources")
    t["description"] = "ad-hoc run from the command line"
    return [t]


def _confirm(cfg, profile_name, a, targets):
    spec = cfg.profile(profile_name)
    if not spec.get("heavy") or not cfg.suite.get("confirm_heavy", True) or a.yes:
        return True
    msg = (f"'{profile_name}' is a heavy test ({spec.get('description', '')}) against "
           f"{', '.join(t['name'] for t in targets)}.\nTell the environment owners (DevOps) first. Continue? [y/N] ")
    if not sys.stdin.isatty():
        raise LtkError(f"'{profile_name}' is a heavy profile - add --yes to run it non-interactively")
    return input(msg).strip().lower() in ("y", "yes")


# ---------------------------------------------------------------- commands ---
def cmd_list(a):
    cfg = _cfg()
    what = a.what or "all"
    if what in ("all", "targets"):
        print(color("Targets", "bold") + f"  (config/targets/)")
        for n, t in cfg.targets.items():
            srcs = []
            for s in t.get("sources") or []:
                for k, v in s.items():
                    if k in ("curl_file", "postman"):
                        srcs.append(f"{k}:{os.path.basename(str(v))}")
                    elif k in ("curl", "requests"):
                        srcs.append(f"{k}:{len(v) if isinstance(v, list) else 1}")
            print(f"  {'●' if t.get('enabled', True) else '○'} {n:<26} {t.get('base_url') or '':<28} auth={(t.get('auth') or {}).get('type', 'none'):<9} "
                  f"tags={','.join(t.get('tags') or [])}  {' '.join(s[:40] for s in srcs)}")
        if not cfg.targets:
            print("  (none) - copy config/targets/_template.yaml, or ./ltk import ...")
        print("  ● enabled  ○ disabled (runs only when named with -t)\n")
    if what in ("all", "profiles"):
        from .profiles import build_profile

        print(color("Profiles", "bold") + "  (config/profiles/)")
        for n, spec in cfg.profiles.items():
            try:
                d = build_profile(n, spec)["human_duration"]
            except LtkError:
                d = "?"
            print(f"  {n:<12} {d:>7}  {'heavy ' if spec.get('heavy') else '      '}{spec.get('description', '')}")
        print()
    if what in ("all", "runs"):
        from .report import run_index

        idx = run_index(path(cfg.suite.get("results_dir", "results")))
        print(color("Recent runs", "bold") + "  (results/)")
        for r in idx["runs"][: a.limit]:
            c = {"PASS": "green", "WARN": "yellow", "FAIL": "red"}.get(r["verdict"], "bold")
            print(f"  {color(r['verdict'], c):<4} {r['id']:<60} p95={r['p95']}ms err={r['err_pct']}%")
        if not idx["runs"]:
            print("  (none yet)")
    return 0


def cmd_plan(a):
    from .plan import build_plan, describe_plan

    cfg = _cfg()
    opts = _opts(a)
    targets = _select(cfg, a, opts)
    for g, prm in _groups(targets, a.profile, _profile_params(a, a.profile), "parallel"):
        plan, secrets = build_plan(cfg, g, a.profile, {**opts, "params": prm})
        if a.json:
            from .plan import redact

            print(json.dumps(redact(plan), indent=2))
        else:
            print(describe_plan(plan, secrets))
    return 0


def cmd_validate(a):
    """Compile every target with the smoke profile - catches config errors without traffic."""
    from .plan import build_plan

    cfg = _cfg()
    bad = 0
    targets = cfg.select_targets(_split(a.target), None, not a.target, include_disabled=True)
    for t in targets:
        try:
            _check_target_suite(cfg, t)
            plan, secrets = build_plan(cfg, [t], "smoke", {"time_scale": 1})
            et = plan["targets"][0]
            print(f"{color('OK  ', 'green')} {t['name']:<26} {len(et['requests'])} requests, {et['user_count']} users, auth={et['auth']['type']}")
            if t.get("suite"):
                own = _target_profiles(t, cfg.suite["suite"]["profiles"])
                prm = (t["suite"].get("params") or {})
                print(f"       suite: {', '.join(own) or '(nothing)'}" + (f" · own params for {', '.join(prm)}" if prm else ""))
            for w in plan["warnings"]:
                print(color(f"       ⚠ {w}", "yellow"))
        except LtkError as e:
            bad += 1
            print(f"{color('FAIL', 'red')} {t['name']:<26} {e}")
    from .profiles import build_profile

    for n, spec in cfg.profiles.items():
        try:
            build_profile(n, spec)
        except LtkError as e:
            bad += 1
            print(f"{color('FAIL', 'red')} profile {n}: {e}")
    print(f"\n{len(targets)} targets, {len(cfg.profiles)} profiles, {bad} problem(s)")
    return 1 if bad else 0


def cmd_check(a):
    """Log every user in once (no load) - finds wrong passwords / missing access before a long run."""
    import urllib.error
    import urllib.parse
    import urllib.request

    from .plan import build_plan

    cfg = _cfg()
    opts = _opts(a)
    targets = _select(cfg, a, opts)
    plan, secrets = build_plan(cfg, targets, "smoke", opts)
    bad = 0
    for t in plan["targets"]:
        au = t["auth"]
        users = secrets[t["user_offset"]: t["user_offset"] + t["user_count"]]
        print(color(f"{t['name']}: {len(users)} users, auth={au['type']}", "bold"))
        if au["type"] not in ("oauth2",):
            print("  (only oauth2/keycloak logins can be checked here; preflight checks the rest at run time)")
            continue
        for u in users:
            form = {"client_id": au["client_id"], "grant_type": "password" if au.get("grant") == "password" and u["username"] else "client_credentials"}
            if au.get("client_secret"):
                form["client_secret"] = au["client_secret"]
            if form["grant_type"] == "password":
                form.update(username=u["username"], password=u["password"])
            if au.get("scope"):
                form["scope"] = au["scope"]
            req = urllib.request.Request(au["token_url"], data=urllib.parse.urlencode(form).encode(), method="POST")
            t0 = time.time()
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    j = json.loads(r.read())
                    print(f"  {color('OK  ', 'green')} {u['name']:<24} {(time.time() - t0) * 1000:5.0f} ms  token lifetime {j.get('expires_in')} s")
            except urllib.error.HTTPError as e:
                bad += 1
                body = e.read().decode(errors="replace")[:160]
                print(f"  {color('FAIL', 'red')} {u['name']:<24} HTTP {e.code} {body}")
            except OSError as e:
                bad += 1
                print(f"  {color('FAIL', 'red')} {u['name']:<24} {e}")
    return 1 if bad else 0


def _target_profiles(t, base):
    """A target's own suite list: `suite.profiles` replaces the global list, `suite.skip` removes from it."""
    s = t.get("suite") or {}
    lst = list(s["profiles"]) if s.get("profiles") else list(base)
    skip = set(s.get("skip") or [])
    return [p for p in lst if p not in skip]


def _target_params(t, profile):
    """A target's own params for one profile (`suite.params.<profile>`)."""
    return dict(((t.get("suite") or {}).get("params") or {}).get(profile) or {})


def _check_target_suite(cfg, t):
    s = t.get("suite") or {}
    if not isinstance(s, dict):
        raise LtkError(f"{t['name']}: 'suite' must be a mapping (profiles / skip / params)")
    unknown = set(s) - {"profiles", "skip", "params"}
    if unknown:
        raise LtkError(f"{t['name']}: unknown key(s) in suite: {', '.join(sorted(unknown))} (use profiles / skip / params)")
    for p in list(s.get("profiles") or []) + list(s.get("skip") or []) + list((s.get("params") or {}).keys()):
        cfg.profile(p)  # raises on unknown profile names


def _groups(targets, profile, cli_params, mode):
    """-> [(targets, params)]. Target params sit under --param values; targets with different params never share
    one k6 run (parallel mode), sequential mode is one target per run anyway."""
    if mode != "parallel":
        return [([t], {**_target_params(t, profile), **cli_params}) for t in targets]
    out = {}
    for t in targets:
        prm = {**_target_params(t, profile), **cli_params}
        out.setdefault(json.dumps(prm, sort_keys=True, default=str), (prm, []))[1].append(t)
    return [(ts, prm) for prm, ts in out.values()]


def _run_one(cfg, targets, profile, opts, a, run_id=None, out_root=None):
    from .plan import build_plan, describe_plan
    from .runner import run_plan

    o = dict(opts)
    if run_id:
        o["run_id"] = run_id
    plan, secrets = build_plan(cfg, targets, profile, o)
    print(describe_plan(plan, secrets))
    return run_plan(cfg, plan, secrets, out_root=out_root, quiet=a.quiet)


def cmd_run(a):
    cfg = _cfg()
    opts = _opts(a)
    targets = _select(cfg, a, opts)
    if not _confirm(cfg, a.profile, a, targets):
        print("cancelled")
        return 1
    mode = "sequential" if a.sequential else "parallel" if a.parallel else cfg.suite.get("multi_target", "parallel")
    if a.no_dashboard:
        cfg.suite["k6"]["web_dashboard"] = False
    base = cfg.suite["suite"]["profiles"]
    for t in targets:
        _check_target_suite(cfg, t)
        if t.get("suite") and a.profile not in _target_profiles(t, base):
            print(color(f"note: {a.profile} is not in {t['name']}'s suite list - running it anyway because you asked", "yellow"))
    groups = _groups(targets, a.profile, _profile_params(a, a.profile), mode)
    worst = 0
    for i, (g, prm) in enumerate(groups):
        if i and a.cooldown:
            print(f"cooldown {a.cooldown} ...")
            time.sleep(to_seconds(a.cooldown))
        res = _run_one(cfg, g, a.profile, {**opts, "params": prm}, a)
        st = (res["summary"] or {}).get("verdict", {}).get("status", "FAIL")
        worst = max(worst, {"PASS": 0, "WARN": 0, "FAIL": 1}.get(st, 1))
        if res["exit_code"] == -2:
            return 130
    return worst


def cmd_suite(a):
    """The full campaign: each profile in order, gates, cooldown, one suite summary."""
    from .report import write_index

    cfg = _cfg()
    opts = _opts(a)
    targets = _select(cfg, a, opts)
    base = list(cfg.suite["suite"]["profiles"])
    for t in targets:
        _check_target_suite(cfg, t)
    if a.profiles:  # command line wins for every target
        profiles = _split(a.profiles)
        per = {t["name"]: list(profiles) for t in targets}
    else:
        per = {t["name"]: _target_profiles(t, base) for t in targets}
        profiles = []
        for p in base + [p for t in targets for p in per[t["name"]]]:
            if p not in profiles and any(p in v for v in per.values()):
                profiles.append(p)
    for p in profiles:
        cfg.profile(p)
    if not profiles:
        raise LtkError("nothing to run - every selected target skips every profile")
    stop = set(_split(a.stop_on_fail) or cfg.suite["suite"].get("stop_on_fail") or [])
    heavy = [p for p in profiles if cfg.profile(p).get("heavy")]
    if heavy and cfg.suite.get("confirm_heavy", True) and not a.yes:
        if not sys.stdin.isatty():
            raise LtkError(f"suite includes heavy profiles ({', '.join(heavy)}) - add --yes")
        if input(f"Suite runs heavy profiles {', '.join(heavy)} against {', '.join(t['name'] for t in targets)}. "
                 "Tell DevOps first. Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1
    a.yes = True
    if a.no_dashboard:
        cfg.suite.setdefault("k6", {})["web_dashboard"] = False
    from .profiles import build_profile

    mode = "sequential" if a.sequential else "parallel" if a.parallel else cfg.suite.get("multi_target", "parallel")

    def _secs(p):
        ds = [build_profile(p, cfg.profile(p), prm, opts["time_scale"])["total_seconds"]
              for _, prm in _groups([t for t in targets if p in per[t["name"]]], p, _profile_params(a, p), mode)]
        return sum(ds)

    total = sum(_secs(p) for p in profiles)
    suite_id = f"suite_{datetime.now().strftime('%Y%m%d-%H%M%S')}_{slug('+'.join(t['name'] for t in targets))[:50]}"
    root = path(cfg.suite.get("results_dir", "results"))
    sdir = os.path.join(root, suite_id)
    os.makedirs(sdir, exist_ok=True)
    cooldown = to_seconds(a.cooldown or cfg.suite["suite"].get("cooldown", "60s"))
    print(color(f"Suite {suite_id}: {' → '.join(profiles)}  (~{fmt_duration(total + cooldown * (len(profiles) - 1))} of load)", "bold"))
    if len({tuple(v) for v in per.values()}) > 1 or any(t.get("suite") for t in targets):
        for n, v in per.items():
            print(f"  {n:<26} {', '.join(v) or '(nothing)'}")
    state = {"id": suite_id, "started": datetime.now().isoformat(timespec="seconds"), "targets": [t["name"] for t in targets],
             "profiles": profiles, "target_profiles": per, "steps": [], "status": "running", "time_scale": opts["time_scale"]}

    def save():
        with open(os.path.join(sdir, "suite.json"), "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)

    save()
    worst = 0
    for i, p in enumerate(profiles):
        if i:
            print(color(f"\n… cooldown {fmt_duration(cooldown)} before {p}", "dim"))
            time.sleep(cooldown)
        tp = [t for t in targets if p in per[t["name"]]]
        step_status = "PASS"
        for g, prm in _groups(tp, p, _profile_params(a, p), mode):
            po = dict(opts)
            po["params"] = prm
            rid = f"{i + 1:02d}_{p}_{slug('+'.join(t['name'] for t in g))[:50]}"
            try:
                res = _run_one(cfg, g, p, po, a, run_id=rid, out_root=sdir)
            except LtkError as e:
                print(color(f"✕ {p}: {e}", "red"))
                state["steps"].append({"profile": p, "path": f"{suite_id}/{rid}", "verdict": "FAIL", "error": str(e)})
                step_status = "FAIL"
                continue
            v = (res["summary"] or {}).get("verdict", {}).get("status", "FAIL")
            state["steps"].append({"profile": p, "path": f"{suite_id}/{rid}", "verdict": v,
                                   "headline": (res["summary"] or {}).get("verdict", {}).get("headline", ""), "exit_code": res["exit_code"]})
            save()
            if v == "FAIL":
                step_status = "FAIL"
            if res["exit_code"] == -2:
                state["status"] = "interrupted"
                save()
                write_index(root)
                return 130
        if step_status == "FAIL":
            worst = 1
            if p in stop and not a.continue_on_fail:
                print(color(f"\n✕ {p} failed - stopping the suite (stop_on_fail). Fix it first, or use --continue-on-fail.", "red"))
                state["status"] = f"stopped after {p}"
                break
    else:
        state["status"] = "completed"
    state["finished"] = datetime.now().isoformat(timespec="seconds")
    save()
    write_index(root)
    _write_suite_md(sdir, state)
    print(color(f"\nSuite finished: {state['status']}", "bold"))
    for s in state["steps"]:
        print(f"  {s['verdict']:<4} {s['profile']:<11} {s.get('headline', s.get('error', ''))}")
    print(f"  summary: {rel(os.path.join(sdir, 'SUITE.md'))}   ·   ./ltk serve → http://localhost:8090")
    return worst


def _profile_params(a, profile):
    """--param minutes=60 applies to all; --param soak.minutes=60 only to soak."""
    out = {}
    for k, v in parse_kv(a.param).items():
        if "." in k:
            p, kk = k.split(".", 1)
            if p == profile:
                out[kk] = v
        else:
            out[k] = v
    return out


def _write_suite_md(sdir, state):
    L = [f"# Test suite {state['id']}\n", f"- Targets: {', '.join(state['targets'])}",
         f"- Started {state['started']} · finished {state.get('finished', '')} · status **{state['status']}**",
         f"- Time scale: {state.get('time_scale', 1)}\n", "| # | Profile | Verdict | Result | Report |", "|---:|---|---|---|---|"]
    for i, s in enumerate(state["steps"], 1):
        rd = s["path"].split("/", 1)[-1]
        L.append(f"| {i} | {s['profile']} | **{s['verdict']}** | {s.get('headline', s.get('error', ''))} | [{rd}]({rd}/report.md) · [dashboard]({rd}/dashboard.html) |")
    with open(os.path.join(sdir, "SUITE.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")


def cmd_report(a):
    from .analyze import analyze_run
    from .report import write_index, write_reports

    cfg = _cfg()
    rd = os.path.abspath(a.run_dir)
    if not os.path.isfile(os.path.join(rd, "plan.json")):
        raise LtkError(f"{a.run_dir} is not an ltk run folder (no plan.json)")
    s = analyze_run(rd, cfg.suite.get("report") or {})
    root = path(cfg.suite.get("results_dir", "results"))
    write_reports(rd, s, root)
    write_index(root)
    print(f"{s['verdict']['status']}: {s['verdict']['headline']}\n  {rel(os.path.join(rd, 'report.md'))}\n  {rel(os.path.join(rd, 'dashboard.html'))}")
    return 0


def cmd_combine(a):
    """Merge raw results of the same test from several machines into one report."""
    import gzip

    from .analyze import analyze_run
    from .report import write_index, write_reports

    cfg = _cfg()
    base = os.path.abspath(a.run_dir)
    raws = [os.path.join(base, "raw.json.gz")] + [os.path.abspath(r) for r in a.raw]
    for r in raws:
        try:
            with gzip.open(r, "rb") as f:
                while f.read(1 << 20):
                    pass
        except (OSError, EOFError) as e:
            raise LtkError(f"{r}: not a complete gzip file (copied before that machine finished?): {e}") from None
    root = path(cfg.suite.get("results_dir", "results"))
    out = os.path.join(root, f"combined_{datetime.now().strftime('%Y%m%d-%H%M%S')}_{os.path.basename(base)}"[:120])
    os.makedirs(out)
    for f in ("plan.json", "run.json", "k6-console.log"):
        if os.path.isfile(os.path.join(base, f)):
            shutil.copy(os.path.join(base, f), out)
    with open(os.path.join(out, "plan.json"), encoding="utf-8") as f:
        pl = json.load(f)
    pl["run_id"] = os.path.basename(out)
    with open(os.path.join(out, "plan.json"), "w", encoding="utf-8") as f:
        json.dump(pl, f, indent=2)
    s = analyze_run(out, cfg.suite.get("report") or {}, raw_files=raws)
    write_reports(out, s, root)
    write_index(root)
    print(f"Combined {len(raws)} raw files → {rel(out)}  ({s['verdict']['status']}: {s['verdict']['headline']})")
    return 0


def cmd_serve(a):
    from .server import serve

    cfg = _cfg()
    serve(path(cfg.suite.get("results_dir", "results")), a.host, a.port, a.open)
    return 0


def cmd_import(a):
    """Create config/targets/<name>.yaml from a Postman collection or a curl file."""
    import yaml

    cfg = _cfg()
    name = slug(a.name, "-_")
    dest = path("config", "targets", f"{name}.yaml")
    if os.path.exists(dest) and not a.force:
        raise LtkError(f"{rel(dest)} exists - use --force to overwrite")
    t = {"name": name, "description": a.description or f"imported {a.kind} {os.path.basename(a.file)}", "enabled": True,
         "tags": _split(a.tags)}
    if a.kind == "postman":
        from .sources.postman import load_collection

        os.makedirs(path("collections"), exist_ok=True)
        cdst = path("collections", f"{name}.postman_collection.json")
        if os.path.abspath(a.file) != cdst:
            shutil.copy(a.file, cdst)
        src = {"postman": rel(cdst)}
        envs = []
        for i, e in enumerate(a.env or []):
            edst = path("collections", f"{name}{'' if i == 0 else '.' + str(i)}.postman_environment.json")
            if os.path.abspath(e) != edst:
                shutil.copy(e, edst)
            envs.append(rel(edst))
        if envs:
            src["env"] = envs if len(envs) > 1 else envs[0]
        reqs, _, info = load_collection(cdst)
        print(f"Collection '{info.get('name')}': {len(reqs)} requests")
        for r in reqs[:30]:
            print(f"  {r['method']:<6} {r['name']}")
    else:
        from .sources.curl import parse_curl_file

        os.makedirs(path("curls"), exist_ok=True)
        cdst = path("curls", f"{name}.curl")
        if os.path.abspath(a.file) != cdst:
            shutil.copy(a.file, cdst)
        reqs = parse_curl_file(cdst)
        print(f"{len(reqs)} curl command(s)")
        src = {"curl_file": rel(cdst)}
    t["sources"] = [src]
    if a.base_url:
        t["base_url"] = a.base_url
    if a.auth_from:
        b = cfg.target(a.auth_from)
        t["auth"] = b["auth"]
        t["users"] = b["users"]
        t["traffic"] = b["traffic"]
    else:
        t["auth"] = {"type": "none", "_comment": "set keycloak/oauth2/login_request/static/basic/header - see _template.yaml"}
        t["users"] = {"file": f"secrets/{name}.users.json"}
        t["traffic"] = {"rate_mode": "per_user", "peak_rps": 5}
    t["slo"] = {"p95_ms": 500, "p99_ms": 1500, "error_rate": 0.01}
    with open(dest, "w", encoding="utf-8") as f:
        f.write(f"# Generated by ltk import on {datetime.now():%Y-%m-%d %H:%M}. Edit freely - see _template.yaml for all options.\n")
        yaml.safe_dump(t, f, sort_keys=False, allow_unicode=True)
    print(f"Wrote {rel(dest)}")
    if not a.auth_from:
        ufile = path("secrets", f"{name}.users.json")
        if not os.path.exists(ufile):
            os.makedirs(path("secrets"), exist_ok=True)
            with open(ufile, "w", encoding="utf-8") as f:
                json.dump([{"name": "user1", "username": "<email>", "password": "<password>", "peak_rps": 1}], f, indent=2)
            os.chmod(ufile, 0o600)
            print(f"Wrote {rel(ufile)} (fill in users)")
    print(f"Next: edit auth/users, then  ./ltk validate -t {name}  and  ./ltk run -t {name} -p smoke")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ltk", description=f"ltk {__version__} - k6 load/stress testing for many servers, "
                                 "Postman collections, curls and N users", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG)
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("list", help="targets, profiles, recent runs")
    p.add_argument("what", nargs="?", choices=["targets", "profiles", "runs", "all"])
    p.add_argument("--limit", type=int, default=15)
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("validate", help="check all target/profile configs (no traffic)")
    p.add_argument("-t", "--target", action="append", default=[])
    p.set_defaults(fn=cmd_validate)

    for nm, fn, hlp in (("plan", cmd_plan, "show what a run would do (no traffic)"),
                        ("run", cmd_run, "run one profile against one or more targets"),
                        ("suite", cmd_suite, "run the full campaign (all profiles in order)"),
                        ("check", cmd_check, "log every user in once (no load)")):
        p = sub.add_parser(nm, help=hlp, formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG)
        _add_selection(p)
        _add_tuning(p)
        if nm in ("plan", "run"):
            p.add_argument("-p", "--profile", default="smoke", help="smoke|load|stress|spike|soak|step|breakpoint|custom|...")
        if nm == "plan":
            p.add_argument("--json", action="store_true", help="print the compiled plan (secrets redacted)")
        if nm in ("run", "suite"):
            p.add_argument("--yes", "-y", action="store_true", help="do not ask before heavy profiles")
            p.add_argument("--parallel", action="store_true", help="several targets at the same time (one k6 run)")
            p.add_argument("--sequential", action="store_true", help="several targets one after another")
            p.add_argument("--quiet", "-q", action="store_true", help="no k6 progress bars")
            p.add_argument("--no-dashboard", action="store_true", help="no k6 web dashboard")
            p.add_argument("--cooldown", help="pause between runs, e.g. 60s")
        if nm == "suite":
            p.add_argument("--profiles", action="append", default=[], help="override the profile list, e.g. smoke,load,soak")
            p.add_argument("--stop-on-fail", action="append", default=[], help="profiles that stop the suite when they fail")
            p.add_argument("--continue-on-fail", action="store_true")
        p.set_defaults(fn=fn)

    p = sub.add_parser("report", help="rebuild report + dashboard of a run")
    p.add_argument("run_dir")
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("combine", help="merge raw results from other machines into one report")
    p.add_argument("run_dir", help="the run folder on this machine")
    p.add_argument("raw", nargs="+", help="raw.json.gz files from the other machines")
    p.set_defaults(fn=cmd_combine)

    p = sub.add_parser("serve", help="web UI with all runs (http://localhost:8090)")
    p.add_argument("--port", type=int, default=8090)
    p.add_argument("--host", default="127.0.0.1", help="0.0.0.0 = reachable from other machines")
    p.add_argument("--open", action="store_true", help="open the browser")
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("import", help="create a target from a Postman collection or curl file")
    p.add_argument("kind", choices=["postman", "curl"])
    p.add_argument("file")
    p.add_argument("--env", action="append", default=[], help="Postman environment file(s)")
    p.add_argument("--name", required=True)
    p.add_argument("--description")
    p.add_argument("--tags", action="append", default=[])
    p.add_argument("--base-url")
    p.add_argument("--auth-from", help="copy auth/users/traffic from an existing target")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_import)

    a = ap.parse_args(argv)

    def _term(*_):  # docker stop / pod deletion: end like Ctrl+C, so the report is still built
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _term)
    if not getattr(a, "fn", None):
        ap.print_help()
        return 0
    try:
        return a.fn(a) or 0
    except LtkError as e:
        print(color(f"error: {e}", "red"), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130
