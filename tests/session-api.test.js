const test = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { runInNewContext } = require("node:vm");

const source = readFileSync(require.resolve("../static/js/api.js"), "utf8");

function client(fetch) {
  return runInNewContext(source + "\nJQApi", { fetch, Headers, URLSearchParams, AbortController, AbortSignal });
}

test("session discovery precedes scoped browser reads, writes and logout", async () => {
  const requests = [];
  const api = client(async (url, options) => {
    requests.push({ url, ...options });
    return Response.json({ user: { user_id: 7 }, session_context: "browser-session" });
  });
  const me = await api.me();
  api.setSessionContext(me.session_context);
  await api.me({ activity: true });
  await api.getJobs({ summary: 1 });
  await api.revealToken("placeholder");
  await api.rotateToken("placeholder");
  await api.logout();

  const [discovery, identity, jobs, reveal, rotate, logout] = requests;
  assert.equal(discovery.headers.has("X-JQ-Session-Context"), false);
  for (const request of requests.slice(1)) {
    assert.equal(request.headers.get("X-JQ-Session-Context"), "browser-session");
    assert.equal(request.credentials, "same-origin");
    assert.equal(request.redirect, "error");
    assert.equal(request.cache, "no-store");
  }
  assert.equal(identity.headers.get("X-JQ-Session-Activity"), "1");
  assert.equal(jobs.headers.has("X-JQ-Session-Activity"), false);
  assert.equal(jobs.url, "/api/jobs?summary=1");
  assert.deepEqual(JSON.parse(reveal.body), { password: "placeholder" });
  assert.deepEqual(JSON.parse(rotate.body), { password: "placeholder" });
  assert.equal(logout.method, "POST");
  const result = new URL(api.resultUrl(123), "https://example.test");
  assert.equal(result.pathname, "/api/jobs/123/result.zip");
  assert.equal(result.searchParams.get("session_context"), "browser-session");
});

test("selected Master storage is encoded before multipart upload", async () => {
  const api = client(async (url, options) => {
    assert.equal(url, "/api/jobs/submit_upload?master_root=F%3A%5Cjob%20%26%20data");
    assert.equal(options.method, "POST");
    assert.equal(options.headers.get("X-JQ-Session-Context"), "alice");
    return Response.json({});
  });
  api.setSessionContext("alice");
  await api.submitUpload(new FormData(), "F:\\job & data");
});

test("responses from a replaced session cannot return data or invalidate the new session", async () => {
  for (const response of [Response.json({ jobs: [{ job_id: 42 }] }), Response.json({}, { status: 401 })]) {
    let finish, signal;
    const api = client((url, options) => {
      signal = options.signal;
      return new Promise((resolve) => { finish = resolve; });
    });
    let lost = 0;
    api.setSessionLostHandler(() => { lost += 1; });
    api.setSessionContext("old-session");
    const oldRequest = api.getJobs();
    api.setSessionContext("new-session");
    assert.equal(signal.aborted, true);
    finish(response);
    await assert.rejects(oldRequest, { code: "SESSION_CHANGED" });
    assert.equal(lost, 0);
  }
});

test("only a lost current session triggers the browser lock handler", async () => {
  let reply;
  const api = client(async () => reply);
  api.setSessionContext("expected");
  const losses = [];
  api.setSessionLostHandler((error) => losses.push(error.status));

  reply = Response.json({ detail: "用户名或密码错误" }, { status: 401 });
  await assert.rejects(api.login("demo-user", "placeholder"), { status: 401 });
  reply = Response.json({ detail: "当前密码不正确" }, { status: 400 });
  await assert.rejects(api.revealToken("placeholder"), { status: 400 });
  reply = Response.json({ detail: "There is a conflicting update" }, { status: 409 });
  await assert.rejects(api.getJobs(), { status: 409 });
  assert.deepEqual(losses, []);

  reply = Response.json({ detail: "SESSION_CHANGED" }, { status: 409 });
  await assert.rejects(api.getJobs(), { code: "SESSION_CHANGED" });
  reply = Response.json({ user: { user_id: 7 }, session_context: "different" });
  await assert.rejects(api.me(), { code: "SESSION_CHANGED" });
  reply = Response.json({}, { status: 401 });
  await assert.rejects(api.getJobs(), { status: 401 });
  assert.deepEqual(losses, [409, 409, 401]);
});
