"""Compile targets + profile + CLI options into the plan the k6 engine runs."""
import copy
import math
import os
import re
from datetime import datetime

from .profiles import build_profile
from .sources import curl as curlsrc
from .sources import postman as pm
from .users import load_users
from .util import LtkError, deep_merge, expand_env, glob_any, load_dotenv, load_json, path, rel, resolve_postman_vars, slug, tag_safe, to_seconds

TEMPLATE_VAR = re.compile(r"\{\{\s*([^{}|]+?)\s*(?:\|[^}]*)?\}\}")
SECRET_KEY = re.compile(r"pass|secret|token|apikey|api_key|credential|authorization", re.I)
MANAGED_AUTH = ("oauth2", "login_request", "static", "basic", "header")


# ------------------------------------------------------------------ requests --
def load_requests(t, extra_sources=None):
    """-> (requests, source_vars, notes)"""
    reqs, svars, notes = [], {}, []
    for src in list(t.get("sources") or []) + list(extra_sources or []):
        if not isinstance(src, dict):
            raise LtkError(f"[{t['name']}] each source must be a mapping (curl_file:, curl:, postman:, requests:)")
        if src.get("enabled") is False:
            continue
        got = []
        if "curl_file" in src:
            files = src["curl_file"] if isinstance(src["curl_file"], list) else [src["curl_file"]]
            for f in files:
                if not os.path.isfile(path(f)):
                    raise LtkError(f"[{t['name']}] curl file not found: {f}")
                got += curlsrc.parse_curl_file(path(f))
        if "curl" in src:
            items = src["curl"] if isinstance(src["curl"], list) else [src["curl"]]
            got += curlsrc.parse_curl_text("\n".join(items))
        if "postman" in src:
            p = path(src["postman"])
            if not os.path.isfile(p):
                raise LtkError(f"[{t['name']}] Postman collection not found: {src['postman']}")
            r, cvars, info = pm.load_collection(p, src.get("folders"), src.get("requests"), src.get("exclude"))
            if not r:
                raise LtkError(f"[{t['name']}] no requests matched in collection {src['postman']} (check folders/requests filters)")
            env = {}
            for key in ("globals", "env", "environment"):
                if src.get(key):
                    for e in src[key] if isinstance(src[key], list) else [src[key]]:
                        if not os.path.isfile(path(e)):
                            raise LtkError(f"[{t['name']}] Postman environment not found: {e}")
                        env.update(pm.load_environment(path(e)))
            load_dotenv()
            pvars = {**cvars, **env}
            # rotated passwords (as in the automation suite) win over the .env seed
            if src.get("password_file") and os.path.isfile(path(src["password_file"])):
                pvars.update({k: v for k, v in load_json(path(src["password_file"])).items() if v})
            pvars, missing = resolve_postman_vars(pvars)
            if missing:
                need = sorted({n for v in missing.values() for n in v})
                raise LtkError(f"[{t['name']}] Postman environment needs: {', '.join(need)} - add to secrets/.env or .env "
                               "(see .env.example; an empty value is allowed)")
            svars = {**svars, **pvars}
            got += r
        if "requests" in src:
            for i, r in enumerate(src["requests"]):
                if "url" not in r:
                    raise LtkError(f"[{t['name']}] inline request #{i + 1} has no url")
                rr = dict(r)
                rr.setdefault("name", f"request{i + 1}")
                rr["name"] = tag_safe(rr["name"])
                rr["method"] = str(rr.get("method", "GET")).upper()
                rr.setdefault("headers", {})
                rr.setdefault("body", None)
                if isinstance(rr["body"], (dict, list)) and not any(h.lower() == "content-type" for h in rr["headers"]):
                    import json

                    rr["body"] = json.dumps(rr["body"])
                    rr["headers"]["Content-Type"] = "application/json"
                rr["source"] = "inline"
                got.append(rr)
        if src.get("weight") is not None:
            for r in got:
                r.setdefault("weight", float(src["weight"]))
        reqs += got
    names = {}
    for r in reqs:
        if r["name"] in names:
            names[r["name"]] += 1
            r["name"] = f"{r['name']} #{names[r['name']]}"
        else:
            names[r["name"]] = 1
        for n in r.pop("notes", []) or []:
            notes.append(f"{r['name']}: {n}")
    return reqs, svars, notes


def _apply_overrides(reqs, overrides):
    out = []
    for r in reqs:
        for pat, ov in (overrides or {}).items():
            if glob_any(r["name"], [pat]) or glob_any(r.get("folder", ""), [pat]):
                ov = dict(ov or {})
                if "headers" in ov:
                    r["headers"] = {**r.get("headers", {}), **ov.pop("headers")}
                r.update(ov)
        if r.get("enabled") is False:
            continue
        out.append(r)
    return out


def _normalize_auth(t):
    a = dict(t.get("auth") or {"type": "none"})
    typ = a.get("type", "none")
    if typ in ("keycloak", "oidc"):
        typ = a["type"] = "oauth2"
    if typ == "oauth2":
        if not a.get("token_url"):
            kc = a.get("keycloak") or {}
            url = (kc.get("url") or a.get("keycloak_url") or "").rstrip("/")
            realm = kc.get("realm") or a.get("realm")
            if not url or not realm:
                raise LtkError(f"[{t['name']}] oauth2 auth needs token_url, or keycloak: {{url, realm}}")
            a["token_url"] = f"{url}/realms/{realm}/protocol/openid-connect/token"
        if not a.get("client_id"):
            raise LtkError(f"[{t['name']}] oauth2 auth needs client_id")
        a.setdefault("grant", "password")
        a.setdefault("grant_mode", "refresh")
        a.setdefault("renew", "jitter")
        a.setdefault("login_share", 0.5)
        if a["grant_mode"] not in ("refresh", "login", "mixed"):
            raise LtkError(f"[{t['name']}] auth.grant_mode must be refresh|login|mixed")
        if a["renew"] not in ("jitter", "sync"):
            raise LtkError(f"[{t['name']}] auth.renew must be jitter|sync")
    elif typ == "login_request":
        if not a.get("url"):
            raise LtkError(f"[{t['name']}] login_request auth needs url (+ body, token_path)")
    elif typ == "header":
        if not a.get("header") or a.get("value") is None:
            raise LtkError(f"[{t['name']}] header auth needs header and value")
    elif typ not in ("none", "static", "basic"):
        raise LtkError(f"[{t['name']}] unknown auth type '{typ}' (oauth2|keycloak|login_request|static|basic|header|none)")
    a.setdefault("header", "Authorization")
    a.setdefault("format", "Bearer {{token}}")
    a.setdefault("token_vars", ["token", "access_token", "accessToken", "bearerToken"])
    for k in ("keycloak", "keycloak_url", "realm"):
        a.pop(k, None)
    return a


def _users_auth_kind(a):
    if a["type"] == "oauth2":
        return "oauth2_password" if a.get("grant") == "password" else "oauth2_client"
    return a["type"]


def _norm_generators(t):
    gens = {}
    for name, g in (t.get("generators") or {}).items():
        g = dict(g)
        typ = g.get("type")
        if typ in ("choice", "csv") and g.get("file"):
            f = path(g["file"])
            if not os.path.isfile(f):
                raise LtkError(f"[{t['name']}] generator {name}: file not found {g['file']}")
            g["file"] = f
        elif typ == "choice":
            vals = g.get("values")
            if not vals:
                raise LtkError(f"[{t['name']}] generator {name}: choice needs values or file")
            if isinstance(vals, dict):  # {value: weight}
                g["values"], g["weights"] = list(vals.keys()), [float(w) for w in vals.values()]
            else:
                g["values"] = list(vals)
        elif typ == "time_window":
            for k in ("start", "end"):
                if not g.get(k):
                    raise LtkError(f"[{t['name']}] generator {name}: time_window needs start and end")
            g.setdefault("tz", "+05:30")
            g.setdefault("windows", [{"span": "1h", "weight": 30}, {"span": "1d", "weight": 30},
                                     {"span": "7d", "weight": 20}, {"span": "30d", "weight": 10},
                                     {"span": "full", "weight": 10}])
            g["windows"] = [dict(w, label=w.get("label") or str(w["span"])) for w in g["windows"]]
        elif typ in ("int", "float"):
            g["min"], g["max"] = float(g.get("min", 0)), float(g.get("max", 100))
        elif typ not in ("counter", "uuid", "now", "csv"):
            raise LtkError(f"[{t['name']}] generator {name}: unknown type '{typ}'")
        gens[name] = g
    return gens


# --------------------------------------------------------------------- rates --
def _per_min(rate):
    if rate <= 0:
        return 0
    return max(1, int(round(rate * 60)))


def _vu_sizes(max_rate, latency_budget_s, cap):
    mx = max(2, int(math.ceil(max_rate * latency_budget_s)))
    mx = min(mx, 3000)
    if cap:
        mx = max(1, min(mx, int(cap)))
    pre = max(1, min(mx, int(math.ceil(max_rate * 1.0)) + 1))
    return pre, mx


def _scenarios(t, users, prof):
    tr = t["traffic"]
    mode = tr.get("rate_mode", "per_user")
    closed = prof["model"] == "closed"
    if closed:
        mode = "shared"
    streams = []  # (key, user_index, peak)
    if mode == "per_user":
        peaks = [u.get("peak_rps") for u in users]
        total = float(tr.get("peak_rps") or 0)
        if any(p is None for p in peaks):
            known = sum(p for p in peaks if p is not None)
            rest = [u for u, p in zip(users, peaks) if p is None]
            wsum = sum(u.get("weight", 1.0) for u in rest)
            left = max(0.0, total - known) if total else 0.0
            if left <= 0 and not known:
                raise LtkError(f"[{t['name']}] set traffic.peak_rps or peak_rps per user")
            for i, u in enumerate(users):
                if peaks[i] is None:
                    peaks[i] = left * u.get("weight", 1.0) / wsum if wsum else 0
        scale = float(tr["_peak_override"]) / sum(peaks) if tr.get("_peak_override") and sum(peaks) else 1.0
        for i, (u, p) in enumerate(zip(users, peaks)):
            streams.append((f"{slug(t['name'], '-_')}__{slug(u['name'], '-_')}", i, p * scale))
    elif mode == "shared":
        peak = float(tr.get("_peak_override") or tr.get("peak_rps") or 0)
        streams.append((f"{slug(t['name'], '-_')}__all", -1, peak))
    else:
        raise LtkError(f"[{t['name']}] traffic.rate_mode must be per_user or shared")

    n_streams = len(streams)
    budget = float(tr.get("latency_budget_s", 10))
    cap_total = tr.get("max_vus")
    scenarios = []
    stage_rps_total = [0.0] * len(prof["stages"])
    for key, ui, peak in streams:
        rates = []
        for s in prof["stages"]:
            if closed:
                v = s.get("vus")
                rates.append(float(v) if v is not None else float(s.get("x", 1)) * float(tr.get("peak_vus", 10)))
            elif "rps" in s:
                rates.append(float(s["rps"]))
            else:
                rates.append(float(s.get("x", 1)) * peak)
        for i, r in enumerate(rates):
            stage_rps_total[i] += r
        if closed:
            stages, prev = [], 0
            for s, r in zip(prof["stages"], rates):
                v = int(round(r))
                if not s["ramp"] and v != prev:
                    stages.append({"target": v, "duration": "1s"})
                    stages.append({"target": v, "duration": f"{max(1, int(s['duration']) - 1)}s"})
                else:
                    stages.append({"target": v, "duration": f"{int(s['duration'])}s"})
                prev = v
            scenarios.append({"key": key, "user_index": ui, "executor": "ramping-vus", "stages": stages, "max_rps": max(rates)})
            continue
        stages, prev = [], None
        first = prof["stages"][0]
        start_rate = 0 if first["ramp"] else _per_min(rates[0])
        prev = start_rate
        for s, r in zip(prof["stages"], rates):
            pm_ = _per_min(r)
            d = int(s["duration"])
            if not s["ramp"] and pm_ != prev and d > 2:
                stages.append({"target": pm_, "duration": "1s"})
                stages.append({"target": pm_, "duration": f"{d - 1}s"})
            else:
                stages.append({"target": pm_, "duration": f"{d}s"})
            prev = pm_
        cap = None
        if cap_total:
            cap = max(1, int(round(float(cap_total) / n_streams)))
        pre, mx = _vu_sizes(max(rates), budget, cap)
        if mode == "shared" and users:
            pre = min(mx, max(pre, min(len(users), mx)))  # spread VUs over as many users as possible
        if tr.get("pre_vus"):  # start this many VUs up front (k6 adds VUs slowly; long flows need them ready)
            pre = max(1, min(mx, int(round(float(tr["pre_vus"]) / n_streams))))
        scenarios.append({
            "key": key, "user_index": ui, "executor": "ramping-arrival-rate", "time_unit": "1m",
            "start_rate": start_rate, "stages": stages, "pre_vus": pre, "max_vus": mx, "max_rps": max(rates),
            "peak_rps": peak,
        })
    return scenarios, [round(x, 3) for x in stage_rps_total], mode


# ---------------------------------------------------------------------- plan --
def compile_target(t, prof, opts):
    """-> (engine_target, users, warnings)"""
    t = copy.deepcopy(t)
    warnings = []
    missing = set()
    t = expand_env(t, missing)
    if missing:
        raise LtkError(f"[{t['name']}] environment variables not set: {', '.join(sorted(missing))} "
                       "(put them in secrets/.env or export them)")
    if opts.get("peak"):
        t["traffic"]["_peak_override"] = float(opts["peak"])
    if opts.get("rate_mode"):
        t["traffic"]["rate_mode"] = opts["rate_mode"]
    if opts.get("max_vus"):
        t["traffic"]["max_vus"] = int(opts["max_vus"])
    if opts.get("slo"):
        t["slo"] = deep_merge(t["slo"], opts["slo"])
    for k, v in (opts.get("auth_over") or {}).items():
        t["auth"][k] = v

    reqs, svars, notes = load_requests(t, opts.get("extra_sources"))
    if opts.get("replace_sources"):
        reqs, svars, notes = load_requests({"name": t["name"], "sources": []}, opts["replace_sources"])
    warnings += notes
    reqs = _apply_overrides(reqs, t.get("request_overrides"))
    if opts.get("requests"):
        reqs = [r for r in reqs if glob_any(r["name"], opts["requests"])]
    if opts.get("exclude"):
        reqs = [r for r in reqs if not glob_any(r["name"], opts["exclude"])]
    if not reqs:
        raise LtkError(f"[{t['name']}] no requests to run (check sources and --request filters)")

    auth = _normalize_auth(t)
    base = (t.get("base_url") or "").rstrip("/")
    vars_ = {**svars, **(t.get("vars") or {})}
    if base:
        vars_["base_url"] = base
    managed = auth["type"] in MANAGED_AUTH and not auth.get("keep_request_auth")
    out_reqs = []
    for r in reqs:
        url = r["url"]
        if url.startswith("/"):
            if not base:
                raise LtkError(f"[{t['name']}] request {r['name']} has a relative URL but no base_url is set")
            url = "{{base_url}}" + url
        elif base and t.get("rebase"):
            url = re.sub(r"^[a-z]+://[^/]+", "{{base_url}}", url, flags=re.I)
        headers = dict(r.get("headers") or {})
        if managed and r.get("auth") != "none":
            for h in list(headers):
                if h.lower() == auth["header"].lower():
                    headers.pop(h)
        er = {
            "name": r["name"],
            "method": r.get("method", "GET"),
            "url": url,
            "headers": headers,
            "body": r.get("body"),
            "weight": float(r.get("weight", 1)),
            "source": r.get("source", ""),
        }
        for k in ("expect_status", "checks", "extract", "timeout", "auth", "slo", "think", "redirects", "folder"):
            if r.get(k) not in (None, "", {}, []):
                er[k] = r[k]
        if isinstance(er.get("expect_status"), (int, str)):
            er["expect_status"] = [int(x) for x in re.split(r"[\s,]+", str(er["expect_status"])) if x]
        if r.get("insecure"):
            t["insecure"] = True
        out_reqs.append(er)

    users_cfg = dict(t.get("users") or {})
    if auth["type"] == "static" and auth.get("token"):
        users_cfg["_static_token"] = True
    users, skipped = load_users(users_cfg, t["name"], _users_auth_kind(auth), opts.get("users"), opts.get("user_limit"))
    if skipped:
        warnings.append(f"skipped users: {', '.join(skipped[:20])}{' ...' if len(skipped) > 20 else ''}")
    if not users:
        if _users_auth_kind(auth) in ("oauth2_password", "login_request", "basic"):
            raise LtkError(f"[{t['name']}] no usable users ({', '.join(skipped) or 'none configured'}) - "
                           "check the users file / credentials")
        users = [{"name": "anon", "username": "", "password": "", "expect": "allow", "vars": {}}]

    if t.get("mode") not in ("weighted", "sequence"):
        raise LtkError(f"[{t['name']}] mode must be weighted or sequence")
    active = [r for r in out_reqs if r["weight"] > 0]
    if not active:
        raise LtkError(f"[{t['name']}] all requests have weight 0")
    if t["mode"] == "weighted":
        out_reqs = active

    gens = _norm_generators(t)
    scenarios, stage_rps, rate_mode = _scenarios(t, users, prof)

    # undefined template variables -> warning (they would be sent literally)
    known = set(vars_) | set(gens) | set(auth["token_vars"]) | {"username", "user", "password"}
    for u in users:
        known |= set(u.get("vars") or {})
    unknown = {}
    for r in out_reqs:
        blob = " ".join([r["url"], *map(str, r["headers"].values()), str(r.get("body") or "")])
        for v in TEMPLATE_VAR.findall(blob):
            root = v.split(".")[0]
            if not v.startswith("$") and root not in known:
                unknown.setdefault(v, []).append(r["name"])
    for v, rs in unknown.items():
        warnings.append(f"template variable {{{{{v}}}}} is not defined anywhere (used by {rs[0]}"
                        f"{f' +{len(rs) - 1} more' if len(rs) > 1 else ''}) - add it to vars:, env or users")

    slo = {k: v for k, v in (t.get("slo") or {}).items() if v is not None}
    pf = dict(t.get("preflight") or {})
    pf["users"] = int(pf.get("users", 3))
    engine_t = {
        "name": t["name"],
        "description": t.get("description", ""),
        "base_url": base,
        "tags": t.get("tags") or [],
        "mode": t["mode"],
        "stop_on_error": bool(t.get("stop_on_error", False)),
        "think_time": t["traffic"].get("think_time") or 0,
        "timeout": t.get("timeout", "30s"),
        "auth": auth,
        "vars": vars_,
        "generators": gens,
        "requests": out_reqs,
        "weights": [r["weight"] for r in out_reqs] if t["mode"] == "weighted" else None,
        "slo": slo,
        "preflight": pf,
        "scenarios": scenarios,
        "stage_rps": stage_rps,
        "rate_mode": rate_mode,
        "peak_rps": round(sum(s.get("peak_rps", 0) or 0 for s in scenarios), 3) if prof["model"] != "closed" else None,
        "has_deny": any(u["expect"] == "deny" for u in users),
        "setup_logins": min(len(users), int(t.get("setup_logins", 50))),
        "insecure": bool(t.get("insecure")),
        "file": t.get("_file"),
    }
    return engine_t, users, warnings


def build_plan(cfg, targets, profile_name, opts):
    spec = cfg.profile(profile_name)
    prof = build_profile(profile_name, spec, opts.get("params"), opts.get("time_scale", 1.0))
    if opts.get("duration_override"):
        raise LtkError("duration override not supported")
    run_id = opts.get("run_id") or f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{profile_name}_{slug('+'.join(t['name'] for t in targets))[:60]}"
    plan_targets, secrets, warnings = [], [], []
    for t in targets:
        et, users, w = compile_target(t, prof, opts)
        et["user_offset"] = len(secrets)
        et["user_count"] = len(users)
        secrets += users
        plan_targets.append(et)
        warnings += [f"[{t['name']}] {x}" for x in w]
    abort = None
    if prof.get("abort"):
        abort = dict(prof["abort"])
    insecure = any(t["insecure"] for t in plan_targets)
    plan = {
        "run_id": run_id,
        "created": datetime.now().isoformat(timespec="seconds"),
        "profile": {k: prof[k] for k in ("name", "kind", "description", "model", "params", "gate", "human_duration")},
        "stages": [{k: s.get(k) for k in ("label", "kind", "duration", "end", "ramp", "steady", "x", "rps", "vus")} for s in prof["stages"]],
        "total_seconds": prof["total_seconds"],
        "time_scale": opts.get("time_scale", 1.0),
        "targets": plan_targets,
        "options": {
            "log_errors": int(opts.get("log_errors", 1)),
            "insecure": insecure,
            "abort": abort,
            "preflight_abort": not opts.get("no_preflight_abort", False),
            "setup_timeout": f"{int(120 + 3 * len(secrets) + 10 * len(plan_targets))}s",
            "user_agent": opts.get("user_agent", "ltk-k6/1.0"),
        },
        "warnings": warnings,
    }
    return plan, secrets


def redact(plan):
    """Copy of the plan that is safe to keep next to the results."""
    p = copy.deepcopy(plan)

    def scrub(o):
        if isinstance(o, dict):
            return {k: ("***" if SECRET_KEY.search(k) and isinstance(v, (str, int, float)) and v not in ("", None)
                        and k not in ("token_vars", "token_url", "token_path", "refresh_path") else scrub(v))
                    for k, v in o.items()}
        if isinstance(o, list):
            return [scrub(x) for x in o]
        return o

    for t in p["targets"]:
        t["auth"] = scrub(t["auth"])
        t["vars"] = scrub(t["vars"])
        for r in t["requests"]:
            r["headers"] = scrub(r["headers"])
    return p


def public_users(secrets):
    return [{"name": u["name"], "expect": u["expect"], "peak_rps": u.get("peak_rps"),
             "vars": sorted((u.get("vars") or {}).keys())} for u in secrets]


def describe_plan(plan, secrets):
    lines = []
    pr = plan["profile"]
    lines.append(f"Run {plan['run_id']}")
    lines.append(f"  profile : {pr['name']} ({pr['description'] or pr['kind']}), {pr['human_duration']}"
                 f"{'' if plan['time_scale'] == 1 else f', time_scale={plan['time_scale']}'}")
    lines.append(f"  stages  : {len(plan['stages'])}  " + " ".join(s["label"] for s in plan["stages"][:12])
                 + (" ..." if len(plan["stages"]) > 12 else ""))
    for t in plan["targets"]:
        us = secrets[t["user_offset"]: t["user_offset"] + t["user_count"]]
        deny = sum(1 for u in us if u["expect"] == "deny")
        max_rps = max(t["stage_rps"]) if t["stage_rps"] else 0
        lines.append(f"  target  : {t['name']}  [{t['file']}]")
        lines.append(f"            base={t['base_url'] or '-'}  auth={t['auth']['type']}"
                     f"{'/' + t['auth'].get('grant_mode', '') if t['auth']['type'] == 'oauth2' else ''}  "
                     f"users={len(us)}{f' ({deny} deny)' if deny else ''}  rate_mode={t['rate_mode']}  "
                     f"peak={t['peak_rps']} rps  max={max_rps:g} {'VUs' if plan['profile']['model'] == 'closed' else 'rps'}  "
                     f"scenarios={len(t['scenarios'])}")
        lines.append(f"            slo={t['slo']}  mode={t['mode']}  requests={len(t['requests'])}")
        for r in t["requests"][:15]:
            lines.append(f"              - [{r['weight']:g}] {r['method']} {r['name']}  {r['url'][:110]}")
        if len(t["requests"]) > 15:
            lines.append(f"              ... {len(t['requests']) - 15} more")
    for w in plan["warnings"]:
        lines.append(f"  warning : {w}")
    return "\n".join(lines)
