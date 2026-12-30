// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

// #285 生产构建的分册对照。只监听回环，静态文件来自本地构建，所有 API 都是合成数据。
"use strict";

const assert = require("node:assert/strict");
const { readFileSync, readdirSync } = require("node:fs");
const { createServer } = require("node:http");
const { join } = require("node:path");
const { promisify } = require("node:util");
const { execFile } = require("node:child_process");
const { chromium } = require("playwright-core");

const root = process.argv[2] || "frontend/dist";
const observe = process.argv.includes("--observe");
const task = {
  task_id: "bench", status: "completed", mode: "doc", enable_refine: false,
  image_dir: "books", output_dir: "out", created_at: "2026-01-01T00:00:00Z", result_count: 2,
};

function book(doc_dir, count) {
  const names = Array.from({ length: count }, (_, i) => `frame-${i + 1}.jpg`);
  const markdown = names.map((name, i) => [
    `<!-- page: ${name} -->`, `## ${doc_dir} / ${i + 1}`,
    `读数 ${i + 1} mL，**保留单位**，表中对应序号 ${i + 1}。`,
    `![图 ${i + 1}](images/item-${i + 1}.png)`,
  ].join("\n\n")).join("\n\n");
  return { task_id: task.task_id, doc_dir, page_names: names, markdown, output_path: "document.md" };
}

function fixture(folder) {
  const files = new Map([["/", "index.html"]]);
  for (const file of ["logo_light.png", "logo_dark.png", "favicon.svg", "icons.svg"]) {
    files.set("/" + file, file);
  }
  for (const entry of readdirSync(join(folder, "assets"), { withFileTypes: true })) {
    if (entry.isFile()) files.set("/assets/" + entry.name, "assets/" + entry.name);
  }
  const requests = [];
  const results = [book("alpha", 14), book("beta", 22)];
  const state = { requests, results, cached: false, original: false, delay: 5, saves: 0 };
  const app = createServer((req, res) => {
    const { pathname, searchParams } = new URL(req.url, "http://localhost");
    if (pathname === "/snapshot" && state.snapshot) {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Content-Security-Policy":
        "default-src 'self' data: blob:; script-src 'none'; style-src 'self' 'unsafe-inline'" });
      return res.end(state.snapshot);
    }
    const key = pathname.replace(/^\/api\/v1\/tasks\/bench\/?/u, "");
    const found = results.find((r) => r.doc_dir === searchParams.get("doc_dir"));
    function send(data, status = 200) {
      res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
      res.end(JSON.stringify(data));
    }
    if (files.has(pathname)) {
      const file = files.get(pathname);
      const type = {
        js: "text/javascript", css: "text/css", html: "text/html", woff2: "font/woff2",
        png: "image/png", svg: "image/svg+xml",
      };
      res.writeHead(200, {
        "Content-Type": type[file.split(".").at(-1)] ?? "application/octet-stream",
        "Content-Security-Policy": "default-src 'self' data: blob:; style-src 'self' 'unsafe-inline'",
      });
      return res.end(readFileSync(join(folder, file)));
    }
    if (pathname === "/api/v1/auth/info") return send({ auth_required: false, token_source: "insecure" });
    if (pathname === "/api/v1/tasks") return send({ tasks: [task], total: 1, page: 1, page_size: 10 });
    if (key === "") return send(task);
    if (key === "results") return send({ task_id: task.task_id, results });
    if (key === "files-index") return send([]);
    if (key === "source-images") return send({
      task_id: task.task_id,
      images: results.flatMap((r) => r.page_names.map((name) => r.doc_dir + "/" + name)),
    });
    if (key === "layout" && found) {
      const pages = found.page_names.map((filename) => ({ filename, image_size: [800, 600], blocks: [] }));
      if (state.hold === found.doc_dir) {
        res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
        res.write('{"processed":false,"pages":');
        state.release = () => res.end(JSON.stringify(pages) + "}");
        return;
      }
      return setTimeout(() => send({ pages, processed: !state.original }), state.delay);
    }
    if (key.startsWith("assets/") || key.startsWith("source-images/") || key === "processed-image") {
      const id = key === "processed-image" ? found?.doc_dir : decodeURIComponent(key).split("/")[1];
      const index = Number((searchParams.get("name") ?? key).match(/-(\d+)\./u)?.[1]);
      if (!results.some((r) => r.doc_dir === id && index > 0 && index <= r.page_names.length)) {
        return send({}, 404);
      }
      const inline = key.startsWith("assets/");
      requests.push({ id, index, type: inline ? "asset" : key === "processed-image" ? "processed" : "original" });
      const [width, height] = inline ? [100, 32] : [800, 600];
      const color = id === "alpha" ? "#e5f1f8" : "#e9f7e6";
      res.writeHead(200, {
        "Content-Type": "image/svg+xml", "Cache-Control": state.cached ? "private, max-age=3600" : "no-store",
      });
      return res.end(`<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}">`
        + `<rect width="100%" height="100%" fill="${color}"/><text x="10" y="25">${id} / ${index}</text></svg>`);
    }
    if (req.method === "PUT" && key === "results/1") {
      let body = "";
      req.setEncoding("utf-8");
      req.on("data", (part) => { body += part; });
      return req.on("end", () => {
        try {
          const { markdown } = JSON.parse(body);
          if (typeof markdown !== "string") return send({}, 400);
          results[1].markdown = markdown;
          state.saves++;
          return send(results[1]);
        } catch { return send({}, 400); }
      });
    }
    return send({}, 404);
  });
  return { state, app };
}

async function select(page, index, state, cold = false) {
  const { doc_dir: id, page_names: names } = state.results[index];
  const offset = state.requests.length;
  const start = await page.evaluate(({ cold, index }) => {
    const button = cold ? document.querySelector(".stl-item") : document.querySelectorAll(".doc-tab")[index];
    const time = performance.now();
    button.click();
    return time;
  }, { cold, index });
  await page.waitForFunction(({ id, count, original }) => {
    const first = document.querySelector(".source-images-list img");
    const url = decodeURIComponent(first?.currentSrc ?? "");
    return document.querySelector(".markdown-preview h2")?.textContent === id + " / 1"
      && document.querySelectorAll(".source-images-list [data-page]").length === count
      && (original ? url.includes("/source-images/" + id + "/") : url.includes("doc_dir=" + id))
      && first.complete && first.naturalWidth === 800;
  }, { id, count: names.length, original: state.original });
  const ms = await page.evaluate(async (start) => {
    await document.querySelector(".source-images-list img").decode();
    return performance.now() - start;
  }, start);
  if (!observe) {
    await page.locator(".markdown-preview img").evaluateAll((images) =>
      Promise.all(images.map((image) => image.decode())));
  }
  // 再收两帧，让浏览器已调度的懒加载和长任务回调有机会抵达。
  await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  const requests = state.requests.slice(offset);
  const records = requests.filter((r) => r.type !== "asset");
  const assets = requests.filter((r) => r.type === "asset");
  const original = records.filter((r) => r.type === "original").length;
  const long = await page.evaluate((t) => globalThis.slow.filter((r) => r.start >= t), start);
  console.log(JSON.stringify({
    id, cached: state.cached, fallback: state.original, cold,
    ms, original, processed: records.length - original, assets: assets.length, long,
  }));
  const shown = await page.locator(".markdown-preview .page-anchor").evaluateAll(
    (elements) => elements.map((e) => e.dataset.page),
  );
  assert.deepEqual(shown, names);
  if (!observe) {
    assert.ok(records.length <= 6);
    assert.ok(records.every((r) => r.id === id && (r.type === "original") === state.original));
    assert.ok(assets.every((r) => r.id === id));
    assert.equal(await page.locator(`.markdown-preview img[src*="/assets/${id}/"]`).count(), names.length);
  }
}

async function scenario(browser, url, state, mode) {
  state.cached = mode === "cached";
  state.original = mode === "original";
  const page = await browser.newPage({ viewport: { width: 1360, height: 840 }, locale: "zh-CN" });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.name));
  page.setDefaultTimeout(10000);
  try {
    await page.addInitScript(() => {
      globalThis.slow = [];
      new PerformanceObserver((list) => {
        for (const e of list.getEntries()) globalThis.slow.push({ start: e.startTime, ms: e.duration });
      }).observe({ type: "longtask", buffered: true });
    });
    await page.goto(url);
    await page.locator(".stl-item").waitFor();
    await select(page, 0, state, true);
    await select(page, 1, state);
    await select(page, 0, state);
    await select(page, 1, state);
    if (process.env.BENCH_SCREENSHOT && mode === "cold") {
      await page.screenshot({ path: process.env.BENCH_SCREENSHOT });
    }
    if (process.env.BENCH_SHELL_SCREENSHOT && mode === "cold") {
      // 保持首屏内容。独立截图进程无需重放交互、轮询或计入测量请求。
      state.snapshot = await page.evaluate(() => {
        const copy = document.documentElement.cloneNode(true);
        copy.querySelectorAll('script, link[rel="modulepreload"]').forEach((e) => e.remove());
        return "<!doctype html>" + copy.outerHTML;
      });
    }
    const last = page.locator(".source-images-list img").last();
    await last.scrollIntoViewIfNeeded();
    await last.evaluate(async (image) => { await image.decode(); });
    const tail = state.results[1];
    assert.equal(await last.getAttribute("alt"), tail.doc_dir + "/" + tail.page_names.at(-1));
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
}

/** 单独验证交错和编辑回执，避免修改计时样本或把编辑时延算进切册。 */
async function interactions(browser, url, state) {
  const page = await browser.newPage({ viewport: { width: 1360, height: 840 }, locale: "zh-CN" });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.name));
  state.original = false;
  state.cached = false;
  try {
    await page.goto(url);
    await page.locator(".stl-item").click();
    const tabs = page.locator(".doc-tab");
    const preview = page.locator(".markdown-preview");
    const image = page.locator(".source-images-list img").first();
    await image.waitFor();
    state.hold = "beta";
    // 确认服务已开始回传本册版面，在正文仍不完整时切走。
    const forBeta = (event) => event.url().includes("/layout?doc_dir=beta");
    const receiving = page.waitForResponse(forBeta);
    const cancelled = page.waitForEvent("requestfailed", forBeta);
    await tabs.nth(1).click();
    await receiving;
    await page.waitForFunction(() => document.querySelector(".markdown-preview h2")?.textContent === "beta / 1");
    assert.equal(await page.locator(".source-images-list img").count(), 0);
    await tabs.first().click();
    await cancelled;
    state.hold = undefined;
    state.release();
    await image.waitFor();
    assert.match(await image.getAttribute("src"), /doc_dir=alpha/u);
    await tabs.nth(1).click();
    await image.waitFor();
    assert.match(await image.getAttribute("src"), /doc_dir=beta/u);
    const toggle = page.locator(".edit-preview-toggle button");
    await toggle.last().click();
    const editor = page.locator(".wysiwyg-editor-content [contenteditable=true]").first();
    await editor.click();
    await page.keyboard.press("Control+End");
    await page.keyboard.press("Enter");
    const marker = "核对保存 37 mL";
    await page.keyboard.insertText(marker);
    await toggle.first().click();
    await preview.getByText(marker).waitFor();
    await tabs.first().click();
    assert.equal(await preview.getByText(marker).count(), 0);
    assert.equal(await preview.locator("img[src*='/assets/beta/']").count(), 0);
    await tabs.nth(1).click();
    await editor.getByText(marker).waitFor();
    await page.locator(".save-btn").click();
    await preview.getByText(marker).waitFor();
    assert.equal(state.saves, 1);
    const { markdown, page_names: names } = state.results[1];
    assert.ok(markdown.includes(marker) && !markdown.includes("/api/"));
    assert.deepEqual([...markdown.matchAll(/<!-- page: (.+?) -->/gu)].map((m) => m[1]), names);
    const placed = await preview.locator("img").evaluateAll((images) =>
      images.map((item) => new URL(item.src).pathname.split("/assets/")[1]));
    assert.deepEqual(placed, names.map((_, i) => "beta/images/item-" + (i + 1) + ".png"));
    assert.equal(await preview.locator(".page-anchor").count(), names.length);
    await tabs.first().click();
    await tabs.nth(1).click();
    await preview.getByText(marker).waitFor();
    await preview.locator("img").last().evaluate(async (img) => {
      img.scrollIntoView();
      await img.decode();
    });
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({ cancelled: 1, late: 1, saves: state.saves, editedPages: placed.length }));
  } finally {
    await page.close();
  }
}

async function visibility(browser, url, state) {
  const context = await browser.newContext();
  const page = await context.newPage();
  const settings = await context.newPage();
  page.setDefaultTimeout(10000);
  const requests = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/v1/tasks/bench/assets/")) requests.push(path);
  });
  state.results[0].markdown = [
    "<!-- page: frame-1.jpg -->",
    '<span hidden>隐藏<img src="images/hidden.png"></span>可见',
    '<ul><li style="display:/**/none">隐藏<img src="images/hidden.png"><li>后项</ul>',
    '前<a hidden>隐藏 /a+b@example.org 后缀![图<!--隐藏-->注](images/item-1.png)</a>尾',
    '前<span aria-hidden="true">隐藏 ![另一处](images/item-1.png)</span>丁',
    '<!-- 隐藏 <img src="images/hidden.png"> -->',
  ].join("\n\n");
  try {
    await page.goto(url);
    await page.locator(".stl-item").click();
    const preview = page.locator(".markdown-preview");
    await preview.waitFor();
    const text = await preview.textContent();
    for (const literal of ["可见", "后项", "后缀", "尾", "丁"]) assert.ok(text.includes(literal));
    assert.ok(!text.includes("隐藏"));
    assert.equal(await preview.locator("img").count(), 1);
    assert.equal(await preview.locator("img").getAttribute("alt"), "图注");
    await preview.locator("img").evaluate(async (img) => { await img.decode(); });
    assert.deepEqual(requests, ["/api/v1/tasks/bench/assets/alpha/images/item-1.png"]);
    console.log(JSON.stringify({ visibleAssets: requests.length, hiddenAssets: 0 }));
    await page.locator(".source-images-list img").first().waitFor();
    await settings.goto(url + "/api/v1/auth/info");
    for (const enabled of [true, false]) {
      await settings.evaluate((on) => {
        if (on) localStorage.setItem("docrestore_api_token", "synthetic");
        else localStorage.clear();
      }, enabled);
      await page.waitForFunction((on) => {
        const images = [...document.querySelectorAll(".preview-split img")];
        return images.length === 2 && images.every((img) => img.complete && img.naturalWidth > 0
          && new URL(img.currentSrc).searchParams.get("token") === (on ? "synthetic" : null));
      }, enabled);
    }
    assert.equal(requests.length, 3);
    assert.ok(requests.every((path) => path.endsWith("/alpha/images/item-1.png")));
    console.log(JSON.stringify({ changes: 2, visibleAssetRequests: requests.length, hiddenAssets: 0 }));
  } finally {
    await context.close();
  }
}

async function run() {
  const { state, app } = fixture(root);
  await new Promise((resolve) => app.listen(0, "127.0.0.1", resolve));
  const url = "http://127.0.0.1:" + app.address().port;
  try {
    const browser = await chromium.launch({ channel: "chrome", args: ["--disable-gpu"] });
    try {
      console.log(JSON.stringify({ chrome: browser.version() }));
      const repeat = Number(process.env.BENCH_REPEAT ?? 1);
      assert.ok(Number.isSafeInteger(repeat) && repeat >= 1 && repeat <= 10);
      for (let i = 0; i < repeat; i++) {
        for (const mode of ["cold", "cached", "original"]) await scenario(browser, url, state, mode);
      }
      if (!observe) {
        await interactions(browser, url, state);
        await visibility(browser, url, state);
      }
    } finally {
      await browser.close();
    }
    if (process.env.BENCH_SHELL_SCREENSHOT) {
      await promisify(execFile)("node", [
        "scripts/screenshot.js", url + "/snapshot", process.env.BENCH_SHELL_SCREENSHOT,
      ]);
    }
  } finally {
    app.closeAllConnections();
    app.close();
  }
}

run().catch((error) => { console.error(error); process.exitCode = 1; });
