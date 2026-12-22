import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { readFile, rm, stat, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";

const base = process.env.DEEPFIELD_BROWSER_APP_URL;
const api = process.env.DEEPFIELD_BROWSER_API_URL;
const control = process.env.DEEPFIELD_BROWSER_CONTROLS;
assert(base && api && control, "Set the browser fixture URLs and controls directory");

const touch = (name) => writeFile(join(control, name), "");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function waitFor(check, description, timeout = 25000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await check()) return;
    await sleep(100);
  }
  throw new Error(`Timed out waiting for ${description}`);
}
const marker = (name) => waitFor(
  () => stat(join(control, name)).then(() => true, () => false), name
);

async function snapshot() {
  const filename = join(control, "snapshot.json");
  await rm(filename, { force: true });
  await touch("snapshot");
  await marker("snapshot.json");
  return JSON.parse(await readFile(filename, "utf8"));
}

async function signUp(page) {
  await page.getByPlaceholder("you@lab.org").fill(`phase-e-${randomBytes(6).toString("hex")}@example.com`);
  await page.getByPlaceholder("至少 8 个字符").fill("private-test-password");
  await page.getByRole("button", { name: "注册" }).click();
  await page.getByRole("textbox").last().waitFor({ state: "visible" });
  await page.waitForFunction(() => !!localStorage.getItem("deepfield_token"));
  return page.evaluate(() => localStorage.getItem("deepfield_token"));
}

async function submit(page, question) {
  const button = page.getByRole("button", { name: "开始研究" });
  await page.locator("form").filter({ has: button }).locator('input[type="text"]').first().fill(question);
  const [created] = await Promise.all([
    page.waitForResponse((res) => res.request().method() === "POST" && res.url() === `${api}/reports`),
    button.click(),
  ]);
  assert.equal(created.status(), 201);
  return created.json();
}

async function receiveSocket(page, id, token) {
  return page.evaluate(({ url, token }) => new Promise((resolve) => {
    const socket = new WebSocket(url, ["deepfield", token]);
    const timer = setTimeout(() => {
      socket.close();
      resolve({ opened: false, complete: false });
    }, 4000);
    let opened = false;
    let hasLog = false;
    const finish = (complete) => {
      clearTimeout(timer);
      socket.close();
      resolve({ opened, complete, hasLog });
    };
    socket.onopen = () => { opened = true; };
    socket.onerror = () => finish(false);
    socket.onclose = () => finish(false);
    socket.onmessage = (event) => {
      const frame = JSON.parse(event.data);
      if (frame.type === "log") hasLog = true;
      if (frame.type === "complete") finish(true);
    };
  }), { url: `${api.replace(/^http/, "ws")}/ws/reports/${id}`, token });
}

const browser = await chromium.launch({
  headless: true,
  executablePath: process.env.DEEPFIELD_BROWSER_EXECUTABLE || undefined,
});
try {
  const context = await browser.newContext();
  await context.routeWebSocket("**/ws/reports/**", (socket) => socket.close());
  const page = await context.newPage();
  page.setDefaultTimeout(25000);
  await page.goto(base);
  const token = await signUp(page);
  const pollCount = new Map();
  page.on("request", (request) => {
    const match = new URL(request.url()).pathname.match(/^\/reports\/(\d+)\/progress$/);
    if (match) pollCount.set(Number(match[1]), (pollCount.get(Number(match[1])) ?? 0) + 1);
  });

  const created = await submit(page, "Browser restart acceptance");
  assert.equal(created.status, "pending");
  await page.getByRole("status").filter({ hasText: /^排队中$/ }).waitFor();
  assert.equal(new URL(page.url()).hash, `#/report/${created.id}`);
  const pending = await snapshot();
  const taskId = pending.rows.find(([id]) => id === created.id)[2];
  assert.ok(taskId);
  assert.deepEqual(pending.rows[0], [created.id, "pending", taskId, "pending"]);

  await touch("start-worker");
  await marker("worker-paused");
  await page.getByRole("status").filter({ hasText: /^执行中$/ }).waitFor();
  const progressLog = "Worker is waiting at the restart checkpoint.";
  await page.getByText(progressLog, { exact: true }).first().waitFor();
  const active = await snapshot();
  assert.ok(active.worker && active.worker !== active.api);
  assert.deepEqual(active.rows[0], [created.id, "running", taskId, "running"]);
  await touch("restart-api");
  await marker("api-stopped");
  await page.getByText("暂时无法读取进度，正在重试…", { exact: true }).waitFor();
  await touch("start-api");
  await marker("api-restarted");
  await page.waitForResponse((res) => res.url().includes(`/reports/${created.id}/progress`) && res.ok());
  const restarted = await snapshot();
  assert.notEqual(restarted.api, active.api);
  assert.equal(restarted.worker, active.worker);
  assert.deepEqual(restarted.rows[0], [created.id, "running", taskId, "running"]);

  await page.reload();
  await page.getByRole("status").filter({ hasText: /^执行中$/ }).waitFor();
  await page.getByText(progressLog, { exact: true }).first().waitFor();
  assert.equal(new URL(page.url()).hash, `#/report/${created.id}`);
  await touch("release-worker");
  await page.getByRole("status").filter({ hasText: /^已完成$/ }).waitFor();
  await page.getByText("Offline synthesis.", { exact: true }).first().waitFor();
  const completed = await snapshot();
  assert.deepEqual(completed.rows[0], [created.id, "completed", taskId, "completed"]);
  await page.getByText("执行记录", { exact: true }).click();
  await page.getByText(progressLog, { exact: true }).waitFor();
  const pollsAfterCompletion = pollCount.get(created.id);
  await sleep(2700);
  assert.equal(pollCount.get(created.id), pollsAfterCompletion);
  console.log(`Browser success: report=${created.id}, task=${taskId}, API ${active.api}->${restarted.api}, Worker ${active.worker}; all states, refresh, logs, sections and poll stop verified`);

  await page.goto(base);
  const failing = await submit(page, "Browser simulated failure");
  await page.getByRole("status").filter({ hasText: /^失败$/ }).waitFor();
  await page.getByText("本次研究未完成", { exact: true }).waitFor();
  const failed = await snapshot();
  const failedRow = failed.rows.find(([id]) => id === failing.id);
  assert.ok(failedRow[2] && failedRow[1] === "failed" && failedRow[3] === "failed");
  console.log(`Browser failure: report=${failing.id}, task=${failedRow[2]}, both failed`);

  const otherContext = await browser.newContext();
  const other = await otherContext.newPage();
  await other.goto(base);
  const otherToken = await signUp(other);
  for (const path of [`/reports/${created.id}`, `/reports/${created.id}/progress`]) {
    assert.equal((await other.request.get(`${api}${path}`, {
      headers: { Authorization: `Bearer ${otherToken}` },
    })).status(), 404);
    assert.equal((await other.request.get(`${api}${path}`)).status(), 401);
  }
  await other.goto(`${base}/#/report/${created.id}`);
  await other.getByText("报告不可用。", { exact: true }).waitFor();
  assert.equal((await receiveSocket(other, created.id, otherToken)).opened, false);
  console.log("Browser permissions: other account denied report, logs and WebSocket; anonymous HTTP rejected");

  // Compatibility requests run the original modes in the API process.
  for (const mode of ["basic", "deep", "chat"]) {
    const auth = { Authorization: `Bearer ${token}` };
    const headers = mode === "deep"
      ? { ...auth, "X-Anthropic-Key": "stub", "X-Tavily-Key": "stub" } : auth;
    const reply = await other.request.post(`${api}/reports`, {
      headers, data: { query: `Legacy ${mode}`, mode },
    });
    assert.equal(reply.status(), 201);
    const report = await reply.json();
    await waitFor(async () => {
      const status = await other.request.get(`${api}/reports/${report.id}/progress`, { headers: auth });
      const body = await status.json();
      return status.ok() && body.status === "completed" && body.queued === false && body.logs.length > 0;
    }, `legacy ${mode} completion`);
    const ws = await receiveSocket(other, report.id, token);
    assert.deepEqual(ws, { opened: true, complete: true, hasLog: true });
    await page.goto(`${base}/#/report/${report.id}`);
    await page.getByText(`Legacy ${mode}`, { exact: true }).waitFor();
    await page.getByRole("status").filter({ hasText: /^已完成$/ }).waitFor();
    const final = await other.request.get(`${api}/reports/${report.id}`, { headers: auth });
    assert.ok((await final.json()).sections.length);
  }
  console.log("Compatibility: basic, BYOK deep, chat completed, rendered and replayed authorized WebSocket logs");
} finally {
  await browser.close();
}
