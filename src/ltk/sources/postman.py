"""Import Postman collections (v2.0 / v2.1) and environments into ltk requests.

* Folders are walked recursively; each request gets a name "<folder>/<request>"
  and can be filtered by folder or request glob.
* {{variables}} are kept as templates and resolved by the k6 engine at run time from
  (lowest -> highest): globals, collection variables, environment, target vars, user vars,
  generators/extracted values. Postman dynamic variables ({{$guid}}, {{$timestamp}}, ...) work.
* Auth: bearer / basic / apikey / noauth / inherit (from folder or collection) are converted.
  oauth2 sections are mapped to the target's own auth (configure `auth:` in the target).
* Bodies: raw, urlencoded, formdata (text fields), graphql. Files are not uploaded.
* Pre-request and test scripts are NOT executed (k6 is not Postman). Simple status
  assertions like `pm.response.to.have.status(200)` / `pm.expect(pm.response.code).to.eql(201)`
  are turned into expected statuses; `pm.environment.set("x", jsonData.a.b)` becomes an extract.
"""
import re

from ..util import LtkError, glob_any, load_json, tag_safe


def load_environment(p):
    """Postman environment / globals export -> {key: value} (enabled values only)."""
    if not p:
        return {}
    d = load_json(p)
    vals = d.get("values") or d.get("variable") or []
    out = {}
    for v in vals:
        if v.get("enabled", True) is False or not v.get("key"):
            continue
        out[v["key"]] = v.get("value", v.get("currentValue", ""))
        if v.get("currentValue") not in (None, ""):
            out[v["key"]] = v["currentValue"]
    return out


def _vars_list(lst):
    out = {}
    for v in lst or []:
        if v.get("disabled") or not v.get("key"):
            continue
        out[v["key"]] = v.get("value", "")
    return out


def _url(u):
    if isinstance(u, str):
        return u
    if not u:
        return ""
    if u.get("raw"):
        raw = u["raw"]
        # Postman stores disabled query params only in the structured form - rebuild if any are disabled
        if any(q.get("disabled") for q in u.get("query") or []):
            raw = raw.split("?", 1)[0]
            q = [f"{p.get('key', '')}={p.get('value', '') or ''}" for p in u["query"] if not p.get("disabled")]
            if q:
                raw += "?" + "&".join(q)
        # path variables  /users/:id  -> value from url.variable
        for pv in u.get("variable") or []:
            if pv.get("key") and pv.get("value") not in (None, ""):
                raw = re.sub(rf"/:{re.escape(pv['key'])}(?=/|\?|$)", "/" + str(pv["value"]), raw)
        return raw
    host = u.get("host") or ""
    host = ".".join(host) if isinstance(host, list) else host
    pth = u.get("path") or ""
    pth = "/".join(pth) if isinstance(pth, list) else pth
    proto = u.get("protocol")
    raw = (f"{proto}://" if proto else "") + host + ("/" + pth if pth else "")
    q = [f"{p.get('key', '')}={p.get('value', '') or ''}" for p in u.get("query") or [] if not p.get("disabled")]
    return raw + ("?" + "&".join(q) if q else "")


def _auth_headers(auth, notes):
    """Postman auth block -> (headers, query_params) or None for 'inherit'."""
    if auth is None:
        return None
    t = auth.get("type", "noauth")

    def val(key):
        items = auth.get(t)
        if isinstance(items, list):
            for it in items:
                if it.get("key") == key:
                    return it.get("value", "")
            return ""
        if isinstance(items, dict):
            return items.get(key, "")
        return ""

    if t == "noauth":
        return ({}, {})
    if t == "bearer":
        return ({"Authorization": f"Bearer {val('token')}"}, {})
    if t == "basic":
        u, pw = val("username"), val("password")
        if "{{" in f"{u}{pw}":
            # resolved at run time by the engine: __B64[...]__ is base64-encoded after templating
            return ({"Authorization": f"Basic __B64[{u}:{pw}]__"}, {})
        import base64

        return ({"Authorization": "Basic " + base64.b64encode(f"{u}:{pw}".encode()).decode()}, {})
    if t == "apikey":
        key, value, where = val("key") or "x-api-key", val("value"), val("in") or "header"
        return ({key: value}, {}) if where != "query" else ({}, {key: value})
    if t == "oauth2":
        tok = val("accessToken")
        if tok:
            notes.append("oauth2 auth: using stored accessToken template; configure target auth for real logins")
            return ({"Authorization": f"Bearer {tok}"}, {})
        notes.append("oauth2 auth: handled by the target's auth block")
        return ({}, {})
    notes.append(f"auth type '{t}' is not supported - configure the target's auth block")
    return ({}, {})


_STATUS_PATTERNS = [
    re.compile(r"pm\.response\.to\.have\.status\(\s*(\d{3})\s*\)"),
    re.compile(r"pm\.response\.code\)\s*\.to\.(?:eql|equal|be)\(\s*(\d{3})\s*\)"),
    re.compile(r"responseCode\.code\s*===?\s*(\d{3})"),
]
_ONEOF = re.compile(r"pm\.response\.code\)\s*\.to\.be\.oneOf\(\s*\[([\d,\s]+)\]")
_SET_VAR = re.compile(
    r"(?:pm\.(?:environment|collectionVariables|globals|variables)\.set|postman\.set(?:Environment|Global)Variable)\(\s*['\"]([^'\"]+)['\"]\s*,\s*"
    r"(?:jsonData|json|responseJson|tokenResponse|response|res|body|data|pm\.response\.json\(\))((?:\.[A-Za-z_$][\w$]*|\[\d+\]|\[['\"][^'\"]+['\"]\])+)\s*\)"
)


def _script_lines(events, listen):
    out = []
    for ev in events or []:
        if ev.get("listen") == listen and not ev.get("disabled"):
            exe = (ev.get("script") or {}).get("exec") or []
            out.append("\n".join(exe) if isinstance(exe, list) else str(exe))
    return "\n".join(out)


def _from_tests(script):
    statuses, extract = [], {}
    for p in _STATUS_PATTERNS:
        statuses += [int(x) for x in p.findall(script)]
    for m in _ONEOF.findall(script):
        statuses += [int(x) for x in re.split(r"[\s,]+", m) if x]
    for var, pth in _SET_VAR.findall(script):
        jp = re.sub(r"\[['\"]([^'\"]+)['\"]\]", r".\1", pth)
        jp = re.sub(r"\[(\d+)\]", r".\1", jp)
        extract[var] = "$" + jp
    return sorted(set(statuses)), extract


def _body(b, headers, notes):
    if not b or b.get("disabled"):
        return None
    mode = b.get("mode")
    if mode == "raw":
        raw = b.get("raw", "")
        lang = ((b.get("options") or {}).get("raw") or {}).get("language")
        if lang == "json" and not any(h.lower() == "content-type" for h in headers):
            headers["Content-Type"] = "application/json"
        return raw
    if mode == "urlencoded":
        pairs = [f"{p.get('key', '')}={p.get('value', '')}" for p in b.get("urlencoded") or [] if not p.get("disabled")]
        if not any(h.lower() == "content-type" for h in headers):
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        return "&".join(pairs)
    if mode == "formdata":
        out = {}
        for p in b.get("formdata") or []:
            if p.get("disabled"):
                continue
            if p.get("type") == "file":
                notes.append(f"form file field '{p.get('key')}' skipped (file uploads not supported)")
                continue
            out[p.get("key", "")] = p.get("value", "")
        return out
    if mode == "graphql":
        import json

        g = b.get("graphql") or {}
        headers.setdefault("Content-Type", "application/json")
        variables = g.get("variables") or "{}"
        return json.dumps({"query": g.get("query", ""), "variables": "__LTK_RAW__"}).replace('"__LTK_RAW__"', variables)
    if mode == "file":
        notes.append("binary file body not supported")
    return None


def load_collection(p, folders=None, requests=None, exclude=None):
    """Returns (requests, collection_vars, info)."""
    d = load_json(p)
    if "item" not in d:
        if "collection" in d and "item" in d["collection"]:
            d = d["collection"]  # Postman API export wrapper
        else:
            raise LtkError(f"{p}: not a Postman collection (no 'item')")
    info = d.get("info", {})
    cvars = _vars_list(d.get("variable"))
    out = []

    def walk(items, trail, inherited_auth, inherited_tests):
        for it in items:
            if "item" in it:  # folder
                fa = it.get("auth")
                walk(
                    it["item"],
                    trail + [it.get("name", "folder")],
                    fa if fa is not None else inherited_auth,
                    inherited_tests + "\n" + _script_lines(it.get("event"), "test"),
                )
                continue
            rq = it.get("request")
            if rq is None:
                continue
            if isinstance(rq, str):
                rq = {"url": rq, "method": "GET"}
            name = "/".join(trail + [it.get("name", "request")])
            folder = "/".join(trail)
            if folders and not any(glob_any(folder, f) or glob_any(folder, f + "/*") for f in folders):
                continue
            if requests and not glob_any(name, requests) and not glob_any(it.get("name", ""), requests):
                continue
            if exclude and (glob_any(name, exclude) or glob_any(it.get("name", ""), exclude)):
                continue
            notes = []
            headers = {}
            for h in rq.get("header") or []:
                if h.get("disabled") or not h.get("key"):
                    continue
                headers[h["key"]] = h.get("value", "")
            url = _url(rq.get("url"))
            auth = rq.get("auth")
            ah = _auth_headers(auth if auth is not None else inherited_auth, notes)
            if ah:
                hh, qq = ah
                for k, v in hh.items():
                    if not any(x.lower() == k.lower() for x in headers):
                        headers[k] = v
                if qq:
                    url += ("&" if "?" in url else "?") + "&".join(f"{k}={v}" for k, v in qq.items())
            body = _body(rq.get("body"), headers, notes)
            tests = inherited_tests + "\n" + _script_lines(it.get("event"), "test")
            statuses, extract = _from_tests(tests)
            if _script_lines(it.get("event"), "prerequest").strip():
                notes.append("pre-request script ignored (use generators/vars instead)")
            r = {
                "name": tag_safe(name),
                "folder": folder,
                "method": (rq.get("method") or "GET").upper(),
                "url": url,
                "headers": headers,
                "body": body,
                "source": f"postman:{info.get('name', p)}",
            }
            if statuses:
                r["expect_status"] = statuses
            if extract:
                r["extract"] = extract
            if notes:
                r["notes"] = notes
            out.append(r)

    walk(d["item"], [], d.get("auth"), _script_lines(d.get("event"), "test"))
    seen = {}
    for r in out:
        if r["name"] in seen:
            seen[r["name"]] += 1
            r["name"] = f"{r['name']} #{seen[r['name']]}"
        else:
            seen[r["name"]] = 1
    return out, cvars, {"name": info.get("name"), "schema": info.get("schema")}
