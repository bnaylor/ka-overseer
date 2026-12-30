// Drives overseer/static/app.js against a tiny fake DOM, fetch and EventSource (no browser in the test
// sandbox). Run by test_page.py: `node page_dom_test.js <path to app.js>`; prints "ok" or throws.
"use strict";
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

// ---------------------------------------------------------------- fake DOM

class ClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  add(...c) { c.forEach((x) => this.set.add(x)); }
  remove(...c) { c.forEach((x) => this.set.delete(x)); }
  contains(c) { return this.set.has(c); }
  toggle(c, force) { const on = force === undefined ? !this.set.has(c) : !!force; on ? this.set.add(c) : this.set.delete(c); return on; }
}

const htmlWrites = [];

class Node {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.childNodes = [];
    this.parentNode = null;
    this.attrs = {};
    this.dataset = {};
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.listeners = {};
    this.classList = new ClassList(this);
    this._text = "";
    this.scrollTop = 0; this.clientHeight = 0; this.scrollHeight = 0;
  }
  get children() { return this.childNodes.filter((n) => n.tagName !== "#TEXT"); }
  get className() { return [...this.classList.set].join(" "); }
  set className(v) { this.classList.set = new Set(String(v).split(/\s+/).filter(Boolean)); }
  get id() { return this.attrs.id || ""; }
  get textContent() { return this.tagName === "#TEXT" ? this._text : this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(v) { this.childNodes.forEach((n) => { n.parentNode = null; }); this.childNodes = []; if (v !== "" && v != null) this.append(String(v)); }
  set innerHTML(v) { htmlWrites.push({node: this, html: v}); this.textContent = ""; this.rawHTML = v; }
  setAttribute(k, v) {
    this.attrs[k] = v;
    if (k.startsWith("data-")) this.dataset[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = v;
    if (k === "class") this.className = v;
  }
  getAttribute(k) { return this.attrs[k]; }
  _adopt(n) {
    if (typeof n === "string") { const t = new Node("#text"); t._text = n; n = t; }
    if (n.parentNode) n.remove();
    n.parentNode = this;
    return n;
  }
  append(...ns) { for (const n of ns) this.childNodes.push(this._adopt(n)); }
  insertBefore(n, before) {
    n = this._adopt(n);
    const i = before ? this.childNodes.indexOf(before) : -1;
    if (i < 0) this.childNodes.push(n); else this.childNodes.splice(i, 0, n);
  }
  replaceChildren(...ns) { this.textContent = ""; this.append(...ns); }
  remove() { if (this.parentNode) { const p = this.parentNode; p.childNodes.splice(p.childNodes.indexOf(this), 1); this.parentNode = null; } }
  addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
  dispatch(t, ev) { (this.listeners[t] || []).forEach((fn) => fn(Object.assign({target: this, preventDefault() {}}, ev || {}))); }
  click() { if (!this.disabled) this.dispatch("click"); }
  focus() {} select() {}
  _all() { const out = []; for (const c of this.children) { out.push(c); out.push(...c._all()); } return out; }
  _match(sel) {
    let m;
    if ((m = /^#([\w-]+)$/.exec(sel))) return this.attrs.id === m[1];
    if ((m = /^\.([\w-]+)$/.exec(sel))) return this.classList.contains(m[1]);
    if (sel === "[data-ts]") return this.dataset.ts !== undefined;
    if ((m = /^(\w+)(?:\[type=(\w+)\])?$/.exec(sel))) return this.tagName === m[1].toUpperCase() && (!m[2] || this.attrs.type === m[2]);
    throw new Error("selector not supported: " + sel);
  }
  querySelectorAll(sel) { return this._all().filter((n) => n._match(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const document = new Node("#document");
document.createElement = (t) => new Node(t);
document.title = "";
for (const id of ["status", "unwoken", "unwoken-detail", "loggedout", "conn", "waiting", "waiting-count",
  "waiting-empty", "answered", "answered-empty", "toasts"]) {
  const n = new Node(id === "waiting" || id === "answered" ? "ul" : "div");
  n.setAttribute("id", id);
  document.append(n);
}
const $ = (s, root) => (root || document).querySelector(s);

// ---------------------------------------------------------------- fake server

const LONG_SHA = "a".repeat(40);
const srv = {listing: null, details: {}, posts: [], replyStatus: 200, replyBody: {reply_id: 1}, lgtm: null, approveResp: null};

function resp(status, body) { return {ok: status >= 200 && status < 300, status, json: async () => body}; }

async function fetch(path, opts) {
  opts = opts || {};
  if ((opts.method || "GET") === "POST") {
    srv.posts.push({path, headers: opts.headers, body: JSON.parse(opts.body)});
    if (path.endsWith("/reply")) return resp(srv.replyStatus, srv.replyBody);
    if (path.endsWith("/approve")) return resp(srv.approveResp[0], srv.approveResp[1]);
    return resp(404, {error: "not found"});
  }
  if (path === "/api/session") return resp(200, {csrf: "tok"});
  if (path === "/api/items") return resp(200, srv.listing);
  let m;
  if ((m = /^\/api\/items\/([^/]+)\/lgtm$/.exec(path))) return resp(200, srv.lgtm);
  if ((m = /^\/api\/items\/([^/]+)\/lgtm\/summary$/.exec(path))) return resp(200, {summary: "SUMMARY <b>x</b>"});
  if ((m = /^\/api\/items\/([^/]+)$/.exec(path))) {
    const d = srv.details[decodeURIComponent(m[1])];
    return d ? resp(200, d) : resp(404, {error: "no such item"});
  }
  return resp(404, {error: "not found"});
}

const sources = [];
class EventSource {
  constructor(url) { this.url = url; this.listeners = {}; this.readyState = 1; sources.push(this); }
  addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
  emit(t, data) { (this.listeners[t] || []).forEach((fn) => fn({data})); }
  close() { this.readyState = 2; }
}
EventSource.CLOSED = 2;

// ---------------------------------------------------------------- items

const OV = {updated: new Date().toISOString(), last_tick: new Date().toISOString(), next_wake: null, tick: 7};
const WAKE = {path: null, ok: null, ts: null, error: null, unwoken: false};
function item(id, extra) {
  return Object.assign({id, type: "decision", status: "open", summary: "Summary " + id, session: "w1", pr: 12,
    created: "2026-12-02T10:00:0" + id.slice(-1) + "Z", tampered: false, body_html: "<p>body " + id + "</p>",
    options: [{label: "A", text: "Do A"}, {label: "B", text: "Do B"}], recommended: "A", recommended_why: "safer",
    commands: [], replies: [], runs: {}}, extra || {});
}
function listing(items, wake) { return {rev: 1, repo: "o/r", overseer: OV, wake: wake || WAKE, items}; }

const flush = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };
const row = (id) => document.querySelectorAll("li").find((li) => li.dataset.id === id);
const head = (li) => li.children[0];
const findText = (root, sel, text) => root.querySelectorAll(sel).find((n) => n.textContent.includes(text));

// ---------------------------------------------------------------- run

(async () => {
  const xss = "<img src=x onerror=alert(1)>";
  const i1 = item("I-1", {type: "veto", expires: "2030-01-01T00:00:00Z", options: [], recommended: null});
  const i2 = item("I-2", {summary: xss});
  const bare = {id: "A:x", type: "notice", status: "open", summary: "bare one", session: "s", pr: null, body: "",
    body_html: "", bare: true, since: "2026-12-02T09:00:00Z", tampered: false, options: [], commands: []};
  srv.listing = listing([i2, i1, bare]);
  Object.assign(srv.details, {"I-1": i1, "I-2": i2, "A:x": bare});

  const copied = [];
  const navigator = {clipboard: {writeText(t) { copied.push(t); return Promise.resolve(); }}};
  const ctx = {document, fetch, navigator, EventSource, location: {replace() { throw new Error("navigated away"); }},
    setTimeout, clearTimeout, setInterval, clearInterval, console, Date, JSON, Promise, Error};
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
  await flush();

  // boot: three rows, newest first, nothing highlighted, one live-updates stream
  assert.deepStrictEqual($("#waiting").children.map((li) => li.dataset.id), ["I-2", "I-1", "A:x"]);
  assert.ok(!row("I-2").classList.contains("fresh"));
  assert.strictEqual(sources.filter((s) => s.url === "/api/events").length, 1);
  // XSS: the summary is text, not markup
  assert.ok(head(row("I-2")).textContent.includes(xss));

  // expand two at once, type in one
  head(row("I-2")).click();
  head(row("I-1")).click();
  await flush();
  const li2 = row("I-2");
  const ta2 = li2.querySelector("textarea");
  assert.ok(ta2 && !li2.children[1].hidden && !row("I-1").children[1].hidden);
  ta2.value = "my draft";
  // the only HTML written is the item body
  assert.ok(htmlWrites.length >= 2 && htmlWrites.every((w) => w.node.classList.contains("body")));

  // a reply error keeps the typed text and shows the server's error beside the control
  srv.replyStatus = 409; srv.replyBody = {error: "item closed"};
  // on an item with options and none chosen, a text-only send needs a second, visible click
  const sendReply2 = findText(li2, "button", "Send reply");
  const nBefore = srv.posts.length;
  sendReply2.click();
  await flush();
  assert.strictEqual(srv.posts.length, nBefore, "first click with no option chosen must not send");
  assert.ok(sendReply2.classList.contains("armed") && sendReply2.textContent.includes("No option chosen"));
  sendReply2.click();
  await flush();
  assert.strictEqual(ta2.value, "my draft");
  assert.ok(findText(li2, ".err", "item closed"));
  const post = srv.posts.pop();
  assert.strictEqual(post.headers["X-CSRF"], "tok");
  assert.deepStrictEqual(post.body, {kind: "text", text: "my draft"});

  // a new item arrives: inserted highlighted; open rows keep node, expansion and text
  const i3 = item("I-3");
  srv.details["I-3"] = i3;
  srv.listing = listing([i3, i2, i1, bare]);
  sources[0].emit("rev", "2");
  await flush();
  assert.deepStrictEqual($("#waiting").children.map((li) => li.dataset.id), ["I-3", "I-2", "I-1", "A:x"]);
  assert.ok(row("I-3").classList.contains("fresh"));
  assert.strictEqual(row("I-2"), li2);
  assert.strictEqual(li2.querySelector("textarea"), ta2);
  assert.strictEqual(ta2.value, "my draft");
  assert.ok(!li2.children[1].hidden && li2.classList.contains("expanded"));

  // an option click only selects (one at a time, visibly); Send choice sends the selected label + note
  srv.replyStatus = 200; srv.replyBody = {reply_id: 2};
  const sendChoice = findText(li2, "button", "Send choice");
  assert.ok(sendChoice.disabled, "Send choice is disabled until an option is selected");
  const nPosts = srv.posts.length;
  findText(li2, "button", "Do A").click();
  findText(li2, "button", "Do B").click();
  await flush();
  assert.strictEqual(srv.posts.length, nPosts, "selecting an option must not send");
  assert.ok(findText(li2, "button", "Do B").classList.contains("selected"));
  assert.ok(!findText(li2, "button", "Do A").classList.contains("selected"));
  assert.ok(!sendChoice.disabled);
  sendChoice.click();
  await flush();
  assert.strictEqual(srv.posts.length, nPosts + 1);
  const opt = srv.posts.pop();
  assert.strictEqual(opt.path, "/api/items/I-2/reply");
  assert.strictEqual(opt.headers["X-CSRF"], "tok");
  assert.deepStrictEqual(opt.body, {kind: "option", option: "B", text: "my draft"});
  assert.strictEqual(ta2.value, "", "sent text is cleared on success");
  assert.ok(!findText(li2, "button", "Do B").classList.contains("selected") && sendChoice.disabled);
  ta2.value = "second thoughts";

  // with an option selected, "Send reply" sends the choice plus the note, never a bare text reply
  findText(li2, "button", "Do A").click();
  ta2.value = "100%";
  const nPosts3 = srv.posts.length;
  findText(li2, "button", "Send reply").click();
  await flush();
  assert.strictEqual(srv.posts.length, nPosts3 + 1);
  assert.deepStrictEqual(srv.posts.pop().body, {kind: "option", option: "A", text: "100%"});
  ta2.value = "second thoughts";

  // each option has a copy button beside it (button text isn't selectable); it copies the option text only
  const copyBtns = li2.querySelectorAll("button").filter((n) => n.classList.contains("copy"));
  assert.strictEqual(copyBtns.length, 2);
  const nPosts2 = srv.posts.length;
  copyBtns[1].click();
  await flush();
  assert.deepStrictEqual(copied, ["Do B"]);
  assert.strictEqual(srv.posts.length, nPosts2, "copy must not send");
  assert.ok(!findText(li2, "button", "Do B").classList.contains("selected"), "copy must not select");

  // Veto needs a second, visible confirm click
  const li1 = row("I-1");
  const vetoBtn = findText(li1, "button", "Veto");
  const before = srv.posts.length;
  vetoBtn.click();
  await flush();
  assert.strictEqual(srv.posts.length, before, "first Veto click must not send");
  assert.ok(vetoBtn.classList.contains("armed") && vetoBtn.textContent === "Click again to veto");
  vetoBtn.click();
  await flush();
  assert.strictEqual(srv.posts.length, before + 1);
  const veto = srv.posts.pop();
  assert.strictEqual(veto.path, "/api/items/I-1/reply");
  assert.deepStrictEqual(veto.body, {kind: "veto"});
  assert.strictEqual(veto.headers["X-CSRF"], "tok");

  // I-2 answered while open: muted in place, not moved; collapse moves it to Answered
  const i2a = Object.assign({}, i2, {status: "answered"});
  srv.details["I-2"] = i2a;
  srv.listing = listing([i3, i2a, i1, bare]);
  sources[0].emit("rev", "3");
  await flush();
  assert.ok(li2.classList.contains("answered") && li2.parentNode === $("#waiting"));
  head(li2).click();
  assert.strictEqual(li2.parentNode, $("#answered"));
  assert.strictEqual(ta2.value, "second thoughts");

  // closed: a row with unsent text stays, marked; one without is removed
  srv.listing = listing([i3, bare]);
  sources[0].emit("rev", "4");
  await flush();
  assert.strictEqual(row("I-2"), li2);
  assert.ok(li2.classList.contains("gone") && head(li2).textContent.includes("closed by the Overseer"));
  assert.strictEqual(ta2.value, "second thoughts");
  assert.ok(li2.querySelectorAll("button").every((b) => b.disabled || b.textContent === "Dismiss"
    || b.classList.contains("copy")), "only Dismiss and copy stay usable on a closed item");
  assert.strictEqual(row("I-1"), undefined);

  // a reply to a bare attention item makes a real item: same row, still open where it was
  const liBare = row("A:x");
  head(liBare).click();
  await flush();
  // a reply to a bare item carries the `since` of the version the row shows
  srv.replyStatus = 200;
  srv.replyBody = {reply_id: 9};
  liBare.querySelector("textarea").value = "noted";
  findText(liBare, "button", "Send reply").click();
  await flush();
  const bareReply = srv.posts.pop();
  assert.strictEqual(bareReply.path, "/api/items/A%3Ax/reply");
  assert.deepStrictEqual(bareReply.body, {kind: "text", text: "noted", since: "2026-12-02T09:00:00Z"});

  // the session asks something new while the row is open: the page says so, a send stays bound to what was
  // opened, and the server's refusal keeps the text and moves the row to the new version
  const bareQ2 = {...bare, summary: "bare two", since: "2026-12-02T09:40:00Z"};
  srv.details["A:x"] = bareQ2;
  srv.listing = listing([i3, bareQ2]);
  sources[0].emit("rev", "4b");
  await flush();
  assert.ok(liBare.textContent.includes("asked something new"));
  srv.replyStatus = 409;
  srv.replyBody = {error: "item changed since shown"};
  liBare.querySelector("textarea").value = "my answer";
  findText(liBare, "button", "Send reply").click();
  await flush();
  assert.strictEqual(srv.posts.pop().body.since, "2026-12-02T09:00:00Z");
  assert.strictEqual(liBare.querySelector("textarea").value, "my answer");
  assert.ok(liBare.textContent.includes("Read the question above, then send again"));
  srv.replyStatus = 200;
  srv.replyBody = {reply_id: 10};
  findText(liBare, "button", "Send reply").click();
  await flush();
  assert.strictEqual(srv.posts.pop().body.since, "2026-12-02T09:40:00Z");
  liBare.querySelector("textarea").value = "half typed";
  // the real item can be a different kind from the bare stand-in (the Overseer's own rich item linked by
  // attention_id): the open row is rebuilt for it, not left showing the bare placeholder
  const i4 = item("I-4", {type: "command", status: "answered", attention_id: "x", summary: "bare one",
    created: "2026-12-02T11:00:00Z", options: [], recommended: null,
    commands: [{cmd: "echo hi", expect: "hi", why_human: "blocked"}]});
  srv.details["I-4"] = i4;
  srv.listing = listing([i4, i3]);
  sources[0].emit("rev", "5");
  await flush();
  assert.strictEqual(row("I-4"), liBare);
  const replyBoxes = liBare.querySelectorAll("textarea").filter((t) => t.parentNode.classList.contains("reply"));
  assert.strictEqual(replyBoxes.length, 1);
  assert.strictEqual(replyBoxes[0].value, "half typed"); // carried into the rebuilt reply box
  assert.ok(!liBare.classList.contains("fresh") && liBare.parentNode === $("#waiting"));
  assert.ok(!liBare.textContent.includes("Raised automatically"), "the bare placeholder must not survive");
  assert.ok(htmlWrites.some((w) => w.html.includes("body I-4")), "the real item's body is rendered");
  assert.ok(liBare.textContent.includes("echo hi"));
  assert.ok(findText(liBare, "button", "Run"));

  // lgtm: warnings make Approve ask twice; it sends the full head shown
  const lg = item("I-5", {type: "lgtm", options: [], recommended: null, pr: 77, summary: "lgtm wanted on #77 (some-author)"});
  srv.details["I-5"] = lg;
  srv.lgtm = {view: {number: 77, title: "T <i>", url: "https://github.com/o/r/pull/77", author: "a", additions: 1,
    deletions: 2, changed_files: 3, state: "OPEN", draft: false, mergeable: "MERGEABLE", merge_state: "CLEAN",
    review_decision: "", checks: {passing: 1, failing: 0, pending_count: 0, fail: [], pending: []}, unresolved: 0,
    labels: [], head: LONG_SHA.slice(0, 8), approved_at_head: false, approved_earlier: false, pending: null, since: null},
    warnings: ["draft"], blockers: [], head: LONG_SHA};
  srv.listing = listing([lg, i4, i3]);
  sources[0].emit("rev", "6");
  await flush();
  const li5 = row("I-5");
  // the PR author in an lgtm summary is emphasised, text otherwise unchanged
  const authorSpan = li5.querySelectorAll("span").find((n) => n.classList.contains("author"));
  assert.ok(authorSpan && authorSpan.textContent === "some-author", "lgtm summary author is wrapped for emphasis");
  assert.ok(head(li5).textContent.includes("lgtm wanted on #77 (some-author)"));
  // a bare #N in a summary is a link to the repo's PR, and clicking it doesn't toggle the row
  const ref = li5.querySelectorAll("a").find((n) => n.classList.contains("ref"));
  assert.ok(ref && ref.getAttribute("href") === "https://github.com/o/r/pull/77" && ref.textContent === "#77",
    "summary #N is linked");
  head(li5).click();
  await flush();
  assert.ok(findText(li5, "li", "⚠ draft"));
  assert.ok(findText(li5, "pre", "SUMMARY <b>x</b>"));
  const approveBtn = findText(li5, "button", "Approve");
  approveBtn.click();
  await flush();
  assert.ok(!srv.posts.some((p) => p.path.endsWith("/approve")), "first click only arms");
  assert.strictEqual(approveBtn.textContent, "Approve anyway");
  // the note box goes with Approve (to the Overseer); an unrecorded approval keeps it
  const ta5 = li5.querySelectorAll("textarea")[0];
  assert.ok(ta5.getAttribute("placeholder").includes("go with Approve"));
  ta5.value = "watch the scroll jump";
  srv.approveResp = [200, {approved: true, recorded: false, text: "approved #77 at aaaaaaaa", reason: "item closed"}];
  approveBtn.click();
  await flush();
  const ap = srv.posts.pop();
  assert.deepStrictEqual(ap.body, {confirm: true, head: LONG_SHA, note: "watch the scroll jump"});
  assert.strictEqual(ap.headers["X-CSRF"], "tok");
  assert.ok(findText(li5, ".result", "WAS approved on GitHub"));
  assert.strictEqual(ta5.value, "watch the scroll jump", "an unrecorded approval keeps the note");

  // the not-woken banner
  srv.listing = listing([lg, i4, i3], Object.assign({}, WAKE, {path: "tmux", ok: false, ts: Date.now() / 1000, unwoken: true, error: "no pane"}));
  sources[0].emit("rev", "7");
  await flush();
  assert.ok(!$("#unwoken").hidden);

  // "last tick" is the Overseer's own tick, not the last write to state (any report moves "updated")
  assert.ok($("#status").textContent.includes("Overseer last tick"));
  srv.listing = Object.assign(listing([lg, i4, i3]), {overseer: {updated: new Date().toISOString(), last_tick: null, next_wake: null, tick: null}});
  sources[0].emit("rev", "8");
  await flush();
  assert.ok($("#status").textContent.includes("Overseer has not ticked yet"));

  // an explicit cross-repo ref in a summary links to that repo, with or without a space before #N, and the
  // #N in it is not also linked to the configured repo; a bare #N still goes to the configured repo, and
  // owner/name inside a path is no cross-repo ref
  const xr = item("I-6", {summary: "upstream bnaylor/ka-overseer #27, also o2/r2#28, here #9, docs/a.md-x/y #5 and a.b/c#6"});
  srv.details["I-6"] = xr;
  srv.listing = listing([xr, lg, i4, i3]);
  sources[0].emit("rev", "9");
  await flush();
  const refs = row("I-6").querySelectorAll("a").filter((n) => n.classList.contains("ref"))
    .map((n) => [n.textContent, n.getAttribute("href")]);
  assert.deepStrictEqual(refs, [
    ["bnaylor/ka-overseer #27", "https://github.com/bnaylor/ka-overseer/issues/27"],
    ["o2/r2#28", "https://github.com/o2/r2/issues/28"],
    ["#9", "https://github.com/o/r/pull/9"],
    ["#5", "https://github.com/o/r/pull/5"],
  ], "cross-repo refs link to their repo and bare #N to the configured one: " + JSON.stringify(refs));
  assert.ok(head(row("I-6")).textContent.includes("upstream bnaylor/ka-overseer #27, also o2/r2#28, here #9"),
    "the summary text is unchanged");

  console.log("ok");
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
