// The inbox page and the login page. Plain JS, no build step, no third-party code.
//
// Rules this file keeps:
// - XSS: an item's body_html (rendered and escaped by the server) is the only value inserted as HTML.
//   Every other string from the server goes in through textContent / text nodes (see el()).
// - Every POST goes through api(), which sends the X-CSRF header.
// - Live updates merge by item id: a row keeps its DOM node, expanded state and typed text; nothing the
//   human has open or is typing in is moved, collapsed or cleared, and an error never clears typed text.
"use strict";
(function () {
  const $ = (sel, root) => (root || document).querySelector(sel);
  const enc = encodeURIComponent;

  // el("div", {class: "x", text: "..."}, child, "text", ...): strings become text nodes, never HTML.
  function el(tag, attrs, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === "class") e.className = v;
      else if (k === "text") e.textContent = v;
      else if (k === "hidden") e.hidden = true;
      else if (k.startsWith("on")) throw new Error("use addEventListener");
      else e.setAttribute(k, v === true ? "" : String(v));
    }
    for (const kid of kids) if (kid != null && kid !== false) e.append(kid);
    return e;
  }

  function button(label, cls, onClick) {
    const b = el("button", {type: "button", class: cls || null}, label);
    b.addEventListener("click", onClick);
    return b;
  }

  // An lgtm item's summary names the PR author in parentheses ("lgtm wanted on #N (author)" or
  // "lgtm #N (author): ..."); the author is emphasised so whose PR it is reads at a glance.
  const AUTHOR_IN_SUMMARY = /\(([A-Za-z0-9][A-Za-z0-9-]{0,38})\)/;
  function setSummary(node, it) {
    const text = it.summary || "(no summary)";
    // Rebuilt only when the text changes: replacing the nodes on every poll would drop a selection the
    // human is copying from.
    if (node.dataset.text === text + "\u0000" + it.type) return;
    node.dataset.text = text + "\u0000" + it.type;
    const m = it.type === "lgtm" ? AUTHOR_IN_SUMMARY.exec(text) : null;
    if (!m) { node.replaceChildren(...refNodes(text)); return; }
    node.replaceChildren(...refNodes(text.slice(0, m.index) + "("), el("span", {class: "author"}, m[1]),
      ...refNodes(")" + text.slice(m.index + m[0].length)));
  }

  // Splits text into text nodes and <a> links for each explicit cross-repo ref ("owner/name#N" or
  // "owner/name #N"), linked to that repo, and each bare #N, linked to the configured one (same rules as
  // md.py: a bare #N not after a word char, '&' or '/'; a cross-repo ref not after those or '.' or '-',
  // and the #N inside one is never also a bare ref). Links stop click propagation so a link in a row
  // head doesn't toggle the row.
  const REF = /(^|[^\w&/])(?:([A-Za-z0-9][A-Za-z0-9-]*\/[\w.-]+)( ?))?#(\d{1,7})\b/g;
  function refNodes(text) {
    const out = [];
    let last = 0, m;
    REF.lastIndex = 0;
    while ((m = REF.exec(text))) {
      let at = m.index + m[1].length, xrepo = m[2], shown;
      if (xrepo && /[.-]$/.test(m[1])) {
        // Not a cross-repo ref here (it continues a path or a name): the #N alone is read by the bare
        // rule, linked only when a space stands before it.
        if (!m[3]) continue;
        at += xrepo.length + 1;
        xrepo = "";
      }
      const url = xrepo ? "https://github.com/" + xrepo + "/issues/" + m[4] : prUrl(m[4]);
      if (!url) continue;
      shown = (xrepo ? xrepo + m[3] : "") + "#" + m[4];
      if (at > last) out.push(text.slice(last, at));
      const a = el("a", {href: url, class: "ref", target: "_blank", rel: "noopener noreferrer"}, shown);
      a.addEventListener("click", (ev) => ev.stopPropagation());
      out.push(a);
      last = at + shown.length;
    }
    if (last < text.length) out.push(text.slice(last));
    return out;
  }

  // Copies text to the clipboard. navigator.clipboard needs a secure context, so plain http falls back to
  // a hidden textarea and execCommand.
  function copyText(text) {
    const nav = typeof navigator !== "undefined" ? navigator : null;
    if (nav && nav.clipboard && nav.clipboard.writeText) return nav.clipboard.writeText(text);
    const ta = el("textarea", {"aria-hidden": "true", class: "copybuf"});
    ta.value = text;
    document.body.append(ta);
    ta.select();
    try {
      return document.execCommand("copy") ? Promise.resolve() : Promise.reject(new Error("copy refused"));
    } catch (e) {
      return Promise.reject(e);
    } finally {
      ta.remove();
    }
  }

  function copyButton(text) {
    const b = el("button", {type: "button", class: "small copy", title: "Copy text", "aria-label": "Copy text"}, "⧉");
    b.addEventListener("click", () => {
      copyText(text).then(() => { b.textContent = "✓"; }, () => { b.textContent = "✗"; })
        .then(() => setTimeout(() => { b.textContent = "⧉"; }, 1500));
    });
    return b;
  }

  function spinner(label) {
    return el("p", {class: "loading"}, el("span", {class: "spin", "aria-hidden": "true"}), " ", label);
  }

  function errEl() {
    return el("span", {class: "err", role: "alert"});
  }

  function showErr(e, msg) {
    e.textContent = msg || "";
  }

  // ---------------------------------------------------------------- time

  function span(seconds) {
    const d = Math.abs(seconds);
    if (d < 60) return Math.floor(d) + "s";
    if (d < 3600) return Math.floor(d / 60) + "m";
    if (d < 86400) return Math.floor(d / 3600) + "h" + Math.floor((d % 3600) / 60) + "m";
    return Math.floor(d / 86400) + "d" + Math.floor((d % 86400) / 3600) + "h";
  }

  // fmt: "short" (2h / in 2h), "exp" (expires in 2h / expired 5m ago), default (2h ago / in 2h)
  function fmtTs(iso, fmt) {
    const t = Date.parse(iso);
    if (isNaN(t)) return "—";
    const d = (Date.now() - t) / 1000;
    if (fmt === "exp") return d < 0 ? "expires in " + span(d) : "expired " + span(d) + " ago";
    if (d < 0) return "in " + span(d);
    return fmt === "short" ? span(d) : span(d) + " ago";
  }

  function tsEl(iso, fmt, cls) {
    const e = el("span", {class: cls || null, "data-ts": iso, title: iso});
    if (fmt) e.dataset.fmt = fmt;
    e.textContent = fmtTs(iso, fmt);
    return e;
  }

  function tickAges(root) {
    (root || document).querySelectorAll("[data-ts]").forEach((e) => {
      e.textContent = fmtTs(e.dataset.ts, e.dataset.fmt);
      const lim = parseFloat(e.dataset.stale || "0");
      if (lim) e.classList.toggle("stale", (Date.now() - Date.parse(e.dataset.ts)) / 60000 > lim);
    });
  }

  // ---------------------------------------------------------------- toasts

  function toast(msg, kind, ms) {
    const t = el("div", {class: "toast" + (kind ? " " + kind : ""), role: "status"}, msg);
    $("#toasts").append(t);
    const life = ms || 4000;
    setTimeout(() => t.classList.add("leaving"), life);
    setTimeout(() => t.remove(), life + 600);
  }

  // ---------------------------------------------------------------- API

  let csrf = "";
  let booted = false;

  class ApiError extends Error {
    constructor(status, body) {
      super((body && body.error) || (status ? "HTTP " + status : "request failed"));
      this.status = status;
      this.body = body || {};
    }
  }

  async function api(method, path, body, retried) {
    const opts = {method, headers: {}, credentials: "same-origin"};
    if (method === "POST") {
      opts.headers["X-CSRF"] = csrf;
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body || {});
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (_) {
      throw new ApiError(0, {error: "could not reach the server"});
    }
    let data = null;
    try {
      data = await res.json();
    } catch (_) { /* not JSON */ }
    if (res.status === 401 && path !== "/api/login") loggedOut();
    // a new login (another tab) changes the token; a 403 for it comes before any route runs, so retry once
    if (res.status === 403 && data && data.error === "bad csrf token" && !retried) {
      await loadSession();
      return api(method, path, body, true);
    }
    if (!res.ok) throw new ApiError(res.status, data);
    return data;
  }

  async function loadSession() {
    const s = await api("GET", "/api/session");
    csrf = s.csrf;
  }

  // ---------------------------------------------------------------- login page

  function bootLogin() {
    const form = $("#login-form"), pw = $("#password"), err = $("#login-error");
    const btn = $("button[type=submit]", form);
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      showErr(err, "");
      btn.disabled = true;
      try {
        await api("POST", "/api/login", {password: pw.value});
        location.replace("/");
      } catch (e) {
        showErr(err, e.status === 401 ? "Wrong password." : e.message);
        pw.select();
      } finally {
        btn.disabled = false;
      }
    });
    pw.focus();
  }

  // ---------------------------------------------------------------- inbox: state

  const TYPES = {decision: ["⚑", "decision"], lgtm: ["✓", "lgtm"], veto: ["⏱", "veto"],
    notice: ["ⓘ", "notice"], command: ["▶", "command"]};
  const PLACEHOLDER = {
    decision: "A free-form reply, or a note to go with the option you choose",
    veto: "An optional note to go with Ack or Veto, or a free-form reply",
    notice: "An optional note to go with Ack, or a free-form reply",
    lgtm: "An optional note to go with Approve (it reaches the Overseer, not GitHub), or a free-form reply",
  };
  const rows = new Map(); // item id ("I-3" or "A:<attention id>") -> row
  let repo = "";
  let firstLoad = true;

  // An item for a PR outside the configured repo carries its own `repo`; #N there is a different PR.
  function prUrl(pr, itemRepo) {
    const rp = itemRepo || repo;
    if (!/^\d+$/.test(String(pr)) || !/^[\w.-]+\/[\w.-]+$/.test(rp)) return null;
    return "https://github.com/" + rp + "/pull/" + pr;
  }
  function prLabel(pr, itemRepo) {
    return (itemRepo && itemRepo !== repo ? itemRepo.split("/")[1] : "") + "#" + pr;
  }

  function dirty(r) {
    for (const t of r.li.querySelectorAll("textarea")) if (t.value.trim()) return true;
    return false;
  }

  function sortKey(r) {
    const t = Date.parse(r.item.created || r.item.since || "");
    return isNaN(t) ? 0 : t;
  }

  // ---------------------------------------------------------------- inbox: list merge

  let refreshing = false, refreshAgain = false;

  async function refresh() {
    if (refreshing) {
      refreshAgain = true;
      return;
    }
    refreshing = true;
    try {
      do {
        refreshAgain = false;
        const data = await api("GET", "/api/items");
        applyListing(data);
        await Promise.all([...rows.values()].filter((r) => r.expanded && !r.closed).map((r) =>
          loadDetail(r).catch((e) => { if (e.status !== 404) showErr(r.detailErr, "Could not refresh: " + e.message); })));
      } while (refreshAgain);
      setConn(null);
    } catch (e) {
      if (e.status !== 401) setConn("Could not refresh the list: " + e.message);
    } finally {
      refreshing = false;
    }
  }

  function applyListing(data) {
    repo = data.repo || "";
    renderStatus(data.overseer || {}, data.wake || {});
    const ids = new Set(data.items.map((it) => it.id));
    // a reply to a bare attention item makes a real item for it: keep the same row (and what's open in it)
    for (const it of data.items) {
      const bare = it.attention_id ? "A:" + it.attention_id : null;
      if (bare && !rows.has(it.id) && rows.has(bare) && !ids.has(bare)) {
        const r = rows.get(bare);
        rows.delete(bare);
        r.id = it.id;
        r.li.dataset.id = it.id;
        rows.set(it.id, r);
        resetDetail(r); // the real item may be another kind entirely (the Overseer's rich item): rebuild
      }
    }
    for (const it of data.items) {
      let r = rows.get(it.id);
      if (!r) {
        r = makeRow(it);
        rows.set(it.id, r);
        placeRow(r);
        if (!firstLoad) {
          r.li.classList.add("fresh");
          setTimeout(() => r.li.classList.remove("fresh"), 10000);
        }
        continue;
      }
      const moved = r.item.status !== it.status;
      r.item = it;
      if (r.expanded && versionNotice(r)) showErr(r.detailErr, versionNotice(r));
      if (r.closed) {
        r.closed = false;
        if (r.parts) r.parts.closed.hidden = true;
        updateControls(r);
      }
      updateHead(r);
      r.stale = true;
      if (moved) {
        if (r.expanded) r.pendingMove = true; // moved when collapsed, never under the human's hands
        else placeRow(r);
      }
    }
    for (const [id, r] of rows) {
      if (ids.has(id) || r.closed) continue;
      if (dirty(r) || r.streams.size) markClosed(r);
      else removeRow(r);
    }
    firstLoad = false;
    updateCounts();
  }

  // Drop a row's built detail so the next load builds it afresh for what the row now is; unsent text in
  // its reply box is carried into the new one.
  function resetDetail(r) {
    r.keepText = r.ta ? r.ta.value : "";
    r.parts = null;
    r.data = null;
    r.controls = [];
    r.steps = [];
    r.lg = null;
    r.stale = true;
    r.body.replaceChildren(r.detailErr);
  }

  function placeRow(r) {
    const list = r.item.status === "answered" ? $("#answered") : $("#waiting");
    let before = null;
    for (const c of list.children) {
      const o = rows.get(c.dataset.id);
      if (o && o !== r && sortKey(o) < sortKey(r)) {
        before = c;
        break;
      }
    }
    list.insertBefore(r.li, before);
    r.pendingMove = false;
  }

  function removeRow(r) {
    for (const es of r.streams) es.close();
    r.streams.clear();
    r.li.remove();
    rows.delete(r.id);
    updateCounts();
  }

  function markClosed(r) {
    r.closed = true;
    r.li.classList.add("gone");
    if (r.parts) r.parts.closed.hidden = false;
    updateHead(r);
    updateControls(r);
  }

  function updateCounts() {
    const n = $("#waiting").children.length, m = $("#answered").children.length;
    $("#waiting-count").textContent = n ? String(n) : "";
    $("#waiting-empty").hidden = n > 0;
    $("#answered-empty").hidden = m > 0;
    document.title = n ? "(" + n + ") Overseer inbox" : "Overseer inbox";
  }

  // ---------------------------------------------------------------- inbox: rows

  function makeRow(it) {
    const r = {id: it.id, item: it, expanded: false, stale: true, closed: false, busy: false, data: null,
      parts: null, controls: [], streams: new Set(), steps: [], lg: null, pendingMove: false};
    const h = {
      marker: el("span", {class: "marker"}),
      iid: el("span", {class: "iid"}),
      summary: el("span", {class: "summary"}),
      flags: el("span", {class: "flags"}),
      session: el("span", {class: "session"}),
      pr: el("a", {class: "pr", target: "_blank", rel: "noopener noreferrer"}),
      expiry: el("span", {class: "expiry"}),
      age: el("span", {class: "age"}),
    };
    h.pr.addEventListener("click", (ev) => ev.stopPropagation());
    h.head = el("div", {class: "head", role: "button", tabindex: "0", "aria-expanded": "false"},
      el("span", {class: "chev", "aria-hidden": "true"}, "▸"), h.marker, h.iid, h.summary, h.flags, h.session,
      h.pr, h.expiry, h.age);
    h.head.addEventListener("click", () => {
      // The end of a drag-select over the summary is also a click: keep the row open so the text can be copied.
      const sel = typeof getSelection === "function" ? getSelection() : null;
      if (sel && !sel.isCollapsed && h.head.contains(sel.anchorNode)) return;
      toggle(r);
    });
    h.head.addEventListener("keydown", (ev) => {
      if (ev.target === h.head && (ev.key === "Enter" || ev.key === " ")) {
        ev.preventDefault();
        toggle(r);
      }
    });
    r.h = h;
    r.detailErr = errEl();
    r.body = el("div", {class: "detail", hidden: true}, r.detailErr);
    r.li = el("li", {class: "item"}, h.head, r.body);
    r.li.dataset.id = it.id;
    updateHead(r);
    return r;
  }

  function updateHead(r) {
    const it = r.item, h = r.h;
    const [icon, word] = TYPES[it.type] || ["•", String(it.type || "item")];
    for (const t of Object.keys(TYPES)) r.li.classList.toggle("t-" + t, it.type === t);
    r.li.classList.toggle("answered", it.status === "answered");
    r.li.classList.toggle("waiting", it.status !== "answered");
    r.li.classList.toggle("gone", r.closed);
    h.marker.textContent = icon + " " + word;
    h.iid.textContent = it.bare ? "auto" : String(it.id);
    h.iid.title = it.bare ? "raised automatically from state.json" : "";
    setSummary(h.summary, it);
    h.session.textContent = it.session || "";
    const url = prUrl(it.pr, it.repo);
    h.pr.hidden = !url;
    if (url) {
      h.pr.href = url;
      h.pr.textContent = prLabel(it.pr, it.repo);
    }
    h.expiry.replaceChildren();
    if (it.type === "veto" && it.expires) h.expiry.append(tsEl(it.expires, "exp"));
    h.age.replaceChildren();
    const when = it.created || it.since;
    if (when) h.age.append(tsEl(when, "short"));
    const flags = [];
    if (it.tampered) flags.push(el("span", {class: "badge bad"}, "changed since shown"));
    if (r.closed) flags.push(el("span", {class: "badge"}, "closed by the Overseer"));
    h.flags.replaceChildren(...flags);
  }

  async function toggle(r) {
    r.expanded = !r.expanded;
    r.li.classList.toggle("expanded", r.expanded);
    r.h.head.setAttribute("aria-expanded", String(r.expanded));
    r.body.hidden = !r.expanded;
    if (!r.expanded) {
      if (r.pendingMove && !r.closed) {
        placeRow(r);
        updateCounts();
      }
      return;
    }
    r.shownSince = r.item.since; // a bare item's reply is bound to the version the human opened
    if (!r.parts) r.body.append(spinner("Loading…"));
    if (!r.closed && (r.stale || !r.data)) {
      try {
        await loadDetail(r);
      } catch (e) {
        showErr(r.detailErr, "Could not load this item: " + e.message);
      }
    }
  }

  async function loadDetail(r) {
    const data = await api("GET", "/api/items/" + enc(r.id));
    r.data = data;
    r.stale = false;
    showErr(r.detailErr, versionNotice(r));
    if (!r.parts) buildDetail(r);
    updateDetail(r);
  }

  // ---------------------------------------------------------------- inbox: expanded item

  function buildDetail(r) {
    const d = r.data, type = d.type;
    const p = r.parts = {};
    r.body.replaceChildren(r.detailErr);

    p.tampered = el("div", {class: "alert", role: "alert", hidden: true},
      type === "command"
        ? "This command changed in the database after it was first shown, so running it is refused. Reply in text, or ask the Overseer to raise it again."
        : "This item changed in the database after it was first shown, so choosing an option or approving is refused. You can still reply in text.");
    p.closed = el("div", {class: "alert soft", hidden: !r.closed},
      "Closed by the Overseer. Your unsent text is kept below so you can copy it; it can no longer be sent from here. ",
      button("Dismiss", "small", () => removeRow(r)));

    const meta = el("p", {class: "meta"}, (TYPES[type] || ["", String(type)])[1]);
    if (!d.bare) meta.append(" ", String(d.id));
    if (d.session) meta.append(" · session ", el("strong", null, String(d.session)));
    const url = prUrl(d.pr, d.repo);
    if (url) meta.append(" · ", el("a", {href: url, target: "_blank", rel: "noopener noreferrer"}, "PR " + prLabel(d.pr, d.repo)));
    if (d.created || d.since) meta.append(" · raised ", tsEl(d.created || d.since));
    if (type === "veto" && d.expires) meta.append(" · goes ahead unless vetoed; ", tsEl(d.expires, "exp"));

    const body = el("div", {class: "body"});
    if (d.body_html) {
      body.innerHTML = d.body_html; // server-rendered, escape-first markdown: the only HTML this page inserts
    } else {
      body.append(el("p", {class: "muted"}, !d.bare ? "No details."
        : type === "lgtm" ? "Raised automatically from state.json; the PR's facts are below."
        : "Raised automatically from state.json; there are no details beyond the summary."));
    }

    r.body.append(p.tampered, p.closed, meta, body);
    if (type === "lgtm") r.body.append(buildLgtm(r));
    if (type === "command" && (d.commands || []).length) r.body.append(buildSteps(r));
    if ((d.options || []).length) r.body.append(buildOptions(r));
    r.body.append(buildReplyBox(r));
    p.replies = el("ul", {class: "replies"});
    p.repliesBox = el("div", {class: "replies-box", hidden: true}, el("h4", null, "Replies so far"), p.replies);
    r.body.append(p.repliesBox);
    if (type === "lgtm") loadLgtm(r);
  }

  function updateDetail(r) {
    const d = r.data, p = r.parts;
    p.tampered.hidden = !d.tampered;
    const reps = d.replies || [];
    p.replies.replaceChildren(...reps.map(replyLine));
    p.repliesBox.hidden = !reps.length;
    if (r.steps.length) syncSteps(r);
    updateControls(r);
  }

  function replyLine(rep) {
    let what;
    switch (rep.kind) {
      case "option": what = "chose " + rep.option; break;
      case "text": what = "replied"; break;
      case "ack": what = "acked"; break;
      case "veto": what = "vetoed"; break;
      case "approve": what = "approved"; break;
      case "run": {
        const run = rep.run || {};
        what = "ran step " + run.step + ": " + (run.timed_out ? "timed out" : "exit " + run.exit_code);
        break;
      }
      default: what = String(rep.kind);
    }
    const li = el("li", null, tsEl(rep.ts, null, "when"), " ", el("strong", null, what), " ",
      el("span", {class: rep.consumed ? "badge good" : "badge"}, rep.consumed ? "read by the Overseer" : "not yet read"));
    const text = rep.kind === "run" ? (rep.run || {}).note : rep.text;
    if (text) li.append(el("div", {class: "rtext"}, String(text)));
    return li;
  }

  // Each control is enabled only when its own predicate holds, the row isn't closed, and nothing is in flight.
  function updateControls(r) {
    for (const c of r.controls) c.btn.disabled = r.closed || r.busy || !c.ok();
  }

  function control(r, btn, ok) {
    r.controls.push({btn, ok: ok || (() => true)});
    return btn;
  }

  function noteOf(r) {
    return r.ta.value.trim() ? r.ta.value : undefined;
  }

  function isBare(r) {
    return String(r.id).startsWith("A:");
  }

  // shown on an open bare row whose session has asked something new since the human opened it
  function versionNotice(r) {
    return isBare(r) && r.shownSince !== undefined && r.item.since !== r.shownSince
      ? "The session has asked something new since you opened this (see the summary above). " +
        "Your text is kept; read the new question before you send."
      : "";
  }

  function changedSinceShown(e) {
    return e.status === 409 && (e.body || {}).error === "item changed since shown";
  }

  async function sendReply(r, body, err, done, onSent) {
    showErr(err, "");
    if (body.kind === "text" && !(body.text || "").trim()) {
      showErr(err, "Type a reply first.");
      return;
    }
    const sent = r.ta.value;
    // a bare item's reply is bound to the version the human opened; the server refuses it if the session
    // has asked something new since
    if (isBare(r)) body = {...body, since: r.shownSince};
    r.busy = true;
    updateControls(r);
    try {
      await api("POST", "/api/items/" + enc(r.id) + "/reply", body);
      if (r.ta.value === sent) r.ta.value = ""; // only on success, and only if nothing more was typed since
      if (onSent) onSent();
      toast(done + "; the Overseer will be woken", "good");
      r.stale = true;
      refresh();
    } catch (e) {
      if (isBare(r) && changedSinceShown(e)) {
        r.shownSince = r.item.since; // the human now sees the new question; the next send answers it
        showErr(err, "The session asked something new since you opened this. Read the question above, then send again.");
        return;
      }
      showErr(err, e.message);
    } finally {
      r.busy = false;
      updateControls(r);
    }
  }

  // A button that needs a second click within a few seconds: the first only arms it, visibly.
  function confirmButton(label, armedLabel, cls, act) {
    let timer = null;
    const disarm = () => {
      clearTimeout(timer);
      b.classList.remove("armed");
      b.textContent = label;
    };
    const b = button(label, cls, () => {
      if (!b.classList.contains("armed")) {
        b.classList.add("armed");
        b.textContent = armedLabel;
        timer = setTimeout(disarm, 6000);
        return;
      }
      disarm();
      act();
    });
    return b;
  }

  // Options are selected first (one at a time), then sent with Send choice: the Overseer may act on an
  // answer at once, so a misclick must not send.
  function buildOptions(r) {
    const d = r.data, err = errEl();
    const box = el("div", {class: "options"}, el("h4", null, "Choose one, then send"));
    const buttons = [];
    r.selected = null;
    const select = (label) => {
      r.selected = r.selected === label ? null : label;
      for (const [b, l] of buttons) {
        b.classList.toggle("selected", l === r.selected);
        b.setAttribute("aria-pressed", String(l === r.selected));
      }
      updateControls(r);
    };
    for (const o of d.options) {
      const rec = d.recommended != null && o.label === d.recommended;
      const b = el("button", {type: "button", class: "option" + (rec ? " rec" : ""), "aria-pressed": "false"},
        el("span", {class: "olabel"}, String(o.label)), el("span", {class: "otext"}, String(o.text)),
        rec ? el("span", {class: "badge good"}, "recommended") : null,
        el("span", {class: "badge sel"}, "✓ selected"));
      b.addEventListener("click", () => select(o.label));
      buttons.push([b, o.label]);
      // Text inside a <button> can't be selected, so each option gets a copy button beside it.
      box.append(el("div", {class: "optrow"}, control(r, b, () => !r.data.tampered), copyButton(String(o.text))));
    }
    if (d.recommended && d.recommended_why) {
      box.append(el("p", {class: "why"}, el("strong", null, "Why " + d.recommended + ": "), ...refNodes(String(d.recommended_why))));
    }
    const send = button("Send choice", "primary", () => {
      const label = r.selected;
      sendReply(r, {kind: "option", option: label, text: noteOf(r)}, err, "Chose " + label,
        () => { if (r.selected === label) select(label); });
    });
    box.append(el("div", {class: "actions"}, control(r, send, () => r.selected != null && !r.data.tampered),
      el("span", {class: "hint"}, "the note box below goes with it"), err));
    return box;
  }

  function buildReplyBox(r) {
    const type = r.data.type, err = errEl();
    r.ta = el("textarea", {rows: "3", placeholder: PLACEHOLDER[type] || "A free-form reply to the Overseer"});
    if (r.keepText) { // text typed before the row was rebuilt for a different item
      r.ta.value = r.keepText;
      r.keepText = "";
    }
    // With an option selected, "Send reply" (or Cmd/Ctrl+Enter) sends the choice with this text as its note:
    // a text-only send used to drop the selection, so the answer arrived with no option attached.
    // On an item with options and none selected, a text-only send needs a second click: the recommended
    // option's badge can read as a selection, and a bare note then reaches the Overseer with no choice.
    const hasOptions = (r.data.options || []).length > 0;
    let armTimer = null;
    const disarm = () => { clearTimeout(armTimer); send.classList.remove("armed"); send.textContent = "Send reply"; };
    const send = button("Send reply", "primary", () => {
      if (r.selected != null) {
        disarm();
        sendReply(r, {kind: "option", option: r.selected, text: noteOf(r)}, err, "Chose " + r.selected);
        return;
      }
      if (hasOptions && !send.classList.contains("armed")) {
        send.classList.add("armed");
        send.textContent = "No option chosen: click again to send text only";
        armTimer = setTimeout(disarm, 6000);
        return;
      }
      disarm();
      sendReply(r, {kind: "text", text: r.ta.value}, err, "Reply sent");
    });
    r.ta.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) {
        ev.preventDefault();
        if (!send.disabled) send.click();
      }
    });
    const actions = el("div", {class: "actions"});
    // Ack and Veto act at once on the Overseer's side, so each needs a second, visible confirm click
    const ack = () => confirmButton("Ack", "Click again to ack", null,
      () => sendReply(r, {kind: "ack", text: noteOf(r)}, err, "Acked"));
    if (type === "veto") {
      actions.append(control(r, ack()));
      actions.append(control(r, confirmButton("Veto", "Click again to veto", "danger",
        () => sendReply(r, {kind: "veto", text: noteOf(r)}, err, "Vetoed"))));
    } else if (type === "notice") {
      actions.append(control(r, ack()));
    }
    actions.append(control(r, send), el("span", {class: "hint"}, "⌘/Ctrl+Enter sends"), err);
    return el("div", {class: "reply"}, r.ta, actions);
  }

  // ---------------------------------------------------------------- inbox: command steps

  function buildSteps(r) {
    const ol = el("ol", {class: "steps"});
    r.steps = r.data.commands.map((c, i) => {
      const st = {k: i + 1, runId: null, running: false, exit: null, timedOut: false, sent: false, es: null, lost: false};
      st.status = el("span", {class: "st"});
      st.run = button("Run", "primary", () => runStep(r, st));
      st.err = errEl();
      st.out = el("pre", {class: "output", hidden: true});
      st.note = el("textarea", {rows: "2", placeholder: "Optional note for the Overseer: what you saw, what to try next"});
      st.sendErr = errEl();
      st.sendBtn = button("Send to Overseer", null, () => sendRun(r, st));
      st.sendBox = el("div", {class: "sendbox", hidden: true},
        el("p", null, "This step failed. Send the output to the Overseer with an optional note. (Not sending still records the run; the Overseer just isn't woken.)"),
        st.note, el("div", {class: "actions"}, st.sendBtn, st.sendErr));
      control(r, st.run, () => canRun(r, st));
      control(r, st.sendBtn, () => st.runId != null && !st.sent && !st.running);
      ol.append(el("li", {class: "step"},
        el("div", {class: "step-head"}, el("span", {class: "stepno"}, "Step " + (i + 1)), st.status),
        el("pre", {class: "cmd"}, String(c.cmd || "")),
        c.expect ? el("p", {class: "expect"}, el("strong", null, "Expect: "), String(c.expect)) : null,
        c.why_human ? el("p", {class: "whyh"}, el("strong", null, "Why you: "), String(c.why_human)) : null,
        el("div", {class: "actions"}, st.run, st.err), st.out, st.sendBox));
      return st;
    });
    return el("div", {class: "commands"}, el("h4", null, "Run these in order"), ol);
  }

  const succeeded = (st) => st.runId != null && !st.running && st.exit === 0 && !st.timedOut;

  // only the first step that hasn't succeeded (so its predecessor has), and nothing running
  function canRun(r, st) {
    if (r.data.tampered || r.steps.some((s) => s.running)) return false;
    const next = r.steps.find((s) => !succeeded(s));
    return next === st;
  }

  function renderStep(st) {
    st.status.className = "st";
    if (st.runId == null) {
      st.status.textContent = "not run";
    } else if (st.running) {
      st.status.textContent = "running…";
      st.status.classList.add("s-warn");
    } else if (succeeded(st)) {
      st.status.textContent = "✓ exit 0" + (st.sent ? ", sent to the Overseer" : "");
      st.status.classList.add("s-good");
    } else {
      st.status.textContent = st.timedOut ? "✗ timed out" : st.exit == null ? "✗ did not finish" : "✗ exit " + st.exit;
      st.status.classList.add("s-bad");
      if (st.sent) st.status.textContent += ", sent to the Overseer";
    }
    st.run.textContent = st.runId != null && !st.running && !succeeded(st) ? "Run again" : "Run";
    st.sendBox.hidden = st.runId == null || st.running || succeeded(st) || st.sent;
  }

  // adopt what the server has recorded, unless this page is streaming the step live
  function syncSteps(r) {
    const runs = r.data.runs || {};
    for (const st of r.steps) {
      const run = runs[st.k];
      if (st.es || !run) {
        renderStep(st);
        continue;
      }
      if (st.runId == null || run.id > st.runId) {
        st.runId = run.id;
        st.out.textContent = run.output_tail || "";
        st.out.hidden = !st.out.textContent;
        st.running = run.finished == null;
        st.exit = run.exit_code;
        st.timedOut = false;
        st.sent = !!run.sent;
        if (st.running && !r.closed) attachStream(r, st, run.id);
      } else if (run.id === st.runId) {
        st.sent = st.sent || !!run.sent;
        if (run.finished != null && (st.running || st.lost)) {
          st.running = false;
          st.lost = false;
          st.exit = run.exit_code;
          st.out.textContent = run.output_tail || "";
          st.out.hidden = !st.out.textContent;
        }
      }
      renderStep(st);
    }
  }

  async function runStep(r, st) {
    showErr(st.err, "");
    showErr(st.sendErr, "");
    r.busy = true;
    updateControls(r);
    try {
      const res = await api("POST", "/api/items/" + enc(r.id) + "/run", {step: st.k});
      st.runId = res.run_id;
      st.exit = null;
      st.timedOut = false;
      st.sent = false;
      attachStream(r, st, res.run_id);
    } catch (e) {
      showErr(st.err, e.message);
    } finally {
      r.busy = false;
      renderStep(st);
      updateControls(r);
    }
  }

  function attachStream(r, st, runId) {
    if (st.es) st.es.close();
    st.out.textContent = "";
    st.out.hidden = false;
    st.running = true;
    st.lost = false;
    const es = new EventSource("/api/runs/" + runId + "/stream");
    st.es = es;
    r.streams.add(es);
    const finish = () => {
      es.close(); // or EventSource reconnects and replays the run
      r.streams.delete(es);
      if (st.es === es) st.es = null;
    };
    es.addEventListener("out", (ev) => {
      let chunk;
      try { chunk = JSON.parse(ev.data); } catch (_) { return; }
      const atEnd = st.out.scrollTop + st.out.clientHeight >= st.out.scrollHeight - 4;
      st.out.append(String(chunk));
      if (atEnd) st.out.scrollTop = st.out.scrollHeight;
    });
    es.addEventListener("done", (ev) => {
      let d = {};
      try { d = JSON.parse(ev.data) || {}; } catch (_) { /* keep defaults */ }
      finish();
      st.running = false;
      st.exit = d.exit_code;
      st.timedOut = !!d.timed_out;
      if (succeeded(st)) {
        st.sent = true; // the server sends a success to the Overseer itself
        toast("Step " + st.k + " succeeded; sent to the Overseer", "good");
      } else if (st.exit == null) {
        showErr(st.err, "This run never finished (the server restarted). Run the step again, or reply in text below.");
      }
      renderStep(st);
      updateControls(r);
      refresh();
    });
    es.addEventListener("error", () => {
      if (st.es !== es) return;
      finish();
      st.running = false;
      st.lost = true;
      showErr(st.err, "Lost the live output; the step may still be running. Collapse and reopen the item to check.");
      renderStep(st);
      updateControls(r);
    });
    renderStep(st);
  }

  async function sendRun(r, st) {
    showErr(st.sendErr, "");
    const note = st.note.value;
    r.busy = true;
    updateControls(r);
    try {
      await api("POST", "/api/runs/" + st.runId + "/send", {note});
      st.sent = true;
      if (st.note.value === note) st.note.value = "";
      toast("Step " + st.k + ": sent to the Overseer", "good");
      refresh();
    } catch (e) {
      let msg = e.message;
      if (e.status === 409 && /earlier server/.test(msg)) {
        msg = "This run is from an earlier server process, so it can't be sent. Its stored output is shown above; run the step again, or reply in text below.";
      }
      showErr(st.sendErr, msg);
    } finally {
      r.busy = false;
      renderStep(st);
      updateControls(r);
    }
  }

  // ---------------------------------------------------------------- inbox: lgtm

  function buildLgtm(r) {
    const lg = r.lg = {head: null, view: null, warnings: [], blockers: [], armed: false, approved: false,
      loading: false, summaryHead: null};
    lg.facts = el("div", {class: "facts"});
    lg.blockEl = el("ul", {class: "blockers", hidden: true});
    lg.warnEl = el("ul", {class: "warnings", hidden: true});
    lg.summary = el("div", {class: "lg-summary"});
    lg.confirm = el("p", {class: "confirm", hidden: true},
      "There are warnings above. Click “Approve anyway” to approve regardless.");
    lg.approve = control(r, button("Approve", "primary", () => approve(r)),
      () => !!lg.head && !lg.blockers.length && !lg.approved && !lg.loading && !r.data.tampered);
    lg.refresh = control(r, button("Refresh facts", null, () => loadLgtm(r)), () => !lg.loading);
    lg.err = errEl();
    lg.result = el("p", {class: "result", hidden: true});
    return el("div", {class: "lgtm"}, lg.facts, lg.blockEl, lg.warnEl, el("h4", null, "Summary"), lg.summary,
      lg.confirm, el("div", {class: "actions"}, lg.approve, lg.refresh, lg.err), lg.result);
  }

  async function loadLgtm(r, keepErr) {
    const lg = r.lg;
    lg.loading = true;
    lg.armed = false;
    renderArm(lg);
    if (!keepErr) showErr(lg.err, "");
    lg.facts.replaceChildren(spinner("Fetching the facts from GitHub…"));
    updateControls(r);
    try {
      const v = await api("GET", "/api/items/" + enc(r.id) + "/lgtm");
      lg.view = v.view || {};
      lg.head = v.head; // the full SHA: approve sends it back and is refused if the PR moved since
      lg.warnings = v.warnings || [];
      lg.blockers = v.blockers || [];
      renderFacts(lg);
    } catch (e) {
      lg.head = null;
      lg.facts.replaceChildren(el("p", {class: "err"}, "Could not fetch the facts: " + e.message));
    } finally {
      lg.loading = false;
      renderLists(lg);
      updateControls(r);
    }
    if (lg.head && lg.summaryHead !== lg.head) loadSummary(r);
  }

  async function loadSummary(r) {
    const lg = r.lg, head = lg.head;
    lg.summaryHead = head;
    lg.summary.replaceChildren(spinner("Asking Claude for a summary (this can take a minute)…"));
    try {
      const s = await api("GET", "/api/items/" + enc(r.id) + "/lgtm/summary");
      if (lg.summaryHead !== head) return;
      const text = String(s.summary || "");
      if (text.startsWith("(claude failed:")) lg.summaryHead = null; // Refresh facts tries again
      lg.summary.replaceChildren(el("pre", {class: "summary-text"}, text));
    } catch (e) {
      if (lg.summaryHead !== head) return;
      lg.summaryHead = null;
      lg.summary.replaceChildren(el("p", {class: "err"}, "The summary failed: " + e.message + " (Refresh facts tries again.)"));
    }
  }

  function renderFacts(lg) {
    const v = lg.view, ck = v.checks || {};
    const title = el("p", {class: "pr-title"});
    const link = /^https:\/\/github\.com\//.test(String(v.url || "")) ? el("a", {href: v.url, target: "_blank", rel: "noopener noreferrer"}) : el("span");
    link.textContent = "#" + v.number + " " + (v.title || "");
    title.append(link, " ", el("span", {class: "muted"}, "by "), el("span", {class: "author"}, String(v.author || "")),
      el("span", {class: "muted"}, "   +" + v.additions + "/−" + v.deletions + ", " + v.changed_files + " files"));
    const line = (...kids) => el("p", {class: "fact"}, ...kids);
    const facts = [title,
      line("state " + v.state + (v.draft ? " (draft)" : "") + " · mergeable " + v.mergeable + " · " + v.merge_state +
        (v.review_decision ? " · review " + v.review_decision : "")),
      line(el("span", {class: ck.failing ? "s-bad" : "s-good"}, "checks " + ck.passing + " pass · " + ck.failing + " fail"),
        " · " + ck.pending_count + " pending",
        (ck.fail || []).length ? el("span", {class: "s-bad"}, "   failing: " + ck.fail.join(", ")) : null),
      line("unresolved threads " + v.unresolved + " · labels " + ((v.labels || []).join(", ") || "none")),
      line("head " + v.head + " · " + (v.approved_at_head ? "you approved at head ✓" :
        v.approved_earlier ? "you approved an earlier commit" : "not approved by you") +
        " · pending review " + (v.pending ? "at " + v.pending.commit + " ✓" : "none")),
    ];
    if (v.since) {
      const s = v.since;
      facts.push(line(el("span", {class: "s-warn"}, s.ahead + " commit(s) pushed after the minder's draft:")));
      const ul = el("ul", {class: "since"});
      for (const c of s.commits || []) ul.append(el("li", null, String(c)));
      if ((s.files || []).length) ul.append(el("li", {class: "muted"}, "files: " + s.files.join(", ")));
      facts.push(ul);
    }
    lg.facts.replaceChildren(...facts);
  }

  function renderLists(lg) {
    lg.blockEl.replaceChildren(...lg.blockers.map((b) => el("li", null, "⛔ Can't approve: " + b)));
    lg.blockEl.hidden = !lg.blockers.length;
    lg.warnEl.replaceChildren(...lg.warnings.map((w) => el("li", null, "⚠ " + w)));
    lg.warnEl.hidden = !lg.warnings.length;
  }

  function renderArm(lg) {
    lg.approve.textContent = lg.approved ? "Approved" : lg.armed ? "Approve anyway" : "Approve";
    lg.approve.classList.toggle("danger", lg.armed);
    lg.approve.classList.toggle("primary", !lg.armed);
    lg.confirm.hidden = !lg.armed;
  }

  async function approve(r) {
    const lg = r.lg;
    showErr(lg.err, "");
    if (lg.warnings.length && !lg.armed) { // a second click confirms, like pr-lgtm's y/N
      lg.armed = true;
      renderArm(lg);
      return;
    }
    r.busy = true;
    updateControls(r);
    try {
      const body = {confirm: lg.armed, head: lg.head};
      if (isBare(r)) body.since = r.shownSince;
      const note = r.ta ? noteOf(r) : undefined; // the note box goes with the approval, as with a decision's choice
      if (note !== undefined) body.note = note;
      const res = await api("POST", "/api/items/" + enc(r.id) + "/approve", body);
      lg.approved = true;
      lg.armed = false;
      if (note !== undefined && res.recorded && r.ta.value === note) r.ta.value = "";
      lg.result.hidden = false;
      if (res.recorded) {
        lg.result.className = "result good";
        lg.result.textContent = "Approved on GitHub: " + res.text + ". The Overseer will be woken.";
        toast("Approved #" + r.data.pr, "good");
      } else {
        lg.result.className = "result warn";
        lg.result.textContent = "The PR WAS approved on GitHub (" + res.text + "), but the item " +
          (res.reason || "changed") + " meanwhile, so the approval was not recorded in the inbox.";
        toast("#" + r.data.pr + " was approved on GitHub, but not recorded in the inbox (" + (res.reason || "item changed") + ")", "warn", 12000);
      }
      refresh();
    } catch (e) {
      const b = e.body || {};
      if (isBare(r) && changedSinceShown(e)) {
        r.shownSince = r.item.since;
        lg.armed = false;
        renderArm(lg);
        showErr(lg.err, "This item changed since you opened it. Read it above, then approve again. Nothing was approved.");
      } else if (e.status === 409 && b.error === "PR changed since shown") {
        showErr(lg.err, "The PR changed since you looked. The fresh facts are above; review them, then approve again.");
        r.busy = false;
        await loadLgtm(r, true);
      } else if (e.status === 409 && b.blockers) {
        lg.blockers = b.blockers;
        lg.armed = false;
        renderLists(lg);
        showErr(lg.err, "This PR can't be approved; see above.");
      } else if (e.status === 409 && b.needs_confirm) {
        lg.warnings = b.warnings || [];
        lg.armed = true;
        renderLists(lg);
        showErr(lg.err, "There are warnings now. Read them, then click “Approve anyway” to go ahead.");
      } else {
        showErr(lg.err, e.message);
      }
    } finally {
      r.busy = false;
      renderArm(lg);
      updateControls(r);
    }
  }

  // ---------------------------------------------------------------- inbox: header and banners

  function renderStatus(ov, wake) {
    const s = $("#status");
    s.replaceChildren();
    if (ov.last_tick) {
      const t = tsEl(ov.last_tick, null, "tick");
      t.dataset.stale = "30";
      s.append("Overseer last tick ", t);
      if (ov.tick != null) s.append(" (#" + ov.tick + ")");
    } else {
      s.append("Overseer has not ticked yet");
    }
    if (ov.next_wake) s.append(" · next wake ", tsEl(ov.next_wake));
    if (wake.ts) {
      s.append(" · last woken by " + wake.path + " ", tsEl(new Date(wake.ts * 1000).toISOString()));
      if (wake.ok === false) s.append(el("span", {class: "s-bad"}, " (failed" + (wake.error ? ": " + wake.error : "") + ")"));
    } else {
      s.append(" · not woken by this server yet");
    }
    tickAges(s);
    $("#unwoken").hidden = !wake.unwoken;
    $("#unwoken-detail").textContent = wake.unwoken
      ? "Both inject and tmux failed" + (wake.error ? " (" + wake.error + ")" : "") + ". Your replies are stored; nudge the Overseer by hand."
      : "";
  }

  function setConn(msg) {
    const c = $("#conn");
    c.hidden = !msg;
    c.textContent = msg || "";
  }

  let loginPoll = null;

  function loggedOut() {
    if (!booted) {
      location.replace("/login");
      return;
    }
    $("#loggedout").hidden = false;
    if (loginPoll) return;
    loginPoll = setInterval(async () => {
      try {
        const res = await fetchSessionQuietly();
        if (!res) return;
        csrf = res.csrf;
        clearInterval(loginPoll);
        loginPoll = null;
        $("#loggedout").hidden = true;
        startEvents();
        refresh();
      } catch (_) { /* still logged out */ }
    }, 5000);
  }

  // GET only, so it needs no CSRF token; doesn't re-enter loggedOut()
  async function fetchSessionQuietly() {
    const res = await fetch("/api/session", {credentials: "same-origin"});
    return res.ok ? res.json() : null;
  }

  // ---------------------------------------------------------------- inbox: live updates

  let events = null;

  function startEvents() {
    if (events) events.close();
    const es = events = new EventSource("/api/events");
    let broken = false;
    es.addEventListener("rev", () => refresh());
    es.addEventListener("open", () => {
      if (broken) {
        setConn(null);
        refresh(); // catch up on anything missed while disconnected
      }
      broken = false;
    });
    es.addEventListener("error", () => {
      broken = true;
      setConn("Live updates interrupted; reconnecting…");
      if (es.readyState === EventSource.CLOSED) { // a non-200 (e.g. logged out) ends it for good
        fetchSessionQuietly().then((s) => {
          if (!s) loggedOut();
          else setTimeout(() => { if (events === es) startEvents(); }, 3000);
        }, () => setTimeout(() => { if (events === es) startEvents(); }, 3000));
      }
    });
  }

  async function boot() {
    try {
      await loadSession();
    } catch (e) {
      if (e.status !== 401) setConn("Could not reach the server: " + e.message);
      return;
    }
    booted = true;
    await refresh();
    startEvents();
    setInterval(() => tickAges(), 15000);
  }

  if ($("#login-form")) bootLogin();
  else if ($("#waiting")) boot();
})();
