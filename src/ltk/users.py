"""Users for a target: from a JSON/CSV/YAML file, inline, or generated - any number of them.

User fields (all optional except what the auth type needs):
  name         label in reports (emails/usernames are never shown)
  username     login name (oauth2 password grant, basic auth, login_request)
  password
  token        static token (auth type static)
  peak_rps     this user's own peak (rate_mode per_user). Missing -> target peak / N
  weight       share of the target's traffic in per_user mode when peak_rps is missing
  expect       allow (default) | deny  -> for deny users 401/403 is correct, 2xx = security violation
  enabled      false = skip
  login_share  per-user override of auth.login_share (grant_mode mixed)
  vars         {name: value} template variables only this user uses. A list value is picked
               at random on every request (e.g. "vars": {"id": ["a", "b"]})
  ids          (legacy) same as vars.id = [...]
  fixed_query  (legacy) replaces the query string of every request for this user

CSV files: a header row with the field names above; extra columns named var.<x> become vars.
"""
import csv
import os
import re

from .util import LtkError, expand_env, glob_any, is_placeholder, load_json, load_yaml, path, rel, slug


def _read_file(p):
    full = path(p)
    if not os.path.isfile(full):
        raise LtkError(f"Users file not found: {p}")
    if full.endswith((".csv", ".tsv")):
        with open(full, encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f, delimiter="\t" if full.endswith(".tsv") else ","))
        out = []
        for r in rows:
            u, vars_ = {}, {}
            for k, v in r.items():
                if k is None:
                    continue
                k = k.strip()
                v = (v or "").strip()
                if k.startswith("var."):
                    if v != "":
                        vars_[k[4:]] = [x for x in v.split("|")] if "|" in v else v
                elif v != "":
                    u[k] = v
            if vars_:
                u["vars"] = vars_
            out.append(u)
        return out
    data = load_yaml(full) if full.endswith((".yaml", ".yml")) else load_json(full)
    if isinstance(data, dict):
        data = data.get("users", [])
    if not isinstance(data, list):
        raise LtkError(f"{p}: must be a list of users")
    return data


def _generate(g):
    """generate: {count: 100, start: 1, name: "u{n}", username: "lt{n}@x.org", password: "${PW}", ...}"""
    count = int(g.get("count", 0))
    start = int(g.get("start", 1))
    width = int(g.get("pad", 0))
    out = []
    for i in range(start, start + count):
        n = str(i).zfill(width)
        u = {}
        for k, v in g.items():
            if k in ("count", "start", "pad"):
                continue
            u[k] = v.replace("{n}", n) if isinstance(v, str) else v
        u.setdefault("name", f"gen{n}")
        out.append(u)
    return out


def load_users(cfg, target_name, auth_type, select=None, limit=None):
    """-> (users, skipped). `cfg` is the target's `users:` block."""
    cfg = cfg or {}
    raw = []
    files = cfg.get("file") or cfg.get("files") or []
    for f in [files] if isinstance(files, str) else files:
        raw += _read_file(f)
    raw += list(cfg.get("inline") or [])
    if cfg.get("generate"):
        raw += _generate(cfg["generate"])
    missing = set()
    raw = expand_env(raw, missing)
    if missing:
        raise LtkError(f"[{target_name}] users reference unset environment variables: {', '.join(sorted(missing))}")

    needs_login = auth_type in ("oauth2_password", "login_request", "basic")
    users, skipped, seen = [], [], {}
    for i, u in enumerate(raw):
        if not isinstance(u, dict):
            skipped.append(f"#{i + 1} (not an object)")
            continue
        name = slug(u.get("name") or f"user{i + 1}")
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        why = None
        if str(u.get("enabled", True)).lower() in ("false", "0", "no"):
            why = "enabled=false"
        elif needs_login and (is_placeholder(u.get("username")) or is_placeholder(u.get("password"))):
            why = "no username/password"
        elif auth_type == "static" and is_placeholder(u.get("token")) and not cfg.get("_static_token"):
            why = "no token"
        if why:
            skipped.append(f"{name} ({why})")
            continue
        if select and not glob_any(name, select):
            continue
        vars_ = dict(u.get("vars") or {})
        ids = u.get("ids")
        if ids:
            ids = ids if isinstance(ids, list) else re.split(r"[\s,|]+", str(ids))
            ids = [str(x) for x in ids if not is_placeholder(x)]
            if ids:
                vars_.setdefault("id", ids if len(ids) > 1 else ids[0])
        user = {
            "name": name,
            "username": "" if is_placeholder(u.get("username")) else str(u.get("username")),
            "password": "" if is_placeholder(u.get("password")) else str(u.get("password")),
            "expect": "deny" if str(u.get("expect", "allow")).lower() == "deny" else "allow",
            "vars": vars_,
        }
        for k in ("token", "login_share", "fixed_query"):
            if not is_placeholder(u.get(k)):
                user[k] = u[k]
        for k in ("peak_rps", "weight"):
            if u.get(k) not in (None, ""):
                try:
                    user[k] = float(u[k])
                except ValueError:
                    raise LtkError(f"[{target_name}] user {name}: {k} must be a number") from None
        users.append(user)
    if limit:
        users = users[: int(limit)]
    return users, skipped


def describe(users):
    allow = sum(1 for u in users if u["expect"] == "allow")
    return f"{len(users)} users ({allow} allow, {len(users) - allow} deny)"


def source_label(cfg):
    if not cfg:
        return "none"
    parts = []
    f = cfg.get("file") or cfg.get("files")
    if f:
        parts += [rel(path(x)) for x in ([f] if isinstance(f, str) else f)]
    if cfg.get("inline"):
        parts.append(f"{len(cfg['inline'])} inline")
    if cfg.get("generate"):
        parts.append(f"{cfg['generate'].get('count', 0)} generated")
    return ", ".join(parts) or "none"
