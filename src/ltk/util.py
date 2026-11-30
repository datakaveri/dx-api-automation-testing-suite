"""Small helpers shared by the whole kit."""
import fnmatch
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


class LtkError(Exception):
    """A user-facing configuration/usage error (printed without a traceback)."""


def path(*parts):
    """Path relative to the kit root (absolute paths are returned unchanged)."""
    p = os.path.join(*parts)
    sec = os.environ.get("LTK_SECRETS_DIR")  # e.g. a mounted folder outside the checkout
    if sec and (p == "secrets" or p.startswith("secrets/")):
        p = os.path.join(os.path.abspath(sec), p[8:]) if p != "secrets" else os.path.abspath(sec)
    return p if os.path.isabs(p) else os.path.join(ROOT, p)


def rel(p):
    try:
        return os.path.relpath(p, ROOT)
    except ValueError:
        return p


def to_seconds(v):
    """'90s', '2m', '1h', '1.5h', 120 -> seconds (float)."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.fullmatch(r"\s*([\d.]+)\s*(ms|s|m|h|d|w)?\s*", str(v))
    if not m:
        raise LtkError(f"Bad duration '{v}' (use e.g. 30s, 5m, 1h)")
    return float(m.group(1)) * _UNITS[m.group(2) or "s"]


def fmt_duration(sec):
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s" if s else f"{m}m"
    return f"{s}s"


def slug(s, keep="-_."):
    out = re.sub(rf"[^A-Za-z0-9{re.escape(keep)}]+", "_", str(s)).strip("_")
    return out or "x"


def tag_safe(s):
    """k6 threshold tag filters cannot contain ',' '{' '}' ':' - keep names simple."""
    return re.sub(r"[^A-Za-z0-9 _./()#-]+", "_", str(s)).strip() or "request"


# ---- ${VAR} / ${VAR:-default} expansion from the environment + secrets/.env ----
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_dotenv_loaded = False


def load_dotenv(files=None):
    global _dotenv_loaded
    if _dotenv_loaded:
        return
    _dotenv_loaded = True
    for f in files or [path("secrets", ".env"), path(".env")]:
        if not os.path.isfile(f):
            continue
        if not os.access(f, os.R_OK):
            raise LtkError(f"{f} is not readable by this user (uid {os.getuid()}) - in Docker use --user <owner uid>:0")
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip().removeprefix("export ").strip()
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                    v = v[1:-1]
                os.environ.setdefault(k, v)


def expand_env(obj, missing=None):
    """Recursively replace ${VAR} in strings. Unknown vars are collected in `missing`."""
    if isinstance(obj, str):
        def rep(m):
            v = os.environ.get(m.group(1))
            if v is None:
                if m.group(2) is not None:
                    return m.group(2)
                if missing is not None:
                    missing.add(m.group(1))
                return ""
            return v
        return _ENV_RE.sub(rep, obj)
    if isinstance(obj, list):
        return [expand_env(x, missing) for x in obj]
    if isinstance(obj, dict):
        return {k: expand_env(v, missing) for k, v in obj.items()}
    return obj


# Same ${VAR} rule as the automation suite's resolveEnvRefs: UPPER_CASE names only,
# so a JS template literal like `${token}` in a script-valued variable is left alone.
_POSTMAN_ENV_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::-([^}]*))?\}")


def resolve_postman_vars(values):
    """{key: value} of a Postman env/collection -> (resolved, {key: [missing VAR, ...]})."""
    out, missing = {}, {}
    for k, v in values.items():
        if isinstance(v, str):
            def rep(m, k=k):
                found = os.environ.get(m.group(1), m.group(2))
                if found is None:
                    missing.setdefault(k, []).append(m.group(1))
                    return ""
                return found
            v = _POSTMAN_ENV_RE.sub(rep, v)
        out[k] = v
    return out, missing


def load_yaml(p):
    import yaml

    with open(p, encoding="utf-8") as f:
        try:
            return yaml.safe_load(f) or {}
        except yaml.YAMLError as e:
            raise LtkError(f"{rel(p)}: invalid YAML: {e}") from None


def load_json(p):
    with open(p, encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError as e:
            raise LtkError(f"{rel(p)}: invalid JSON: {e}") from None


def deep_merge(a, b):
    """b wins; dicts merge recursively, everything else is replaced."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return b if b is not None else a
    out = dict(a)
    for k, v in b.items():
        out[k] = deep_merge(a.get(k), v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
    return out


def glob_any(name, patterns):
    if not patterns:
        return True
    if isinstance(patterns, str):
        patterns = [patterns]
    return any(fnmatch.fnmatchcase(name.lower(), str(p).lower()) for p in patterns)


def is_placeholder(v):
    if v is None:
        return True
    s = str(v).strip()
    return s == "" or bool(re.fullmatch(r"<.*>", s)) or bool(re.search(r"change_?me", s, re.I))


def parse_kv(items):
    """['a=1', 'b=x'] -> {'a': 1, 'b': 'x'} (numbers/JSON parsed when possible)."""
    out = {}
    for it in items or []:
        if "=" not in it:
            raise LtkError(f"Expected key=value, got '{it}'")
        k, v = it.split("=", 1)
        try:
            out[k.strip()] = json.loads(v)
        except json.JSONDecodeError:
            out[k.strip()] = v
    return out


def color(s, c):
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        return s
    codes = {"red": 31, "green": 32, "yellow": 33, "blue": 34, "bold": 1, "dim": 2, "cyan": 36}
    return f"\033[{codes[c]}m{s}\033[0m"
