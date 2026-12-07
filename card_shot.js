// 把个股盯盘里指定 key 的卡片精确截图（CDP，无第三方依赖）
// 用法: node card_shot.js <key> <output.png> [port]
const { spawn } = require("child_process");
const os = require("os");
const fs = require("fs");

const key = process.argv[2];
const out = process.argv[3];
const pagePort = process.argv[4] || "8899";
const cdpPort = 9340 + Math.floor(Math.random() * 100);
const BIN = process.env.CHROME_BIN ||
  os.homedir() + "/Library/Caches/ms-playwright/chromium_headless_shell-1217/chrome-headless-shell-mac-arm64/chrome-headless-shell";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  if (!key || !out) throw new Error("usage: node card_shot.js <key> <output.png>");
  const proc = spawn(BIN, ["--headless", `--remote-debugging-port=${cdpPort}`, "--disable-gpu",
    "--no-sandbox", "--hide-scrollbars", "--window-size=1400,1200", "about:blank"], { stdio: "ignore" });
  let target = null;
  for (let i = 0; i < 50 && !target; i++) {
    await sleep(200);
    try { target = await (await fetch(`http://127.0.0.1:${cdpPort}/json/new?about:blank`, { method: "PUT" })).json(); } catch (e) {}
  }
  if (!target) throw new Error("无法启动无头浏览器");
  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  let id = 0; const pending = new Map();
  ws.onmessage = (e) => { const m = JSON.parse(e.data);
    if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); } };
  const send = (method, params = {}) => new Promise((r) => { const i = ++id; pending.set(i, r); ws.send(JSON.stringify({ id: i, method, params })); });
  const ev = async (x) => (await send("Runtime.evaluate", { expression: x, returnByValue: true, awaitPromise: true })).result?.result?.value;

  await send("Page.enable"); await send("Runtime.enable");
  await send("Emulation.setDeviceMetricsOverride", { width: 1400, height: 1200, deviceScaleFactor: 2, mobile: false });
  await send("Page.navigate", { url: `http://127.0.0.1:${pagePort}/#stock` });
  let found = false;
  for (let i = 0; i < 60; i++) {
    await sleep(500);
    found = await ev(`!!document.querySelector('.ta-card[data-key="${key.replace(/"/g, '\\"')}"]')`);
    if (found) break;
  }
  if (!found) throw new Error(`页面上找不到卡片: ${key}`);
  await sleep(600);

  const clip = await ev(`(()=>{
    const el=document.querySelector('.ta-card[data-key="${key.replace(/"/g, '\\"')}"]');
    const r=el.getBoundingClientRect();
    return JSON.stringify({x:r.left+window.scrollX,y:r.top+window.scrollY,width:r.width,height:r.height});
  })()`);
  const box = JSON.parse(clip);
  if (!box.width || !box.height) throw new Error("卡片尺寸为 0");
  const shot = await send("Page.captureScreenshot", { format: "png",
    captureBeyondViewport: true, clip: { ...box, scale: 2 } });
  if (!shot.result?.data) throw new Error("截图失败");
  fs.writeFileSync(out, Buffer.from(shot.result.data, "base64"));
  ws.close(); proc.kill();
  console.log(JSON.stringify({ ok: true, key, width: box.width, height: box.height, bytes: fs.statSync(out).size }));
  process.exit(0);
})().catch((e) => { console.log(JSON.stringify({ ok: false, error: e.message })); process.exit(1); });
