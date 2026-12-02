const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const html = readFileSync(join(__dirname, "../server/mcp-server/playback_widget.html"), "utf8");
const script = html.match(/<script>([\s\S]+?)<\/script>/)[1];
const appUrl = "https://m.music.163.com/m/applink/?scheme=orpheus%3A%2F%2Fsong%2F101";
const webUrl = "https://y.music.163.com/m/song?id=101";
const output = {
  target: "ios", status: "awaiting_user", url: appUrl, web_url: webUrl,
  track: { song_id: 101, title: "<b>Fixture</b>", artist: "Band", album: "Album" },
};
const cover = { type: "image", mimeType: "image/jpeg", data: "/9j/" };

function mount({ openai, clipboard } = {}) {
  const outbound = [];
  const listeners = {};
  const elements = Object.fromEntries(
    Array.from(html.matchAll(/id="([^"]+)"/g), match => {
      const id = match[1];
      const events = {};
      return [id, {
        hidden: true,
        addEventListener(name, callback) { events[name] = callback; },
        click(isTrusted = true) { return events.click({ isTrusted }); },
        removeAttribute(name) { delete this[name]; },
        getBoundingClientRect() { return { width: 350, height: 200 }; },
        focus() { this.focused = true; },
        select() { this.selected = true; },
      }];
    })
  );
  const host = { postMessage(message, origin) { outbound.push({ message, origin }); } };
  const window = { parent: host, openai, addEventListener(name, callback) { listeners[name] = callback; } };
  const document = { documentElement: { dataset: {} }, getElementById(id) { return elements[id]; } };
  runInNewContext(script, { window, document, navigator: { clipboard }, setTimeout, clearTimeout });
  const receive = (fields, source = host, origin = "https://host.example") => listeners.message({
    source, origin, data: { jsonrpc: "2.0", ...fields },
  });
  async function initialize(capabilities = {}) {
    const first = outbound[0].message;
    assert.equal(first.method, "ui/initialize");
    receive({ id: first.id, result: { hostCapabilities: capabilities, hostContext: { theme: "dark" } } });
    await Promise.resolve();
    assert.equal(outbound[1].message.method, "ui/notifications/initialized");
    assert.equal(outbound[1].origin, "https://host.example");
    assert.equal(document.documentElement.dataset.theme, "dark");
  }
  const sendResult = result => receive({ method: "ui/notifications/tool-result", params: result });
  return { elements, outbound, initialize, receive, sendResult };
}

test("ChatGPT opens the exact song link from a user click with no redirect parameter", async () => {
  const opened = [];
  const widget = mount({ openai: { openExternal: args => opened.push(args) } });
  await widget.initialize();
  widget.sendResult({ structuredContent: output, content: [cover] });
  assert.equal(widget.elements.title.textContent, "<b>Fixture</b>");
  assert.equal(widget.elements.cover.src, "data:image/jpeg;base64,/9j/");
  assert.equal(widget.elements.actions.hidden, false);
  assert.equal(opened.length, 0);
  widget.elements["open-app"].click(false);
  assert.equal(opened.length, 0);
  widget.elements["open-app"].click();
  widget.elements["open-web"].click();
  assert.equal(opened[0].href, appUrl);
  assert.equal(opened[0].redirectUrl, false);
  assert.equal(opened[1].href, webUrl);
});

test("the standard bridge respects a host denial and allows a manual copy", async () => {
  const widget = mount();
  await widget.initialize({ openLinks: {} });
  widget.sendResult({ structuredContent: output });
  widget.elements["open-app"].click();
  const { id, method, params } = widget.outbound.at(-1).message;
  assert.equal(method, "ui/open-link");
  assert.equal(params.url, appUrl);
  widget.receive({ id, error: { code: -32000, message: "Denied" } });
  await Promise.resolve();
  assert.match(widget.elements.status.textContent, /未能打开/);
  assert.equal(widget.outbound.filter(entry => entry.message.method === "ui/open-link").length, 1);
  await widget.elements["copy-app"].click();
  assert.equal(widget.elements.handoff.value, appUrl);
  assert.equal(widget.elements.handoff.selected, true);
});

test("ignores other frames and rejects untrusted origins, paths, and encoded schemes", async () => {
  const opened = [];
  const widget = mount({ openai: { openExternal: args => opened.push(args) } });
  await widget.initialize();
  widget.receive({ method: "ui/notifications/tool-result", params: { structuredContent: output } }, {});
  assert.equal(widget.elements.actions.hidden, true);
  for (const bad of [
    appUrl.replace("m.music.163.com", "m.music.163.com.example"),
    appUrl.replace("/m/applink/", "/other/"),
    appUrl.replace("%2Fsong%2F", "%2Fother%2F"),
    `${appUrl}&redirectUrl=https://evil.example/`,
    `${appUrl}\n`,
    appUrl.replace(/101$/, "102"),
  ]) {
    widget.sendResult({ structuredContent: { ...output, url: bad } });
    assert.equal(widget.elements.actions.hidden, true);
    widget.elements["open-app"].click();
  }
  widget.sendResult({ structuredContent: { ...output, web_url: "https://evil.example/" },
    content: [{ ...cover, mimeType: "image/svg+xml" }] });
  assert.equal(widget.elements.actions.hidden, false);
  assert.equal(widget.elements["open-web"].hidden, true);
  assert.equal(widget.elements.cover.hidden, true);
  widget.elements["open-web"].click();
  assert.equal(opened.length, 0);
});

test("a rejected ChatGPT jump never retries through another mechanism", async () => {
  const widget = mount({ openai: { toolOutput: output, openExternal: () => Promise.reject(Error("Denied")) } });
  assert.equal(widget.elements.actions.hidden, false);
  await widget.initialize({ openLinks: {} });
  widget.elements["open-app"].click();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(widget.elements.status.textContent, /未能打开/);
  assert.equal(widget.outbound.some(entry => entry.message.method === "ui/open-link"), false);
});
