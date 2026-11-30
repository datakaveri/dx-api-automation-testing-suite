// =============================================================================
// ltk generic k6 engine
//
// Do not run this file by hand - `./ltk run ...` compiles your targets (Postman
// collections, curl files, YAML targets), users and the chosen profile into a
// plan.json and starts k6 with:   LTK_PLAN=<plan.json> LTK_SECRETS=<users.json>
//
// Everything the engine does is driven by the plan:
//   * one or more targets (servers) run at the same time, each with its own
//     base URL, auth, users, request mix, SLOs and rate
//   * per_user rate mode: one k6 scenario per user, each at its own rate
//   * shared rate mode:   one scenario per target, VUs are spread over N users
//   * auth: oauth2 (Keycloak/any token URL, password or client_credentials,
//     refresh/login/mixed renewal, jittered or synced), login_request (any
//     custom login endpoint + JSON path), static token, basic, header, none
//   * request templates with {{vars}}, Postman dynamic vars ({{$guid}}...),
//     per-iteration generators (choice / int / time_window / csv / counter)
//     and filters ({{x|url}}, {{x|json}}, {{x|b64}})
//   * weighted request mix or sequence (flow) mode with value extraction
// =============================================================================
import http from 'k6/http';
import { check, sleep } from 'k6';
import { SharedArray } from 'k6/data';
import { Counter, Trend, Gauge } from 'k6/metrics';
import exec from 'k6/execution';
import encoding from 'k6/encoding';

const PLAN = JSON.parse(open(__ENV.LTK_PLAN));
const RUNOPT = PLAN.options || {};

// Users (with secrets) live in a separate file that is deleted after the run.
// SharedArray keeps one copy in memory no matter how many VUs/users there are.
const SECRETS = new SharedArray('ltk-users', function () {
  if (!__ENV.LTK_SECRETS) return [];
  return JSON.parse(open(__ENV.LTK_SECRETS));
});
// flat list: target ti owns SECRETS[user_offset .. user_offset+user_count-1]
const userAt = (ti, ui) => SECRETS[PLAN.targets[ti].user_offset + ui];
function usersOf(ti) {
  const out = [];
  for (let i = 0; i < PLAN.targets[ti].user_count; i++) out.push(userAt(ti, i));
  return out;
}

// Files used by generators (one line per value, or CSV with a header)
const DATA_FILES = {};
for (const t of PLAN.targets) {
  for (const g of Object.values(t.generators || {})) {
    if (g.file && !DATA_FILES[g.file]) {
      const f = g.file;
      DATA_FILES[f] = new SharedArray(`ltk-file-${f}`, function () {
        const txt = open(f);
        const lines = txt.split(/\r?\n/).filter((l) => l.trim() !== '' && !l.startsWith('#'));
        if (g.type === 'csv') {
          const head = splitCsv(lines.shift() || '');
          return lines.map((l) => {
            const cells = splitCsv(l);
            const row = {};
            head.forEach((h, i) => (row[h] = cells[i] === undefined ? '' : cells[i]));
            return row;
          });
        }
        return lines.map((l) => l.trim());
      });
    }
  }
}

function splitCsv(line) {
  const out = [];
  let cur = '';
  let q = false;
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (q) {
      if (c === '"' && line[i + 1] === '"') { cur += '"'; i++; }
      else if (c === '"') q = false;
      else cur += c;
    } else if (c === '"') q = true;
    else if (c === ',') { out.push(cur); cur = ''; }
    else cur += c;
  }
  out.push(cur);
  return out.map((s) => s.trim());
}

// ---------------------------------------------------------------- stages -----
// All scenarios share the same stage timing (the profile shape); only rates differ.
const STAGES = PLAN.stages; // [{label, kind, duration, end}]
function stageAt(elapsedSec) {
  for (let i = 0; i < STAGES.length; i++) if (elapsedSec < STAGES[i].end) return i;
  return STAGES.length - 1;
}

// --------------------------------------------------------------- options -----
const scenarios = {};
const SCEN = {}; // scenario key -> { ti, ui (user index or -1 for shared), stages }
for (let ti = 0; ti < PLAN.targets.length; ti++) {
  const t = PLAN.targets[ti];
  for (const s of t.scenarios) {
    SCEN[s.key] = { ti, ui: s.user_index, stageRates: s.stage_rates };
    if (s.executor === 'ramping-vus') {
      scenarios[s.key] = {
        executor: 'ramping-vus',
        startVUs: 0,
        stages: s.stages,
        gracefulRampDown: '30s',
        gracefulStop: '30s',
        tags: { target: t.name, scen: s.key },
      };
    } else {
      scenarios[s.key] = {
        executor: 'ramping-arrival-rate', // open model: arrivals do not wait for responses
        startRate: s.start_rate || 0,
        timeUnit: s.time_unit || '1m', // per-minute units allow fractional RPS (0.5 rps = 30/m)
        preAllocatedVUs: s.pre_vus,
        maxVUs: s.max_vus,
        stages: s.stages,
        gracefulStop: '30s',
        tags: { target: t.name, scen: s.key },
      };
    }
  }
}

const thresholds = {};
const addTh = (metric, rules) => {
  thresholds[metric] = (thresholds[metric] || []).concat(rules);
};
for (const t of PLAN.targets) {
  const slo = t.slo || {};
  const dur = [];
  if (slo.p95_ms) dur.push(`p(95)<${slo.p95_ms}`);
  if (slo.p99_ms) dur.push(`p(99)<${slo.p99_ms}`);
  if (slo.avg_ms) dur.push(`avg<${slo.avg_ms}`);
  if (dur.length) addTh(`http_req_duration{target:${t.name},kind:api}`, dur);
  if (slo.error_rate !== undefined && slo.error_rate !== null) {
    addTh(`http_req_failed{target:${t.name},kind:api}`, [`rate<${slo.error_rate}`]);
  }
  for (const r of t.requests) {
    const rs = r.slo || {};
    const rd = [];
    if (rs.p95_ms) rd.push(`p(95)<${rs.p95_ms}`);
    if (rs.p99_ms) rd.push(`p(99)<${rs.p99_ms}`);
    if (rd.length) addTh(`http_req_duration{target:${t.name},request:${r.name}}`, rd);
  }
  if (t.has_deny) addTh(`security_violations{target:${t.name}}`, ['count==0']);
}
if (RUNOPT.abort) {
  // breakpoint-style runs: stop as soon as the system is clearly broken
  const a = RUNOPT.abort;
  const delay = a.delay || '30s';
  if (a.error_rate) {
    addTh('http_req_failed{kind:api}', [{ threshold: `rate<${a.error_rate}`, abortOnFail: true, delayAbortEval: delay }]);
  }
  if (a.p95_ms) {
    addTh('http_req_duration{kind:api}', [{ threshold: `p(95)<${a.p95_ms}`, abortOnFail: true, delayAbortEval: delay }]);
  }
}
if (!Object.keys(thresholds).length) thresholds['http_req_duration{kind:api}'] = ['max>=0'];

export const options = {
  scenarios,
  thresholds,
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
  discardResponseBodies: false, // we pick per request (responseType) below
  insecureSkipTLSVerify: !!RUNOPT.insecure,
  setupTimeout: RUNOPT.setup_timeout || '300s',
  teardownTimeout: '60s',
  userAgent: RUNOPT.user_agent || 'ltk-k6',
  noConnectionReuse: !!RUNOPT.no_connection_reuse,
};

// --------------------------------------------------------------- metrics -----
const M = {
  s401: new Counter('resp_401'),
  s403: new Counter('resp_403'),
  s429: new Counter('resp_429'),
  s5xx: new Counter('resp_5xx'),
  timeouts: new Counter('resp_timeout'),
  security: new Counter('security_violations'),
  authErrors: new Counter('auth_token_errors'),
  authFetch: new Counter('auth_token_fetches'),
  unresolved: new Counter('template_unresolved'),
  extractFail: new Counter('extract_failures'),
  flow: new Trend('flow_duration', true),
  start: new Gauge('ltk_scenario_start'),
};
const LOG_ERRORS = Number(RUNOPT.log_errors === undefined ? 1 : RUNOPT.log_errors);
const loggedErrors = {};
const warnedOnce = {};
const warnOnce = (k, msg) => {
  if (!warnedOnce[k]) {
    warnedOnce[k] = true;
    console.warn(msg);
  }
};

// ---------------------------------------------------------------- helpers ----
const UNITS = { ms: 0.001, s: 1, m: 60, h: 3600, d: 86400, w: 604800 };
function toSec(v) {
  if (typeof v === 'number') return v;
  const m = String(v).trim().match(/^([\d.]+)\s*(ms|s|m|h|d|w)?$/);
  return m ? Number(m[1]) * UNITS[m[2] || 's'] : NaN;
}
function pickWeighted(items, weights) {
  if (!weights) return items[Math.floor(Math.random() * items.length)];
  const total = weights.reduce((a, b) => a + b, 0);
  let r = Math.random() * total;
  for (let i = 0; i < items.length; i++) if ((r -= weights[i]) < 0) return items[i];
  return items[items.length - 1];
}
const uuid4 = () =>
  'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    return (c === 'x' ? r : (r & 0x3) | 0x8).toString(16);
  });
const randAlnum = (n) => {
  const cs = 'abcdefghijklmnopqrstuvwxyz0123456789';
  let s = '';
  for (let i = 0; i < n; i++) s += cs[Math.floor(Math.random() * cs.length)];
  return s;
};
function fmtTime(ms, fmt, tz) {
  if (fmt === 'epoch') return String(Math.floor(ms / 1000));
  if (fmt === 'epoch_ms') return String(Math.floor(ms));
  // ISO with a fixed offset, e.g. tz "+05:30" (default) or "Z"
  if (!tz || tz === 'Z' || tz === 'UTC') return new Date(ms).toISOString().slice(0, 19) + 'Z';
  const m = tz.match(/^([+-])(\d{2}):?(\d{2})$/);
  const off = m ? (m[1] === '-' ? -1 : 1) * (Number(m[2]) * 60 + Number(m[3])) * 60000 : 0;
  return new Date(ms + off).toISOString().slice(0, 19) + tz;
}

// Postman-style dynamic variables
function dynamicVar(name) {
  switch (name) {
    case '$guid':
    case '$randomUUID':
      return uuid4();
    case '$timestamp':
      return String(Math.floor(Date.now() / 1000));
    case '$isoTimestamp':
      return new Date().toISOString();
    case '$randomInt':
      return String(Math.floor(Math.random() * 1001));
    case '$randomAlphaNumeric':
      return randAlnum(1);
    case '$randomEmail':
      return `ltk.${randAlnum(8)}@example.com`;
    case '$randomUserName':
      return `ltk_${randAlnum(8)}`;
    case '$randomBoolean':
      return String(Math.random() < 0.5);
    default:
      return undefined;
  }
}

const FILTERS = {
  url: (v) => encodeURIComponent(v),
  json: (v) => JSON.stringify(v),
  b64: (v) => encoding.b64encode(String(v)),
  lower: (v) => String(v).toLowerCase(),
  upper: (v) => String(v).toUpperCase(),
  trim: (v) => String(v).trim(),
};

const TPL = /\{\{\s*([^{}|]+?)\s*(?:\|\s*([a-z0-9_|\s]+?)\s*)?\}\}/gi;
function lookup(vars, key) {
  if (key.startsWith('$')) return dynamicVar(key);
  if (Object.prototype.hasOwnProperty.call(vars, key)) return vars[key];
  // dotted access into objects: {{row.name}}
  if (key.indexOf('.') > 0) {
    const parts = key.split('.');
    let cur = vars[parts[0]];
    for (let i = 1; i < parts.length && cur !== undefined && cur !== null; i++) cur = cur[parts[i]];
    return cur;
  }
  return undefined;
}
function render(str, vars, ctx) {
  if (typeof str !== 'string' || str.indexOf('{{') < 0) return str;
  // up to 3 passes so variables can contain other variables
  let out = str;
  for (let pass = 0; pass < 3 && out.indexOf('{{') >= 0; pass++) {
    out = out.replace(TPL, (whole, key, filters) => {
      let v = lookup(vars, key);
      if (v === undefined || v === null) {
        if (pass === 2 || !/\{\{/.test(whole)) {
          M.unresolved.add(1, { target: ctx.target });
          warnOnce(`unres:${ctx.target}:${key}`, `[${ctx.target}] template variable {{${key}}} is not defined (request ${ctx.request})`);
        }
        return whole;
      }
      if (typeof v === 'object' && !filters) v = JSON.stringify(v);
      if (filters) for (const f of filters.split('|').map((x) => x.trim()).filter(Boolean)) v = FILTERS[f] ? FILTERS[f](v) : v;
      return String(v);
    });
    if (out === str) break;
  }
  return out;
}

function jsonPath(obj, path) {
  // supports "$.a.b[0].c", "a.b.0.c"
  const parts = String(path).replace(/^\$\.?/, '').replace(/\[(\d+)\]/g, '.$1').split('.').filter(Boolean);
  let cur = obj;
  for (const p of parts) {
    if (cur === undefined || cur === null) return undefined;
    cur = cur[p];
  }
  return cur;
}

// ------------------------------------------------------------ generators -----
const counters = {};
function runGenerators(t, vars, tags) {
  const gens = t.generators || {};
  const variant = [];
  for (const name of Object.keys(gens)) {
    const g = gens[name];
    switch (g.type) {
      case 'choice': {
        const values = g.file ? DATA_FILES[g.file] : g.values;
        vars[name] = pickWeighted(values, g.file ? null : g.weights);
        if (g.tag) variant.push(`${name}=${vars[name]}`);
        break;
      }
      case 'int':
        vars[name] = Math.floor(g.min + Math.random() * (g.max - g.min + 1));
        break;
      case 'float':
        vars[name] = (g.min + Math.random() * (g.max - g.min)).toFixed(g.decimals === undefined ? 3 : g.decimals);
        break;
      case 'counter': {
        const k = `${t.name}:${name}`;
        counters[k] = counters[k] === undefined ? g.start || 0 : counters[k] + (g.step || 1);
        vars[name] = counters[k];
        break;
      }
      case 'uuid':
        vars[name] = uuid4();
        break;
      case 'now':
        vars[name] = fmtTime(Date.now() + toSec(g.offset || 0) * 1000, g.format, g.tz);
        break;
      case 'csv': {
        const rows = DATA_FILES[g.file];
        let row;
        if (g.mode === 'sequential') {
          const k = `${t.name}:${name}`;
          counters[k] = ((counters[k] === undefined ? exec.vu.idInTest : counters[k] + 1)) % rows.length;
          row = rows[counters[k]];
        } else if (g.mode === 'per_vu') {
          row = rows[exec.vu.idInTest % rows.length];
        } else row = rows[Math.floor(Math.random() * rows.length)];
        vars[name] = row;
        break;
      }
      case 'time_window': {
        const start = Date.parse(g.start);
        const end = g.end === 'now' ? Date.now() : Date.parse(g.end);
        const win = pickWeighted(g.windows, g.windows.map((w) => w.weight || 1));
        const span = end - start;
        let a = start;
        let b = end;
        const wsec = win.span === 'full' ? null : toSec(win.span);
        if (wsec !== null && wsec * 1000 < span) {
          a = start + Math.random() * (span - wsec * 1000);
          b = a + wsec * 1000;
        }
        vars[name] = { start: fmtTime(a, g.format, g.tz), end: fmtTime(b, g.format, g.tz), label: win.label || String(win.span) };
        variant.push(`${name}=${vars[name].label}`);
        break;
      }
      default:
        warnOnce(`gen:${name}`, `[${t.name}] unknown generator type "${g.type}" for ${name}`);
    }
  }
  if (variant.length) tags.variant = variant.join(',');
}

// ------------------------------------------------------------------ auth -----
// Per-VU token state, keyed by target/user. Strategy (avoids login storms):
//  * setup() logs the first users in once; VUs start with those tokens
//  * each VU renews at a random point between 50% and 85% of the token lifetime
//    (renew: sync -> everyone renews 60 s before expiry, to reproduce bursts)
//  * grant_mode: refresh (refresh token), login (full login each time) or
//    mixed (LOGIN_SHARE of the VUs log in, the rest refresh) - compared in the report
//  * a failed login backs off 5-10 s instead of retrying on every request
const AUTH_STATE = {};

function authMode(a, user) {
  if (!a || (a.type !== 'oauth2' && a.type !== 'login_request')) return a ? a.type : 'none';
  const gm = (a.grant_mode || 'refresh').toLowerCase();
  if (a.type === 'login_request') return 'login';
  if (a.grant === 'client_credentials') return 'client';
  if (gm !== 'mixed') return gm === 'login' ? 'login' : 'refresh';
  const share = user.login_share !== undefined && user.login_share !== null ? Number(user.login_share) : Number(a.login_share === undefined ? 0.5 : a.login_share);
  return exec.vu.idInTest % 10 < Math.round(share * 10) ? 'login' : 'refresh';
}

function jwtExp(jwt) {
  try {
    return JSON.parse(encoding.b64decode(String(jwt).split('.')[1], 'rawurl', 's')).exp || 0;
  } catch (e) {
    return 0;
  }
}

const renewAt = (a, iat, exp) => (a.renew === 'sync' ? exp - 60 : iat + (exp - iat) * (0.5 + 0.35 * Math.random()));

function fetchToken(t, user, st, useRefresh) {
  const a = t.auth;
  const vars = Object.assign({}, t.vars, user.vars || {}, { username: user.username, password: user.password });
  const tags = { kind: 'auth', target: t.name, user: user.name, name: `${t.name}:auth` };
  let res;
  let grant;
  if (a.type === 'login_request') {
    grant = 'login_request';
    const body = a.body !== undefined ? render(typeof a.body === 'string' ? a.body : JSON.stringify(a.body), vars, { target: t.name, request: 'auth' }) : null;
    const headers = {};
    for (const [k, v] of Object.entries(a.headers || { 'Content-Type': 'application/json' })) headers[k] = render(v, vars, { target: t.name, request: 'auth' });
    res = http.request(a.method || 'POST', render(a.url, vars, { target: t.name, request: 'auth' }), body, {
      headers,
      tags: Object.assign({ grant }, tags),
      responseType: 'text',
      timeout: a.timeout || '30s',
    });
  } else {
    const form = { client_id: a.client_id };
    if (a.client_secret) form.client_secret = a.client_secret;
    if (a.scope) form.scope = a.scope;
    if (useRefresh && st.refresh) {
      form.grant_type = 'refresh_token';
      form.refresh_token = st.refresh;
    } else if (a.grant === 'client_credentials' || !user.username) {
      form.grant_type = 'client_credentials';
    } else {
      form.grant_type = 'password';
      form.username = user.username;
      form.password = user.password;
    }
    grant = form.grant_type;
    res = http.post(a.token_url, form, { tags: Object.assign({ grant }, tags), responseType: 'text', timeout: a.timeout || '30s' });
  }
  M.authFetch.add(1, { target: t.name, grant });
  if (res.status < 200 || res.status >= 300) {
    if (grant === 'refresh_token') {
      st.refresh = null; // refresh token rejected (session ended) -> full login
      return fetchToken(t, user, st, false);
    }
    M.authErrors.add(1, { target: t.name, user: user.name });
    st.warn = (st.warn || 0) + 1;
    if (st.warn <= 2) console.warn(`[${t.name}/${user.name}] token request failed: HTTP ${res.status} ${String(res.body || res.error).slice(0, 200)}`);
    return null;
  }
  let j;
  try {
    j = res.json();
  } catch (e) {
    console.warn(`[${t.name}/${user.name}] token response is not JSON`);
    return null;
  }
  const tokenPath = a.token_path || 'access_token';
  const tok = jsonPath(j, tokenPath);
  if (!tok) {
    console.warn(`[${t.name}/${user.name}] no token at "${tokenPath}" in login response`);
    return null;
  }
  const rt = jsonPath(j, a.refresh_path || 'refresh_token');
  if (rt) st.refresh = rt;
  const iat = Date.now() / 1000;
  let ttl = Number(jsonPath(j, a.expires_path || 'expires_in'));
  if (!(ttl > 0)) {
    const e = jwtExp(tok);
    ttl = e ? e - iat : Number(a.ttl ? toSec(a.ttl) : 300);
  }
  return { token: String(tok), iat, exp: iat + ttl };
}

function getToken(t, user, data) {
  const a = t.auth;
  if (!a || a.type === 'none' || a.type === 'basic' || a.type === 'header') return null;
  if (a.type === 'static') return user.token || a.token || null;
  const key = `${t.name}/${user.name}`;
  let st = AUTH_STATE[key];
  if (!st) {
    st = AUTH_STATE[key] = { token: null, exp: 0, at: 0, nextTry: 0, refresh: null };
    const seed = data && data.tokens && data.tokens[key];
    if (seed) {
      st.token = seed.token;
      st.exp = seed.exp;
      st.at = renewAt(a, seed.iat, seed.exp);
    }
  }
  const now = Date.now() / 1000;
  if ((!st.token || now >= st.at) && now >= st.nextTry) {
    const res = fetchToken(t, user, st, authMode(a, user) === 'refresh');
    if (res) {
      // sync mode: stay on the shared cycle so all VUs keep renewing together
      st.at = a.renew === 'sync' && st.at ? st.at + (res.exp - res.iat) - 60 : renewAt(a, res.iat, res.exp);
      st.token = res.token;
      st.exp = res.exp;
    } else {
      st.nextTry = now + 5 + Math.random() * 5;
    }
  }
  return st.token;
}

// ------------------------------------------------------------- requests ------
const VU_USER = {};
function userFor(scen, key) {
  if (VU_USER[key]) return VU_USER[key];
  const t = PLAN.targets[scen.ti];
  // per_user: fixed user; shared: each VU sticks to one user (token reuse), spread over all users
  const ui = scen.ui >= 0 ? scen.ui : (exec.vu.idInTest - 1) % t.user_count;
  return (VU_USER[key] = userAt(scen.ti, ui));
}

function buildVars(t, user, vuVars, token) {
  const v = Object.assign({}, t.vars || {});
  // user vars: a list value is picked at random on every iteration (e.g. several entity ids)
  for (const [k, val] of Object.entries(user.vars || {})) v[k] = Array.isArray(val) ? val[Math.floor(Math.random() * val.length)] : val;
  Object.assign(v, vuVars);
  v.username = user.username;
  v.user = user.name;
  if (token) for (const name of (t.auth && t.auth.token_vars) || ['token']) v[name] = token;
  return v;
}

function isExpected(r, user, status) {
  if (user.expect === 'deny') return status === 401 || status === 403;
  if (r.expect_status && r.expect_status.length) return r.expect_status.indexOf(status) >= 0;
  return status >= 200 && status < 400;
}

function doRequest(t, r, user, vars, baseTags, token, phase) {
  const ctx = { target: t.name, request: r.name };
  let url = render(r.url, vars, ctx);
  // legacy per-user fixed_query: same request, this user's own query string
  if (user.fixed_query) url = url.split('?')[0] + '?' + render(String(user.fixed_query).replace(/^\?/, ''), vars, ctx);
  const headers = {};
  for (const [k, v] of Object.entries(r.headers || {})) {
    headers[k] = render(v, vars, ctx).replace(/__B64\[(.*?)\]__/g, (m, x) => encoding.b64encode(x));
  }
  const a = t.auth || {};
  const hasAuthHeader = Object.keys(headers).some((h) => h.toLowerCase() === String(a.header || 'authorization').toLowerCase());
  if (r.auth !== 'none' && (!hasAuthHeader || a.override)) {
    if (a.type === 'basic') headers.Authorization = `Basic ${encoding.b64encode(`${user.username}:${user.password}`)}`;
    else if (a.type === 'header') headers[a.header] = render(a.value, vars, ctx);
    else if (token) headers[a.header || 'Authorization'] = render(a.format || 'Bearer {{token}}', Object.assign({}, vars, { token }), ctx);
  }
  let body = null;
  if (r.body !== null && r.body !== undefined) {
    body = typeof r.body === 'string' ? render(r.body, vars, ctx) : (() => {
      const o = {};
      for (const [k, v] of Object.entries(r.body)) o[k] = render(String(v), vars, ctx);
      return o;
    })();
  }
  const needBody = phase === 'preflight' || (r.checks && (r.checks.body_contains || r.checks.json_path)) || (r.extract && Object.keys(r.extract).length) || LOG_ERRORS > 0;
  const tags = Object.assign({}, baseTags, {
    kind: phase === 'preflight' ? 'preflight' : 'api',
    request: r.name,
    name: `${t.name}:${r.name}`, // stable name -> no metric explosion from random query strings
    method: r.method,
  });
  const params = {
    headers,
    tags,
    timeout: r.timeout || t.timeout || '30s',
    responseType: needBody ? 'text' : 'none',
    redirects: r.redirects === undefined ? 10 : r.redirects,
  };
  if (user.expect === 'deny') params.responseCallback = http.expectedStatuses(401, 403);
  else if (r.expect_status && r.expect_status.length) params.responseCallback = http.expectedStatuses(...r.expect_status);

  const res = http.request(r.method, url, body, params);
  const ok = isExpected(r, user, res.status);
  if (phase === 'preflight') return { res, ok, url };

  const checks = {};
  checks[user.expect === 'deny' ? 'denied as expected' : 'status as expected'] = () => ok;
  if (r.checks) {
    if (r.checks.max_ms) checks[`under ${r.checks.max_ms} ms`] = () => res.timings.duration < r.checks.max_ms;
    if (r.checks.body_contains) checks[`body contains "${String(r.checks.body_contains).slice(0, 30)}"`] = () => String(res.body || '').indexOf(r.checks.body_contains) >= 0;
    if (r.checks.json_path) {
      checks[`json has ${r.checks.json_path}`] = () => {
        try {
          return jsonPath(JSON.parse(res.body), r.checks.json_path) !== undefined;
        } catch (e) {
          return false;
        }
      };
    }
  }
  check(res, checks, tags);

  const st = res.status;
  if (st === 401) M.s401.add(1, tags);
  if (st === 403) M.s403.add(1, tags);
  if (st === 429) M.s429.add(1, tags);
  if (st >= 500) M.s5xx.add(1, tags);
  if (st === 0) M.timeouts.add(1, tags);
  if (user.expect === 'deny' && st >= 200 && st < 300) {
    M.security.add(1, tags);
    const n = (loggedErrors.sec = (loggedErrors.sec || 0) + 1);
    if (n <= 3) console.error(`[${new Date().toISOString()}] SECURITY: ${t.name}/${user.name} (expect=deny) got HTTP ${st} on ${r.name}`);
  }
  if (!ok && LOG_ERRORS > 0) {
    const k = `${t.name}:${st}`;
    const n = (loggedErrors[k] = (loggedErrors[k] || 0) + 1);
    if (n <= LOG_ERRORS) {
      const b = String(res.body || res.error || '').replace(/\s+/g, ' ').slice(0, 300);
      console.warn(`[${new Date().toISOString()}] [${t.name}/${user.name}] ${r.name} HTTP ${st} (${res.timings.duration.toFixed(0)} ms): ${b}`);
    }
  }
  if (r.extract && ok) {
    let j = null;
    try {
      j = JSON.parse(res.body);
    } catch (e) {
      j = null;
    }
    for (const [name, path] of Object.entries(r.extract)) {
      let v;
      if (String(path).startsWith('header:')) v = res.headers[String(path).slice(7)];
      else if (j) v = jsonPath(j, path);
      if (v === undefined) M.extractFail.add(1, tags);
      else vars[name] = v;
    }
  }
  return { res, ok };
}

// per-VU state: extracted variables (sequence mode) and request weights
const VU_VARS = {};

// ------------------------------------------------------------- lifecycle -----
export function setup() {
  const prof = PLAN.profile;
  console.log(`ltk run ${PLAN.run_id}: profile=${prof.name}, duration=${Math.round(PLAN.total_seconds / 60)} min, targets=${PLAN.targets.length}`);
  const tokens = {};
  const failures = [];
  for (let ti = 0; ti < PLAN.targets.length; ti++) {
    const t = PLAN.targets[ti];
    const users = usersOf(ti);
    console.log(`  [${t.name}] ${t.base_url || ''} users=${users.length} rate_mode=${t.rate_mode} peak=${t.peak_rps} rps requests=${t.requests.length} mode=${t.mode} auth=${(t.auth && t.auth.type) || 'none'}`);
    const loginUsers = t.auth && (t.auth.type === 'oauth2' || t.auth.type === 'login_request') ? users.slice(0, t.setup_logins) : [];
    for (const u of loginUsers) {
      const st = { refresh: null };
      const tk = fetchToken(t, u, st, false);
      if (!tk) {
        failures.push(`[${t.name}/${u.name}] could not log in - check username/password/client`);
        continue;
      }
      tokens[`${t.name}/${u.name}`] = { token: tk.token, iat: tk.iat, exp: tk.exp };
    }
    if (!t.preflight || t.preflight.enabled === false) continue;
    const pfUsers = users.filter((u, i) => i < t.preflight.users || u.expect === 'deny');
    for (const u of pfUsers) {
      const seed = tokens[`${t.name}/${u.name}`];
      let token = seed ? seed.token : null;
      if (!token && t.auth && t.auth.type === 'static') token = u.token || t.auth.token;
      if (!token && t.auth && (t.auth.type === 'oauth2' || t.auth.type === 'login_request')) {
        const tk = fetchToken(t, u, { refresh: null }, false);
        if (!tk) {
          failures.push(`[${t.name}/${u.name}] could not log in - check username/password/client`);
          continue;
        }
        token = tk.token;
        tokens[`${t.name}/${u.name}`] = { token: tk.token, iat: tk.iat, exp: tk.exp };
      }
      if (t.auth && t.auth.type === 'static' && token) {
        const left = jwtExp(token) - Date.now() / 1000;
        if (jwtExp(token) && left < PLAN.total_seconds + 60) {
          failures.push(`[${t.name}/${u.name}] static token expires in ${Math.round(left)} s but the run takes ${PLAN.total_seconds} s - use oauth2 auth`);
        }
      }
      const reqs = t.preflight.all_requests ? t.requests : [t.requests[0]];
      for (const r of reqs) {
        const vars = buildVars(t, u, {}, token);
        const tags = { target: t.name, user: u.name, expect: u.expect, stage: '00-preflight' };
        runGenerators(t, vars, tags);
        const { res, ok } = doRequest(t, r, u, vars, tags, token, 'preflight');
        console.log(`Preflight [${t.name}/${u.name}] ${r.name}: HTTP ${res.status}, ${res.timings.duration.toFixed(0)} ms, ${(res.body || '').length} bytes${ok ? '' : ' <-- NOT EXPECTED'}`);
        if (!ok) {
          if (u.expect === 'deny') {
            console.error(`SECURITY: [${t.name}/${u.name}] expected to be DENIED but got HTTP ${res.status}`);
          } else {
            const hint = String(res.body).includes('No data found') ? ' (time range has no data - fix the query/generator range)' : '';
            failures.push(`[${t.name}/${u.name}] preflight ${r.name} -> HTTP ${res.status}${hint}: ${String(res.body || res.error).replace(/\s+/g, ' ').slice(0, 250)}`);
          }
        }
      }
    }
  }
  if (failures.length) {
    failures.forEach((f) => console.error(f));
    if (RUNOPT.preflight_abort !== false) exec.test.abort(`Preflight failed (${failures.length}): ${failures[0]}`);
  }
  return { tokens };
}

let startSent = false;
export default function (data) {
  if (!startSent) {
    // real scenario start (ms epoch) -> the analyzer aligns stage boundaries with it
    M.start.add(exec.scenario.startTime);
    startSent = true;
  }
  const scen = SCEN[exec.scenario.name];
  const t = PLAN.targets[scen.ti];
  const user = userFor(scen, exec.scenario.name);
  const elapsed = (Date.now() - exec.scenario.startTime) / 1000;
  const si = stageAt(elapsed);
  const stage = STAGES[si];
  const token = getToken(t, user, data);
  const vkey = `${t.name}/${user.name}`;
  const vuVars = (VU_VARS[vkey] = VU_VARS[vkey] || {});
  const vars = buildVars(t, user, vuVars, token);
  const tags = {
    target: t.name,
    user: user.name,
    expect: user.expect,
    stage: stage.label,
    target_rps: String(t.stage_rps[si]),
    auth_mode: authMode(t.auth, user),
  };
  runGenerators(t, vars, tags);

  if (t.mode === 'sequence') {
    const t0 = Date.now();
    for (const r of t.requests) {
      if (r.weight === 0) continue;
      const { ok } = doRequest(t, r, user, vars, tags, token, 'run');
      for (const k of Object.keys(r.extract || {})) if (vars[k] !== undefined) vuVars[k] = vars[k];
      if (!ok && t.stop_on_error) break;
      if (r.think) sleep(toSec(r.think));
    }
    M.flow.add(Date.now() - t0, { target: t.name, stage: stage.label });
  } else {
    const r = pickWeighted(t.requests, t.weights);
    doRequest(t, r, user, vars, tags, token, 'run');
    for (const k of Object.keys(r.extract || {})) if (vars[k] !== undefined) vuVars[k] = vars[k];
  }
  if (t.think_time) sleep(toSec(t.think_time));
}
