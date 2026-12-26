"use strict";

const form = document.getElementById("config");
const portInput = document.getElementById("port");
const tokenInput = document.getElementById("token");
const settings = document.getElementById("settings");
const state = document.getElementById("state");
const help = document.getElementById("help");
const frame = document.getElementById("desk");
const tokenPattern = /^[A-Za-z0-9_-]{32,128}$/;
let connection = null;
let revision = 0;
let timer;
let inflight = null;
let framed = false;
let wasConnected = false;
let failStreak = 0;

function saveSettings(open) {
  form.hidden = !open;
  settings.textContent = open ? "收起" : "设置";
  settings.setAttribute("aria-expanded", String(open));
}
function status(message, online=false) {
  state.textContent = message;
  state.classList.toggle("on", online);
}
function checked(port, token) {
  port = Number(port);
  return Number.isInteger(port) && port >= 1 && port <= 65535 && tokenPattern.test(String(token || "")) ? {port, token} : null;
}
function fromForm() {
  const entered = tokenInput.value.trim();
  if (entered.startsWith("{")) {
    try {
      const config = JSON.parse(entered);
      return checked(config.port, config.token);
    } catch (error) { return null; }
  }
  return checked(portInput.value, entered);
}
async function connect() {
  if (!connection || inflight) return;
  const attempt = revision;
  const current = connection;
  const base = new URL("http://127.0.0.1:" + current.port);
  const request = new AbortController();
  inflight = request;
  const watchdog = setTimeout(() => request.abort(), 1600);
  try {
    const response = await fetch(new URL("/api/health", base), {
      cache:"no-store", credentials:"omit", signal:request.signal,
    });
    const data = response.ok ? await response.json() : null;
    if (attempt !== revision) return;
    if (!data?.ok || data.app !== "ext_collab_desk") throw new Error("服务未就绪");
    const sessionResp = await fetch(new URL("/api/session", base), {
      cache:"no-store", credentials:"omit", signal:request.signal,
      headers: {"X-Desk-Token": current.token},
    });
    if (attempt !== revision) return;
    if (sessionResp.status === 401 || sessionResp.status === 403) {
      failStreak = 0;
      status("Token 无效 · " + current.port, false);
      frame.hidden = true;
      help.hidden = false;
      help.textContent = "本机交付台已在线，但 Token 不匹配。请在交付台点击「复制侧栏配置」后重新粘贴保存。";
      if (framed) frame.removeAttribute("src");
      framed = false;
      wasConnected = false;
      saveSettings(true);
      return;
    }
    if (!sessionResp.ok) throw new Error("鉴权校验失败");
    failStreak = 0;
    status("已连接 · " + current.port, true);
    help.hidden = true;
    frame.hidden = false;
    if (!wasConnected) saveSettings(false);
    wasConnected = true;
    if (!framed) {
      base.searchParams.set("token", current.token);
      base.searchParams.set("embed", "sidepanel");
      frame.src = base.href;
      framed = true;
    }
  } catch (error) {
    if (attempt !== revision) return;
    failStreak++;
    if (framed && failStreak < 3) {
      status("重连中… · " + current.port, false);
    } else {
      status("等待本机服务 · " + current.port, false);
      frame.hidden = true;
      help.hidden = false;
      help.textContent = "请启动本机交付台并核对端口。侧栏每 2 秒检查一次。";
      wasConnected = false;
    }
  } finally {
    clearTimeout(watchdog);
    if (inflight === request) inflight = null;
    if (attempt === revision) timer = setTimeout(connect, 2000);
  }
}
function apply(connectionConfig) {
  revision++;
  clearTimeout(timer);
  if (inflight) inflight.abort();
  inflight = null;
  connection = connectionConfig;
  portInput.value = connection.port;
  tokenInput.value = connection.token;
  frame.removeAttribute("src");
  frame.hidden = true;
  framed = false;
  wasConnected = false;
  failStreak = 0;
  status("正在连接本机交付台");
  connect();
}
settings.addEventListener("click", () => saveSettings(form.hidden));
form.addEventListener("submit", async event => {
  event.preventDefault();
  const config = fromForm();
  if (!config) { status("连接配置无效"); return; }
  try {
    await chrome.storage.local.set({deskConnection:config});
  } catch (error) {
    status("无法保存设置");
    return;
  }
  apply(config);
});
chrome.storage.local.get("deskConnection").then(({deskConnection}) => {
  if (deskConnection && checked(deskConnection.port, deskConnection.token)) apply(deskConnection);
}).catch(() => status("无法读取设置"));
