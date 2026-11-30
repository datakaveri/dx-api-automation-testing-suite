# ltk — load & stress testing kit (k6)

Runs every k6 test type (smoke, load, stress, spike, soak, step, breakpoint, custom, closed-model)
against **any number of servers**. Each server can have its own requests (**Postman collections +
environments, curl commands, or inline requests**), its own auth and its own **N users**. Every run ends
with a **report** (`report.md`) and an interactive **dashboard** (`dashboard.html`), and `./ltk serve`
gives a web UI with all runs and side-by-side comparison.

```
./ltk list                                   # targets, profiles, recent runs
./ltk check  -t dataplane-uat                # log every user in once (no load)
./ltk run    -t dataplane-uat -p smoke       # one server, one test
./ltk suite  -t dataplane-uat --yes          # the whole campaign, in order
./ltk serve                                  # http://localhost:8090
```

---

## 1. Layout

| Path | What |
|---|---|
| `ltk` | the command (`./ltk --help`, `./ltk <command> --help`) |
| `config/suite.yaml` | global settings: results folder, suite order, gates, cooldown, defaults for every target, k6 options |
| `config/profiles/*.yaml` | the test types (shapes); edit or add your own |
| `config/targets/*.yaml` | **one file per server** (`_template.yaml` documents every option; files starting with `_` are ignored) |
| `collections/` | Postman collections + environments |
| `curls/` | files with curl commands |
| `data/` | data files for generators (ids, CSV rows) |
| `secrets/` | users files and `secrets/.env` (passwords, client secrets) — `chmod 600`, never commit/share |
| `results/` | one folder per run (and per suite); `results/index.html` lists them |
| `engine/runner.js` | the generic k6 script (driven by a compiled plan — you don't edit it) |
| `src/ltk/` | the Python tool (compiler, importers, analyzer, reports, UI) |
| `automation-scripts/` | cleanup scripts from the automation suite (not run by ltk; `post-run.json` next to a collection lists its steps) |
| `.env.example` | every value the `${VAR}` placeholders in the Postman environments need; copy into `secrets/.env` or `.env` (gitignored). A missing variable stops the run, an empty one is allowed |

Requirements: `k6` (v1+; tested with v2.4) and `python3` with PyYAML (`sudo apt install k6 python3-yaml`, or `pip install -r requirements.txt`).
No other dependencies — the dashboards are self-contained HTML (work offline, from `file://`).

## 2. Servers (targets)

A target = base URL + where the requests come from + auth + users + traffic + SLOs.

```yaml
# config/targets/my-server.yaml
name: my-server
base_url: https://api.example.org
tags: [uat, team-x]
sources:
  - postman: collections/my-server.postman_collection.json
    env: collections/my-server.postman_environment.json
    folders: ["Orders"]           # optional filters (globs)
  - curl_file: curls/my-server.curl
auth:
  type: keycloak
  keycloak: {url: "https://idp.example.org/auth", realm: myrealm}
  client_id: my-client
  client_secret: ${MY_SERVER_SECRET}     # from secrets/.env
users:
  file: secrets/my-server.users.json
traffic: {rate_mode: per_user, peak_rps: 10}
slo: {p95_ms: 500, p99_ms: 1500, error_rate: 0.01}
```

**Fastest way to add a server** (writes the YAML, copies the files into `collections/` / `curls/`):

```bash
./ltk import postman ~/Downloads/server3.postman_collection.json --env ~/Downloads/uat.postman_environment.json --name server3
./ltk import curl my-curls.txt --name server4 --auth-from dataplane-uat     # reuse an existing target's auth + users
./ltk validate -t server3        # compiles it, lists warnings (e.g. undefined {{variables}})
./ltk check -t server3           # logs every user in
./ltk run -t server3 -p smoke
```

### Postman support
* Collections v2.0/v2.1, nested folders (request names become `Folder/Request`), filters `folders:`,
  `requests:`, `exclude:` (globs), or `--request "Orders/*"` on the command line.
* Variables: globals → collection variables → environment(s) → target `vars:` → user `vars` → generators.
  Postman dynamic variables work: `{{$guid}} {{$timestamp}} {{$isoTimestamp}} {{$randomInt}} …`
* Auth: bearer/basic/apikey/inherit are converted. When the target has its own `auth:`, the fresh token
  replaces the collection's `Authorization` and is also available as `{{token}}` / `{{accessToken}}` /
  `{{access_token}}` / `{{bearerToken}}` (configure more with `auth.token_vars`).
* Bodies: raw/JSON, urlencoded, form-data (text fields), GraphQL. File uploads are not sent.
* Scripts are **not executed** (k6 is not Postman), but status assertions
  (`pm.response.to.have.status(201)`) become expected statuses and `pm.environment.set("x", jsonData.a.b)`
  becomes an extraction (`{{x}}` in later requests of a `sequence` flow).
* Use `request_overrides:` to set weights, expected statuses, per-request SLOs, checks or to disable requests.

### curl support
Paste curls as copied from the browser/Postman/docs (bash `\`, Windows `^`, PowerShell `` ` `` continuations).
`-X -H -d --data-raw --data-binary --data-urlencode -G -u --json -F -b -A -k --url` are understood.
Optional comment lines before a command: `# name: x`, `# weight: 2`, `# expect: 200,201`.
A hard-coded `Authorization` header in a curl is replaced by the target's fresh token (they expire in 5 min).

**Run only specific curls, directly:**
```bash
./ltk run -t dataplane-uat -p smoke --curl "curl 'https://uat.iudx.io/dataplane/...'"    # target's auth+users
./ltk run --curl-file only-these.curl --auth-from dataplane-uat -p load                 # ad-hoc target
./ltk run --curl "curl https://httpbin.org/get" -p smoke                                # no auth
```

### Auth types
`keycloak`/`oauth2` (password per user or client_credentials; renewal `grant_mode: refresh | login | mixed`,
`renew: jitter | sync`), `login_request` (any login endpoint + `token_path`), `static` token, `basic`,
`header` (API key), `none`. See `_template.yaml`. Tokens are renewed automatically for any test length.

## 3. Users (any number)

```json
[
  {"name": "user1", "username": "a@x.org", "password": "…", "peak_rps": 5},
  {"name": "reader", "username": "b@x.org", "password": "…", "peak_rps": 1, "vars": {"id": ["e1", "e2"]}},
  {"name": "outsider", "username": "c@x.org", "password": "…", "peak_rps": 1, "expect": "deny"}
]
```
or CSV (`name,username,password,peak_rps,expect,var.id`), YAML, inline, or generated:
`users: {generate: {count: 500, username: "loadtest{n}@x.org", password: "${LT_PW}", pad: 3}}`.

| Field | Meaning |
|---|---|
| `peak_rps` | this user's own peak (per_user mode). Missing → the target's `peak_rps` is shared out (by `weight`) |
| `expect: deny` | 401/403 is the correct answer; any 2xx is a **security violation** (flagged everywhere) |
| `vars` | template variables for this user; a list is picked at random per request |
| `enabled: false` | skip. Placeholders like `<email>` are skipped too |
| `login_share` | per-user override for `grant_mode: mixed` |
| `ids`, `fixed_query` | legacy fields from the old kit (still work) |

**Rate modes** (`traffic.rate_mode`):
* `per_user` — one k6 scenario per user at its own rate (exact per-user rates, per-user report). Best up to ~100 users.
* `shared` — one scenario per target at `peak_rps`; VUs are spread over all users (each VU sticks to one user so
  tokens are reused). Use for hundreds/thousands of users. `setup_logins` users log in during setup, the rest lazily.

`--users "user1,user*"` and `--user-limit 50` pick users per run; `--peak 30` scales a whole target.

## 4. Test types (profiles)

All rates are multiples of the target's peak, so one profile fits every server.

| Profile | Shape | Duration | Answers |
|---|---|---|---|
| `smoke` | 1 rps per stream, 1 min | 1 min | Does it work at all? (gate: the suite stops if it fails) |
| `load` | 0.25× → 0.5× → **1× held 10 min** | ~19 min | Within SLO at the expected peak? |
| `stress` | 0.5, 1, 1.5, 2, 3, 4, **6×** (4 min each) + 5 min recovery | ~43 min | Where does it break, how, does it recover? |
| `spike` | 0.2× → **5×** for 2 min → 0.2× | ~9.5 min | Does a sudden burst hurt / recover? |
| `soak` | **0.7×** for `minutes` (120) | 2 h | Leaks, slow degradation, periodic problems (drift analysis) |
| `step` | each of `levels` (0.75, 1) for `minutes` (10) | ~22 min | Does trouble follow a load step (autoscaling)? |
| `breakpoint` | continuous ramp 0.25× → 10×, **aborts when broken** | ≤ 41 min | What is the breaking point? |
| `custom` | `--param stages="ramp:0.5:60,hold:0.5:300,…"` | any | Any shape without editing files |
| `users-load` | closed model: `peak_vus` looping users | ~17 min | Behaviour with N concurrent users (think time) |

Change any parameter per run: `--param minutes=60`, `--param levels=0.5,1,0.25,1`, `--param spike=8`.
In a suite, scope a param to one profile: `--param soak.minutes=60`.
`--time-scale 0.1` runs any profile at 1/10 of its duration (dry run).
Heavy profiles ask for confirmation (or `--yes`) — **tell DevOps before stress/spike/soak/breakpoint**.

## 5. Running

```bash
./ltk run -t dataplane-uat -p load                      # one target
./ltk run -t a,b,c -p load                              # several targets AT THE SAME TIME (one k6 run, one report)
./ltk run --tag uat -p load --sequential                # one after another (one report each)
./ltk run --all -p smoke                                # every enabled target
./ltk run -t server3 -p load --request "Orders/*" --exclude "*Delete*"
./ltk suite -t dataplane-uat --yes                      # smoke→load→stress→spike→soak→step→breakpoint
./ltk suite --all --profiles smoke,load,soak --param soak.minutes=60 --yes
./ltk plan -t dataplane-uat -p stress                   # what would run (no traffic)
```
Default for several targets is set in `config/suite.yaml` (`multi_target: parallel|sequential`).

**Per-server test list.** A target can choose its own tests and params (see `config/targets/_template.yaml`):
```yaml
suite:
  profiles: [smoke, load, stress]     # only these   (or  skip: [soak, breakpoint])
  params: {stress: {levels: [0.5, 1, 2]}}
```
`./ltk suite --all` then gives each server its own list; servers with different params get separate k6 runs.
`--profiles` / `--param` on the command line override it for that command. `./ltk run -p X` still runs a profile that
is not in the list (it prints a note) and uses the server's params. `./ltk validate` shows each server's list.

During a run, k6's live dashboard is at **http://localhost:5665**. Ctrl+C stops the test; the report is still built.

Overrides: `--peak`, `--rate-mode`, `--max-vus`, `--slo-p95/--slo-p99/--slo-err`, `--grant-mode`, `--renew`,
`--log-errors N`, `--no-preflight-abort`, `--cooldown 60s`, `-q` (no progress bars), `--no-dashboard`.

Every run first **logs users in and sends a preflight request** per user (first `preflight.users`, plus all deny
users). Wrong passwords, missing access, wrong IDs or empty time ranges stop the run in seconds and name the user.

## 6. Results, report and UI

`results/<run>/` contains:

| File | What |
|---|---|
| `dashboard.html` | interactive dashboard (open directly, or via `./ltk serve`) |
| `report.md` | the full written report |
| `summary.json` | all computed metrics (machine-readable) |
| `k6-dashboard.html` | k6's own HTML report (runs ≥ ~30 s) |
| `k6-console.log`, `k6-summary.json`, `raw.json.gz` | raw k6 output |
| `plan.json` | exactly what ran (secrets redacted) |

The report/dashboard covers: verdict per target with reasons; findings (capacity within SLO, where it degrades and
why, congestion collapse, recovery time, soak drift, rate limiting 403/429, timeouts, 5xx, dropped iterations,
security violations, undefined variables, token-mode differences); **incidents** (stalls/error bursts with exact
times, time into stage, users hit, token activity); per-stage table (target vs sent vs successful rps,
p50/p95/p99/max, errors, dropped, verdict, p95 excluding incidents); per request; per user (+ per-user timeline);
per generated variant; per token-renewal mode; per load machine; preflight; checks; error-response samples;
latency distribution; latency-vs-throughput knee; timelines.

```bash
./ltk serve                    # all runs + suites, filter, select 2+ runs → Compare
./ltk report results/<run>     # rebuild report/dashboard (e.g. after changing SLOs)
./ltk combine results/<run> other-machine/raw.json.gz     # merge runs from several load machines
```

## 7. Deploying on a server (DevOps)

The web UI is **view only**: it shows results and the live k6 dashboard. Tests are started by hand from the command line.

1. Install k6 (v1+), Python 3 and `pip install -r requirements.txt`.
2. Keep data outside the checkout, so a redeploy never loses it. Set these for **both** `serve` and test runs:

   | Variable | Example | What |
   |---|---|---|
   | `LTK_RESULTS_DIR` | `/var/lib/ltk/results` | all runs and reports: persistent disk / volume, back it up |
   | `LTK_SECRETS_DIR` | `/etc/ltk/secrets` | holds `.env` (from `.env.example`) and `<server>.users.json`; `chmod 700`, files `600` |

   Set them as real environment variables, not inside `.env`. Without them `results/` and `secrets/` in the checkout are used.
3. Start the UI and the tests in one of these ways. `serve` and the tests only have to **share the results storage**;
   they may be on the same machine, in different containers or in different pods.

   | Where | UI | Test |
   |---|---|---|
   | Plain machine | `./ltk serve --host 0.0.0.0 --port 8090` (systemd) | `./ltk run -t <target> -p smoke --yes` (in tmux) |
   | Docker | `docker compose up -d --build ui` | `LTK_UID=$(id -u) docker compose run --rm test run -t <target> -p smoke --yes` |
   | Kubernetes | `kubectl apply -f deploy/k8s-ui.yaml` | `kubectl create -f deploy/k8s-test-job.yaml` |

   Kubernetes: edit image, host and storage size first. The volume is `ReadWriteOnce`, so the Job is placed on the UI's
   node; use `ReadWriteMany` storage and drop the Job's `affinity` to run it anywhere. The image holds no secrets.

**URL:** a domain, subdomain or subpath all work. If the proxy removes the subpath before forwarding, nothing is needed;
if it keeps it (a plain Kubernetes Ingress path), set `LTK_BASE_PATH=/loadtest` on the UI. Health check: `/healthz`.

**Live dashboard:** while a test runs, the UI shows "Running now" with a link (`/live/<run>/`). The run records the k6
dashboard into the results storage and the UI replays it: no extra port, and viewers cannot delay the end of a test.
Turn off response buffering in the proxy (nginx: `proxy_buffering off; proxy_read_timeout 1h;`).

**Access:** the UI needs no login to work. Anyone who can open the URL can see the results, so if it is public and the
results should not be, limit it at the proxy (VPN, IP list or login).

Times are in the server's timezone (UTC in containers).

## 8. Generators (realistic, varying requests)

```yaml
generators:
  win:    {type: time_window, start: "2021-03-28T21:43:44+05:30", end: now, tz: "+05:30",
           windows: [{span: 1h, weight: 30}, {span: 1d, weight: 30}, {span: full, weight: 10}]}
  limit:  {type: choice, values: {5: 40, 10: 30, 50: 20, 100: 10}}     # value: weight
  id:     {type: choice, file: data/ids.txt}                            # one per line
  row:    {type: csv, file: data/rows.csv, mode: random}               # {{row.column}}
  qty:    {type: int, min: 1, max: 5}
  rid:    {type: uuid}
  ts:     {type: now, format: iso, tz: Z}
```
Use as `{{win.start|url}}`, `{{limit}}`, `{{id|url}}`. Filters: `url json b64 lower upper trim`.
`time_window` tags each request with its window, so the report shows latency per window.
Example: `config/targets/dataplane-uat-mixed.yaml` (the old `QUERY_MODE=mixed`).

## 9. Flows (sequence mode)

`mode: sequence` runs all of a target's requests in order per iteration (one "user journey"), with
`extract: {orderId: "$.data.id"}` (or `header:Location`) passing values to later requests and
`stop_on_error: true` to abort a flow on the first unexpected status. The rate is then flows/second.

## 10. Known behaviour of UAT (from the Nov 2026 campaign)

- Latency p50 ~100–115 ms, p95 ~130–160 ms at low load (fixed query).
- **Rate limit ~500–550 successful requests/min shared by all users and client IPs**; excess is rejected
  with **403** (not 429). Above ~8–9 rps you measure the limiter, not the service (the report flags it).
- 6–12 s stalls at ≥ ~8 rps, a few minutes after load reaches that level (suspected autoscaling).
- Earlier, without the limit: ~40 rps within SLO, ~60 rps ceiling, ~2.5 min recovery after overload.

## 11. Troubleshooting

| Symptom | Fix |
|---|---|
| `environment variables not set: X` | put `X=…` in `secrets/.env` (or export it) |
| `no usable users` / `could not log in` | check the users file; `./ltk check -t <target>` |
| `Preflight … HTTP 404/400 "No data found"` | wrong entity id / time range for that environment |
| `template variable {{x}} is not defined` | add it to the Postman env, target `vars:`, user `vars` or a generator |
| many `dropped iterations` | server too slow for the rate, or `max_vus` too low |
| dropped iterations although `max_vus` is high | `max_vus` is only a cap: pool = `peak_rps × latency_budget_s` (default 10 s) — set `latency_budget_s` ≈ iteration time and `pre_vus` to start VUs up front (long sequence flows) |
| 403 bursts above ~8 rps on UAT | the gateway rate limit (section 10) |
| `heavy profile - add --yes` | non-interactive runs of stress/spike/soak/breakpoint need `--yes` |
| report says `transition` for a stage | ramps are not judged; capacity uses steady stages |
