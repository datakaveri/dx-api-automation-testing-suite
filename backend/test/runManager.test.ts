import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdir, readFile, stat, writeFile } from "node:fs/promises";
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import path from "node:path";
import { after, before, describe, it } from "node:test";
import { scanCatalog, type Catalog } from "../src/catalog";
import { RunError, RunManager } from "../src/runner";
import type { CollectionDescriptor } from "../src/types";
import { collectionsDir, memoryLogger, memoryStore, postmanCollection, postmanEnvironment } from "./helpers";

// Real Newman runs and real post-run child processes over a throwaway collections folder.
const TOKEN = "secret-token-123456";
const REQUIREMENTS = "requests==2.0\n";
let server: Server;
let fixture: Awaited<ReturnType<typeof collectionsDir>>;
let catalog: Catalog;
let dir = ""; // the collections folder; Python venvs live beside it
const kcResets: Array<{ auth: string; password: string }> = [];

const okRequest = (extraTest: string[] = []) => ({
  name: "Ping 200",
  request: { method: "GET", url: "{{base_url}}/ok", header: [{ key: "Authorization", value: "Bearer {{token}}" }] },
  event: [{ listen: "test", script: { type: "text/javascript", exec: ['pm.test("Status code is 200", () => pm.response.to.have.status(200));', ...extraTest] } }],
});
const environment = (baseUrl: string, extra: Array<{ key: string; value: string }> = []) =>
  postmanEnvironment([{ key: "base_url", value: baseUrl }, { key: "token", value: TOKEN, type: "secret" }, ...extra]);
// Writes its arguments to a file and echoes them, so the test can check resolution and redaction.
const STEP_SCRIPT = `
const fs = require("node:fs");
fs.writeFileSync("step-output.json", JSON.stringify({ args: process.argv.slice(2), env: process.env.QA_STEP_VALUE }));
console.log("stdout " + process.argv[2]);
console.error("stderr " + process.argv[2]);
`;
const steps = (name: string, extra: Record<string, unknown> = {}) => [
  { name, command: "node", args: ["step.cjs", "{{exported}}", "{{env.base_url}}"], env: { QA_STEP_VALUE: "{{exported}}" }, shell: false, ...extra },
];

function venvPython(root: string, id: string): string {
  return path.join(root, id, process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
}

before(async () => {
  // Also plays Keycloak for the Control Plane consumer password reset.
  server = createServer((request, response) => {
    const url = request.url ?? "";
    const json = (status: number, body: unknown) => response.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(body));
    if (url.endsWith("/protocol/openid-connect/token")) return json(200, { access_token: "kc-admin-token" });
    if (url.includes("/admin/realms/test/users?")) return json(200, [{ id: "consumer-id" }]);
    if (url.endsWith("/users/consumer-id/reset-password")) {
      let body = "";
      request.on("data", (chunk) => (body += chunk));
      request.on("end", () => {
        kcResets.push({ auth: String(request.headers.authorization), password: JSON.parse(body).value });
        response.writeHead(204).end();
      });
      return;
    }
    json(200, { ok: true });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  const folder = (name: string, postRun?: unknown, extraEnv: Array<{ key: string; value: string }> = [], extraTest: string[] = []) => ({
    [`${name}/collection.json`]: postmanCollection(name, [okRequest(extraTest)]),
    [`${name}/environment.json`]: environment(baseUrl, extraEnv),
    [`${name}/step.cjs`]: STEP_SCRIPT,
    ...(postRun ? { [`${name}/post-run.json`]: postRun } : {}),
  });
  const exportToken = { exported: "environment.token" };

  const files: Record<string, unknown> = {
    ...folder("Plain", { export: exportToken, steps: steps("echo") }),
    ...folder("Shell Failure", { export: exportToken, steps: [{ name: "fail", command: "node", args: ["-e", "console.error('bad {{exported}}'); process.exit(3)", "{{exported}}"], shell: true }] }),
    ...folder("Bad Export", { export: { exported: "nonsense" }, steps: [] }),
    ...folder("Missing Export", { export: { exported: "environment.not_there" }, steps: [] }),
    ...folder("Python Missing", { export: exportToken, python: { requirements: "requirements.txt" }, steps: steps("never") }),
    "Python Missing/requirements.txt": REQUIREMENTS,
    ...folder("Python Stale", { export: exportToken, python: { requirements: "requirements.txt" }, steps: steps("never") }),
    "Python Stale/requirements.txt": REQUIREMENTS,
    ...folder("Python Ready", { export: exportToken, python: { requirements: "requirements.txt" }, steps: steps("ready") }),
    "Python Ready/requirements.txt": REQUIREMENTS,
    ...folder("Optional", { export: exportToken, steps: [
      { name: "off", command: "node", args: ["-e", "require('fs').writeFileSync('off-ran', '')"], shell: false, enabledBy: "QA_OPTIONAL_OFF" },
      { name: "on-fails", command: "node", args: ["-e", "process.exit(4)"], shell: false, enabledBy: "QA_OPTIONAL_ON" },
      ...steps("after-optional"),
    ] }),
    ...folder("Keep Going", { export: exportToken, steps: [
      { name: "first-fails", command: "node", args: ["-e", "process.exit(5)"], shell: false },
      ...steps("after-failure"),
      { name: "last-fails", command: "node", args: ["-e", "process.exit(6)"], shell: false },
    ] }),
    ...folder("Python Escape", { export: exportToken, python: { requirements: "../requirements.txt" }, steps: steps("never") }),
    // The request rotates the password the way the real Control Plane collection does.
    ...folder("Control Plane", undefined, [
      { key: "consumer_pass", value: "" }, { key: "new_password_value", value: "new-password" },
      { key: "kc_host", value: baseUrl }, { key: "realm", value: "test" }, { key: "consumer_user", value: "consumer@example.org" },
    ], [
      // The consumer password the server set must be in place before the collection starts.
      'pm.test("consumer_pass was reset", () => pm.expect(pm.environment.get("consumer_pass")).to.match(/^Dx@\\d+$/));',
      'pm.environment.set("consumer_pass", pm.environment.get("new_password_value"));',
    ]),
  };
  fixture = await collectionsDir(Object.fromEntries(Object.entries(files).map(([name, contents]) => [`collections/${name}`, contents])));
  dir = path.join(fixture.dir, "collections");

  // Prebuilt Python environments, as the Docker image provides them.
  const venvRoot = path.join(fixture.dir, "venvs");
  for (const id of ["python-stale", "python-ready"]) {
    await mkdir(path.dirname(venvPython(venvRoot, id)), { recursive: true });
    await writeFile(venvPython(venvRoot, id), "");
  }
  await writeFile(path.join(venvRoot, "python-ready", ".requirements.sha256"), `${createHash("sha256").update(REQUIREMENTS).digest("hex")}\n`);
  process.env.POST_RUN_VENV_ROOT = venvRoot;
  process.env.QA_OPTIONAL_ON = "true";
  process.env.KC_ADMIN_CLIENT_SECRET = "kc-admin-secret";

  catalog = await scanCatalog(dir);
  assert.deepEqual(catalog.skipped, []);
});

after(async () => {
  server.close();
  delete process.env.POST_RUN_VENV_ROOT;
  delete process.env.QA_OPTIONAL_ON;
  delete process.env.KC_ADMIN_CLIENT_SECRET;
  await fixture.cleanup();
});

const extra = (id: string, overrides: Partial<CollectionDescriptor>): CollectionDescriptor => ({ ...catalog.collections[0], id, ...overrides });

describe("RunManager.runAllAndWait", () => {
  const { store } = memoryStore();
  const logger = memoryLogger();
  const errors = () => Object.fromEntries(logger.entries.filter((e) => e.level === "error").map((e) => [e.metadata?.collectionId, String(e.metadata?.error)]));

  before(async () => {
    const manager = new RunManager(dir, async () => catalog, store, logger);
    const outcome = await manager.runAllAndWait();
    assert.equal(outcome.queued.length, catalog.collections.length);
  });

  it("stores each collection's Newman result", () => {
    for (const collection of catalog.collections) {
      const state = store.get(collection.id);
      assert.equal(state.status, "passed", collection.id);
      assert.equal(state.history?.length, 1);
      assert.equal(state.result?.executions[0].requestHeaders?.find((h) => h.key === "Authorization")?.value, "Bearer [REDACTED]");
    }
  });

  it("runs post-run steps with resolved values and redacts secrets from their output", async () => {
    const output = JSON.parse(await readFile(path.join(dir, "Plain", "step-output.json"), "utf8"));
    assert.equal(output.args[0], TOKEN);
    assert.match(output.args[1], /^http:\/\/127\.0\.0\.1:\d+$/);
    assert.equal(output.env, TOKEN);
    const plainOutput = logger.entries.filter((e) => e.metadata?.step === "echo" && e.metadata?.output).map((e) => e.metadata?.output);
    assert.deepEqual(plainOutput, ["stdout [REDACTED]", "stderr [REDACTED]"]);
    const resolved = logger.entries.find((e) => e.message === "Resolved post-run input" && e.metadata?.variable === "exported");
    assert.deepEqual(resolved?.metadata, { step: "echo", variable: "exported", source: "manifest export", present: true, length: TOKEN.length });
  });

  it("logs post-run failures without failing the collection", () => {
    assert.deepEqual(errors(), {
      "shell-failure": 'Post-run step "fail" exited with code 3. bad [REDACTED]',
      "bad-export": 'Invalid post-run export source "nonsense" for "exported".',
      "missing-export": 'Post-run export "exported" requires environment value "not_there".',
      "keep-going": 'Post-run step "first-fails" exited with code 5.\nPost-run step "last-fails" exited with code 6.',
      "python-missing": `Prebuilt Python environment is missing for collection "python-missing" at ${path.join(process.env.POST_RUN_VENV_ROOT!, "python-missing")}. Rebuild the deployment image.`,
      "python-stale": 'Python environment dependencies are out of date for collection "python-stale". Rebuild the deployment image.',
      "python-escape": "Python requirements file must stay inside the collection folder: ../requirements.txt",
    });
  });

  it("skips opt-in steps that are not enabled and keeps going past an enabled one that fails", async () => {
    await assert.rejects(readFile(path.join(dir, "Optional", "off-ran")));
    assert.ok(logger.entries.some((e) => e.message === "Optional post-run step failed" && e.metadata?.step === "on-fails"));
    const output = JSON.parse(await readFile(path.join(dir, "Optional", "step-output.json"), "utf8"));
    assert.equal(output.args[0], TOKEN);
  });

  it("keeps running post-run steps after a required one fails", async () => {
    const output = JSON.parse(await readFile(path.join(dir, "Keep Going", "step-output.json"), "utf8"));
    assert.equal(output.args[0], TOKEN);
  });

  it("uses a prebuilt Python environment whose requirements match", async () => {
    const output = JSON.parse(await readFile(path.join(dir, "Python Ready", "step-output.json"), "utf8"));
    assert.equal(output.args[0], TOKEN);
  });

  it("resets the Control Plane consumer password before the run and keeps no state", async () => {
    const controlPlane = catalog.collections.find((c) => c.folderName === "Control Plane")!;
    assert.equal(store.get(controlPlane.id).status, "passed");
    assert.ok(kcResets.length >= 1);
    assert.equal(kcResets[0].auth, "Bearer kc-admin-token");
    assert.match(kcResets[0].password, /^Dx@\d+$/);
    assert.ok(logger.entries.some((e) => e.message === "Reset the Control Plane consumer password for this run"));
    // The generated password never reaches the stored result.
    assert.ok(!JSON.stringify(store.get(controlPlane.id)).includes(kcResets[0].password));
    await assert.rejects(stat(path.join(fixture.dir, "data", "control-plane-password.json")), { code: "ENOENT" });
  });
});

describe("RunManager.startOne and friends", () => {

  it("starts one collection and reports unknown, invalid and busy ones", async () => {
    const { store } = memoryStore({ busy: { status: "running", lastRunAt: null, durationMs: null, stats: null, result: null } });
    await store.load();
    const invalid = extra("invalid", { collection: null });
    const busy = extra("busy", {});
    const manager = new RunManager(dir, async () => ({ collections: [catalog.collections[0], invalid, busy], skipped: [] }), store, memoryLogger());

    await assert.rejects(manager.startOne("ghost"), (error: RunError) => error.status === 404 && error.code === "COLLECTION_NOT_FOUND");
    await assert.rejects(manager.startOne("busy"), (error: RunError) => error.status === 409);
    await assert.rejects(manager.startOne("invalid"), (error: RunError) => error.status === 422);
    assert.equal(store.get("invalid").status, "error");

    const selected = await manager.startSelected(["ghost", catalog.collections[0].id]);
    assert.deepEqual(selected.skipped, [{ collectionId: "ghost", reason: "collection_not_found" }]);
    assert.match(selected.queued[0].runId, /^run-/);
    // A scheduled run waits for the manual run already in progress.
    const waited = await manager.runAllAndWait([catalog.collections[0].id]);
    assert.deepEqual(waited.waitedFor, [catalog.collections[0].id]);
    assert.equal(store.get(catalog.collections[0].id).status, "passed");

    await assert.rejects(manager.runAllAndWait(["ghost"]), /Scheduled collections not found: ghost/);
    const all = await manager.startAll();
    assert.deepEqual(all.skipped, ["invalid", "busy"]);
    await manager.runAllAndWait([catalog.collections[0].id]);
  });

  it("stops Control Plane with a clear error when KC_ADMIN_CLIENT_SECRET is missing", async () => {
    const controlPlane = catalog.collections.filter((c) => c.folderName === "Control Plane");
    const { store } = memoryStore();
    const logger = memoryLogger();
    const saved = process.env.KC_ADMIN_CLIENT_SECRET;
    delete process.env.KC_ADMIN_CLIENT_SECRET;
    try {
      await new RunManager(dir, async () => ({ collections: controlPlane, skipped: [] }), store, logger).runAllAndWait();
    } finally {
      process.env.KC_ADMIN_CLIENT_SECRET = saved;
    }
    assert.equal(store.get(controlPlane[0].id).status, "error");
    assert.match(String(logger.entries.find((e) => e.message === "Collection execution failed")?.metadata?.error), /KC_ADMIN_CLIENT_SECRET is not set/);
  });

  it("marks a collection as error when it cannot be executed", async () => {
    const { store } = memoryStore();
    const logger = memoryLogger();
    const missingEnv = extra("missing-env", { environmentFile: "nope.json" });
    const manager = new RunManager(dir, async () => ({ collections: [missingEnv], skipped: [] }), store, logger);
    await manager.runAllAndWait();
    assert.equal(store.get("missing-env").status, "error");
    assert.ok(logger.entries.some((e) => e.message === "Collection execution failed"));
  });

  it("releases reservations when the store cannot mark a run as started", async () => {
    const { store } = memoryStore();
    let failNext = true;
    const flaky = Object.assign(Object.create(store), {
      markRunning: async (id: string) => {
        if (failNext) {
          failNext = false;
          throw new Error("database down");
        }
        return store.markRunning(id);
      },
    });
    const manager = new RunManager(dir, async () => catalog, flaky, memoryLogger());
    const id = catalog.collections[0].id;
    await assert.rejects(manager.startOne(id), /database down/);
    // Nothing stays reserved: the same collection can start right away.
    assert.match(await manager.startOne(id), /^run-/);
    await manager.runAllAndWait([id]);
  });
});
