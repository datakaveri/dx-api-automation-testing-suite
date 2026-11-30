"""Parse curl commands (as copied from a browser, Postman or docs) into ltk requests.

A curl file may contain any number of commands. Each starts with `curl`; backslash /
caret line continuations are joined. Lines starting with `#` are comments, and a comment
right before a command of the form `# name: <name>` names that request (optional
`# weight: 3`, `# expect: 200,201`, `# target: <name>` are also understood).
"""
import base64
import re
import shlex
from urllib.parse import urlsplit, urlunsplit

from ..util import LtkError, tag_safe

_FLAGS_WITH_VALUE = {
    "-X", "--request", "-H", "--header", "-d", "--data", "--data-raw", "--data-binary",
    "--data-ascii", "--data-urlencode", "-u", "--user", "--url", "-A", "--user-agent",
    "-b", "--cookie", "-e", "--referer", "-F", "--form", "--form-string", "-m", "--max-time",
    "--connect-timeout", "-o", "--output", "-w", "--write-out", "--cacert", "--cert", "--key",
    "-x", "--proxy", "--resolve", "-T", "--upload-file", "--json", "-c", "--cookie-jar",
    "--retry", "--limit-rate", "-r", "--range", "--oauth2-bearer",
}


def split_commands(text):
    """Split a text blob into individual curl command strings (+ their # meta comments)."""
    # join line continuations: "\\\n" (bash), "^\n" (cmd), "`\n" (PowerShell)
    text = re.sub(r"[ \t]*(\\|\^|`)\r?\n", " ", text)
    cmds, meta, cur = [], {}, None
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            m = re.match(r"#\s*(name|weight|expect|target|tags?)\s*:\s*(.+)$", s, re.I)
            if m:
                if cur is not None:
                    cmds.append(cur)
                    cur = None
                meta[m.group(1).lower()] = m.group(2).strip()
            continue
        if re.match(r"^(curl|curl\.exe)\s", s):
            if cur is not None:
                cmds.append(cur)
            cur = (s, meta)
            meta = {}
        elif cur is not None:
            cur = (cur[0] + " " + s, cur[1])
    if cur is not None:
        cmds.append(cur)
    return cmds


def parse_curl(cmd, meta=None, index=1):
    meta = meta or {}
    try:
        argv = shlex.split(cmd, posix=True)
    except ValueError as e:
        raise LtkError(f"Cannot parse curl #{index}: {e}") from None
    if not argv or not argv[0].startswith("curl"):
        raise LtkError(f"Not a curl command: {cmd[:60]}")
    method, url, headers, data, form, getmode = None, None, {}, [], {}, False
    insecure, notes = False, []
    i = 1
    while i < len(argv):
        a = argv[i]
        val = None
        if a.startswith("--") and "=" in a and a.split("=", 1)[0] in _FLAGS_WITH_VALUE:
            a, val = a.split("=", 1)
        elif a in _FLAGS_WITH_VALUE:
            i += 1
            if i >= len(argv):
                raise LtkError(f"curl #{index}: {a} needs a value")
            val = argv[i]
        elif re.fullmatch(r"-[A-Za-z]{2,}", a):
            # combined short flags like -sSLk
            if "k" in a:
                insecure = True
            if "G" in a:
                getmode = True
            i += 1
            continue
        if a in ("-X", "--request"):
            method = val.upper()
        elif a in ("-H", "--header"):
            if ":" in val:
                k, v = val.split(":", 1)
                if v.strip() == "" and k.strip():
                    headers.pop(k.strip(), None)
                else:
                    headers[k.strip()] = v.strip()
        elif a in ("-d", "--data", "--data-raw", "--data-binary", "--data-ascii"):
            if val.startswith("@"):
                notes.append(f"body from file {val[1:]} is not supported - paste the body inline")
            data.append(val)
        elif a == "--json":
            data.append(val)
            headers.setdefault("Content-Type", "application/json")
            headers.setdefault("Accept", "application/json")
        elif a == "--data-urlencode":
            if "=" in val:
                k, v = val.split("=", 1)
                data.append(f"{k}={_quote(v)}")
            else:
                data.append(_quote(val))
        elif a in ("-F", "--form", "--form-string"):
            k, _, v = val.partition("=")
            if v.startswith("@"):
                notes.append(f"file upload field '{k}' is not supported - sent as text")
            form[k] = v
        elif a in ("-u", "--user"):
            headers["Authorization"] = "Basic " + base64.b64encode(val.encode()).decode()
        elif a == "--oauth2-bearer":
            headers["Authorization"] = f"Bearer {val}"
        elif a in ("-A", "--user-agent"):
            headers["User-Agent"] = val
        elif a in ("-b", "--cookie"):
            headers["Cookie"] = val
        elif a in ("-e", "--referer"):
            headers["Referer"] = val
        elif a == "--url":
            url = val
        elif a in ("-k", "--insecure"):
            insecure = True
        elif a in ("-G", "--get"):
            getmode = True
        elif a in ("-I", "--head"):
            method = "HEAD"
        elif a in ("-m", "--max-time"):
            meta.setdefault("timeout", f"{val}s")
        elif val is None and not a.startswith("-"):
            url = a
        i += 1
    if not url:
        raise LtkError(f"curl #{index}: no URL found")
    if not re.match(r"^[a-z]+://", url, re.I) and "{{" not in url[:3]:
        url = "http://" + url
    body = None
    if getmode and data:
        sep = "&" if "?" in url else "?"
        url = url + sep + "&".join(data)
    elif data:
        body = "&".join(data)
        headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif form:
        body = form
    if not method:
        method = "POST" if body is not None else "GET"
    # drop headers k6 manages itself
    for h in list(headers):
        if h.lower() in ("content-length", "host", "connection", "accept-encoding"):
            headers.pop(h)
    name = meta.get("name") or _auto_name(method, url, index)
    req = {
        "name": tag_safe(name),
        "method": method,
        "url": url,
        "headers": headers,
        "body": body,
        "source": f"curl#{index}",
    }
    if meta.get("weight"):
        req["weight"] = float(meta["weight"])
    if meta.get("expect"):
        req["expect_status"] = [int(x) for x in re.split(r"[\s,]+", meta["expect"]) if x]
    if meta.get("timeout"):
        req["timeout"] = meta["timeout"]
    if meta.get("target"):
        req["target"] = meta["target"]
    if insecure:
        req["insecure"] = True
    if notes:
        req["notes"] = notes
    return req


def _quote(v):
    from urllib.parse import quote

    return quote(v, safe="")


def _auto_name(method, url, index):
    try:
        parts = urlsplit(url)
        segs = [s for s in parts.path.split("/") if s and not re.fullmatch(r"[0-9a-f-]{16,}|\d+", s)]
        tail = "/".join(segs[-2:]) if segs else parts.netloc
    except ValueError:
        tail = f"request{index}"
    return f"{method} {tail}"


def parse_curl_text(text):
    cmds = split_commands(text)
    if not cmds:
        raise LtkError("No curl command found (each command must start with 'curl ')")
    reqs = [parse_curl(c, m, i + 1) for i, (c, m) in enumerate(cmds)]
    _dedupe_names(reqs)
    return reqs


def parse_curl_file(p):
    with open(p, encoding="utf-8") as f:
        return parse_curl_text(f.read())


def _dedupe_names(reqs):
    seen = {}
    for r in reqs:
        n = r["name"]
        if n in seen:
            seen[n] += 1
            r["name"] = f"{n} #{seen[n]}"
        else:
            seen[n] = 1


def split_base(url):
    """'https://h/x/y?q' -> ('https://h', '/x/y?q')"""
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, "", "", "")), url[len(urlunsplit((p.scheme, p.netloc, "", "", ""))):]
