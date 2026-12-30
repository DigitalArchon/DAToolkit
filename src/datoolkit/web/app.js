"use strict";
/* DAToolkit frontend. The AI never reaches a terminal from here except through the
   technician clicking Run/Insert on a queue item. */

// ------------------------------------------------------------------ token & helpers

// In the app window the server reaches GTK for the clipboard and the Save dialog (see app.Desktop).
const DESKTOP = (() => {
  const fromUrl = new URLSearchParams(location.search).get("desktop") === "1";
  try {
    if (fromUrl) sessionStorage.setItem("dat-desktop", "1");
    return fromUrl || sessionStorage.getItem("dat-desktop") === "1";
  } catch { return fromUrl; }
})();

// The window's token: given in the app window's address (?t=, which no command line shows), or in
// the fragment of the address printed to open by hand (#t=); in a browser the app opened, exchanged
// once for the one-time code its address carries (#c=: what a browser is opened with is on its
// command line, for every user of this computer to read; app.browser_opener). Kept for this tab,
// and the address cleared of all of them. (DA Vibe Manager's, Nov 2026.)
const LAUNCH = /(?:^#|&)c=([\w-]+)/.exec(location.hash || "")?.[1] || null;
let TOKEN = (() => {
  const fromUrl = new URLSearchParams(location.search).get("t") || new URLSearchParams((location.hash || "").slice(1)).get("t");
  try {
    if (fromUrl) sessionStorage.setItem("dat-token", fromUrl);
    const t = fromUrl || sessionStorage.getItem("dat-token");
    history.replaceState(null, "", "/");
    return t;
  } catch { return fromUrl; }
})();

async function launchToken(code) {
  const res = await fetch("/api/launch", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }) });
  let data = {};
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok || !data.token) throw new Error(data.error || data.detail || `${res.status} ${res.statusText}`);
  try { sessionStorage.setItem("dat-token", data.token); } catch { /* kept for this page only */ }
  return data.token;
}

const S = {
  state: null,
  terms: {},          // sid -> {term, fit, host, ws, markers: Map(num -> IMarker)}
  rdps: {},           // sid -> {client, keyboard, host, view, state, clipboard, typedOk}
  wins: {},           // sid -> {host, preview, status, copiedOk} (window sessions)
  activeSid: null,
  streaming: null,    // {text, reasoning, model, tier}
  promptModals: {},   // prompt id -> modal
  rows: new Map(),    // queue num -> row element
  tabs: new Map(),    // session id -> its tab
  stream: null,       // the bubble of the reply being written, and its parts (streamView)
  running: new Set(), // queue nums being run (runItem)
  cardEdits: {},      // "search:<id>" / "research:<id>" -> what the technician typed into the card
  chatHistory: [],    // messages typed by the technician this session (up-arrow recall)
  histIdx: -1,
  histDraft: "",
};

// The page's own elements, found once, as this script starts: before anything a model, a web page,
// a host or a phone wrote is on the page. A lookup by id is answered from here, so an element that
// came later with the same id (none should: md() makes none) could never stand in for the chat
// box, the queue or the dialogs. $("#chat-input") is one of them and $("#chat-strip .unread") is
// looked for inside one; $(selector, root) looks inside an element the caller holds. Nothing is
// looked for across the whole page, where the chat comes before most of what is the page's own.
// (Until Nov 2026 a lookup was document.querySelector, which a reply's <textarea id="chat-input">
// answered first.)
const FIXED = new Map([...document.querySelectorAll("[id]")].map((el) => [el.id, el]));
function $(sel, root) {
  if (root) return root.querySelector(sel);
  const m = /^#([\w-]+)(?:\s+(\S.*))?$/.exec(sel);
  if (!m) throw new Error(`$(${JSON.stringify(sel)}): a lookup with no element to look in starts from one of the page's own, by id`);
  const el = FIXED.get(m[1]) || null;
  return el && m[2] ? el.querySelector(m[2]) : el;
}

// Text only: an element's HTML is written in one place, rendered(), from md().
function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

// Something that acts on a click and isn't one of the browser's own buttons: Tab reaches it, and
// Enter or Space presses it as they press a button. (Until Nov 2026 such things were for the
// mouse only: a session's tab, the reviewer's line.)
function pressable(el, role = "button") {
  el.setAttribute("tabindex", "0");
  el.setAttribute("role", role);
  el.addEventListener("keydown", (e) => {
    if (e.target !== el || (e.key !== "Enter" && e.key !== " ")) return;     // not a key for a button inside it
    e.preventDefault();
    el.click();
  });
  return el;
}

// Element.append writes null as the text "null"; this skips empty children, as h() does.
function add(el, ...children) {
  for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) el.append(c);
  return el;
}

async function api(method, path, body) {
  let res;
  try {
    res = await fetch(path, {
      method,
      headers: { "X-Token": TOKEN, "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    // no answer at all: said in the technician's words, not the browser's ("Failed to fetch")
    const err = new Error("DA Toolkit didn't answer: the connection to it is lost, so this may not have been done.");
    err.unreachable = true;
    throw err;
  }
  let data = {};
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok) {
    const err = new Error(data.error || data.detail || `${res.status} ${res.statusText}`);
    err.commands = Array.isArray(data.commands) ? data.commands : [];
    err.status = res.status;
    throw err;
  }
  return data;
}

// A toast goes by itself after `ms`, or at once with its ×. An error is announced to a screen
// reader as an alert, the others when it is next idle (the list is aria-live).
function toast(text, kind = "info", ms = 6000) {
  const el = h("div", { class: `toast ${kind}`, role: kind === "error" ? "alert" : null },
    h("span", { class: "toast-text" }, text),
    h("button", { type: "button", class: "dismiss", title: "Dismiss", "aria-label": "Dismiss this message", onclick: () => el.remove() }, "×"));
  $("#toasts").append(el);
  setTimeout(() => el.remove(), ms);
}

// An action that needs a case, tried without one, offers to start one; an error that comes
// with commands to fix it stays up, so they can be copied.
function showError(e) {
  if (e.message === "Start a case first." && !S.state?.case) openCaseModal(false, e.message);
  else if (e.commands?.length) fixModal(e.message, e.commands);
  else toast(e.message, "error");
}

async function guarded(fn) {
  try { return await fn(); } catch (e) { showError(e); }
}

// AI output is untrusted (it can be steered by prompt injection in command output), and so is what
// a research report quotes from the web and what a phone sends: it is Markdown, never HTML. Two
// layers hold it to that, each enough alone.
//
// The first is the Markdown renderer. HTML written in the text is not read as HTML at all (marked's
// two tokenizers for it are off, and a token of that kind would be written out escaped), so
// "<your-domain>" shows as typed and no element comes from the text: only the ones Markdown itself
// stands for. A link is made for an http(s) or mailto address and for nothing else, an image is
// shown as a link to it (nothing is loaded from elsewhere), a task list's box is a character.
// (Until Nov 2026 marked passed HTML through: "<your-domain>" vanished, and a reply's
// <textarea id="chat-input"> was an element of the page.)
const escapeHtml = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
  .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
const LINKABLE = /^(?:https?|mailto):/i;
const MARKDOWN = new marked.Marked({
  breaks: true,
  tokenizer: { html() { return undefined; }, tag() { return undefined; } },
  renderer: {
    html(token) { return escapeHtml(token.raw ?? token.text); },
    link(token) {
      const text = this.parser.parseInline(token.tokens);
      if (!LINKABLE.test(String(token.href ?? "").trim())) return text;
      return `<a href="${escapeHtml(token.href)}"${token.title ? ` title="${escapeHtml(token.title)}"` : ""}>${text}</a>`;
    },
    image(token) {
      const text = escapeHtml(token.text || token.href);
      return LINKABLE.test(String(token.href ?? "").trim()) ? `<a href="${escapeHtml(token.href)}">${text}</a>` : text;
    },
    checkbox(token) { return token.checked ? "☑" : "☐"; },
  },
});

// The second is DOMPurify, over what the renderer wrote: the elements and attributes Markdown
// stands for and no others. No id, class or name (the page finds and styles its own by those), no
// data-* (the page's own marks), no form controls or dialogs, nothing that loads a remote
// resource; links are http(s) or mailto and open outside. The lists of what is forbidden stand
// behind the lists of what is allowed, should those ever grow.
const MD_OPTS = {
  ALLOWED_TAGS: ["p", "br", "hr", "strong", "em", "del", "code", "pre", "blockquote", "ul", "ol", "li",
    "h1", "h2", "h3", "h4", "h5", "h6", "table", "thead", "tbody", "tr", "th", "td", "a"],
  ALLOWED_ATTR: ["href", "title", "start", "align"],
  ALLOW_DATA_ATTR: false,
  ALLOW_ARIA_ATTR: false,
  FORBID_TAGS: ["img", "picture", "source", "svg", "math", "video", "audio", "iframe", "object", "embed", "form", "input", "button", "style", "link", "meta", "base",
    "textarea", "select", "option", "optgroup", "datalist", "dialog", "label", "fieldset", "legend", "output", "marquee", "map", "area", "template", "slot"],
  FORBID_ATTR: ["style", "srcset", "poster", "background", "ping", "formaction",
    "id", "class", "name", "for", "form", "hidden", "slot", "is", "tabindex", "contenteditable", "draggable", "popover", "inert", "role"],
  ALLOWED_URI_REGEXP: LINKABLE,
  // with a URI pattern of its own, DOMPurify checks every attribute not marked URI-safe against
  // it: numbered steps split by code blocks would all start at 1, table columns lose alignment
  ADD_URI_SAFE_ATTR: ["start", "align"],
};
DOMPurify.addHook("afterSanitizeAttributes", (node) => {
  if (node.tagName === "A") {
    node.setAttribute("target", "_blank"); node.setAttribute("rel", "noopener noreferrer");
    markInsecure(node);
  }
});

// A link over plain http to anywhere but this computer, its own network or a Tor onion service
// opens a page anyone on the way can read and change: it is marked "⚠ not secure" where it is
// shown (a[data-insecure]: the words are the stylesheet's, so copying and Find leave them out),
// its title is the warning, and it opens only after asking (confirmInsecure). Judged from the
// address the link really has, read as the browser reads it, so link text that says https:// over
// an http:// address is marked all the same; nothing shown can make a mark or take one away.
// (DA Assistant's linkwarning and netguard.insecure_link, Nov 2026.)
const INSECURE_TIP = "Not secure: this address uses plain http, so the page isn't encrypted. Anyone between you and the site can read it, or change it on its way.";
const LOCAL_V4 = [[127, 0, 8], [10, 0, 8], [172, 16, 12], [192, 168, 16], [169, 254, 16]];

function ipv6Words(text) {
  // eight 16-bit words of an IPv6 address as a URL's host has it (brackets off), or null
  const tail = text.match(/(\d+)\.(\d+)\.(\d+)\.(\d+)$/);
  if (tail) text = text.slice(0, -tail[0].length) + ((+tail[1] << 8) | +tail[2]).toString(16) + ":" + ((+tail[3] << 8) | +tail[4]).toString(16);
  const halves = text.split("::");
  if (halves.length > 2) return null;
  const part = (s) => (s ? s.split(":") : []);
  const head = part(halves[0]), rest = halves.length === 2 ? part(halves[1]) : [];
  const words = halves.length === 2 ? [...head, ...Array(8 - head.length - rest.length).fill("0"), ...rest] : head;
  if (words.length !== 8 || !words.every((w) => /^[0-9a-f]{1,4}$/i.test(w))) return null;
  return words.map((w) => parseInt(w, 16));
}

function isLocalHost(host) {
  host = String(host || "").toLowerCase().replace(/\.$/, "");
  if (host === "localhost" || host.endsWith(".localhost") || host.endsWith(".local")) return true;
  const v4 = host.match(/^(\d+)\.(\d+)\.(\d+)\.(\d+)$/);
  const num = (a) => ((a[0] << 24) | (a[1] << 16) | (a[2] << 8) | a[3]) >>> 0;
  const inV4 = (a) => LOCAL_V4.some(([x, y, bits]) => {
    const mask = (~0 << (32 - bits)) >>> 0;
    return ((num(a) & mask) >>> 0) === ((num([x, y, 0, 0]) & mask) >>> 0);
  });
  if (v4) return inV4(v4.slice(1).map(Number));
  if (!host.startsWith("[") || !host.endsWith("]")) return false;
  const w = ipv6Words(host.slice(1, -1));
  if (!w) return false;
  if (w.slice(0, 5).every((x) => x === 0) && w[5] === 0xffff) return inV4([w[6] >> 8, w[6] & 255, w[7] >> 8, w[7] & 255]);
  return (w.slice(0, 7).every((x) => x === 0) && w[7] === 1) || (w[0] & 0xffc0) === 0xfe80 || (w[0] & 0xfe00) === 0xfc00;
}

// This computer itself (127.0.0.0/8, ::1, localhost names): what goes there over plain http never
// leaves it, where any other local address is another machine (netguard.is_loopback).
function isLoopbackHost(host) {
  host = String(host || "").toLowerCase();
  if (/\.$/.test(host) && /^[\d.]+$|^\[/.test(host.slice(0, -1))) return false;
  host = host.replace(/\.$/, "");
  if (host === "localhost" || host.endsWith(".localhost")) return true;
  if (/^127\.\d+\.\d+\.\d+$/.test(host)) return true;
  if (!host.startsWith("[") || !host.endsWith("]")) return false;
  const w = ipv6Words(host.slice(1, -1));
  if (!w) return false;
  if (w.slice(0, 5).every((x) => x === 0) && w[5] === 0xffff) return (w[6] >> 8) === 127;
  return w.slice(0, 7).every((x) => x === 0) && w[7] === 1;
}
// Plain http to another machine on the local network (netguard.in_the_clear): a key sent there can
// be read by anyone on that network, so it is asked about first, No the default.
function inTheClear(u) {
  try {
    const x = new URL(String(u ?? "").trim());
    return x.protocol === "http:" && isLocalHost(x.hostname) && !isLoopbackHost(x.hostname);
  } catch { return false; }
}

function insecureLink(url) {
  // what a browser takes off both ends of an address, and out of it anywhere (WHATWG URL parsing)
  const text = String(url ?? "").replace(/^[\x00-\x20]+|[\x00-\x20]+$/g, "");
  if (!/^http:/i.test(text.replace(/[\t\n\r]/g, ""))) return false;
  let host;
  try { host = new URL(text).hostname; } catch { return true; }     // can't be judged: taken for elsewhere
  return !(isLocalHost(host) || /\.onion$/i.test(host.replace(/\.$/, "")));
}

function markInsecure(a) {
  a.removeAttribute("data-insecure");                       // never one the page brought
  if (insecureLink(a.getAttribute("href"))) {
    a.setAttribute("data-insecure", "");
    a.setAttribute("title", INSECURE_TIP);
  }
  return a;
}

// Asked before a link that isn't secure opens, naming the address in full: what it really opens,
// whatever its text said. Cancel is the default (it has the focus) and Escape's answer.
function confirmInsecure(url) {
  return new Promise((resolve) => {
    let result = false;
    const { box } = modal({
      title: "Open a link that isn't secure?",
      body: h("div", {}, h("div", { class: "insecure-address" }, url),
        h("p", {}, "This address uses plain http, so the page isn't encrypted: anyone between you and the site can read it or change it before it reaches you.")),
      buttons: [{ label: "Cancel" }, { label: "Open anyway", kind: "danger", onClick: () => { result = true; } }],
      onClose: () => resolve(result),
    });
    setTimeout(() => box.querySelector(".buttons button")?.focus(), 40);
  });
}

// The link the technician said to open anyway is one the page made for that click, known by being
// in this set: nothing written on an element says so, so no link can come confirmed already.
// (Until Nov 2026 the mark was a data-confirmed attribute, which a reply's own link could carry.)
const confirmedLinks = new WeakSet();
function openConfirmed(url) {
  const a = h("a", { href: url, target: "_blank", rel: "noopener noreferrer" });
  confirmedLinks.add(a);
  document.body.append(a);
  a.click();
  a.remove();
}

function onLinkActivated(ev) {
  if (ev.type === "auxclick" && ev.button !== 1) return;          // a middle click opens a link too
  const a = ev.target?.closest?.("a[href]");
  const href = a?.getAttribute("href");
  if (!a || confirmedLinks.has(a) || !insecureLink(href)) return;
  ev.preventDefault();
  ev.stopPropagation();
  let url = href;
  try { url = new URL(href.trim()).href; } catch { /* named as written */ }
  confirmInsecure(url).then((yes) => { if (yes) openConfirmed(url); });
}
document.addEventListener("click", onLinkActivated, true);
document.addEventListener("auxclick", onLinkActivated, true);

// A file or a link dropped on the app window would replace this page with it (WebKitGTK loads what
// is dropped, in place, and pywebview lets it). Nothing here takes a dropped file, so a drop is
// cancelled, but for text dropped into a field, which goes in as text. (Nor may a file:// page read
// other files in the app window: app.harden_window.)
function cancelDrop(ev) {
  const field = ev.target?.closest?.("input, textarea, [contenteditable]:not([contenteditable='false'])");
  const files = [...(ev.dataTransfer?.types || [])].includes("Files");
  if (field && !files) return;
  ev.preventDefault();
  if (ev.dataTransfer) ev.dataTransfer.dropEffect = "none";
}
document.addEventListener("dragover", cancelDrop, true);
document.addEventListener("drop", cancelDrop, true);

// A link to a page the model, a search or a provider named: http(s) only (md() holds rendered
// replies to that rule too), anything else is shown as text; one that isn't secure is marked.
function extLink(url, text, attrs = {}) {
  return /^https?:\/\//i.test(url || "") ? markInsecure(h("a", { href: url, target: "_blank", rel: "noopener noreferrer", ...attrs }, text))
    : h("span", { title: url || "" }, text);
}

function md(text) {
  return DOMPurify.sanitize(MARKDOWN.parse(String(text || "")), MD_OPTS);
}

// Text a model, a web page, a host or a phone wrote, shown as the Markdown it is: the one place
// on the page where HTML is given to an element, and all of it is md()'s. Everything else such
// text reaches is a text node.
function rendered(text, cls = "body") {
  const el = h("div", { class: cls });
  el.innerHTML = md(text);
  return el;
}

// Throws when nothing was copied, so no caller says "copied", or marks a command run, over a
// clipboard that still holds what was there before. (Until Nov 2026 a failure went unsaid.)
async function clipWrite(text) {
  if (DESKTOP) {
    try { await api("POST", "/api/desktop/clipboard", { text }); return; } catch { /* the browser's own ways, below */ }
  }
  try { await navigator.clipboard.writeText(text); return; } catch { /* not allowed here, or an older browser: the old way */ }
  const had = document.activeElement;
  const ta = h("textarea", { value: text, tabindex: -1, "aria-hidden": "true", style: "position:fixed;left:-9999px;top:0" });
  (MODALS.at(-1)?.box || document.body).append(ta);       // inside an open dialog, which holds the focus
  ta.focus();
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { /* not copied */ }
  ta.remove();
  had?.focus?.();
  if (!ok) throw new Error("Nothing was copied: the clipboard couldn't be written to. Select the text and copy it by hand.");
}

async function clipRead() {
  if (DESKTOP) return (await api("GET", "/api/desktop/clipboard")).text || "";
  return await navigator.clipboard.readText();
}

// ------------------------------------------------------------------ modals

// Dialogs stack, the newest on top. The top one is a dialog to a screen reader (role, aria-modal,
// its title as its name) and holds the keyboard: Tab goes round inside it, focus that lands
// elsewhere comes back, Escape reaches it wherever the focus is, and when it closes the focus
// returns to what had it before (the button that opened it, or the dialog under it).
//
// guard: the dialog is a form. Once something in it was typed or changed (but for fields marked
// data-no-guard: a filter, a control that saves itself), Escape and a click outside it ask before
// closing, since that would discard it; its own buttons close as they always did. saved() says
// the edits so far are saved, mayDiscard() asks the same question for another way out.
// quiet: the dialog came by itself while the technician was typing (justTyped), so no field or
// button of it is given the focus: the next keys go nowhere until they click or press Tab.
// (Until Nov 2026 a dialog was a plain <div>: Tab left it for the page behind, Escape reached it
// only with the focus inside, and a click on the backdrop closed a half-filled form unasked.)
const MODALS = [];              // the open dialogs, the top one last
let lastKeyAt = -Infinity;      // when a key was last pressed anywhere on the page (performance.now())
const justTyped = () => performance.now() - lastKeyAt < 1500;

function focusables(box) {
  return [...box.querySelectorAll("a[href], button, input, select, textarea, summary, [tabindex]")].filter((el) =>
    !el.disabled && el.getAttribute("tabindex") !== "-1" && el.type !== "hidden" && !el.closest(".hidden") && el.offsetParent !== null);
}

function dialogKeys(e) {
  lastKeyAt = performance.now();
  const top = MODALS.at(-1);
  if (!top) return;
  if (e.key === "Escape") {
    e.preventDefault();
    top.dismiss();
  } else if (e.key === "Tab") {
    const all = focusables(top.box), at = document.activeElement;
    const to = !all.length ? top.box : !top.box.contains(at) ? (e.shiftKey ? all.at(-1) : all[0])
      : e.shiftKey && (at === all[0] || at === top.box) ? all.at(-1) : !e.shiftKey && at === all.at(-1) ? all[0] : null;
    if (to) { e.preventDefault(); to.focus(); }
  }
}
document.addEventListener("keydown", dialogKeys, true);
document.addEventListener("focusin", (e) => {
  const top = MODALS.at(-1);
  if (top && e.target instanceof Element && !top.box.contains(e.target) && !$("#toasts").contains(e.target)) top.box.focus();
});

function modal({ title, body, buttons = [], wide = false, onClose, dismissable = true, guard = false, quiet = false }) {
  const root = $("#modal-root");
  const opener = document.activeElement;
  const box = h("div", { class: `modal${wide ? " wide" : ""}`, tabindex: -1, role: "dialog", "aria-modal": "true", "aria-label": title });
  const overlay = h("div", { class: "overlay" }, box);
  const m = { box, edited: false, closed: false, asking: false };
  const close = () => {
    if (m.closed) return;
    m.closed = true;
    overlay.remove();
    MODALS.splice(MODALS.indexOf(m), 1);
    const back = opener?.isConnected && opener !== document.body ? opener : MODALS.at(-1)?.box;
    back?.focus?.();
    onClose?.();
  };
  const mayDiscard = async () => {
    if (!guard || !m.edited) return true;
    if (m.asking) return false;
    m.asking = true;
    try {
      return await confirmModal("Close without saving?", "What you typed or changed here hasn't been saved or sent. Closing discards it.", "Discard it", "danger");
    } finally {
      m.asking = false;
    }
  };
  m.dismiss = async () => { if (dismissable && await mayDiscard()) close(); };
  if (guard) {
    const edit = (e) => { if (!e.target.closest?.("[data-no-guard]")) m.edited = true; };
    box.addEventListener("input", edit);
    box.addEventListener("change", edit);
  }
  const content = h("div", { class: "content" }, body);
  const btnBar = h("div", { class: "buttons" });
  for (const b of buttons) {
    const btn = h("button", { class: b.kind || "", type: "button" }, b.label);
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      try {
        const keep = await b.onClick?.();
        if (keep !== true) close();
      } catch (e) {
        showError(e);
      } finally {
        btn.disabled = false;
      }
    });
    btnBar.append(btn);
  }
  box.append(h("h2", {}, title), content);
  if (buttons.length) box.append(btnBar);
  // Wide dialogs can be resized from their corner (CSS resize). Centred, a dialog grows on both
  // sides and its corner trails the pointer, so a drag there pins the left edge where it is.
  if (wide) box.addEventListener("mousedown", (e) => {
    const r = box.getBoundingClientRect();
    if (e.clientX < r.right - 20 || e.clientY < r.bottom - 20 || box.style.marginLeft) return;
    const left = r.left - overlay.getBoundingClientRect().left - parseFloat(getComputedStyle(overlay).paddingLeft);
    overlay.style.justifyContent = "flex-start";
    box.style.marginLeft = `${left}px`;
    box.style.maxWidth = `calc(100% - ${left}px)`;
  });
  overlay.addEventListener("mousedown", (e) => { if (e.target === overlay) m.dismiss(); });
  MODALS.push(m);
  root.append(overlay);
  // a dialog with no field takes the focus itself (not its OK button: Enter must not confirm a
  // deletion); so does one that came while the technician was typing, whatever fields it has
  setTimeout(() => {
    if (m.closed || MODALS.at(-1) !== m) return;
    ((!quiet && box.querySelector("input:not([type=checkbox]):not([type=radio]), textarea, select")) || box).focus();
  }, 30);
  return { close, box, saved: () => { m.edited = false; }, mayDiscard };
}

function fixModal(message, commands) {
  modal({
    title: "Needs setting up", wide: true,
    body: [h("div", {}, message), ...commands.map((c) => h("div", { class: "fix-cmd" },
      h("code", {}, c),
      h("button", { class: "small", type: "button", onclick: () => guarded(async () => { await clipWrite(c); toast("Command copied.", "ok", 2000); }) }, "Copy")))],
    buttons: [{ label: "Close", kind: "primary" }],
  });
}

// One line of text, or null when cancelled.
function textModal(title, label, value = "") {
  return new Promise((resolve) => {
    let result = null;
    const input = h("input", { type: "text", value });
    const m = modal({ title, body: h("label", { class: "field" }, h("span", {}, label), input),
      buttons: [{ label: "Cancel" }, { label: "OK", kind: "primary", onClick: () => { result = input.value.trim(); } }],
      onClose: () => resolve(result) });
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); m.box.querySelector(".buttons button.primary").click(); } });
  });
}

function confirmModal(title, message, okLabel = "OK", kind = "primary") {
  return new Promise((resolve) => {
    let result = false;
    modal({
      title, body: h("div", {}, message),
      buttons: [
        { label: "Cancel" },
        { label: okLabel, kind, onClick: () => { result = true; } },
      ],
      onClose: () => resolve(result),
    });
  });
}

// ------------------------------------------------------------------ events socket

// Everything the page shows comes over this socket. When it drops, a banner says so until it is
// back (what is on the page may be out of date by then, and nothing can be run or sent); the
// server sends the whole state again on every connection. Before each new attempt the token is
// tried on a small request: a token the server refuses (it was started again since this page was
// opened) will never connect, so the page says that instead of trying for ever. (Until Nov 2026
// the page looked the same connected or not.)
const NO_TOKEN = "This address carries no access token, so DA Toolkit can't be used from it. Open DA Toolkit from its launcher, or with the whole address it prints when it starts.";
const TOKEN_REFUSED = "DA Toolkit refused this page's access token: it has been started again since the page was opened, and every start has a token of its own. Close this tab and open DA Toolkit again.";

function connectEvents() {
  const ws = new WebSocket(`ws://${location.host}/ws/events?t=${encodeURIComponent(TOKEN)}`);
  ws.onopen = () => connectionLost(false);
  ws.onmessage = (m) => { connectionLost(false); handleEvent(JSON.parse(m.data)); };
  ws.onclose = () => {
    if (S.ended) return;
    connectionLost(true);
    setTimeout(reconnectEvents, 1500);
  };
}

async function reconnectEvents() {
  if (S.ended) return;
  try {
    await api("GET", "/api/phone");
  } catch (e) {
    if (e.status === 403) return noAccess(TOKEN_REFUSED);
    if (e.unreachable) return setTimeout(reconnectEvents, 1500);    // not running, or not yet: keep trying
  }
  connectEvents();
}

function connectionLost(lost) {
  const banner = $("#conn-banner");
  banner.textContent = lost ? "⚠ The connection to DA Toolkit is lost; reconnecting… What is shown here may be out of date, and nothing can be run or sent until it is back." : "";
  banner.classList.toggle("hidden", !lost);
}

// The page can't be used: said in place of the page, where an empty shell would say nothing.
function noAccess(why) {
  S.ended = true;
  document.body.replaceChildren(h("div", { class: "quit-note", role: "alert" }, h("h2", {}, "DA Toolkit isn't open in this page."), h("p", {}, why)));
}

function handleEvent(ev) {
  switch (ev.type) {
    case "state": {
      const first = !S.state, was = S.state?.case?.id ?? null;
      S.state = ev.state;
      // a turn that ended while the page wasn't listening (its turn_end missed) leaves no bubble
      if (!S.state.busy) S.streaming = null;
      const switched = was !== (S.state.case?.id ?? null);
      if (switched) caseSwitched();
      loadLayout(S.state.config?.settings?.layout);
      if (S.state.busy && !S.streaming) {
        // a turn already running when the page (re)loaded: without this its text, searches and
        // research requests would have nowhere to go
        const asking = S.state.search_requests?.length || S.state.research_requests?.length;
        S.streaming = { text: "", reasoning: "", phase: asking ? "tool" : "waiting",
          tool: asking ? (S.state.research_requests?.length ? "research" : "web_search") : "",
          startAt: Date.now(), lastAt: Date.now(), searches: S.state.search_requests || [], research: S.state.research_requests || [] };
      }
      renderAll(first || switched);
      break;
    }
    case "companion":
      S.phones = ev.phones;
      renderPhoneBtn();
      S.phoneDialog?.refresh();
      break;
    case "companion_claim":       // a phone scanned the connect code: asked here, whatever is open
      askToPair(ev.claim);
      S.phoneDialog?.refresh();
      break;
    case "sessions":
      S.state.sessions = ev.sessions;
      renderSessions();
      renderQueue();
      break;
    case "queue":
      S.state.queue = ev.queue;
      renderQueue();
      break;
    case "chat":
      S.state.chat.push(ev.entry);
      if (ev.entry.kind === "assistant") chatActivity();
      renderChat(true);
      break;
    case "turn_start":
      S.state.busy = true;
      S.streaming = { text: "", reasoning: "", model: ev.model, tier: ev.tier, phase: "waiting", tool: "",
        startAt: Date.now(), lastAt: Date.now() };
      S.stream = null;
      S.lastTurn = null;
      renderBusy();
      renderChat(true);
      break;
    case "delta":
      if (!S.streaming) break;
      S.streaming.lastAt = Date.now();
      if (ev.kind === "tool") {
        S.streaming.phase = "tool";
        S.streaming.tool = ev.name;
        renderStatus();
        break;
      }
      S.streaming.phase = ev.kind === "text" ? "writing" : "reasoning";
      S.streaming[ev.kind === "text" ? "text" : "reasoning"] += ev.text;
      scheduleStreamRender();
      break;
    case "turn_end":
      S.state.busy = false;
      S.lastTurn = { error: ev.error, secs: S.streaming ? Math.round((Date.now() - S.streaming.startAt) / 1000) : null };
      S.streaming = null;
      S.state.chat = ev.chat;
      S.state.can_retry = !!ev.can_retry;
      S.state.last_error = ev.error || null;
      if (ev.usage) S.state.last_usage = ev.usage;
      if (document.hidden) document.title = ev.error ? "✕ DA Toolkit" : "✓ DA Toolkit: your turn";
      chatActivity();
      renderBusy();
      renderChat(true);
      renderUsage();
      if (ev.error && ev.error !== "stopped") toast(/^(not sent|failed): /.test(ev.error) ? `AI request ${ev.error}` : `AI request failed: ${ev.error}`, "error", 12000);
      break;
    case "search":
      if (!S.streaming) break;
      S.streaming.searches = S.streaming.searches || [];
      {
        const i = S.streaming.searches.findIndex((r) => r.id === ev.search.id);
        if (i >= 0) S.streaming.searches[i] = ev.search; else S.streaming.searches.push(ev.search);
      }
      S.streaming.lastAt = Date.now();
      scheduleStreamRender();
      renderStatus();
      break;
    case "research":
      if (!S.streaming) break;
      S.streaming.research = S.streaming.research || [];
      {
        const i = S.streaming.research.findIndex((r) => r.id === ev.research.id);
        if (i >= 0) S.streaming.research[i] = ev.research; else S.streaming.research.push(ev.research);
      }
      S.streaming.lastAt = Date.now();
      scheduleStreamRender();
      renderStatus();
      break;
    case "toast":
      toast(ev.text, ev.level || "info", 10000);
      break;
    case "hypotheses":
      S.state.hypotheses = ev.items;
      renderHypotheses();
      break;
    case "similar":
      S.state.similar_cases = ev.cases;
      break;
    case "prompt":
      showCredentialPrompt(ev.prompt);
      break;
    case "prompt_done":
      S.promptModals[ev.id]?.close();
      delete S.promptModals[ev.id];
      break;
  }
}

// ------------------------------------------------------------------ top bar

function renderTop() {
  const st = S.state;
  $("#case-btn").textContent = st.case ? (st.case.client ? `${st.case.name} · ${st.case.client}` : st.case.name) : "No case";
  $("#case-edit-btn").classList.toggle("hidden", !st.case);
  // the bar shows the start of a long name; its tooltip has all of it
  $("#case-btn").title = `${st.case ? `${$("#case-btn").textContent}\n` : ""}Start a new case, or open, edit or delete a previous one`;
  const sb = $("#sens-badge");
  sb.textContent = st.case ? st.case.sensitivity : "";
  sb.className = `badge clickable ${st.case?.sensitivity || ""}`;
  sb.title = st.case ? "Raise this case's sensitivity" : "";
  $("#model-name").textContent = st.config.active_model || "Choose model";
  // which provider the chat model is reached through, the API it speaks, and its route
  const act = st.active;
  const pc = $("#model-prov");
  pc.classList.toggle("hidden", !act);
  pc.textContent = act ? act.provider : "";
  pc.className = `prov-chip k-${act?.kind || ""}${act ? "" : " hidden"}`;
  $("#model-btn").title = act ? `${act.provider}: ${act.kind_label}, ${act.api === "anthropic" ? "Anthropic Messages API" : "OpenAI-compatible API"}\n${act.base_url}\nModel: ${act.model || "none chosen"}\nClick to choose another model.` : "Choose model";
  const rb = $("#route-btn");
  rb.classList.toggle("hidden", !act?.routable);
  if (act?.routable) {
    rb.textContent = act.route ? `⚡ ${act.route_label}` : "route: default";
    rb.title = act.route ? `${act.model} is routed: ${act.route_label}. Click to change.` : `${act.model} is served by ${act.kind_label}'s own routing. Click to choose a host, or the fastest or cheapest.`;
    rb.classList.toggle("on", !!act.route);
  }
  const sc = $("#search-chip");
  const sst = st.search || {};
  sc.classList.toggle("hidden", !sst.native);
  sc.textContent = sst.native ? "🔎 Anthropic search" : "";
  sc.title = sst.native ? "Claude searches the web on Anthropic's side as it works: queries aren't approved one by one (Settings → General). Research, if offered, is still gated." : "";
  const tb = $("#tier-badge");
  tb.textContent = st.active_tier || "";
  tb.className = `badge ${st.active_tier || ""}`;
  const pb = $("#privacy-badge");
  const chip = privacyChip(act?.model ? act.privacy : null);
  pb.className = chip ? chip.className : "privacy hidden";
  pb.textContent = chip ? chip.textContent : "";
  pb.title = chip ? chip.title + (act.case_privacy?.level && act.case_privacy.level !== "none"
    ? `\n\nThis case was answered with ${act.case_privacy.level_words.toLowerCase()}: it moves only to a model at that level or higher.` : "") : "";
  const ab = $("#attest-btn");
  const att = st.attestation && st.attestation.model === st.config.active_model ? st.attestation : null;
  const lab = attestLabel(att);
  ab.classList.toggle("hidden", !lab);
  if (lab) {
    ab.className = `ghost small ${lab.cls}`;
    ab.textContent = lab.text;
    ab.title = lab.title + (["verified", "failed", "retired"].includes(att.status) ? "\nClick to re-check." : "");
  }
  const banner = $("#keyring-banner");
  // a locked keyring stores and reads again once unlocked: it isn't said to be unable to
  banner.textContent = !st.keyring_error ? "" : st.keyring_locked ? `🔒 ${st.keyring_error}`
    : `⚠ ${st.keyring_error} API keys and passwords cannot be stored.`;
  banner.classList.toggle("hidden", !st.keyring_error);
  $("#notice-banner").textContent = st.ui_notice ? `ⓘ ${st.ui_notice}` : "";
  $("#notice-banner").classList.toggle("hidden", !st.ui_notice);
}

// Attestation state of a model, as short text and a CSS class (chat model and vision helper).
// TEE models: Intel TDX + NVIDIA attestation (llm/tee.py); "partial" names what couldn't be checked.
// What was attested leads (att.what, llm/tee.py what_was_attested): for most TEE models it is
// RedPill's gateway, which passes each request on, and the machine that runs the model is its word.
const TEE_CLEAR = "The text passes NanoGPT's servers in the clear. A private/ model is end-to-end encrypted instead.";
// The services' own addresses (llm/privacy.py): what Add Tinfoil and Add Chutes fill in.
const TINFOIL_BASE_URL = "https://inference.tinfoil.sh/v1";
const CHUTES_BASE_URL = "https://llm.chutes.ai/v1";
// What the provider form says of each (llm/privacy.py TINFOIL_NOTE, CHUTES_NOTE, CHUTES_PLAIN_NOTE).
const TINFOIL_NOTE = "Tinfoil's own API, end-to-end encrypted (preliminary): every request is sealed on this machine to the key of Tinfoil's attested router enclave and sent over a connection pinned to the enclave's attested TLS key. Highest privacy, whatever the API is set to. The model list is read without the key.";
const CHUTES_PROVIDER_NOTE = "Chutes (preliminary): its -TEE models are always sent end-to-end encrypted to an attested Chutes instance (partial privacy: the program that holds the key is Chutes' signed, closed binary, not measured); its other models aren't private, Chutes reads their text. The key goes only to Chutes' own hosts (llm, api and claude.chutes.ai).";
const PRIVACY_CHIP = { highest: "🔐 highest privacy", partial: "partial privacy", none: "not private" };
// How private a model is (llm/privacy.py, engine.py _privacy_view): a chip saying its level, the
// level's own note in its tooltip, wherever a model is chosen or a reply is marked.
function privacyChip(pv, extra = "") {
  if (!pv?.level) return null;
  const text = pv.level === "partial" && pv.service === "chutes" ? "🔐 partial privacy (Chutes)" :
    pv.level === "highest" && pv.service === "tinfoil" ? "🔐 highest privacy (Tinfoil)" : PRIVACY_CHIP[pv.level];
  return h("span", { class: `privacy ${pv.level}`, title: `${pv.note || pv.level_words || ""}${extra}` }, text);
}
// Settings → Model, under "Name the provider behind each TEE reply" (off by default): what it does,
// and whom it tells (SealedLore's TEE_UPSTREAMS_NOTE, 44e145d).
const TEE_UPSTREAMS_NOTE = "Most TEE models are attested as RedPill's gateway, which passes each request on to the provider that runs the model. With this on, after a TEE reply checks out DA Toolkit asks RedPill which provider that was (Phala, Fortanix, NEAR AI, 0G, Tinfoil…) and shows it beside the reply's mark. This connects to api.redpill.ai directly, not through NanoGPT, so RedPill sees this computer's internet address and that one of its models was used around then. Only the session's id is sent, never your messages or your key. It is one small download per model about an hour, and never for models Chutes serves, whose records are megabytes each. What it names is RedPill's word, matched to the receipt the attested gateway signed.";
// The keys a TEE model's replies are checked against (llm/tee.py signers): its attested signing key,
// or every key RedPill's gateway's quote binds; for a model attested by its instances (Chutes, which
// signs no replies), those of the gateway, for a reply it answers in their place.
function teeSigners(att) {
  const keys = att.signers?.length ? att.signers : att.signing_address ? [att.signing_address] : [];
  if (!keys.length) return "";
  const what = att.instances ? "A reply RedPill's gateway answers instead is checked against" :
    `Reply-signing key${keys.length > 1 ? "s" : ""}`;
  return `\n${what}: ${keys.join(", ")}`;
}
// The suite a sealed request goes with (llm/tinfoil_v3.py), as the attestation says it: Tinfoil's V3
// hpke-pq key, ML-KEM-768 with X25519, or an X25519 key (NanoGPT's relay's).
const POST_QUANTUM = "mlkem768-x25519";
function suiteWords(att) {
  return att.sealing === POST_QUANTUM || att.post_quantum ? "post-quantum" : "X25519 only";
}
function attestLabel(att) {
  if (!att) return null;
  const tee = att.kind === "tee";
  if (att.status === "checking") return { text: tee ? "TEE attesting…" : "attesting…", cls: "",
    title: tee ? "Verifying the enclave: Intel TDX quote, Intel's revocation lists and TCB, NVIDIA's GPU verdict…" : "Verifying the enclave…" };
  if (att.status === "failed") return { text: tee ? "⚠ TEE attestation refused" : "⚠ attestation failed", cls: "bad", title: `${att.error}\nNothing is sent to it until attestation succeeds.` };
  if (att.status === "retired") return { text: "⚠ no longer offered", cls: "bad", title: `${att.error}.\nNothing is sent to it.${att.offered?.length ? `\nStill offered: ${att.offered.join(", ")}` : ""}` };
  if (att.service === "chutes") {
    // Chutes' own end-to-end encryption: always partial (llm/tee.py WORKLOAD_UNMEASURED, MEASUREMENTS_LISTED)
    return { text: `🔐 ${att.headline || "E2EE attested (Chutes)"} (partial)`, cls: "warn",
      title: `Partial privacy. ${att.what ? `${att.what}\n\n` : ""}${att.summary}.\n${att.detail}.`
        + (att.costs?.length ? `\n\n${att.costs.join("\n\n")}` : "") };
  }
  if (att.service === "tinfoil") {
    // Tinfoil's V3 attestation, checked on this computer: no "latest release" is looked up
    return { text: `🔐 attested, Tinfoil · ${suiteWords(att)}`, cls: "ok",
      title: `Highest privacy. ${att.what || att.summary}\n${att.summary}\nKey sha256: ${(att.hpke_key_sha256 || "").slice(0, 16)}…` };
  }
  if (tee) {
    const partial = att.level === "partial";
    // "TEE gateway attested" where RedPill's gateway is what was attested, not the model's machine
    return { text: `🛡 ${att.headline || "TEE attested"}${partial ? " (partial)" : ""}`, cls: partial ? "warn" : "ok",
      title: `${att.what ? `${att.what}\n\n` : ""}${att.summary}.\n${att.detail}.${teeSigners(att)}${att.what ? "" : `\n${TEE_CLEAR}`}`
        // what each shortfall costs (llm/tee.py SHORTFALL_COSTS): every one has its words
        + (att.costs?.length ? `\n\n${att.costs.join("\n\n")}` : "") };
  }
  return { text: `${att.latest_release ? "🔐 attested (older release)" : "🔐 attested"} · ${suiteWords(att)}`, cls: "ok",
    title: `End-to-end encrypted to an attested enclave.\n${att.summary}\nKey sha256: ${(att.hpke_key_sha256 || "").slice(0, 16)}…` };
}

// A TEE reply: attested before it was sent; was it that enclave's, as received (llm/tee.py
// check_reply)? Anything short of verified says so in the mark itself, as SealedLore's do, and
// each tooltip says what is someone's word (SealedLore's TEE_MARK_TIPS, 9af15c1).
const TEE_SIGNATURE = {
  checking: ["checking reply…", "", "Asking NanoGPT for this reply's signed record…"],
  verified: ["✔ verified", "ok", "The attested enclave's key signed this reply's record, and the record is for the exact bytes this app received (the price RedPill puts at a reply's end, which NanoGPT takes out, put back first). For a model RedPill serves, that enclave is RedPill's gateway, which passed the request on to the machine running the model: the gateway's signed receipt, read too, says that machine was verified, which is the gateway's word, not checked by DA Toolkit (the top bar says what was attested), and that the reply was served after this request was sent. The receipt is only as strong as its key, which the attestation names when the hardware's quote doesn't bind it."],
  signed: ["signed, text not compared", "", "The attested enclave's key signed this reply's record, but the reply's text can't be compared with it (NanoGPT rebuilds this model's replies), so a change on the way here wouldn't show. As for a verified reply, the machine running the model is the gateway's word."],
  failed: ["✖ check failed", "bad", "This reply doesn't match its record: not signed by the attested enclave's key, not the bytes that were signed, or its receipt doesn't hold (another key, another reply, one the gateway served before this request was sent, or a model that wasn't verified). Treat it with suspicion. The enclave is attested again before anything more is sent to it."],
  unsigned: ["unsigned", "", "This model's provider (Chutes) signs no replies, so nothing shows which machine answered: every instance that could answer was attested before sending, but NanoGPT routes each request, and a model may be served elsewhere when its provider is busy. A reply RedPill's gateway answers in its place names a receipt, and is checked against the gateway's attested keys."],
  unchecked: ["⚠ reply not verified", "warn", "No signed record of this reply could be read (the provider kept none, it was out of reach, the gateway's keys changed since it was attested, or its record came with no receipt this app could read, which is what says when a reply was served), or the reply couldn't be compared with it (cut short, or changed by NanoGPT in a way that couldn't be told from the price it takes out), so nothing shows it came from the enclave that was attested. NanoGPT routes each request, and a model may be served elsewhere when its provider is busy. That is not a failed check."],
};
// Who ran a TEE reply's model, by RedPill's record of it (Settings → Model, "Name the provider behind
// each TEE reply"; llm/tee.py served_by): shown only beside a mark whose receipt the name rests on, and
// its tooltip says it is RedPill's word.
function teeRunBy(e) {
  const named = ["verified", "signed"].includes(e.tee_signature) ? e.tee_upstream : null;
  return { text: named?.name ? ` · run by ${named.label || named.name}` : "", why: named?.words ? `\n\n${named.words}` : "" };
}
function teeBadge(e) {
  const [text, cls, said] = TEE_SIGNATURE[e.tee_signature] || ["", "", ""];
  // Whether a receipt was read under the attested keys and held, for every reply the mark is of
  // (e.tee_receipt, engine.py _tee_found), as for every one since Dec 30 2026. An entry saved
  // before may be verified by its key's signature alone: its tooltip says so, and what that
  // shows. One saved before Nov 13 2026 doesn't say whether one was read, and its tooltip says that.
  let why = said;
  if (["verified", "signed"].includes(e.tee_signature) && e.tee_receipt !== true) {
    const compared = e.tee_signature === "verified"
      ? "and the record is for the exact bytes this app received (the price RedPill puts at a reply's end, which NanoGPT takes out, put back first)"
      : "but the reply's text can't be compared with it (NanoGPT rebuilds this model's replies), so a change on the way here wouldn't show";
    why = e.tee_receipt === false
      ? `Checked against the attested signing key: that key signed this reply's record, ${compared}. No receipt was read (none came with the record, or the attestation kept no receipt keys to read one by; where the mark is of several replies, at least one had none). So for a model RedPill serves, nothing here says the machine running the model was verified, or when the reply was served: the signature shows that it passed through the attested gateway (the top bar says what was attested). A reply checked today would read "not verified".`
      : `${said} Whether a receipt was read for this reply wasn't kept with it (it was saved by an earlier version).`;
  }
  // "TEE gateway attested before sending" for RedPill's gateway; an entry saved before Nov 11 2026
  // has no headline: "Attested before sending", as then
  const before = e.tee_headline ? `${e.tee_headline} before sending` : "Attested before sending";
  const ran = teeRunBy(e);
  return h("span", { class: `tee-badge ${cls}`, title: `${before}: ${e.tee_attested}.${why ? `\n\nReply: ${why}` : ""}${ran.why}\n\n${TEE_CLEAR}` },
    "🛡 TEE", text ? ` · ${text}` : "", ran.text);
}
// The same mark on whatever else a TEE model wrote, each checked as a turn's replies are: an
// image's description, a write-up, a second opinion, a research report, a compaction summary.
function teeMark(r) { return r?.tee_attested ? teeBadge(r) : null; }

// Can images be used with the current model? native: it reads them; helper: a vision model
// describes them first (slower); none: image features are disabled, with the reason.
function visionState() { return S.state?.vision || { mode: "none", why: "Choose a model first." }; }

function renderVision() {
  const v = visionState();
  const b = $("#vision-btn");
  const hl = v.mode === "helper" ? attestLabel(S.state.helper_attestation) : null;
  b.textContent = { native: "👁", helper: `👁 via ${v.helper}${hl ? ` · ${hl.text}` : ""}`, none: "no images" }[v.mode];
  b.className = `ghost small vision ${v.mode}${hl ? ` att-${hl.cls}` : ""}`;
  b.setAttribute("aria-label", { native: "Images: the model reads them", helper: `Images: described by ${v.helper}`, none: "Images: off" }[v.mode]);
  b.title = v.mode === "native" ? `${v.model} reads images directly.`
    : v.mode === "helper" ? `${v.model} can't read images: ${v.helper} describes each image first and ${v.model} gets the description. Replies with images take longer. Change in Settings → Model.${hl ? `\n\nVision helper: ${hl.title}` : ""}`
    : `${v.why}\nImage features are off. Choose a vision model, or set a vision helper in Settings → Model.`;
  // the buttons that need images: under the chat box, on a session's bar, in a dialog
  for (const root of [$("#chat-form"), $("#term-pane"), $("#modal-root")]) {
    for (const el of root.querySelectorAll("[data-needs-vision]")) {
      if (!visionTitles.has(el)) visionTitles.set(el, el.title);
      const title = visionTitles.get(el);
      el.disabled = v.mode === "none";
      el.title = v.mode === "none" ? `Not available: ${v.why}` : v.mode === "helper"
        ? `${title}\n(${v.helper} will describe it for ${v.model}; this takes a little longer.)` : title;
    }
  }
}
const visionTitles = new WeakMap();    // such a button -> its own tooltip

function needVision() {
  const v = visionState();
  if (v.mode === "none") throw new Error(`${v.why} Choose a vision model, or set a vision helper in Settings → Model.`);
  if (v.mode === "helper" && !S.helperNoticeShown) {
    S.helperNoticeShown = true;
    toast(`${v.model} can't see images, so ${v.helper} will describe them first. Replies with images take longer.`, "info", 9000);
  }
}

function hostOf(u) { try { return new URL(u).hostname.toLowerCase(); } catch { return ""; } }
// Where an address sends what is sent to it, as netguard.origin writes it ("https://host:443"): a
// saved key is held to the one it was entered for. "" for text that isn't an http(s) address.
function originOf(u) {
  try {
    const x = new URL(String(u ?? "").trim());
    if (!/^https?:$/.test(x.protocol) || !x.hostname) return "";
    return `${x.protocol}//${x.hostname.toLowerCase()}:${x.port || (x.protocol === "https:" ? "443" : "80")}`;
  } catch { return ""; }
}
// Where a host's saved password goes, as config.host_origin writes it ("ssh://web01.lan:22"), an SSH
// host's jump hosts with it as ssh.jump_route reads them ("ssh://192.168.1.1:22 via bastion.example")
function hostOrigin(kind, host, port, ssl, jump) {
  const k = kind === "winrm" ? `winrm+${ssl ? "https" : "http"}` : kind;
  const dflt = { ssh: 22, rdp: 3389 }[kind] || (ssl ? 5986 : 5985);
  const route = kind !== "ssh" ? [] : String(jump ?? "").split(",").map((hop) => {
    let at = hop.trim().replace(/^ssh:\/\//, "");
    at = at.slice(at.lastIndexOf("@") + 1);
    if (at.startsWith("[")) at = at.slice(1).split("]")[0];
    else if ((at.match(/:/g) || []).length === 1) at = at.split(":")[0];
    return at.toLowerCase().replace(/\.+$/, "");
  }).filter(Boolean);
  const origin = `${k}://${String(host ?? "").trim().toLowerCase()}:${port || dflt}`;
  return route.length ? `${origin} via ${route.join(",")}` : origin;
}
// Chutes' own three hosts, as llm/privacy.py CHUTES_KEY_ORIGINS writes them: a Chutes key saved for one
// goes to the others too, over https, the one stated exception to a key going only where it was entered.
const CHUTES_KEY_ORIGINS = ["https://llm.chutes.ai:443", "https://api.chutes.ai:443", "https://claude.chutes.ai:443"];
// Whether a key saved for `was` goes to `now` (llm/privacy.py key_may_go): the same origin, or, for a
// Chutes key, another of Chutes' own hosts, which isn't asked about.
function keyReaches(was, now) {
  return !!was && (was === now || (CHUTES_KEY_ORIGINS.includes(was) && CHUTES_KEY_ORIGINS.includes(now)));
}
// An origin as said to the technician, without its scheme's own port (netguard.shown_origin).
function shownOrigin(o) { return String(o || "").replace(/^(https:\/\/.*):443$|^(http:\/\/.*):80$/, "$1$2"); }
// A saved key or password goes only where it was entered for (engine._key_problem): an address
// changed without a new one asks first whether to use it there, No being the default. A No is kept
// for that address (key_declined, password_declined) and not asked again at each save, only by an
// action that sends the key at once (Save & test) or by Ask again: a question asked at every save
// is soon answered Yes without reading (the cross-app standard, Nov 2026).
function askUseSaved(what, where) {
  return new Promise((resolve) => {
    let yes = false;
    const { box } = modal({
      title: `Use the saved ${what} with ${where}?`,
      body: h("div", {}, h("p", {}, `The ${what} saved here was entered for another address. Sent to ${where}, it goes, with everything sent with it, to whoever answers there.`),
        h("p", {}, `No keeps it for the address it was entered for, and it isn't sent to ${where}: enter the ${what} again for it there, or put the address back.`)),
      buttons: [{ label: "No" }, { label: `Use it with ${where}`, kind: "danger", onClick: () => { yes = true; } }],
      onClose: () => resolve(yes),
    });
    setTimeout(() => box.querySelector(".buttons button")?.focus(), 40);
  });
}
// A key about to go over plain http to another machine is asked about first (engine.save_provider
// holds to the answer): No, the default, saves nothing.
function askInTheClear(where) {
  return new Promise((resolve) => {
    let yes = false;
    const { box } = modal({
      title: `Send the API key unencrypted to ${where}?`,
      body: h("div", {}, h("p", {}, `${where} is reached over plain http, so the API key, and everything sent with it, would cross your network unencrypted: anyone on that network can read it (a café's or a hotel's Wi-Fi too).`),
        h("p", {}, "No saves nothing: use the server's https:// address, or leave the key blank if it needs none.")),
      buttons: [{ label: "No" }, { label: "Send it unencrypted", kind: "danger", onClick: () => { yes = true; } }],
      onClose: () => resolve(yes),
    });
    setTimeout(() => box.querySelector(".buttons button")?.focus(), 40);
  });
}
// A provider's kind by its address, as llm/providers.py kind_of reads it (the kinds the form needs):
// Tinfoil's host, or the Tinfoil protocol chosen, whatever else; Chutes' hosts.
function kindOf(u, api = "") {
  const host = hostOf(u).replace(/\.$/, "");
  if (api === "tinfoil" || /(^|\.)tinfoil\.sh$/.test(host)) return "tinfoil";
  if (/(^|\.)chutes\.(ai|dev)$/.test(host)) return "chutes";
  return /(^|\.)nano-gpt\.com$/.test(host) ? "nanogpt" : /(^|\.)openrouter\.ai$/.test(host) ? "openrouter" : "";
}
// The API a provider speaks, as llm/privacy.py chat_api reads it.
function apiOf(u, api = "") {
  if (kindOf(u, api) === "tinfoil") return "tinfoil";
  if (api) return api;
  return /(^|\.)(api\.anthropic\.com|claude\.chutes\.ai)$/.test(hostOf(u).replace(/\.$/, "")) ? "anthropic" : "openai";
}
// A token count as typed (engine.parse_tokens): 32768, 32k, 1.5M; 0 when it isn't one.
function parseTokens(v) {
  let t = String(v || "").trim().toLowerCase().replace(/[,_\s]/g, "");
  const scale = { k: 1000, m: 1000000 }[t.slice(-1)] || 1;
  if (scale > 1) t = t.slice(0, -1);
  return /^\d+(\.\d+)?$/.test(t) ? Math.floor(parseFloat(t) * scale) : 0;
}

function fmtTokens(n) { return n >= 1000 ? `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)}k` : String(n); }

function renderUsage() {
  const el = $("#usage");
  const btn = $("#context-btn");
  const u = S.state?.last_usage;
  if (!u || !u.prompt_tokens) {
    el.textContent = "Context"; el.className = "";
    btn.title = "What the AI knows, similar past cases, timeline replay, the case folder";
    return;
  }
  const setting = S.state.config.settings.context_warn_tokens || 100000;
  const lim = S.state.context_limit;           // the selected model's window, when known
  const warn = lim ? Math.min(setting, Math.round(lim.tokens * 0.75)) : setting;
  const bad = lim ? Math.round(lim.tokens * 0.9) : setting * 1.5;
  const p = u.prompt_tokens;
  el.textContent = `Context ${fmtTokens(p)}` + (lim ? ` / ${fmtTokens(lim.tokens)}` : "");
  el.className = p >= bad ? "bad" : p >= warn ? "warn" : "";
  const cached = u.cache_read_input_tokens ?? u.prompt_tokens_details?.cached_tokens ?? 0;
  const written = u.cache_creation_input_tokens || 0;
  if (cached) el.textContent += ` · ${Math.round(100 * cached / p)}% cached`;
  btn.title = `Last request: ${p.toLocaleString()} prompt tokens, ${(u.completion_tokens || 0).toLocaleString()} completion tokens.`
    + (cached || written ? `\nPrompt cache: ${cached.toLocaleString()} read, ${written.toLocaleString()} written.` : "")
    + (lim ? `\n${S.state.config.active_model}'s context window: ${lim.tokens.toLocaleString()} tokens (${{ override: "your override in Settings → AI providers", provider: "reported by the provider", learned: "named in an earlier error" }[lim.source]}).`
      : "\nThe selected model's context window isn't known; set it under Settings → AI providers for local models.")
    + (lim && p >= bad ? "\nThe next request may not fit. Compact or remove earlier exchanges under Context ▾ → What the AI knows…."
      : p >= warn ? `\nThe conversation is getting long (warning threshold ${setting.toLocaleString()} in Settings → General). Consider a new case or a ticket summary.` : "");
}

// `scroll`: to the end of the chat (the first load, another case); any other refresh of the
// state keeps the chat where the technician is reading, unless they were at the end anyway
function renderAll(scroll = false) {
  renderTop();
  renderVision();
  renderUsage();
  renderHypotheses();
  renderChat(scroll);
  renderSessions();
  renderQueue();
  renderBusy();
  for (const p of S.state.prompts || []) if (!S.promptModals[p.id]) showCredentialPrompt(p);
  // offered once when the app opens; closing it leaves the app usable for setting up
  if (!S.state.case && !S.caseOffered && !$("#modal-root .case-modal")) { S.caseOffered = true; openCaseModal(true); }
}

// ------------------------------------------------------------------ hypothesis board

function renderHypotheses() {
  const box = $("#hyp-board");
  const items = S.state?.hypotheses || [];
  box.classList.toggle("hidden", !items.length);
  if (!items.length) return;
  const mark = (id, m) => guarded(() => api("POST", `/api/hypotheses/${encodeURIComponent(id)}/mark`, { mark: m }));
  $("#hyp-list").replaceChildren(...items.map((x) => {
    const pinned = x.tech_mark === "pinned", killed = x.tech_mark === "ruled_out" || x.status === "ruled_out";
    return h("div", { class: `hyp${killed ? " dead" : ""}${pinned ? " pinned" : ""}`, title: x.evidence || "" },
      h("span", { class: `badge ${x.status === "supported" ? "read_only" : x.status === "ruled_out" ? "" : "modifying"}` }, x.status.replace("_", " ")),
      h("span", { class: "text" }, x.text),
      h("div", { class: "bar", title: `confidence ${Math.round(x.confidence * 100)}%` }, h("div", { style: `width:${Math.round(x.confidence * 100)}%` })),
      h("span", { class: "pct" }, `${Math.round(x.confidence * 100)}%`),
      h("button", { class: `small ghost${pinned ? " on" : ""}`, title: "Pin: tell the AI to focus on this", "aria-label": "Pin this hypothesis", "aria-pressed": String(pinned),
        onclick: () => mark(x.id, pinned ? "" : "pinned") }, "📌"),
      h("button", { class: `small ghost${x.tech_mark === "ruled_out" ? " on" : ""}`, title: "Rule out: tell the AI to drop this", "aria-label": "Rule out this hypothesis",
        "aria-pressed": String(x.tech_mark === "ruled_out"), onclick: () => mark(x.id, x.tech_mark === "ruled_out" ? "" : "ruled_out") }, "✕"));
  }));
}

// ------------------------------------------------------------------ chat

function nearBottom(el) { return el.scrollHeight - el.scrollTop - el.clientHeight < 80; }

function renderEntry(e, live = false, parts = null) {
  if (e.kind === "note") {
    const last = S.state.chat[S.state.chat.length - 1] === e;
    const canRetry = e.retry && last && S.state.can_retry && !S.state.busy;
    const stillRetired = e.retired && S.state.config.active_model === e.retired.model;   // retrying with it would fail again
    return h("div", { class: "msg note" }, e.text,
      e.context && last && !S.state.busy ? h("span", {}, " ", h("button", { class: "small", onclick: () => guarded(openContextView) }, "What the AI knows…")) : null,
      canRetry && e.retired ? retireNote(e.retired) : null,
      canRetry && !stillRetired ? h("span", {}, " ", retryButton()) : null);
  }
  if (e.kind === "user") {
    const box = h("div", { class: "msg user" }, h("div", { class: "who" }, "You", e.via === "phone" ? " · 📱 from your phone" : ""));
    if (e.text) box.append(rendered(e.text));
    for (const r of e.results || []) {
      const label = `#${r.num} ${r.status.toUpperCase()} · ${r.session_id} · ${r.command}`;
      box.append(h("details", {}, h("summary", {}, label),
        r.note ? h("div", { class: "small" }, `Note: ${r.note}`) : null,
        r.text ? h("pre", {}, r.text) : null));
    }
    for (const s of e.snippets || []) {
      box.append(h("details", {}, h("summary", {}, `Terminal excerpt · ${s.session_id}`), h("pre", {}, s.text)));
    }
    if (e.images?.length) {
      const strip = h("div", { class: "thumbs" });
      for (const name of e.images) {
        const img = h("img", { class: "thumb", alt: name, title: name });
        caseImage(name).then((url) => { if (url) img.src = url; });
        strip.append(img);
      }
      box.append(strip);
      for (const [name, d] of Object.entries(e.image_notes || {})) {
        box.append(h("details", {}, h("summary", { title: d.sealed ? `End-to-end encrypted: ${d.sealed}` : "" },
          `👁 ${name} as described by ${d.model} for the chat model${d.sealed ? ` · 🔐${d.sealing === POST_QUANTUM ? " post-quantum" : ""}` : ""}`, d.tee_attested ? [" ", teeMark(d)] : null),
          h("pre", {}, d.text)));
      }
    }
    return box;
  }
  // assistant (final or streaming)
  const who = h("div", { class: "who" }, "AI", e.model ? ` · ${e.model}` : "",
    e.tier ? h("span", { class: `badge ${e.tier}` }, e.tier) : null,
    e.privacy ? [" ", privacyChip(e.privacy)] : null,
    e.served_by ? h("span", { class: "small warn", title: `${e.model} declined part of this request, so Anthropic had ${e.served_by} answer it (the refusal fallback).` }, ` answered by ${e.served_by}`) : null,
    e.route ? h("span", { class: `route-badge ${e.route.met === false ? "bad" : e.route.met ? "ok" : ""}`, title: `Route: ${e.route.label}.${e.route.why ? `\n${e.route.why}` : ""}` },
      e.route.met === false ? "⚠ route not followed" : "⚡ routed") : null,
    // its suite where it was recorded (from Dec 2026): post-quantum said beside the mark, any in its tooltip
    e.sealed ? h("span", { class: "sealed", title: e.sealed },
      `🔐 end-to-end encrypted${e.sealing === POST_QUANTUM ? ", post-quantum" : ""}`) : null,
    e.tee_attested ? teeBadge(e) : null,
    !e.streaming && e.text ? h("button", { type: "button", class: "small ghost copy", title: "Copy this message (Markdown)",
      onclick: () => guarded(async () => { await clipWrite(e.text); toast("Message copied.", "ok", 2000); }) }, "Copy") : null);
  const box = h("div", { class: "msg assistant" }, who);
  if (e.reasoning) {
    const noMessage = !e.streaming && !e.text;
    box.append(h("details", { open: !e.text ? true : false },
      h("summary", {}, noMessage ? "Reasoning (the AI wrote no message this turn)" : "Reasoning"), h("div", { class: "reasoning" }, e.reasoning)));
  }
  const body = rendered(e.text);
  box.append(body);
  if (parts) parts.body = body;
  if (e.refusal) box.append(h("div", { class: "warnbox small" },
    `${e.model || "The model"} declined this request${e.refusal.category ? ` (Anthropic's ${e.refusal.category} safeguard)` : ""}. Nothing it began was queued. Rephrase it, add context about the system you are working on, or switch model.`,
    e.refusal.explanation ? h("div", { class: "muted" }, e.refusal.explanation) : null));
  if (e.searches?.length) box.append(h("div", { class: "scards" }, e.searches.map((r) => searchCard(r))));
  if (e.citations?.length) box.append(h("div", { class: "citations small" }, h("span", { class: "muted" }, "Sources: "),
    e.citations.map((c, i) => [i ? " · " : "", extLink(c.url, c.title || c.url, { title: c.url })])));
  if (e.research?.length) box.append(h("div", { class: "scards" }, e.research.map((r) => researchCard(r))));
  if (e.withdrawn?.length || e.reordered?.length) {
    box.append(h("div", { class: "revisions small" },
      ...(e.withdrawn || []).map((w) => h("div", {}, h("button", { type: "button", class: "chip", title: "Show in queue", onclick: () => flashQueueItem(w.num) }, `#${w.num}`), " withdrawn", w.reason ? `: ${w.reason}` : "")),
      e.reordered?.length ? h("div", {}, "Reordered pending: ", e.reordered.map((n) => `#${n}`).join(" → ")) : null));
  }
  if (e.questions?.length) box.append(questionBlock(e.questions, live));
  if (e.hyp_changes?.length) box.append(hypChanges(e.hyp_changes));
  if (e.proposals?.length) box.append(h("div", { class: "pcards" }, e.proposals.map(proposalCard)));
  return box;
}

// Questions from ask_technician. Quick replies on the latest AI message fill the draft (the chat
// box, or the results dialog's message); the technician still sends it, so they can add context
// or answer several at once.
function questionBlock(questions, live, input = () => $("#chat-input")) {
  return h("div", { class: "questions" }, questions.map((q) => h("div", { class: "question" },
    h("div", { class: "q" }, q.question),
    live && q.options?.length ? h("div", { class: "qopts" }, q.options.map((o) =>
      h("button", { type: "button", class: "small", title: "Add this answer to your reply",
        onclick: (ev) => {
          for (const b of ev.target.parentElement.children) b.classList.toggle("on", b === ev.target);
          answerQuestion(q.question, o, input());
        } }, o))) : null)));
}

function answerQuestion(question, answer, input) {
  const prefix = `Q: ${question.replace(/\s+/g, " ").trim()} — `;   // one line, so a second pick replaces it
  const lines = input.value ? input.value.split("\n") : [];
  const i = lines.findIndex((l) => l.startsWith(prefix));
  if (i >= 0) lines[i] = prefix + answer; else lines.push(prefix + answer);
  input.value = lines.join("\n");
  if (input.id === "chat-input") saveDraftSoon();
  if (input.style.height) autosize(input);       // only boxes that grow with their text (the dialog's)
  input.focus();
  input.selectionStart = input.selectionEnd = input.value.length;
}

// Questions in the newest AI message, if the technician hasn't replied since.
function openQuestions() {
  const chat = S.state.chat || [];
  for (let i = chat.length - 1; i >= 0; i--) {
    if (chat[i].kind === "user") return [];
    if (chat[i].kind === "assistant") return chat[i].questions || [];
  }
  return [];
}

function hypChanges(list) {
  const pct = (x) => `${Math.round((x || 0) * 100)}%`;
  const label = (c) => ({ new: `+ ${c.id} ${pct(c.to)}`, up: `▲ ${c.id} ${pct(c.from)}→${pct(c.to)}`,
    down: `▼ ${c.id} ${pct(c.from)}→${pct(c.to)}`, supported: `✓ ${c.id} ${pct(c.to)}`,
    ruled_out: `✕ ${c.id}`, dropped: `${c.id}` })[c.kind] || c.id;
  return h("div", { class: "hyp-changes" }, h("span", { class: "muted" }, "Hypotheses"),
    list.map((c) => h("span", { class: `hc ${c.kind}`, title: `${c.text}${c.kind === "dropped" ? " (dropped)" : c.kind === "ruled_out" ? " (ruled out)" : ""}` }, label(c))));
}

// A web search the AI asked for. While it awaits approval the query is editable; the search
// runs only when the technician clicks Search (or the mode is auto on an Open case).
const SEARCH_STATE = { pending: "queued", awaiting: "waiting for your approval", running: "searching…",
  declined: "skipped by you", timed_out: "not answered in time", cancelled: "cancelled" };

// What the technician types into a card waiting for approval (a query, a brief, a URL), kept
// across the chat's re-renders, which rebuild the card: an edit (and the caret) used to be lost
// to any refresh that came meanwhile. Which field is which card's is kept here, not written on
// the field, so only a field the page made is ever given the focus.
const cardFields = new Map();       // "search:<id>" / "research:<id>" -> the field showing it now
const cardFieldKeys = new WeakMap(); // and back
function cardInput(key, el, initial) {
  el.value = S.cardEdits[key] ?? initial;
  cardFields.set(key, el);
  cardFieldKeys.set(el, key);
  el.addEventListener("input", () => { S.cardEdits[key] = el.value; });
  return el;
}

// Runs `rebuild` (which replaces chat elements) and puts the focus and caret back into the card
// field that had them.
function keepingCardFocus(rebuild) {
  const a = document.activeElement, key = a ? cardFieldKeys.get(a) : undefined;
  const range = key ? [a.selectionStart, a.selectionEnd] : null;
  rebuild();
  for (const [k, field] of cardFields) if (!field.isConnected) cardFields.delete(k);
  if (!key) return;
  const el = cardFields.get(key);
  if (el && el !== a) {
    el.focus();
    el.setSelectionRange(...range);
  }
}

function searchCard(rec) {
  const state = rec.status === "done" ? `${rec.results.length} result${rec.results.length === 1 ? "" : "s"}${typeof rec.cost === "number" ? ` · $${rec.cost.toFixed(3)}` : ""}${rec.edited_by_technician ? " · query edited by you" : ""}`
    : rec.status === "failed" || rec.status === "unavailable" ? `not run: ${rec.error}` : SEARCH_STATE[rec.status] || rec.status;
  const el = h("div", { class: `scard s-${rec.status}` },
    h("div", { class: "phead" }, h("span", {}, "🔎 Web search"), h("span", { class: "muted small", title: rec.native ? "Run on Anthropic's side as Claude worked, without asking (Settings → General)" : "" }, rec.native ? "Anthropic (unasked)" : rec.provider),
      h("span", { class: "spacer" }), h("span", { class: "small sstate" }, state)));
  if (rec.status === "awaiting") {
    const q = cardInput(`search:${rec.id}`, h("input", { type: "text", spellcheck: "false" }), rec.query);
    const answer = (approve) => guarded(async () => {
      await api("POST", `/api/web-search/${rec.id}`, { approve, query: q.value });
      delete S.cardEdits[`search:${rec.id}`];
    });
    q.addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); answer(true); } });
    add(el, q, rec.reason ? h("div", { class: "muted small" }, rec.reason) : null,
      h("div", { class: "muted small" }, "The query goes to the search provider through NanoGPT, in the clear. Edit out anything that identifies the client."),
      h("div", { class: "pactions" }, h("button", { type: "button", class: "small primary", onclick: () => answer(true) }, "Search"),
        h("button", { type: "button", class: "small", onclick: () => answer(false) }, "Skip")));
  } else {
    add(el, h("div", { class: "pcmd" }, rec.query), rec.reason ? h("div", { class: "muted small" }, rec.reason) : null,
      rec.note ? h("div", { class: "small warn" }, rec.note) : null);
  }
  if (rec.status === "done" && rec.results.length) {
    el.append(h("details", {}, h("summary", {}, "Results"), h("ol", { class: "sresults" }, rec.results.map((r) =>
      h("li", {}, r.url ? extLink(r.url, r.title || r.url) : (r.title || "(untitled)"),
        r.date ? h("span", { class: "muted small" }, ` · ${r.date}`) : null,
        r.url ? h("div", { class: "muted small surl" }, r.url) : null)))));
  }
  return el;
}

// A research task the AI asked for: the agent searches and reads pages, then reports. While it
// awaits approval the brief (or the page's URL) is editable; it runs only when the technician
// clicks Research / Fetch, unless the mode is auto on an Open case and, for a page, the URL came
// from search results, a report or the technician.
const RESEARCH_STATE = { pending: "queued", awaiting: "waiting for your approval", running: "researching…",
  declined: "skipped by you", timed_out: "not answered in time", cancelled: "cancelled", cached: "reused a report from an earlier case" };

function researchCard(rec) {
  const page = rec.task === "page";
  const cost = typeof rec.cost === "number" ? ` · $${rec.cost.toFixed(3)}` : "";
  const state = rec.status === "done" ? (page ? `page fetched${cost}` : `${rec.searches} search${rec.searches === 1 ? "" : "es"}, ${rec.pages} page${rec.pages === 1 ? "" : "s"}${cost}`)
      + (rec.edited ? " · edited by you" : "")
    : rec.status === "failed" || rec.status === "unavailable" ? `not done: ${rec.error}` : RESEARCH_STATE[rec.status] || rec.status;
  const el = h("div", { class: `scard rcard s-${rec.status}` },
    h("div", { class: "phead" }, h("span", {}, page ? "📄 Read a page" : "🔬 Research"), h("span", { class: "muted small" }, rec.model || ""),
      teeMark(rec), h("span", { class: "spacer" }), h("span", { class: "small sstate" }, state)));
  if (rec.status === "awaiting") {
    const input = cardInput(`research:${rec.id}`, page ? h("input", { type: "text", spellcheck: "false" })
      : h("textarea", { rows: 4, spellcheck: "false" }), page ? rec.url : rec.brief);
    const answer = (approve) => guarded(async () => {
      await api("POST", `/api/research/${rec.id}`, { approve, text: input.value });
      delete S.cardEdits[`research:${rec.id}`];
    });
    add(el, input, rec.reason ? h("div", { class: "muted small" }, rec.reason) : null,
      h("div", { class: "muted small" }, page
        ? (rec.unknown_url ? "This URL didn't come from a search result, a report or you, so it is always asked about: a URL can carry data out. " : "")
          + "The page is fetched through NanoGPT's scraper, then the research model checks it for text aimed at an AI before the chat model gets it whole."
        : "The research model reads this brief, never the case; its searches and page fetches go through NanoGPT in the clear. Edit out anything that identifies the client."),
      h("div", { class: "pactions" }, h("button", { type: "button", class: "small primary", onclick: () => answer(true) }, page ? "Fetch" : "Research"),
        h("button", { type: "button", class: "small", onclick: () => answer(false) }, "Skip")));
  } else {
    add(el, h("div", { class: "pcmd" }, page ? rec.url : rec.brief), rec.reason ? h("div", { class: "muted small" }, rec.reason) : null);
  }
  if (rec.steps?.length) {
    el.append(h("ol", { class: "rsteps small" }, rec.steps.map((st) => h("li", { class: `r-${st.status}` },
      st.kind === "search" ? `🔎 ${st.mode === "links" ? "links: " : ""}${st.query}${st.sites?.length ? ` [${st.sites.join(", ")}]` : ""}${st.after ? ` [after ${st.after}]` : ""}${st.before ? ` [before ${st.before}]` : ""}${st.status === "done" ? ` → ${st.count} result${st.count === 1 ? "" : "s"} (${st.note || st.provider})` : st.status === "failed" ? ` ✕ ${st.error}` : " …"}`
      : st.kind === "check" ? (st.status !== "done" ? "🛡 Checking the page for text aimed at an AI …"
        : st.unreadable ? "🛡 Page check: no readable verdict" : st.flagged ? `🛡 Page check: ${st.flagged} passage(s) flagged, ${st.removed} removed`
          : st.clean === false ? "🛡 Page check: text aimed at an AI may remain (the AI was told)" : "🛡 Page check: clean")
      : st.status === "done" ? h("span", {}, "📄 ", ...st.pages.map((pg, i) => h("span", {}, i ? ", " : "",
          extLink(pg.url, pg.url, { class: "surl" }),
          pg.ok ? (pg.stealth ? " (stealth)" : "") : ` ✕ ${pg.error}`)))
      : st.status === "failed" ? `📄 ${st.urls.join(", ")} ✕ ${st.error}` : `📄 ${st.urls.join(", ")} …`))));
  }
  if (rec.report) {
    el.append(h("details", {}, h("summary", {}, rec.status === "cached" ? `Report (from ${new Date(rec.cached_at * 1000).toLocaleDateString()})` : "Report"),
      rendered(rec.report, "rreport body")));
  }
  return el;
}

// A proposal inside the AI's message: a live view of its queue item, updated in place on
// every queue change. Run goes through runItem, the same technician action as the queue.
// The cards on the page are kept here with their item's number: the page fills the cards it made,
// and never something in a message that only looks like one.
const proposalCards = new Map();    // card element -> { num, cmd: its command box, size: the line under it }
function proposalCard(num) {
  const el = h("div", { class: "pcard" });
  const card = { num: Number(num), text: "", cmd: h("div", { class: "pcmd", role: "group", "aria-label": `Command #${num}` }), size: h("div", { class: "cmd-size" }) };
  proposalCards.set(el, card);
  watchCommandBox(card.cmd, card.size, () => card.text);
  fillProposalCard(el);
  return el;
}
function forgetGoneCards() {
  for (const [el, card] of proposalCards) {
    if (el.isConnected) continue;
    unwatchCommandBox(card.cmd);
    proposalCards.delete(el);
  }
}

function fillProposalCard(el) {
  const card = proposalCards.get(el), num = card.num;
  const item = (S.state?.queue || []).find((i) => i.num === num);
  if (!item) {
    el.className = "pcard st-sent";
    el.replaceChildren(h("span", { class: "muted small" }, `#${num} is no longer in the queue`));
    return;
  }
  el.className = `pcard risk-${item.risk} st-${item.status}`;
  // the same box through every update, so it keeps its place when scrolled; measured as the row's is
  if (card.text !== item.command) { card.text = item.command; card.cmd.textContent = item.command; }
  const pending = item.status === "pending";
  const btn = (label, fn, kind = "", title = "") => h("button", { type: "button", class: `small ${kind}`, title, onclick: () => guarded(fn) }, label);
  const sessOpen = (S.state.sessions || []).some((s) => s.id === item.session_id && !s.exited);
  let actions = null;
  if (pending) {
    // not while the chat is moving under the pointer (justMoved)
    const steady = () => (justMoved(el, S.chatMovedAt) ? undefined : runItem(num, "run"));
    const run = isWindowSession(item.session_id)
      ? btn("Copy to run", steady, item.risk === "disruptive" ? "danger" : "primary", "Copy the command to paste into the window, and mark it run")
      : btn("Run", steady, item.risk === "disruptive" ? "danger" : "primary", "Type into the terminal and press Enter");
    run.disabled = !sessOpen;
    actions = h("div", { class: "pactions" }, run,
      btn("Skip…", () => skipItem(item), "", "Skip, with a reason for the AI"),
      btn("Force skip", () => forceSkip(item), "ghost", "Skip in one click; the AI is told you chose not to run it"));
  } else if (item.status === "withdrawn") {
    actions = h("div", { class: "pactions" },
      btn("Restore", () => api("POST", `/api/queue/${num}`, { status: "pending", note: "" }), "ghost", "Put it back in the queue as pending"));
  }
  el.replaceChildren(...[
    h("div", { class: "phead" },
      h("button", { type: "button", class: "chip", title: "Show in queue", onclick: () => flashQueueItem(num) }, `#${num}`),
      h("span", { class: `badge risk ${item.risk}` }, item.risk.replace("_", " ")),
      item.sensitive?.length ? h("span", { class: "badge sensitive", title: sensitiveTitle(item) }, "sensitive") : null,
      h("span", { class: "muted small" }, item.session_id),
      h("span", { class: "spacer" }),
      h("span", { class: `status ${item.status}` }, STATUS_LABEL[item.status] + (item.status === "skipped" && !item.note ? " (no reason)" : ""))),
    card.cmd, card.size,
    item.purpose ? h("div", { class: "muted small" }, item.purpose) : null,
    item.cuts_session ? h("div", { class: "cuts small" }, `⚠ Cuts this session: ${item.cuts_session}`) : null,
    item.hidden?.length ? h("div", { class: "invis small" }, invisText(item)) : null,
    item.sensitive?.length ? h("div", { class: "sens small" }, `🔍 May expose sensitive data: ${item.sensitive.join("; ")}`) : null,
    reviewLine(item),
    item.note ? h("div", { class: "small warn" }, `Note: ${item.note}`) : null,
    actions].filter(Boolean));
}

function updateProposalCards() {
  forgetGoneCards();
  for (const el of proposalCards.keys()) fillProposalCard(el);
  requestAnimationFrame(() => { for (const card of proposalCards.values()) fitCommandBox(card.cmd); });
}

function renderChat(scroll) {
  const log = $("#chat-log");
  const stick = scroll || nearBottom(log);
  const chat = S.state.chat || [];
  // quick replies only on the newest AI message that the technician hasn't answered yet
  let live = -1;
  for (let i = chat.length - 1; i >= 0; i--) {
    if (chat[i].kind === "user") break;
    if (chat[i].kind === "assistant") { live = i; break; }
  }
  keepingCardFocus(() => {
    const entries = chat.map((e, i) => renderEntry(e, i === live && !S.streaming));
    // the reply being written stays the element it is: the messages before it are put in around it
    const bubble = S.streaming ? (S.stream ||= streamView()).el : null;
    if (!S.streaming) S.stream = null;
    if (bubble && bubble.parentNode === log) {
      for (const el of [...log.children]) if (el !== bubble) el.remove();
      bubble.before(...entries);
    } else {
      log.replaceChildren(...entries);
      if (bubble) log.append(bubble);
    }
    if (S.streaming) updateStream(S.stream);
  });
  if (S.chatDrawn) S.chatMovedAt = performance.now();        // every message is a new element now
  S.chatDrawn = true;
  forgetGoneCards();                 // the cards just replaced
  requestAnimationFrame(() => { for (const card of proposalCards.values()) fitCommandBox(card.cmd); });
  if (!S.state.case) {
    log.append(h("div", { class: "empty" },
      h("p", {}, "No case is open. Settings, providers, models and hosts work without one; the conversation, sessions and the command queue belong to a case."),
      h("button", { class: "primary", onclick: () => openCaseModal(false) }, "Start or open a case")));
  } else if (!chat.length && !S.streaming) {
    log.append(h("div", { class: "empty" },
      "Describe the problem as you would to a colleague. The AI will talk it through with you, ask what it needs to know, and propose commands; nothing runs until you click Run."));
  }
  if (stick) chatToEnd(log);
}

// The chat follows its end while the technician is reading there. Whatever was under the pointer
// then isn't any more: a card's Run waits a moment (justMoved).
function chatToEnd(log) {
  const was = log.scrollTop;
  log.scrollTop = log.scrollHeight;
  if (log.scrollTop !== was) S.chatMovedAt = performance.now();
}

// The reply being written is one bubble that stays on the page for the whole turn and is brought
// up to date in place (S.stream), so what the technician does in it meanwhile holds: the
// Reasoning section they opened stays open, text they selected in a finished paragraph stays
// selected, a report they are reading stays unfolded, a field they are typing in stays theirs.
// Only what changed is touched: the reasoning grows at its end, the message's paragraphs are
// replaced from the first that differs (the last, as a rule), and a search or research card is
// built again only when its own record changes. (Until Nov 2026 the whole bubble was built anew
// for every frame.)
function streamView() {
  const st = S.streaming, parts = {};
  const el = renderEntry({ kind: "assistant", model: st.model, tier: st.tier, text: "", streaming: true }, false, parts);
  el.classList.add("streaming");
  const view = { el, body: parts.body, details: null, reasoning: null, shut: false, touched: false,
    searches: h("div", { class: "scards hidden" }), research: h("div", { class: "scards hidden" }), cards: new Map() };
  el.append(view.searches, view.research);
  return view;
}

// `target`'s children become `fresh`'s, the ones at its start that are the same already left as they are.
function patchChildren(target, fresh) {
  const have = [...target.childNodes], want = [...fresh.childNodes];
  let same = 0;
  while (same < have.length && same < want.length && have[same].isEqualNode(want[same])) same++;
  for (const node of have.slice(same)) node.remove();
  target.append(...want.slice(same));
}

function updateStream(view) {
  const st = S.streaming;
  if (st.reasoning) {
    if (!view.details) {
      view.reasoning = document.createTextNode("");
      view.details = h("details", { open: true },
        h("summary", { onclick: () => { view.touched = true; } }, "Reasoning"), h("div", { class: "reasoning" }, view.reasoning));
      view.el.insertBefore(view.details, view.body);
    }
    const had = view.reasoning.data;
    if (st.reasoning.startsWith(had)) view.reasoning.appendData(st.reasoning.slice(had.length));
    else view.reasoning.data = st.reasoning;
    // open while it is all there is, closed as the message starts: once, and not if the technician has opened or closed it
    if (st.text && !view.shut) {
      view.shut = true;
      if (!view.touched) view.details.open = false;
    }
  }
  const fresh = rendered(st.text);
  (fresh.lastElementChild || fresh).append(h("span", { class: "caret" }));
  patchChildren(view.body, fresh);
  // each card is kept until its record changes; a card in its place already is not touched
  const cards = (box, records, kind, build) => {
    const wanted = (records || []).map((rec) => {
      const key = `${kind}:${rec.id}`, json = JSON.stringify(rec), old = view.cards.get(key);
      if (old?.json === json) return old.el;
      const el = build(rec);
      view.cards.set(key, { json, el });
      return el;
    });
    wanted.forEach((el, i) => { if (box.children[i] !== el) box.insertBefore(el, box.children[i] || null); });
    for (const el of [...box.children].slice(wanted.length)) el.remove();
    box.classList.toggle("hidden", !wanted.length);
  };
  keepingCardFocus(() => {
    cards(view.searches, st.searches, "search", searchCard);
    cards(view.research, st.research, "research", researchCard);
  });
}

let streamPending = false;
function scheduleStreamRender() {
  if (streamPending) return;
  streamPending = true;
  requestAnimationFrame(() => {
    streamPending = false;
    if (!S.streaming) return;
    const log = $("#chat-log");
    const stick = nearBottom(log);
    if (!S.stream?.el.isConnected) {
      S.stream = streamView();
      log.append(S.stream.el);
    }
    updateStream(S.stream);
    if (stick) chatToEnd(log);
  });
}

// The status line under the chat always says whose turn it is: while the AI works it names
// the phase and flags silence (tool-call arguments stream without visible text), and once the
// reply is complete it says so and lists what is waiting for the technician.
const TOOL_PHASE = { propose_commands: "Preparing commands", update_hypotheses: "Updating hypotheses",
  ask_technician: "Writing questions", run_recipe: "Queuing a recipe", revise_queue: "Revising the queue",
  web_search: "Searching the web", research: "Research agent is reading the documentation", describe_image: "Vision helper is reading the image (this adds a step)" };

function clock(secs) { return `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}`; }

// The line has two parts: what is happening, which a screen reader announces when it changes (the
// phase, whose turn it is), and the clock beside it, which it doesn't: while the AI answers the
// line is drawn again every second, and each part is written only when its words differ. (Until
// Nov 2026 the whole line was one live region, announced every second.)
function renderStatus() {
  const bar = $("#chat-status"), text = $("#chat-status-text"), ticking = $("#chat-status-clock");
  if (!S.state) return;
  const say = (cls, words, counting = "") => {
    bar.className = cls;
    if (text.textContent !== words) text.textContent = words;
    if (ticking.textContent !== counting) ticking.textContent = counting;
  };
  if (S.state.busy) {
    const st = S.streaming || { phase: "waiting", startAt: Date.now(), lastAt: Date.now() };
    const now = Date.now(), total = Math.round((now - st.startAt) / 1000), quiet = Math.round((now - st.lastAt) / 1000);
    if ((st.searches || []).some((r) => r.status === "awaiting")) {
      return say("waiting", "Waiting for you: approve or skip the web search in the AI's message", `·  ${clock(total)}`);
    }
    if ((st.research || []).some((r) => r.status === "awaiting")) {
      return say("waiting", "Waiting for you: approve or skip the research in the AI's message", `·  ${clock(total)}`);
    }
    if ((st.research || []).some((r) => r.status === "running")) {
      return say("busy", `AI is responding: ${TOOL_PHASE.research}…`, `·  ${clock(total)}`);
    }
    let msg = { waiting: "Waiting for the model", reasoning: "Thinking", writing: "Writing",
      tool: TOOL_PHASE[st.tool] || "Working" }[st.phase] || "Working";
    let silent = "";
    if (st.phase === "waiting" && total >= 8) msg += " (slow to start; still waiting)";
    else if (st.phase !== "tool" && st.phase !== "waiting" && quiet >= 5) { msg += "… still working"; silent = `no new text for ${quiet}s  `; }
    else msg += "…";
    return say("busy", `AI is responding: ${msg}`, `${silent}·  ${clock(total)}`);
  }
  ticking.textContent = "";
  // checked first: after a failed request the last chat entry is the technician's own message
  if (S.state.can_retry) {
    bar.className = "failed";
    const err = S.lastTurn?.error || S.state.last_error;
    const lastNote = S.state.chat?.[S.state.chat.length - 1];
    if (lastNote?.retired && S.state.config.active_model === lastNote.retired.model) {
      text.replaceChildren("✕ Not sent: the model is no longer offered. ",
        h("span", { class: "muted" }, "Carry on with one the note above offers, or choose another model."));
      return;
    }
    text.replaceChildren(err === "stopped" ? "■ Stopped. " : "✕ The last message got no answer. ",
      retryButton(), h("span", { class: "muted" }, " or change the model first, or type a new message."));
    return;
  }
  const chat = S.state.chat || [];
  const last = [...chat].reverse().find((e) => e.kind === "assistant" || e.kind === "user");
  if (!last || last.kind !== "assistant") { bar.className = "hidden"; return; }
  const pending = S.state.queue.filter((i) => i.status === "pending").length;
  const ready = readyItems().length;
  const todo = [];
  if (pending) todo.push(`${pending} command${pending > 1 ? "s" : ""} to run or skip`);
  if (ready) todo.push(`${ready} result${ready > 1 ? "s" : ""} ready to send`);
  if (last.questions?.length) todo.push(`${last.questions.length} question${last.questions.length > 1 ? "s" : ""} to answer`);
  say("done", `✓ AI finished${S.lastTurn?.secs ? ` (${clock(S.lastTurn.secs)})` : ""}. Your turn${todo.length ? ": " + todo.join(" · ") : "."}`);
}

// NanoGPT no longer offers the private model the last message went to (nothing was sent): offer
// to ask again with an end-to-end encrypted model its list still has - the list just read,
// nothing more is fetched - which the conversation then carries on with.
function retireNote(retired) {
  const offered = retired.offered || [];
  if (!offered.length) return h("div", { class: "small" }, "NanoGPT lists no other end-to-end encrypted model; choose another model with the model button.");
  const prov = S.state.config.active_provider;
  const pick = h("select", {}, offered.map((m) => h("option", { value: m }, m)));
  return h("div", { class: "row small", style: "margin-top:6px" }, "Carry on with ", pick,
    h("button", { type: "button", class: "small primary", title: "Choose this model and send the last message again with it",
      onclick: () => guarded(async () => { await api("POST", "/api/model", { provider: prov, model: pick.value }); await api("POST", "/api/retry"); }) },
    "Ask again with it"));
}

function retryButton() {
  return h("button", { type: "button", class: "small primary", title: "Send the last message again, with the model selected now",
    onclick: () => guarded(() => api("POST", "/api/retry")) }, `Retry with ${S.state.config.active_model || "the selected model"}`);
}

function renderBusy() {
  const busy = !!S.state.busy;
  renderStatus();
  $("#stop-btn").classList.toggle("hidden", !busy);
  $("#send-btn").disabled = busy;
  $("#send-results-btn").disabled = busy || readyItems().length === 0;
  renderChatResults();
}

// Per-case things this page keeps: queue numbers start at 1 and images are img-1, img-2, …
// in every case, so a terminal's output markers and the image cache would match another case's
// items. The chat box holds the new case's own draft.
function caseSwitched() {
  for (const t of Object.values(S.terms)) {
    t.markers.forEach((m) => m.dispose());
    t.markers.clear();
  }
  for (const url of imageCache.values()) if (url) URL.revokeObjectURL(url);
  imageCache.clear();
  swapDraft().catch(showError);
}

// ------------------------------------------------------------------ the chat box's draft
// Each case keeps what its chat box holds, a message not sent yet and the photos attached to
// it (Engine.save_draft): it never goes out with another case's message, and it is back when the
// case is opened again or the page reloads. S.draftCase is the case the box's contents are for.
//
// A save takes what the box holds, and whose it is, at the moment it is asked for, and is sent
// once the save before it has been answered: two never cross on their way, so an older text can't
// land on a newer one. When another case opens the box is emptied at once, before the new case's
// draft is fetched, so one case's unsent words are never on show in another, whether or not that
// fetch works; the messages ↑ recalls are the open case's own. (Until Nov 2026 a draft that
// failed to load, or two switches crossing, left the previous case's text in the box, to be
// sent to the wrong case.)
let draftTimer = null, draftSaves = Promise.resolve(), draftSwaps = 0;
function saveDraftSoon() {
  if (S.loadingDraft) return;
  clearTimeout(draftTimer);
  draftTimer = setTimeout(() => saveDraft().catch(() => {}), 800);
}
function saveDraft() {
  clearTimeout(draftTimer);
  draftTimer = null;
  if (!S.draftCase) return Promise.resolve();
  const body = { case_id: S.draftCase, text: $("#chat-input").value, images: pendingImages.slice() };
  const sent = draftSaves.then(() => api("POST", "/api/draft", body));
  draftSaves = sent.catch(() => {});
  return sent;
}
// The chat box and its photos, set without that counting as typing (nothing to save).
function setComposer(text, images) {
  S.loadingDraft = true;
  try {
    $("#chat-input").value = text;
    pendingImages.splice(0, pendingImages.length, ...images);
    renderAttachments();
  } finally {
    S.loadingDraft = false;
  }
}
async function swapDraft() {
  const swap = ++draftSwaps;
  const was = S.draftCase, now = S.state.case?.id ?? null;
  const box = $("#chat-input");
  const typed = () => !!(box.value.trim() || pendingImages.length);
  const carried = !was && typed();
  const saving = was && draftTimer ? saveDraft() : null;     // the last of what was typed stays with its case
  S.draftCase = now;
  S.chatHistory = [];
  S.histIdx = -1;
  S.histDraft = "";
  // typed (or photographed) before any case existed, to be sent once one starts: it is this one's
  if (carried) return now ? saveDraft() : undefined;
  if (was) setComposer("", []);
  if (saving) await saving.catch((e) => toast(`What you had typed for the case you left couldn't be saved with it: ${e.message}`, "error", 12000));
  if (!now) return;
  let draft;
  try {
    draft = await api("GET", `/api/draft?case_id=${encodeURIComponent(now)}`);
  } catch (e) {
    if (swap === draftSwaps) toast(`This case's unsent message couldn't be fetched: ${e.message}`, "error", 12000);
    return;
  }
  // another case opened meanwhile, or the technician has started typing in this one: left alone
  if (swap !== draftSwaps || typed()) return;
  setComposer(draft.text || "", draft.images || []);
}

const imageCache = new Map();
async function caseImage(name) {
  if (imageCache.has(name)) return imageCache.get(name);
  try {
    const r = await fetch(`/api/case/file/${encodeURIComponent(name)}`, { headers: { "X-Token": TOKEN } });
    if (!r.ok) return null;
    const url = URL.createObjectURL(await r.blob());
    imageCache.set(name, url);
    return url;
  } catch { return null; }
}

// Photos attached to the next message: resized on this machine, sent as data URLs.
const pendingImages = [];
function renderAttachments() {
  const strip = $("#attachments");
  strip.replaceChildren(...pendingImages.map((d, i) => h("div", { class: "att" }, h("img", { src: d, class: "thumb" }),
    h("button", { class: "small ghost", title: "Remove", "aria-label": `Remove photo ${i + 1}`, onclick: () => { pendingImages.splice(i, 1); renderAttachments(); } }, "×"))));
  strip.classList.toggle("hidden", !pendingImages.length);
  if (pendingImages.length) setChatCollapsed(false);   // an attachment waits in the chat box: show it
  saveDraftSoon();
}
async function attachPhoto(file) {
  if (!file || !file.type.startsWith("image/")) return;
  needVision();
  if (pendingImages.length >= 4) return toast("Up to four photos per message.");
  const url = URL.createObjectURL(file);
  try {
    const full = await shrinkImage(url, 4000, "image/jpeg", 0.92);      // decode once, at working size
    if (!full) throw new Error(`${file.name || "This image"} can't be read here (HEIC, for one): convert it to JPEG or PNG first.`);
    const redacted = await redactImage(full, `Photo: black out anything sensitive`);
    if (!redacted) return;
    pendingImages.push(await shrinkImage(redacted, IMAGE_MAX, "image/jpeg", 0.9));
    renderAttachments();
  } finally {
    URL.revokeObjectURL(url);
  }
}

// Send sends just the message; Results (n) beside it sends the message with the results.
async function sendChat(ev) {
  ev?.preventDefault();
  const message = $("#chat-input").value.trim();
  if (!message && !pendingImages.length) return;
  if (!S.state.case) return openCaseModal(false, "Start a case to send this; your message stays in the chat box.");
  await guarded(async () => {
    await api("POST", "/api/send", { message, images: pendingImages.slice() });
    composerSent(message);
  });
}

// The chat box's message and photos were sent: clear them and remember the message for ↑.
function composerSent(message) {
  pendingImages.length = 0;
  renderAttachments();
  if (message && S.chatHistory[S.chatHistory.length - 1] !== message) S.chatHistory.push(message);
  S.histIdx = -1;
  $("#chat-input").value = "";
  saveDraft().catch(() => {});
}

// Up/Down at the edge of the chat box recalls earlier messages, like a shell.
function chatHistoryKey(e) {
  const input = e.target;
  const hist = S.chatHistory;
  if (!hist.length || e.altKey || e.ctrlKey || e.metaKey) return;
  const atTop = input.selectionStart === 0 && input.selectionEnd === 0;
  const atEnd = input.selectionStart === input.value.length;
  if (e.key === "ArrowUp" && (atTop || S.histIdx !== -1)) {
    if (S.histIdx === -1) { S.histDraft = input.value; S.histIdx = hist.length; }
    if (S.histIdx > 0) { S.histIdx -= 1; input.value = hist[S.histIdx]; e.preventDefault(); saveDraftSoon(); }
  } else if (e.key === "ArrowDown" && S.histIdx !== -1 && atEnd) {
    S.histIdx += 1;
    if (S.histIdx >= hist.length) { S.histIdx = -1; input.value = S.histDraft; } else input.value = hist[S.histIdx];
    saveDraftSoon();
    e.preventDefault();
  }
}

// ------------------------------------------------------------------ terminals

function ensureTerm(sess) {
  if (S.terms[sess.id]) return S.terms[sess.id];
  const cfg = S.state.config.settings;
  const host = h("div", { class: "term-host" });
  $("#terms").append(host);
  const term = new Terminal({
    fontFamily: '"JetBrains Mono", "Fira Code", "DejaVu Sans Mono", "Ubuntu Mono", monospace',
    fontSize: cfg.font_size || 13,
    scrollback: cfg.scrollback || 10000,
    cursorBlink: true,
    allowProposedApi: true,
    theme: { background: "#0b0d10", foreground: "#d8dee6", selectionBackground: "#2f6fc080" },
    // a link the session's output sets (OSC 8) opens by the page's rules, not xterm's own
    // confirm() and window.open(); xterm offers only http(s) ones here
    linkHandler: { activate: (ev, uri) => openTerminalLink(uri) },
  });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(host);
  const t = { id: sess.id, term, fit, host, ws: null, markers: new Map() };
  term.onData((d) => termSend(t, { type: "input", data: d }));
  term.onResize(({ cols, rows }) => termSend(t, { type: "resize", cols, rows }));
  term.attachCustomKeyEventHandler((e) => {
    if (e.type !== "keydown") return true;
    if (altDigit(e)) return true;            // the program's own (isGlobalShortcut)
    if (isGlobalShortcut(e)) return false;   // let it bubble to the document handler
    if (!e.ctrlKey || !e.shiftKey) return true;
    // Returning false only stops xterm; preventDefault also stops the browser's own
    // Ctrl+Shift+V paste, which xterm would otherwise paste a second time.
    if (e.code === "KeyC") { e.preventDefault(); if (term.hasSelection()) clipWrite(term.getSelection()).catch(showError); return false; }
    if (e.code === "KeyV") { e.preventDefault(); clipRead().then((txt) => termPaste(t, txt)).catch(() => toast("Clipboard not available", "error")); return false; }
    return true;
  });
  // every other way a paste arrives (the browser's own paste, Shift+Insert, the middle button):
  // taken here, before xterm's handlers, so it goes through termPaste too
  host.addEventListener("paste", (e) => {
    const text = e.clipboardData?.getData?.("text/plain");
    if (typeof text !== "string") return;
    e.preventDefault();
    e.stopPropagation();
    termPaste(t, text);
  }, true);
  S.terms[sess.id] = t;
  connectTerm(t);
  return t;
}

// A terminal's socket, connected again when it drops for as long as the session is listed. The
// server sends what the session has printed so far (its backlog) on every connection, so a
// connection that isn't the first clears the screen before that arrives: the scrollback is then
// the backlog once, not twice. The output marks of commands run before go with the screen (their
// captures come from the transcript instead). (Until Nov 2026 a dropped socket left a terminal
// that showed nothing more and took no keys until the page was reloaded.)
function connectTerm(t) {
  const ws = new WebSocket(`ws://${location.host}/ws/term/${encodeURIComponent(t.id)}?t=${encodeURIComponent(TOKEN)}`);
  ws.binaryType = "arraybuffer";
  let replay = t.wasOpen;
  ws.onopen = () => { t.ws = ws; t.wasOpen = true; t.tries = 0; fitTerm(t, true); };
  ws.onmessage = (m) => {
    if (replay) {
      replay = false;
      t.markers.forEach((mark) => mark.dispose());
      t.markers.clear();
      t.term.reset();
    }
    t.term.write(new Uint8Array(m.data));
  };
  ws.onclose = () => {
    if (t.ws === ws) {
      t.ws = null;
      if (!t.gone) t.term.write("\r\n\x1b[0;33m[The connection to this session dropped; reconnecting…]\x1b[0m\r\n");
    }
    if (t.gone || S.ended) return;
    t.retry = setTimeout(() => connectTerm(t), Math.min(1000 * 2 ** (t.tries || 0), 15000));
    t.tries = (t.tries || 0) + 1;
  };
}

function closeTerm(t) {
  t.gone = true;
  clearTimeout(t.retry);
  t.ws?.close();
  t.term.dispose();
  t.host.remove();
}

// What the clipboard holds is pasted as text. Control characters in it would act in the terminal
// instead: an escape sequence can end the bracketed paste, so that what follows runs as if typed,
// line by line. They are taken out (line breaks and tabs stay), as the server takes them out of a
// queued command (safety/hidden.py), and a toast says so. (Until Nov 2026 the clipboard went to
// the session as it was.)
function termPaste(t, text) {
  const raw = String(text ?? "").replace(/\r\n?/g, "\n");
  const clean = raw.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, "");
  if (clean.length !== raw.length) {
    const n = raw.length - clean.length;
    toast(`${n} control character${n === 1 ? " was" : "s were"} left out of what you pasted into ${t.id}: they would have acted in the terminal instead of being text.`, "info", 8000);
  }
  if (clean) t.term.paste(clean);
}

// A link in a terminal is the session's to write: an OSC 8 hyperlink puts any text over any
// address. It opens as a link in the chat does (http or https only, outside the app, and one that
// isn't secure asks first with its warning), and, its address being hidden behind the text, it
// always asks first, naming the address in full. (Until Nov 2026 xterm.js's own handler asked with
// the browser's confirm() and opened a window itself.)
function openTerminalLink(uri) {
  let url = null;
  try { url = new URL(String(uri ?? "").trim()); } catch { /* not an address */ }
  if (!url || !/^https?:$/.test(url.protocol)) return toast("That link isn't an http or https address, so it wasn't opened.", "error");
  if (insecureLink(url.href)) return confirmInsecure(url.href).then((yes) => { if (yes) openConfirmed(url.href); });
  return new Promise((resolve) => {
    let open = false;
    const { box } = modal({
      title: "Open this link from the terminal?",
      body: h("div", {}, h("div", { class: "insecure-address" }, url.href),
        h("p", {}, "The session's output made this link. Its text in the terminal can say anything; this is the address it opens, in your browser.")),
      buttons: [{ label: "Cancel" }, { label: "Open", kind: "primary", onClick: () => { open = true; } }],
      onClose: () => { if (open) openConfirmed(url.href); resolve(open); },
    });
    setTimeout(() => box.querySelector(".buttons button")?.focus(), 40);
  });
}

function termSend(t, msg) {
  if (t.ws && t.ws.readyState === WebSocket.OPEN) t.ws.send(JSON.stringify(msg));
}

function fitTerm(t, force) {
  if (!t || t.host.style.display === "none") return;
  try { t.fit.fit(); } catch { /* not visible yet */ }
  if (force) termSend(t, { type: "resize", cols: t.term.cols, rows: t.term.rows });
}

function activateTab(sid, focus = true) {
  S.activeSid = sid;
  for (const [id, t] of Object.entries(S.terms)) t.host.style.display = id === sid ? "" : "none";
  for (const [id, r] of Object.entries(S.rdps)) r.host.style.display = id === sid ? "" : "none";
  for (const [id, w] of Object.entries(S.wins)) w.host.style.display = id === sid ? "" : "none";
  for (const [id, tab] of S.tabs) {
    tab.classList.toggle("active", id === sid);
    tab.setAttribute("aria-selected", String(id === sid));
  }
  // the strip scrolls sideways when the tabs don't fit: the active one is brought into it (until
  // Nov 2026 a session opened, or switched to, past its edge was the active one out of sight)
  S.tabs.get(sid)?.scrollIntoView?.({ block: "nearest", inline: "nearest" });   // (a DOM without it: the tests' jsdom)
  const t = S.terms[sid];
  if (t) { fitTerm(t, true); if (focus) t.term.focus(); }
  const r = S.rdps[sid];
  if (!r) rdpMaximize(null, false);
  if (r) { rdpFit(r); if (focus) r.view.focus(); }
  const w = S.wins[sid];
  if (w && w.host.isConnected) winPreview(w, true);
}

// Sessions on the same device get the same colour; the 🔗 button links or unlinks.
const DEVICE_COLOURS = ["#a371f7", "#3fb97f", "#e0a93a", "#4f9cf5", "#e5534b", "#39c5cf"];

function linkMenu(s) {
  const sessions = (S.state.sessions || []).filter((x) => x.id !== s.id && !x.exited);
  const linkedWith = sessions.filter((x) => x.device === s.device);
  const choose = (to) => guarded(async () => { await api("POST", `/api/sessions/${encodeURIComponent(s.id)}/link`, { to }); m.close(); });
  const m = modal({ title: `Device link for ${s.id}`,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "muted small" }, "Linked sessions reach the same machine; the AI is told so, and sends commands to the shell while you look at the desktop. Sessions to the same address link automatically."),
      h("div", {}, linkedWith.length ? `Linked with: ${linkedWith.map((x) => x.id).join(", ")} (${s.link === "manual" ? "linked by you" : "automatic"})` : "Not linked to any other session."),
      ...sessions.filter((x) => x.device !== s.device).map((x) =>
        h("button", { type: "button", onclick: () => choose(x.id) }, `Same machine as ${x.id} (${x.kind} ${x.target})`)),
      linkedWith.length ? h("button", { type: "button", class: "danger", onclick: () => choose(null) },
        "Unlink (and don't link it automatically again)") : null),
    buttons: [{ label: "Close" }] });
}

function renderSessions() {
  const sessions = S.state.sessions || [];
  const ids = new Set(sessions.map((s) => s.id));
  for (const [id, t] of Object.entries(S.terms)) {
    if (!ids.has(id)) { closeTerm(t); delete S.terms[id]; }
  }
  for (const [id, r] of Object.entries(S.rdps)) {
    if (!ids.has(id)) { try { r.client.disconnect(); } catch { /* gone */ } r.host.remove(); delete S.rdps[id]; }
  }
  for (const [id, w] of Object.entries(S.wins)) {
    if (!ids.has(id)) { w.host.remove(); delete S.wins[id]; }
  }
  if (!S.rdps[S.activeSid]) rdpMaximize(null, false);
  const counts = {};
  for (const s of sessions) if (!s.exited) counts[s.device] = (counts[s.device] || 0) + 1;
  const colour = {};
  for (const d of Object.keys(counts)) if (counts[d] > 1) colour[d] = DEVICE_COLOURS[Object.keys(colour).length % DEVICE_COLOURS.length];
  const list = $("#tab-list");
  list.replaceChildren();
  S.tabs.clear();
  for (const s of sessions) {
    if (s.kind === "rdp") ensureRdp(s); else if (s.kind === "window") ensureWin(s); else ensureTerm(s);
    const linked = colour[s.device];
    const tab = pressable(h("div", { class: `tab${s.exited ? " exited" : ""}${linked ? " linked" : ""}${s.kind === "rdp" && !s.connected ? " offline" : ""}`,
      "data-sid": s.id, title: `${s.target} ${s.os_hint || ""}`, style: linked ? `--dev:${linked}` : null,
      "aria-label": `Session ${s.id}, ${s.kind}${s.exited ? ", closed" : ""}`, onclick: () => activateTab(s.id) },
      h("span", { class: "dot" }), h("span", { class: "name" }, s.id), h("span", { class: "kind" }, s.kind),
      h("button", { class: `link${linked ? " on" : ""}`, title: linked ? "Linked to another session on the same machine: click to change" : "Link to another session on the same machine",
        "aria-label": `Link ${s.id} to another session on the same machine`, onclick: (e) => { e.stopPropagation(); linkMenu(s); } }, "🔗"),
      h("button", { class: "close", title: "Close session", "aria-label": `Close session ${s.id}`, onclick: (e) => { e.stopPropagation(); closeSession(s); } }, "×")), "tab");
    S.tabs.set(s.id, tab);
    list.append(tab);
  }
  $("#terms-empty").classList.toggle("hidden", sessions.length > 0);
  if (!ids.has(S.activeSid)) S.activeSid = sessions.length ? sessions[sessions.length - 1].id : null;
  activateTab(S.activeSid, false);
}

async function closeSession(s) {
  const what = s.kind === "window" ? "The window itself stays open; DA Toolkit just stops using it." : "The process will be terminated.";
  if (!s.exited && !(await confirmModal("Close session", `Close ${s.id} (${s.target})? ${what}`, "Close", "danger"))) return;
  await guarded(() => api("DELETE", `/api/sessions/${encodeURIComponent(s.id)}`));
}

async function openSession(kind, host) {
  hideMenus();
  const r = await guarded(() => api("POST", "/api/sessions", { kind, host }));
  if (r) setTimeout(() => activateTab(r.id), 50);
}

function renderSessionMenu() {
  const menu = $("#session-menu");
  const hosts = S.state.config.hosts || [];
  menu.replaceChildren(
    h("button", { onclick: () => openSession("local") }, "Local shell"),
    h("button", { title: "A ScreenConnect, TeamViewer or other window on this screen: the AI sees it through screenshots",
      onclick: () => { hideMenus(); guarded(pickWindow); } }, "Window on this screen…"),
    h("div", { class: "sep" }),
    h("div", { class: "label" }, "Saved hosts"),
    ...(hosts.length ? hosts.map((x) => h("button", { onclick: () => openSession(x.kind, x.name) },
      `${x.name}  `, h("span", { class: "muted small" }, `${x.kind.toUpperCase()} ${x.user ? x.user + "@" : ""}${x.host}`)))
      : [h("div", { class: "label" }, "none yet")]),
    h("div", { class: "sep" }),
    h("button", { onclick: () => { hideMenus(); openSettings("hosts"); } }, "Manage hosts…"),
  );
}

// Text of the terminal buffer from a marker to the next marker (or the cursor). When the
// buffer no longer has it (reload, closed session, resumed case) the server slices the
// transcript file instead.
async function captureFor(item) {
  const kind = (S.state.sessions || []).find((s) => s.id === item.session_id)?.kind;
  if (S.rdps[item.session_id] || kind === "rdp" || kind === "window") {
    return { text: "", rdp: true, window: kind === "window" };
  }
  const local = captureFromBuffer(item);
  if (!local.error) return local;
  try {
    const remote = await api("GET", `/api/queue/${item.num}/capture`);
    if (!remote.error) return { text: remote.text, source: "transcript" };
    return { text: "", error: `${local.error} (${remote.error})` };
  } catch (e) {
    return { text: "", error: `${local.error} (${e.message})` };
  }
}

// Where item `num`'s output starts in the terminal, for captureFromBuffer. Only in the normal
// buffer: inside tmux, screen or a full-screen program the marker would number the alternate
// screen's rows, which mean nothing in the scrollback, so the capture comes from the transcript.
function markOutput(t, num) {
  t.markers.get(num)?.dispose();
  if (t.term.buffer.active.type === "normal") t.markers.set(num, t.term.registerMarker(0));
  else t.markers.delete(num);
}

function captureFromBuffer(item) {
  const t = S.terms[item.session_id];
  if (!t) return { text: "", error: "Session is no longer open" };
  const m = t.markers.get(item.num);
  if (!m) return { text: "", error: "Not run from this window" };
  if (m.isDisposed || m.line < 0) return { text: "", error: "Output has scrolled out of the terminal buffer" };
  const buf = t.term.buffer.normal;
  let end = buf.baseY + buf.cursorY;
  for (const [num, other] of t.markers) {
    if (num !== item.num && !other.isDisposed && other.line > m.line && other.line - 1 < end) end = other.line - 1;
  }
  const lines = [];
  for (let i = m.line; i <= end; i++) {
    const line = buf.getLine(i);
    if (!line) continue;
    const s = line.translateToString(true);
    if (line.isWrapped && lines.length) lines[lines.length - 1] += s;
    else lines.push(s);
  }
  while (lines.length && !lines[lines.length - 1].trim()) lines.pop();
  return { text: lines.join("\n") };
}

// ------------------------------------------------------------------ terminal screenshot

// Appliance logins (OPNsense, pfSense, Sophos, switch consoles) often land on a menu, not a
// shell; as plain text the model can miss that. This draws the visible screen, colours and
// inverse video included, from xterm's buffer onto a canvas (the DOM renderer has no canvas
// to copy, and the CSP rightly blocks screenshot libraries).
const ANSI16 = ["#2e3436", "#cc0000", "#4e9a06", "#c4a000", "#3465a4", "#75507b", "#06989a", "#d3d7cf",
  "#555753", "#ef2929", "#8ae234", "#fce94f", "#729fcf", "#ad7fa8", "#34e2e2", "#eeeeec"];

function paletteColor(n) {
  if (n < 16) return ANSI16[n];
  if (n < 232) {
    const v = [0, 95, 135, 175, 215, 255], i = n - 16;
    return `rgb(${v[Math.floor(i / 36)]},${v[Math.floor(i / 6) % 6]},${v[i % 6]})`;
  }
  const g = 8 + (n - 232) * 10;
  return `rgb(${g},${g},${g})`;
}

function cellColor(cell, fg, fallback) {
  if (fg ? cell.isFgDefault() : cell.isBgDefault()) return fallback;
  const c = fg ? cell.getFgColor() : cell.getBgColor();
  if (fg ? cell.isFgRGB() : cell.isBgRGB()) return `#${c.toString(16).padStart(6, "0")}`;
  return paletteColor(c);
}

function terminalScreenshot(sid) {
  const t = S.terms[sid];
  if (!t) throw new Error("No terminal open.");
  const term = t.term, buf = term.buffer.active;
  const theme = term.options.theme || {};
  const bg0 = theme.background || "#000000", fg0 = theme.foreground || "#ffffff";
  const size = term.options.fontSize || 13, family = term.options.fontFamily || "monospace";
  const ctx0 = document.createElement("canvas").getContext("2d");
  ctx0.font = `${size}px ${family}`;
  const cw = ctx0.measureText("W").width, ch = Math.ceil(size * 1.3), pad = 8;
  const atBottom = buf.viewportY === buf.baseY;
  const cell = buf.getNullCell();
  // only the rows in use: down to the last row with content (or the cursor)
  let rows = atBottom ? buf.cursorY + 1 : 1;
  for (let row = term.rows - 1; row >= rows; row--) {
    const line = buf.getLine(buf.viewportY + row);
    if (line && line.translateToString(true).trim()) { rows = row + 1; break; }
  }
  const baseW = term.cols * cw + pad * 2, baseH = rows * ch + pad * 2;
  const scale = baseW * 2 <= 2048 ? 2 : 1;                 // whole-number scale: fractional blurs every glyph
  const W = Math.ceil(baseW * scale), H = Math.ceil(baseH * scale);
  const canvas = document.createElement("canvas");
  canvas.width = W; canvas.height = H;
  const ctx = canvas.getContext("2d");
  // Text goes on its own transparent layer: text drawn straight onto an opaque background may be
  // sub-pixel antialiased (coloured fringes on every letter); on a transparent layer it can't be.
  const layer = document.createElement("canvas");
  layer.width = W; layer.height = H;
  const tx = layer.getContext("2d");
  ctx.scale(scale, scale);
  tx.scale(scale, scale);
  ctx.fillStyle = bg0;
  ctx.fillRect(0, 0, baseW, baseH);
  tx.textBaseline = "middle";
  for (let row = 0; row < rows; row++) {
    const line = buf.getLine(buf.viewportY + row);
    if (!line) continue;
    const y = pad + row * ch;
    for (let col = 0; col < term.cols; col++) {
      if (!line.getCell(col, cell) || cell.getWidth() === 0) continue;   // right half of a wide char
      let fg = cellColor(cell, true, fg0), bg = cellColor(cell, false, null);
      // as xterm.js draws it: inverse swaps first, then bold brightens the colour now in front
      if (cell.isInverse()) {
        [fg, bg] = [bg || bg0, fg];
        if (cell.isBold() && !cell.isBgDefault() && cell.isBgPalette() && cell.getBgColor() < 8) fg = ANSI16[cell.getBgColor() + 8];
      } else if (cell.isBold() && !cell.isFgDefault() && cell.isFgPalette() && cell.getFgColor() < 8) {
        fg = ANSI16[cell.getFgColor() + 8];
      }
      const x = pad + col * cw, w = cw * cell.getWidth();
      if (bg) { ctx.fillStyle = bg; ctx.fillRect(x, y, w + 0.5, ch); }
      const chars = cell.getChars();
      if (!chars || chars === " " || cell.isInvisible()) continue;
      tx.font = `${cell.isItalic() ? "italic " : ""}${cell.isBold() ? "bold " : ""}${size}px ${family}`;
      tx.globalAlpha = cell.isDim() ? 0.6 : 1;
      tx.fillStyle = fg;
      tx.fillText(chars, x, y + ch / 2);
      if (cell.isUnderline()) tx.fillRect(x, y + ch - 2, w, 1);
      tx.globalAlpha = 1;
    }
  }
  if (atBottom) {                                           // cursor, when the screen isn't scrolled back
    tx.strokeStyle = fg0;
    tx.lineWidth = 1;
    tx.strokeRect(pad + buf.cursorX * cw + 0.5, pad + buf.cursorY * ch + 0.5, cw - 1, ch - 1);
  }
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.drawImage(layer, 0, 0);
  return canvas.toDataURL("image/png");
}

// ------------------------------------------------------------------ RDP (guacd)

// The server does the guacd handshake (the password never reaches this page) and relays the
// Guacamole protocol; guacamole-common-js draws the desktop and sends mouse and keyboard.
const RDP_STATES = ["idle", "connecting…", "waiting…", "connected", "disconnecting…", "disconnected"];

// The desktop is drawn 1:1 and scrolls when it is larger than the tab. Its size changes only
// when asked (Fit to window), so resizing panes or the window never disturbs the remote.
function rdpViewSize(r) {
  const w = r.view.offsetWidth || $("#terms").clientWidth || 1280;              // scroll bars included
  const hh = r.view.offsetHeight || ($("#terms").clientHeight - 34) || 800;
  return [Math.max(200, Math.floor(w)), Math.max(200, Math.floor(hh))];
}

function rdpFits(r) {
  const d = r.client.getDisplay(), [w, hh] = rdpViewSize(r);
  return Math.abs(d.getWidth() - w) <= 2 && Math.abs(d.getHeight() - hh) <= 2;    // guacd evens the width
}

// Highlight Fit to window while the remote size differs from the tab; scroll only when it doesn't fit.
function rdpFit(r) {
  const d = r.client?.getDisplay();
  if (!d) return;
  if (d.getScale() !== 1) d.scale(1);
  const fits = !!d.getWidth() && !!r.view.offsetWidth && rdpFits(r);
  r.view.style.overflow = fits ? "hidden" : "";    // fitted to the outer size: scroll bars would only keep themselves
  r.fitBtn.classList.toggle("due", r.state === 3 && !!d.getWidth() && !!r.view.offsetWidth && !fits);
}

// Ask the remote to take the tab's size (RDP display-update). Servers that don't follow it are
// reconnected at the new size instead, which Windows treats as resuming the same session.
const RDP_FIT_WAIT = 4000;
function rdpFitToWindow(r) {
  if (r.state !== 3) throw new Error("The remote desktop is not connected.");
  if (rdpFits(r)) return;
  if (r.fitByReconnect) return rdpConnect(r);
  const client = r.client;
  clearTimeout(r.fitTimer);
  r.status.textContent = "resizing…";
  client.sendSize(...rdpViewSize(r));
  r.fitTimer = setTimeout(() => {
    r.fitTimer = null;
    if (client !== r.client || r.state !== 3) return;
    r.fitByReconnect = true;
    toast("This server didn't resize live, so the desktop reconnects at the new size (and will from now on).", "info", 6000);
    rdpConnect(r);
  }, RDP_FIT_WAIT);
}

// Maximize: the remote desktop takes the whole window (chat, queue, tabs and top bar hidden)
// until Restore. Saved pane sizes are untouched. A desktop that fitted before is fitted again.
function rdpMaximize(r, on) {
  if (document.body.classList.contains("rdp-max") === on) return;
  const refit = r && r.state === 3 && rdpFits(r);
  document.body.classList.toggle("rdp-max", on);
  for (const x of Object.values(S.rdps)) {
    x.maxBtn.textContent = on ? "Restore" : "Maximize";
    x.maxBtn.title = on ? "Bring back the chat, the queue and the tabs" : "Give the remote desktop the whole window";
  }
  if (refit) guarded(() => rdpFitToWindow(r));
  if (r) r.view.focus();
}

function needsVision(el) { el.setAttribute("data-needs-vision", ""); return el; }

function ensureRdp(sess) {
  if (S.rdps[sess.id]) return S.rdps[sess.id];
  const r = { id: sess.id, state: 0, clipboard: "", typedOk: false };
  const btn = (label, title, fn) => h("button", { type: "button", class: "small ghost", title, onclick: () => guarded(fn) }, label);
  r.view = h("div", { class: "rdp-view", tabindex: 0 });
  r.status = h("span", { class: "rdp-status muted small" }, "connecting…");
  r.clipBtn = btn("Clipboard → AI", "Send the text last copied in the remote desktop to the AI", () => sendRdpClipboard(r));
  r.clipBtn.disabled = true;
  r.bar = h("div", { class: "rdp-bar" },
    btn("Ctrl+Alt+Del", "Send Ctrl+Alt+Del", () => rdpKeys(r, [0xFFE3, 0xFFE9, 0xFFFF])),
    btn("Win", "Press the Windows key", () => rdpKeys(r, [0xFFEB])),
    btn("Win+R", "Open the Run dialog", () => rdpKeys(r, [0xFFEB, 0x72])),
    needsVision(btn("Screenshot → chat", "Attach a screenshot of the remote desktop to your next message", attachScreenshot)),
    r.clipBtn,
    btn("Paste text…", "Put text on the remote clipboard, or type it into the focused window", () => rdpPasteText(r)),
    r.maxBtn = btn(document.body.classList.contains("rdp-max") ? "Restore" : "Maximize", "Give the remote desktop the whole window",
      () => rdpMaximize(r, !document.body.classList.contains("rdp-max"))),
    r.fitBtn = btn("Fit to window", "Resize the remote desktop to fill this tab", () => rdpFitToWindow(r)),
    btn("Reconnect", "Reconnect the remote desktop", () => rdpConnect(r)),
    h("span", { class: "spacer" }), r.status);
  r.host = h("div", { class: "term-host rdp-host" }, r.bar, r.view);
  setTimeout(renderVision, 0);
  $("#terms").append(r.host);
  r.keyboard = new Guacamole.Keyboard(r.view);
  r.keyboard.onkeydown = (keysym) => { rdpKey(r, 1, keysym); return false; };
  r.keyboard.onkeyup = (keysym) => { rdpKey(r, 0, keysym); };
  r.view.addEventListener("blur", () => r.keyboard.reset());
  r.view.addEventListener("mousedown", () => r.view.focus());
  new ResizeObserver(() => rdpFit(r)).observe(r.view);
  S.rdps[sess.id] = r;
  rdpConnect(r);
  return r;
}

function rdpConnect(r) {
  try { r.client?.disconnect(); } catch { /* already gone */ }
  clearTimeout(r.fitTimer);
  r.fitTimer = null;
  const client = new Guacamole.Client(new Guacamole.WebSocketTunnel(`ws://${location.host}/ws/rdp/${encodeURIComponent(r.id)}`));
  r.client = client;
  r.error = "";
  const display = client.getDisplay();
  r.view.replaceChildren(display.getElement());
  client.onstatechange = (st) => {
    if (client !== r.client) return;
    r.state = st;
    // the disconnect that follows an error keeps its reason (a wrong password, a security
    // mode the server refuses) on the bar after the toast is gone
    r.status.textContent = st === 5 && r.error ? `disconnected: ${r.error}` : RDP_STATES[st] || "";
    r.host.classList.toggle("rdp-off", st === 5);
    rdpFit(r);
  };
  client.onerror = (status) => {
    if (client !== r.client) return;
    r.error = status.message || `error ${status.code}`;
    r.status.textContent = `error: ${r.error}`;
    r.status.title = r.status.textContent;
    toast(`RDP ${r.id}: ${r.error}`, "error", 12000);
  };
  client.onclipboard = (stream, mimetype) => {
    if (!/^text\//.test(mimetype)) return;
    const reader = new Guacamole.StringReader(stream);
    let data = "";
    reader.ontext = (t) => { data += t; };
    reader.onend = () => { r.clipboard = data; r.clipBtn.disabled = !data.trim(); };
  };
  display.onresize = () => {
    if (client !== r.client) return;
    if (r.fitTimer) { clearTimeout(r.fitTimer); r.fitTimer = null; r.status.textContent = RDP_STATES[r.state] || ""; }
    rdpFit(r);
  };
  const mouse = new Guacamole.Mouse(display.getElement());
  mouse.onEach(["mousedown", "mousemove", "mouseup"], (e) => { if (r.state === 3) client.sendMouseState(e.state, true); });
  // The remote pointer becomes this page's pointer over the desktop; drawn into the display it
  // lags behind, and stays behind where the pointer last left the desktop like a second mouse.
  display.showCursor(false);
  display.oncursor = (canvas, x, y) => { if (!mouse.setCursor(canvas, x, y)) display.showCursor(true); };
  const [w, hh] = rdpViewSize(r);
  client.connect(`t=${encodeURIComponent(TOKEN)}&width=${w}&height=${hh}&dpi=96`);
}

function rdpKeys(r, keysyms) {
  if (r.state !== 3) throw new Error("The remote desktop is not connected.");
  for (const k of keysyms) r.client.sendKeyEvent(1, k);
  for (const k of [...keysyms].reverse()) r.client.sendKeyEvent(0, k);
  r.view.focus();
}

// A key the technician presses in the remote desktop's view. Not sent while a command is being
// typed there for them: it would land in the middle of the command.
function rdpKey(r, pressed, keysym) {
  if (r.state === 3 && !r.typingNow) r.client.sendKeyEvent(pressed, keysym);
}

function keysymFor(ch) {
  if (ch === "\n") return 0xFF0D;
  const c = ch.codePointAt(0);
  return (c >= 0x20 && c <= 0x7E) || (c >= 0xA0 && c <= 0xFF) ? c : 0x01000000 | c;
}

// Text is typed into a remote desktop as key presses, so a line break is the Enter key there
// (rdpTypeNow) and a tab would be the Tab key, which moves the focus or completes a name instead
// of standing in the text: text with a tab, or any other control character, is refused, and
// nothing of it is typed. (Until Nov 2026 a tab was pressed as Tab.)
function rdpTypable(text, what = "This text") {
  const plain = text.replace(/\r\n?/g, "\n");
  if (plain.includes("\t")) {
    throw new Error(`${what} has a tab character in it, which can't be typed into a remote desktop: there it is the Tab key, which moves the focus or completes a name. Replace the tab with spaces, or put the text on the remote clipboard (Paste text…) and paste it there.`);
  }
  if (/[\x00-\x09\x0b-\x1f\x7f-\x9f]/.test(plain)) throw new Error(`${what} has control characters in it, which can't be typed into a remote desktop as keys.`);
  return plain;
}

// Type text into whichever window has focus on the remote desktop (Run adds Enter). One text
// at a time per session: two typed at once would interleave their keystrokes.
function rdpType(r, text, enter) {
  r.typing = (r.typing || Promise.resolve()).catch(() => {}).then(() => rdpTypeNow(r, text, enter));
  return r.typing;
}

async function rdpTypeNow(r, text, enter) {
  if (r.state !== 3) throw new Error("The remote desktop is not connected.");
  const chars = [...rdpTypable(text)];
  // keys still held down there (the Ctrl+Shift of Ctrl+Shift+Enter pressed in the remote
  // desktop) would turn every character into a shortcut, and Enter into Ctrl+Shift+Enter
  r.keyboard?.reset();
  r.typingNow = true;                 // the technician's own keys wait until it is typed (rdpKey)
  try {
    for (let i = 0; i < chars.length; i++) {
      const k = keysymFor(chars[i]);
      r.client.sendKeyEvent(1, k);
      r.client.sendKeyEvent(0, k);
      if (i % 16 === 15) await new Promise((res) => setTimeout(res, 15));   // let the remote app keep up
    }
    if (enter) { r.client.sendKeyEvent(1, 0xFF0D); r.client.sendKeyEvent(0, 0xFF0D); }
  } finally {
    r.typingNow = false;
  }
}

function rdpPasteText(r) {
  const ta = h("textarea", { rows: 6, class: "mono", spellcheck: "false", placeholder: "Text to send to the remote desktop" });
  modal({ title: `Paste into ${r.id}`, guard: true, body: h("div", { class: "field" }, ta,
    h("div", { class: "muted small" }, "“Remote clipboard” puts it on the remote clipboard; then press Ctrl+V there. “Type it” types it into the focused window as key presses: every line break is the Enter key there, and text with a tab in it can't be typed.")),
    buttons: [{ label: "Cancel" },
      { label: "Type it", onClick: async () => { await rdpType(r, ta.value, false); } },
      { label: "Remote clipboard", kind: "primary", onClick: () => {
        if (r.state !== 3) throw new Error("The remote desktop is not connected.");
        const writer = new Guacamole.StringWriter(r.client.createClipboardStream("text/plain"));
        writer.sendText(ta.value);
        writer.sendEnd();
        toast("On the remote clipboard: press Ctrl+V in the remote desktop.", "ok", 4000);
        r.view.focus();
      } }] });
}

async function sendRdpClipboard(r) {
  if (!r.clipboard.trim()) return toast("Copy some text in the remote desktop first.");
  if (waitingResults(r.id).length) return openSendResults({ sid: r.id, text: r.clipboard });
  await sendExcerpt(r.id, r.clipboard, `Send copied text from ${r.id}`);
}

// ------------------------------------------------------------------ window sessions

// A window of another program on this screen (a ScreenConnect control window, a VM console),
// found by its X window id. The AI sees it only through screenshots the technician sends;
// commands for it are copied to the clipboard and pasted there by the technician.
const isWindowSession = (sid) => (S.state?.sessions || []).find((s) => s.id === sid)?.kind === "window";

async function pickWindow() {
  if (!S.state?.case) throw new Error("Start a case first.");
  const res = await api("GET", "/api/windows");
  if (!res.available) throw new Error(res.why);
  const name = h("input", { type: "text", placeholder: "Session name, e.g. the computer's name (optional)" });
  const os = h("input", { type: "text", value: "Windows", placeholder: "OS of the computer shown in it" });
  const list = h("div", { class: "win-list" });
  let chosen = null;
  const free = res.windows.filter((w) => !w.open);
  const render = () => list.replaceChildren(...(free.length ? free.map((w) =>
    h("button", { type: "button", class: `win-item${chosen === w ? " on" : ""}${w.visible ? "" : " hidden-win"}`,
      onclick: () => { chosen = w; if (!name.value.trim() || name.dataset.auto) { name.value = w.short_name; name.dataset.auto = "1"; } render(); } },
      h("span", { class: "win-title" }, w.title || "(no title)"),
      h("span", { class: "muted small" }, `${w.wm_class || w.instance || "?"} · ${w.width}×${w.height}${w.visible ? "" : " · minimised or on another workspace"}${w.remote_tool ? " · remote support" : ""}`)))
    : [h("div", { class: "muted" }, "No other windows found.")]));
  name.addEventListener("input", () => { delete name.dataset.auto; });
  render();
  modal({ title: "Open a window as a session", wide: true, guard: true,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "muted small" }, "Pick the window to work through, for example a ScreenConnect control window. The AI can't see it until you send a screenshot (you black out anything sensitive first). Commands for it are copied to your clipboard for you to paste there."),
      list, h("div", { class: "row" }, h("label", { class: "field", style: "flex:2" }, h("span", {}, "Name"), name),
        h("label", { class: "field", style: "flex:1" }, h("span", {}, "OS"), os))),
    buttons: [{ label: "Cancel" }, { label: "Open", kind: "primary", onClick: async () => {
      if (!chosen) throw new Error("Pick a window first.");
      const r = await api("POST", "/api/sessions", { kind: "window", xid: chosen.xid, name: name.value.trim(), os_hint: os.value.trim() });
      setTimeout(() => activateTab(r.id), 50);
    } }] });
}

function ensureWin(sess) {
  if (S.wins[sess.id]) return S.wins[sess.id];
  const w = { id: sess.id, copiedOk: false };
  const btn = (label, title, fn) => h("button", { type: "button", class: "small ghost", title, onclick: () => guarded(fn) }, label);
  w.status = h("span", { class: "rdp-status muted small win-status" });
  w.preview = h("img", { class: "win-preview", alt: "" });
  w.empty = h("div", { class: "win-help muted" },
    h("p", {}, h("b", {}, "Copy to run"), " on a command for this session puts it on your clipboard. Paste it into the window, in PowerShell or cmd as the AI says, and run it there."),
    h("p", {}, "Then send the result: ", h("b", {}, "Screenshot → chat"), ", or copy the output in the window and use ",
      h("b", {}, "Paste result → AI"), ". Commands ending in ", h("code", {}, "| clip"), " put their output on the clipboard for you. ",
      "While a command waits for its result, both open Send results with it filled in, for you to check and send."),
    h("p", {}, "This preview is only for you: nothing reaches the AI until you send it."));
  w.bar = h("div", { class: "rdp-bar" },
    needsVision(btn("Screenshot → chat", "Attach a screenshot of the window: to the waiting result in Send results, or else to your next message", attachScreenshot)),
    btn("Paste result → AI", "Send the text on your clipboard (output copied in the window): into the waiting result in Send results, or else on its own", () => sendWinClipboard(w)),
    btn("Refresh preview", "Show what the window looks like now (the preview stays here)", () => winPreview(w)),
    h("span", { class: "spacer" }), w.status);
  w.host = h("div", { class: "term-host rdp-host" }, w.bar, h("div", { class: "win-view" }, w.preview, w.empty));
  setTimeout(renderVision, 0);
  $("#terms").append(w.host);
  S.wins[sess.id] = w;
  return w;
}

async function winShot(sid, preview = false) {
  return (await api("GET", `/api/sessions/${encodeURIComponent(sid)}/shot${preview ? "?preview=1" : ""}`)).image;
}

// quiet: from switching tabs, which happens on every session change, so at most every few seconds
async function winPreview(w, quiet = false) {
  const sess = (S.state.sessions || []).find((s) => s.id === w.id);
  if (!sess || sess.exited) { w.status.textContent = "window closed"; w.preview.classList.remove("on"); return; }
  if (quiet && Date.now() - (w.shotAt || 0) < 3000) return;
  w.shotAt = Date.now();
  w.status.textContent = sess.wm_class || "";
  try {
    w.preview.src = await winShot(w.id, true);
    w.preview.classList.add("on");
  } catch (e) {
    w.preview.classList.remove("on");
    w.status.textContent = "can't capture";
    if (!quiet) throw e;
  }
}

async function sendWinClipboard(w) {
  const text = await clipRead().catch(() => "");
  if (!text.trim()) return toast("Your clipboard is empty: copy the output in the window first.");
  if (waitingResults(w.id).length) return openSendResults({ sid: w.id, text });
  await sendExcerpt(w.id, text, `Send copied text from ${w.id}`);
}

// ------------------------------------------------------------------ screenshots & redaction

// Every image goes through this before it is attached: drag rectangles to black out, then
// Attach. The pixels are replaced in this page, so the original never leaves it.
function redactImage(dataUrl, title = "Black out anything sensitive, then attach") {
  return new Promise((resolve) => {
    const img = new Image();
    img.onerror = () => resolve(null);
    img.onload = () => {
      const canvas = h("canvas", { class: "redact-canvas" });
      canvas.width = img.naturalWidth;
      canvas.height = img.naturalHeight;
      const ctx = canvas.getContext("2d");
      const rects = [];
      let drag = null, result = null;
      const draw = () => {
        ctx.globalAlpha = 1;
        ctx.globalCompositeOperation = "source-over";
        ctx.drawImage(img, 0, 0);
        ctx.fillStyle = "#000";                 // opaque black painted INTO the one bitmap: no layers
        for (const b of rects) ctx.fillRect(b.x, b.y, b.w, b.h);
        if (drag) {
          ctx.fillRect(drag.x, drag.y, drag.w, drag.h);
          ctx.strokeStyle = "#e5534b";
          ctx.lineWidth = Math.max(2, canvas.width / 500);
          ctx.strokeRect(drag.x, drag.y, drag.w, drag.h);
        }
        count.textContent = rects.length ? `${rects.length} area(s) blacked out` : "Nothing blacked out yet";
      };
      const pt = (e) => {
        const b = canvas.getBoundingClientRect();
        return { x: Math.max(0, Math.min(canvas.width, (e.clientX - b.left) * canvas.width / b.width)),
          y: Math.max(0, Math.min(canvas.height, (e.clientY - b.top) * canvas.height / b.height)) };
      };
      const move = (e) => {
        if (!drag) return;
        const p = pt(e);
        Object.assign(drag, { x: Math.min(drag.x0, p.x), y: Math.min(drag.y0, p.y), w: Math.abs(p.x - drag.x0), h: Math.abs(p.y - drag.y0) });
        draw();
      };
      // Snap outwards to whole pixels: a fractional box would be anti-aliased, leaving its
      // edge pixels only partly black, with a trace of what was under them.
      const snap = (b) => {
        const x = Math.floor(b.x), y = Math.floor(b.y);
        return { x, y, w: Math.min(canvas.width, Math.ceil(b.x + b.w)) - x, h: Math.min(canvas.height, Math.ceil(b.y + b.h)) - y };
      };
      const up = () => {
        if (drag && drag.w > 2 && drag.h > 2) rects.push(snap(drag));
        drag = null;
        draw();
      };
      canvas.addEventListener("mousedown", (e) => { e.preventDefault(); const p = pt(e); drag = { x0: p.x, y0: p.y, x: p.x, y: p.y, w: 0, h: 0 }; });
      window.addEventListener("mousemove", move);
      window.addEventListener("mouseup", up);
      const count = h("span", { class: "muted small" });
      const zoom = h("button", { type: "button", class: "small", onclick: () => {
        canvas.classList.toggle("fit");
        zoom.textContent = canvas.classList.contains("fit") ? "Actual size" : "Fit to window";
      } }, "Fit to window");
      const m = modal({ title, wide: true,
        body: h("div", { class: "redact" }, h("div", { class: "row", style: "align-items:center" }, h("div", { class: "muted small", style: "flex:1" },
          "Drag over anything that shouldn't reach the AI (names, addresses, keys). Blacked-out areas are replaced with black pixels before the image leaves this window. ", count), zoom),
          h("div", { class: "redact-wrap" }, canvas)),
        buttons: [
          { label: "Undo", onClick: () => { rects.pop(); draw(); return true; } },
          { label: "Clear", onClick: () => { rects.length = 0; draw(); return true; } },
          { label: "Cancel" },
          { label: "Attach", kind: "primary", onClick: () => { drag = null; draw(); result = canvas.toDataURL("image/png"); } }],
        // (the server also re-encodes every image from its pixels, dropping all metadata)
        onClose: () => {
          window.removeEventListener("mousemove", move);
          window.removeEventListener("mouseup", up);
          resolve(result);
        } });
      m.box.classList.add("xl");
      draw();
    };
    img.src = dataUrl;
  });
}

// Fit an image within `max` px on its long side. Images already within it are left untouched
// (every resample softens text); larger ones are halved step by step, then scaled once.
const IMAGE_MAX = 2048;
// Resolves null for an image this browser can't decode (HEIC from a phone, TIFF, a broken file).
function shrinkImage(dataUrl, max = IMAGE_MAX, type = "image/png", quality = 0.9) {
  return new Promise((resolve) => {
    const img = new Image();
    img.onerror = () => resolve(null);
    img.onload = () => {
      let w = img.naturalWidth, hh = img.naturalHeight;
      if (Math.max(w, hh) <= max && dataUrl.startsWith(`data:${type}`)) return resolve(dataUrl);
      let src = img;
      while (Math.max(w, hh) / 2 >= max) {
        const c = document.createElement("canvas");
        c.width = Math.round(w / 2); c.height = Math.round(hh / 2);
        const cx = c.getContext("2d"); cx.imageSmoothingQuality = "high";
        cx.drawImage(src, 0, 0, c.width, c.height);
        src = c; w = c.width; hh = c.height;
      }
      const scale = Math.min(1, max / Math.max(w, hh));
      const c = document.createElement("canvas");
      c.width = Math.round(w * scale); c.height = Math.round(hh * scale);
      const cx = c.getContext("2d");
      cx.imageSmoothingQuality = "high";
      cx.drawImage(src, 0, 0, c.width, c.height);
      resolve(c.toDataURL(type, quality));
    };
    img.src = dataUrl;
  });
}

// Screenshot of the active session (terminal or remote desktop) -> redaction -> attachment.
async function attachScreenshot() {
  needVision();
  const sess = activeSession();
  if (!sess) return toast("Open and select a session first.");
  const r = S.rdps[sess.id], w = S.wins[sess.id];
  if (pendingImages.length >= 4 && !((r || w) && waitingResults(sess.id).length)) return toast("Up to four images per message.");
  let shot;
  if (r) {
    if (r.state !== 3) return toast("The remote desktop is not connected.");
    shot = r.client.getDisplay().flatten().toDataURL("image/png");
  } else if (w) {
    shot = await winShot(sess.id);
    w.preview.src = shot;
    w.preview.classList.add("on");
  } else {
    shot = terminalScreenshot(sess.id);
  }
  const redacted = await redactImage(shot, `Screenshot of ${sess.id}: black out anything sensitive`);
  if (!redacted) return;
  if ((r || w) && waitingResults(sess.id).length) return openSendResults({ sid: sess.id, image: await shrinkImage(redacted) });
  pendingImages.push(await shrinkImage(redacted));
  renderAttachments();
  const input = $("#chat-input");
  if (!input.value.trim()) {
    input.value = r ? `This is what I see on the remote desktop of session \`${sess.id}\` right now (screenshot attached).`
      : w ? `This is what the window of session \`${sess.id}\` shows right now (screenshot attached).`
        : `This is what I see in the terminal of session \`${sess.id}\` right now (screenshot attached).`;
    saveDraftSoon();
  }
  input.focus();
  input.selectionStart = input.selectionEnd = input.value.length;
}

// ------------------------------------------------------------------ queue

const STATUS_LABEL = { pending: "pending", ran: "ran", inserted: "inserted", skipped: "skipped", sent: "sent to AI", withdrawn: "withdrawn by AI" };
const HIDDEN_WHEN_DONE = ["sent", "withdrawn"];

const readyItems = () => (S.state?.queue || []).filter((i) => ["ran", "inserted", "skipped"].includes(i.status));

function sessionOptions(item) {
  const sessions = S.state.sessions || [];
  const opts = sessions.map((s) => h("option", { value: s.id, selected: s.id === item.session_id }, s.exited ? `${s.id} (closed)` : s.id));
  if (!sessions.some((s) => s.id === item.session_id)) {
    opts.unshift(h("option", { value: item.session_id, selected: true }, `${item.session_id || "?"} (not open)`));
  }
  return opts;
}

const queueEmpty = h("div", { class: "empty" }, "No commands queued.");

// Rows move while the AI works: it withdraws and reorders items, a reviewer's verdict makes a row
// taller, a result is sent and its row goes. Run is one click, so a click that lands on a row
// which came to be under the pointer less than MOVED_MS ago is taken to have been meant for what
// was there before: it does nothing, and the row flashes. Each row's place in the list is noted
// after every change to the queue's layout, and a row that is new or somewhere else has moved.
// The chat's cards are held to the same rule while the chat is redrawn or follows its end.
// (Until Nov 2026 the click ran whatever had arrived under it.)
const MOVED_MS = 400;
function noteRowsMoved() {
  const now = performance.now();
  for (const row of S.rows.values()) {
    const top = row.offsetTop;
    if (row._top !== undefined && row._top !== top) row._movedAt = now;
    row._top = top;
  }
}
function justMoved(el, movedAt) {
  if (performance.now() - (movedAt ?? -Infinity) >= MOVED_MS) return false;
  el.classList.remove("moved");
  void el.offsetWidth;                // so the flash starts again
  el.classList.add("moved");
  return true;
}

function renderQueue() {
  if (!S.state) return;
  const showDone = $("#show-done").checked;
  const items = S.state.queue.filter((i) => showDone || !HIDDEN_WHEN_DONE.includes(i.status));
  const list = $("#queue-list");
  const keep = new Set(items.map((i) => i.num));
  for (const [num, row] of S.rows) if (!keep.has(num)) { unwatchCommandBox($(".cmd", row)); row.remove(); S.rows.delete(num); }
  items.forEach((item, idx) => {
    let row = S.rows.get(item.num);
    if (!row) {
      row = buildRow(item);
      S.rows.set(item.num, row);
      if (S.queueDrawn) row._movedAt = performance.now();      // a new row, where there was another or none
    }
    updateRow(row, item);
    if (list.children[idx] !== row) list.insertBefore(row, list.children[idx] || null);
  });
  S.queueDrawn = true;
  noteRowsMoved();
  requestAnimationFrame(noteRowsMoved);       // and once the command boxes have been measured (updateRow)
  if (!items.length) {
    if (!queueEmpty.isConnected) list.append(queueEmpty);
  } else queueEmpty.remove();
  const pending = S.state.queue.filter((i) => i.status === "pending").length;
  const ready = readyItems().length;
  $("#queue-count").textContent = `${pending} pending · ${ready} ready to send`;
  $("#send-results-btn").textContent = ready ? `Send results (${ready})` : "Send results";
  $("#send-results-btn").disabled = !!S.state.busy || ready === 0;
  renderChatResults();
  updateProposalCards();
  if (!S.state.busy) renderStatus();
}

// Past the neighbour shown: with sent and withdrawn items hidden, one step in the whole queue
// could swap with one of them, and nothing would seem to move.
function moveItem(num, dir) {
  const all = S.state.queue, showDone = $("#show-done").checked;
  const shown = all.filter((i) => showDone || !HIDDEN_WHEN_DONE.includes(i.status));
  const next = shown[shown.findIndex((i) => i.num === num) + dir];
  if (!next) return;
  const delta = all.findIndex((i) => i.num === next.num) - all.findIndex((i) => i.num === num);
  return api("POST", `/api/queue/${num}/move`, { delta });
}

function renderChatResults() {
  const b = $("#chat-results-btn");
  const ready = readyItems().length;
  b.classList.toggle("hidden", !ready);
  b.textContent = `Results (${ready})`;
  b.disabled = !!S.state?.busy;
}

function autosize(ta) { ta.style.height = "auto"; ta.style.height = `${ta.scrollHeight + 2}px`; }

// ---- a command, where it can be run from: a queue row's box and a chat card's.
// What the box shows is what Run types, so the box never cuts a command short without saying so.
// It is as tall as its text, up to a generous height (the stylesheet's max-height); a command
// taller than that (a tool transfer is megabytes of base64) scrolls inside the box, behind a
// scroll bar that is always drawn, and the line under the box says how much there is. A command of
// several lines always has its count there. The box is measured again whenever its size on the
// page changes (a ResizeObserver: the queue un-collapsed, a pane or the window resized, the row
// first laid out), when its text changes and when a font arrives. (Until Nov 2026 the box was
// measured once and clipped the rest with no scroll bar: built while the queue was collapsed, a
// row showed the first line of a command and Run typed all of it.)
const commandBoxes = new Map();     // box -> { note: the line under it, text: () => what it holds, … }
const commandResize = new ResizeObserver((entries) => {
  for (const e of entries) fitCommandBox(e.target);
  noteRowsMoved();
});
function watchCommandBox(box, note, text) {
  commandBoxes.set(box, { note, text, sized: null, what: "", lines: 1, fitText: null, fitWidth: 0 });
  commandResize.observe(box);
}
function unwatchCommandBox(box) {
  commandBoxes.delete(box);
  commandResize.unobserve(box);
}

function fitCommandBox(box, again = false) {
  const info = commandBoxes.get(box);
  if (!info) return;
  const text = info.text();
  if (info.sized !== text) {
    const bytes = new Blob([text]).size;
    info.sized = text;
    info.lines = text.split("\n").length;
    info.what = `${info.lines.toLocaleString("en")} line${info.lines === 1 ? "" : "s"}`
      + (bytes >= 1048576 ? `, ${(bytes / 1048576).toFixed(1)} MB` : bytes >= 1024 ? `, ${(bytes / 1024).toFixed(1)} kB` : "");
  }
  let more = false;
  if (box.isConnected && box.clientWidth) {     // laid out: a row in a collapsed queue is measured when it shows
    // a textarea is given its height; measured again only when its text or its width changed (or a
    // font came), and with the list and the box left scrolled where they were
    if (box.localName === "textarea" && (again || info.fitText !== text || info.fitWidth !== box.clientWidth)) {
      const list = $("#queue-list"), at = [list.scrollTop, box.scrollTop];
      box.style.height = "auto";
      box.style.height = `${box.scrollHeight + 2}px`;
      if (list.scrollTop !== at[0]) list.scrollTop = at[0];
      if (box.scrollTop !== at[1]) box.scrollTop = at[1];
      info.fitText = text;
      info.fitWidth = box.clientWidth;
    }
    more = box.scrollHeight > box.clientHeight + 1;
  }
  box.classList.toggle("long", more);
  // a card's box that scrolls can be scrolled from the keyboard too
  if (box.localName !== "textarea") { if (more) box.setAttribute("tabindex", "0"); else box.removeAttribute("tabindex"); }
  info.note.textContent = more ? `${info.what}: scroll the box to read all of it` : info.lines > 1 ? info.what : "";
}
function fitCommandBoxes() { for (const box of commandBoxes.keys()) fitCommandBox(box, true); }

// The reviewer's verdict on a queue item: { cls, icon, label } or null.
const REVIEW_LEVEL = {
  ok: { icon: "✓", label: "Reviewer: looks fine" },
  care: { icon: "⚠", label: "Reviewer: proceed with care" },
  stop: { icon: "✗", label: "Reviewer: do not run" },
};

function reviewLine(item) {
  const r = item.review || {};
  if (!r.status) return null;
  if (r.status === "checking") return h("div", { class: "qreview checking" }, h("span", { class: "spinner" }), " Reviewer checking…");
  if (r.status === "error") return h("div", { class: "qreview error", title: r.error }, `Review not run: ${r.error}`);
  const lv = REVIEW_LEVEL[r.level] || { icon: "•", label: `Reviewer: ${r.verdict || "no verdict"}` };
  return pressable(h("div", { class: `qreview ${r.level || ""}`, title: `${r.model}${r.auto ? " (automatic)" : ""} — click for the full review`,
    onclick: () => showReview(item) },
    h("b", {}, `${lv.icon} ${lv.label}`), r.summary ? ` — ${r.summary}` : "", r.tee_attested ? [" ", teeMark(r)] : null,
    r.data ? h("div", { class: "qreview-data" }, `🔍 Reviewer: ${r.data}`) : null));
}

function showReview(item) {
  const r = item.review || {};
  modal({ title: `Second opinion on #${item.num}`, wide: true, body: h("div", {},
    h("pre", { class: "prompt-text" }, item.command),
    h("div", { class: "muted small" }, `Reviewer: ${r.model} (${r.tier})${r.auto ? " · automatic" : ""}${r.different_model ? "" : " — same model as the proposer"}`,
      r.tee_attested ? [" ", teeMark(r)] : null),
    h("div", { class: "pre" }, r.text)), buttons: [{ label: "Close" }] });
}

// The server took characters out of the command that the queue can't show faithfully (control
// codes, bidi overrides, zero-width or tag characters): what is shown is what will be typed.
function invisText(item) {
  return `⚠ Hidden characters were taken out of this command, so what you see is what runs (${item.hidden.join("; ")}). From the AI, that is a sign of prompt injection: check it.`;
}

function sensitiveTitle(item) {
  return `May expose sensitive data:\n${item.sensitive.map((x) => `• ${x}`).join("\n")}\n\nNot run by Ctrl+Shift+Enter. Output is redacted before sending, but only on a best-effort basis: check it.`;
}

// A row's box holds the item's command, or what the technician has typed over it and not saved
// yet (row._unsaved): an update of the queue leaves that alone, so the box never goes back to the
// saved command behind the technician's back. Emptied, it says so and stays empty: Run and Insert
// type nothing from an empty box (runItemNow), and Escape brings the saved command back. (Until
// Nov 2026 an emptied box was not saved, and Run typed the command it no longer showed.)
function buildRow(item) {
  const num = item.num;
  const saved = () => S.state.queue.find((i) => i.num === num)?.command ?? "";
  const cmd = h("textarea", { class: "cmd", rows: 1, spellcheck: "false", "aria-label": `Command #${num}`,
    placeholder: "Empty: Run and Insert type nothing. Skip the item to leave it out, or press Esc to get its command back." });
  const size = h("div", { class: "cmd-size" });
  const sel = h("select", { class: "sess", "aria-label": `Session for #${num}`, onchange: (e) => guarded(() => saveTarget(num, e.target.value)) });
  const row = h("div", { class: "qitem", "data-num": num },
    h("div", { class: "num" }, `#${num}`),
    sel,
    h("div", {}, cmd, size, h("div", { class: "purpose" }), h("div", { class: "rollback" }), h("div", { class: "cuts" }),
      h("div", { class: "invis" }), h("div", { class: "sens" }), h("div", { class: "qreview-slot" }), h("div", { class: "note" })),
    h("div", { class: "meta" }, h("span", { class: "badge risk" }), h("span", { class: "badge sensitive" }), h("span", { class: "group" }), h("span", { class: "status" })),
    h("div", { class: "actions" }));
  watchCommandBox(cmd, size, () => cmd.value);
  cmd.addEventListener("input", () => {
    row._unsaved = cmd.value.trim() !== saved();
    cmd.classList.toggle("empty", !cmd.value.trim());
    fitCommandBox(cmd);
  });
  cmd.addEventListener("change", () => guarded(() => saveCommand(num, cmd.value)));
  cmd.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !row._unsaved) return;
    e.preventDefault();
    row._unsaved = false;
    cmd.value = saved();
    cmd.classList.remove("empty");
    fitCommandBox(cmd);
  });
  return row;
}

// The queue event follows on the events socket, maybe after this returns: the reply updates the
// item here at once, so Run right after an edit types (and confirms) the edited command. An
// emptied box is not a command and is not saved: the item is skipped, not blanked.
async function saveCommand(num, value) {
  const item = S.state.queue.find((i) => i.num === num), row = S.rows.get(num);
  if (!item || !value.trim()) return;
  if (item.command !== value.trim()) {
    const r = await api("POST", `/api/queue/${num}`, { command: value });   // throws: Run must not type the old one
    if (r.item) Object.assign(item, r.item);
  }
  if (!row) return;
  row._unsaved = false;
  // the command as the server keeps it (trimmed, hidden characters taken out) is what the box shows
  const box = $(".cmd", row);
  if (document.activeElement !== box && box.value !== item.command) {
    box.value = item.command;
    fitCommandBox(box);
  }
}

// The session an item is for, as its list shows. One the server refuses puts the list back on the
// session the item has, so the list never names a session other than the one Run types into.
async function saveTarget(num, sid) {
  const item = S.state.queue.find((i) => i.num === num);
  if (!item || item.session_id === sid) return;
  try {
    const r = await api("POST", `/api/queue/${num}`, { session_id: sid });
    if (r.item) Object.assign(item, r.item);
  } catch (e) {
    const row = S.rows.get(num), now = S.state.queue.find((i) => i.num === num);
    if (row && now) { row._sessKey = null; updateRow(row, now); }
    throw e;
  }
}

// Run types what the server has recorded, which is what the technician was shown: the item as it
// is on this page when the last dialog closes, then as the server answers when it is marked run.
// If either differs from what was shown (another window edited it, the AI withdrew it), nothing
// is typed, the item is pending again and the row is pointed out. (Until Nov 2026 Run typed the
// command this page remembered from before its dialogs.)
function changedMeanwhile(num) {
  flashQueueItem(num);
  return new Error(`#${num} changed while you were starting it, so nothing was typed. Check it in the queue, then run it again.`);
}
function stillAsShown(shown) {
  const now = S.state.queue.find((i) => i.num === shown.num);
  if (!now || now.status !== "pending" || now.command !== shown.command || now.session_id !== shown.session_id) throw changedMeanwhile(shown.num);
}
async function markStarted(shown, status) {
  stillAsShown(shown);
  // the server records the transcript position with the status, so the output capture starts here;
  // it refuses an item that is no longer pending
  const r = await api("POST", `/api/queue/${shown.num}`, { status });
  const now = r.item || shown;
  if (now.command !== shown.command || now.session_id !== shown.session_id) {
    await api("POST", `/api/queue/${shown.num}`, { status: "pending" }).catch(() => {});
    throw changedMeanwhile(shown.num);
  }
  return now;
}

function elapsed(ts) {
  const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

function tickElapsed() {
  for (const item of S.state?.queue || []) {
    if (!item.ran_at || !["ran", "inserted"].includes(item.status)) continue;
    const el = S.rows.get(item.num)?.querySelector(".status");
    if (el) el.textContent = `${item.status} · ${elapsed(item.ran_at)} ago`;
  }
}

function updateRow(row, item) {
  const pending = item.status === "pending";
  row.className = `qitem risk-${item.risk}${HIDDEN_WHEN_DONE.includes(item.status) ? " done" : ""}${item.status === "withdrawn" ? " withdrawn" : ""}`;
  const cmd = $(".cmd", row);
  if (!pending) row._unsaved = false;
  if (document.activeElement !== cmd && !row._unsaved) cmd.value = item.command;
  cmd.readOnly = !pending;
  cmd.classList.toggle("empty", pending && !cmd.value.trim());
  requestAnimationFrame(() => fitCommandBox(cmd));
  const sel = $(".sess", row);
  // rebuilt only when it changes: a rebuild closes the dropdown open under the mouse
  const sessKey = JSON.stringify([item.session_id, (S.state.sessions || []).map((s) => [s.id, s.exited])]);
  if (row._sessKey !== sessKey) {
    row._sessKey = sessKey;
    sel.replaceChildren(...sessionOptions(item));
  }
  sel.disabled = !pending;
  $(".purpose", row).textContent = item.purpose + (item.edited ? "  (edited)" : "") + (item.recipe ? `  [recipe ${item.recipe}]` : "");
  // a command the AI called read-only that the local rules don't know as a reader (item.unconfirmed)
  // is shown as modifying: what is said of it is that, not that a change came without its rollback
  const noRollback = !item.rollback && item.risk !== "read_only" && !item.dry_run_of;
  $(".rollback", row).textContent = item.rollback ? `Rollback: ${item.rollback}`
    : !noRollback ? "" : item.unconfirmed ? "The AI calls this read-only; the local rules don't know the command, so check what it does" : "No rollback given";
  $(".rollback", row).classList.toggle("missing", noRollback);
  $(".cuts", row).textContent = item.cuts_session ? `⚠ Cuts this session: ${item.cuts_session}` : "";
  $(".invis", row).textContent = item.hidden?.length ? invisText(item) : "";
  const sensList = item.sensitive || [];
  $(".sens", row).textContent = sensList.length ? `🔍 May expose sensitive data: ${sensList.join("; ")}` : "";
  const sb = $(".badge.sensitive", row);
  sb.textContent = sensList.length ? "sensitive" : "";
  sb.hidden = !sensList.length;
  sb.title = sensList.length ? sensitiveTitle(item) : "";
  $(".qreview-slot", row).replaceChildren(...[reviewLine(item)].filter(Boolean));
  $(".note", row).textContent = item.note ? `Note: ${item.note}` : "";
  const grp = $(".group", row);
  grp.textContent = item.group ? `⇄ ${item.group}` : "";
  grp.title = item.group ? "Paired probe: run the whole group together" : "";
  const badge = $(".risk", row);
  badge.className = `badge risk ${item.risk}`;
  badge.textContent = item.risk.replace("_", " ");
  badge.title = [`Model said: ${item.model_risk}`, ...item.risk_reasons.map((r) => `Local rule: ${r}`)].join("\n");
  const status = $(".status", row);
  status.className = `status ${item.status}`;
  status.textContent = STATUS_LABEL[item.status];
  if (item.ran_at && (item.status === "ran" || item.status === "inserted")) status.textContent += ` · ${elapsed(item.ran_at)} ago`;

  const actions = $(".actions", row);
  const sessOpen = (S.state.sessions || []).some((s) => s.id === item.session_id && !s.exited);
  // the buttons are rebuilt only when which ones show, or how, changes (a rebuild under a click
  // can lose it), so they act on the item as it is when clicked
  const actKey = JSON.stringify([item.status, item.risk, item.group, item.dry_run, item.watch, item.dry_run_of, sessOpen,
    isWindowSession(item.session_id)]);
  if (row._actKey === actKey) return;
  row._actKey = actKey;
  const num = item.num;
  const now = () => S.state.queue.find((i) => i.num === num) || item;
  const btn = (label, fn, kind = "", title = "") => h("button", { class: `small ${kind}`, title, onclick: () => guarded(fn) }, label);
  const steady = (fn) => () => (justMoved(row, row._movedAt) ? undefined : fn());     // not on a row that just moved here
  const set = (status, extra = {}) => api("POST", `/api/queue/${num}`, { status, ...extra });
  const btns = [];
  if (pending) {
    if (isWindowSession(item.session_id)) {
      const copy = btn("Copy to run", steady(() => runItem(item.num, "run")), item.risk === "disruptive" ? "danger" : "primary", "Copy the command to paste into the window, and mark it run");
      copy.disabled = !sessOpen;
      btns.push(copy);
    } else {
      const run = btn("Run", steady(() => runItem(item.num, "run")), item.risk === "disruptive" ? "danger" : "primary", "Type into the terminal and press Enter");
      const ins = btn("Insert", steady(() => runItem(item.num, "insert")), "", "Type into the terminal without pressing Enter");
      run.disabled = ins.disabled = !sessOpen;
      btns.push(run, ins);
    }
    if (item.group) btns.push(btn("Run group", steady(() => runGroup(item.group)), "", "Type every pending item of this group at the same moment"));
    if (item.dry_run) btns.push(btn("Dry run", () => api("POST", `/api/queue/${item.num}/dry-run`), "", `Queue the rehearsal first (${item.dry_run.description}): ${item.dry_run.command}`));
    if (item.risk === "read_only" && !item.watch && !item.dry_run_of) btns.push(btn("Watch", () => watchItem(now()), "", "Repeat this read-only command for a bounded time and keep only the changes"));
    btns.push(btn("2nd opinion", () => secondOpinion(now()), "", "Ask a reviewer model what this command does and what could go wrong"));
    btns.push(btn("Skip…", () => skipItem(now()), "", "Skip, with a reason for the AI"),
      btn("Force skip", () => forceSkip(now()), "ghost", "Skip in one click; the AI is told you chose not to run it"),
      btn("↑", () => moveItem(item.num, -1), "ghost", "Move up"),
      btn("↓", () => moveItem(item.num, 1), "ghost", "Move down"));
    btns.at(-2).setAttribute("aria-label", `Move #${num} up`);
    btns.at(-1).setAttribute("aria-label", `Move #${num} down`);
  } else if (item.status === "ran" || item.status === "inserted") {
    btns.push(btn("Preview", () => previewCapture(now())), btn("Reset", () => set("pending"), "ghost", "Back to pending"));
  } else if (item.status === "skipped") {
    btns.push(btn("Unskip", () => set("pending", { note: "" }), "ghost"));
  } else if (item.status === "withdrawn") {
    btns.push(btn("Restore", () => set("pending", { note: "" }), "ghost", "Put it back in the queue as pending"));
  }
  btns.push(btn("Copy", async () => { await clipWrite(now().command); toast("Command copied.", "ok", 2000); }, "ghost", "Copy the command text"));
  actions.replaceChildren(...btns);
}

function flashQueueItem(num) {
  if (!$("#show-done").checked && HIDDEN_WHEN_DONE.includes(S.state.queue.find((i) => i.num === num)?.status)) {
    $("#show-done").checked = true;
    renderQueue();
  }
  const row = S.rows.get(num);
  if (!row) return;
  row.scrollIntoView({ block: "nearest", behavior: "smooth" });
  row.classList.remove("flash");
  void row.offsetWidth;
  row.classList.add("flash");
}

// `readOnly` (Ctrl+Shift+Enter): run only a plain read-only command, as it is after saving the
// box, which may have just turned it into something else. A second click while the first is
// still under way (a dialog, the status on its way) does nothing.
async function runItem(num, mode, opts = {}) {
  if (S.running.has(num)) return;
  S.running.add(num);
  try {
    await runItemNow(num, mode, opts);
  } finally {
    S.running.delete(num);
  }
}

// The row's box and session list are saved first, so the item is what the row shows.
async function saveRow(num) {
  const row = S.rows.get(num);
  if (!row) return;
  const cmd = $(".cmd", row), sel = $(".sess", row);
  if (!cmd.value.trim()) {
    flashQueueItem(num);
    throw new Error(`The command box of #${num} is empty, so nothing was typed. To leave the command out, skip the item; to get the command back, press Escape in its box.`);
  }
  await saveCommand(num, cmd.value);
  if (!sel.disabled) await saveTarget(num, sel.value);
}

async function runItemNow(num, mode, { readOnly = false } = {}) {
  await saveRow(num);
  const item = S.state.queue.find((i) => i.num === num);
  if (!item) throw new Error(`#${num} is no longer in the queue.`);
  if (readOnly && (item.risk !== "read_only" || item.sensitive?.length || item.review?.level === "stop")) {
    flashQueueItem(num);
    return toast(`#${num} is no longer a plain read-only command after your edit: run it with its own Run button.`);
  }
  const sess = (S.state.sessions || []).find((s) => s.id === item.session_id);
  if (!sess || sess.exited) throw new Error(`Session ${item.session_id} is not open. Pick another target.`);
  const rv = item.review?.status === "done" ? item.review : null;
  const rvBox = rv ? h("div", { class: `qreview ${rv.level || ""}` }, h("b", {}, `${(REVIEW_LEVEL[rv.level] || { icon: "•" }).icon} Second opinion (${rv.model}): `),
    rv.summary || rv.verdict, rv.tee_attested ? [" ", teeMark(rv)] : null,
    rv.data ? h("div", { class: "qreview-data" }, `🔍 ${rv.data}`) : null) : null;
  if (item.risk !== "disruptive" && rv?.level === "stop") {
    const ok = await confirmModal("The reviewer said not to run this", h("div", {}, rvBox,
      h("pre", { class: "prompt-text" }, item.command), h("div", { class: "pre small" }, rv.text),
      h("p", {}, `Target: ${sess.id} (${sess.target})`)), mode === "run" ? "Run it anyway" : "Insert it anyway", "danger");
    if (!ok) return;
  }
  if (item.risk === "disruptive") {
    const reasons = item.risk_reasons.length ? ` (${item.risk_reasons.join(", ")})` : "";
    const review = h("div", { class: "review hidden" });
    const ok = await confirmModal(item.cuts_session ? "This will cut your own session" : "Disruptive command",
      h("div", {}, h("p", {}, `This command is flagged DISRUPTIVE${reasons}. It may interrupt service, lose data or cut off access.`),
        item.cuts_session ? h("div", { class: "warnbox" }, `Blast radius: it ${item.cuts_session}. You will lose this terminal; make sure you can get back in (console, another path, or a scheduled re-enable).`) : null,
        rvBox,
        h("pre", { class: "prompt-text" }, item.command),
        item.rollback ? h("p", { class: "small" }, `Rollback: ${item.rollback}`) : h("p", { class: "small warn" }, "No rollback was given for this command."),
        h("p", {}, `Target: ${sess.id} (${sess.target})`),
        h("button", { type: "button", class: "small", onclick: async (e) => {
          const asked = e.target;
          asked.disabled = true; review.classList.remove("hidden"); review.textContent = "Asking the reviewer…";
          try {
            const r = await api("POST", `/api/queue/${num}/review`);
            review.replaceChildren();
            add(review, h("b", {}, `Second opinion (${r.model}${r.different_model ? "" : ", same model as the proposer"}): `),
              teeMark(r), h("div", { class: "pre" }, r.text));
            asked.textContent = "Ask again";
          } catch (err) {
            review.textContent = `The reviewer couldn't be asked: ${err.message}`;
          } finally {
            asked.disabled = false;       // to ask again, whether it answered or not
          }
        } }, rv ? "Ask again" : "Get a second opinion"), review),
      mode === "run" ? "Run it" : "Insert it", "danger");
    if (!ok) return;
  }
  const w = S.wins[sess.id];
  if (w) {
    if (!w.copiedOk) {
      const ok = await confirmModal("Copy for the window", h("div", {},
        h("p", {}, `Commands for ${sess.id} aren't typed for you: this copies the command to your clipboard. Paste it into the window, in the shell the AI named, and run it there.`),
        h("pre", { class: "prompt-text" }, item.command),
        item.purpose ? h("p", { class: "muted small" }, item.purpose) : null,
        h("p", { class: "muted small" }, "Then send the result with Screenshot → chat, or copy the output there and use Paste result → AI. You won't be asked again for this session.")),
      "Copy it", "primary");
      if (!ok) return;
      w.copiedOk = true;
    }
    // The clipboard first: an item isn't marked run while the clipboard still holds something
    // else. The server then refuses an item that changed while a dialog was open (withdrawn).
    stillAsShown(item);
    await clipWrite(item.command);
    try {
      await markStarted(item, "ran");
    } catch (e) {
      throw new Error(`${e.message} The command had been copied to your clipboard already: don't paste it.`);
    }
    activateTab(sess.id, false);
    toast(`#${num} copied: paste it into ${sess.id}.`, "ok", 4000);
    return;
  }
  const r = S.rdps[sess.id];
  if (r) {
    if (r.state !== 3) throw new Error(`The remote desktop ${sess.id} is not connected.`);
    rdpTypable(item.command, `The command of #${num}`);
    // Insert is there to leave the last word to the technician; in a remote desktop every line
    // break of a command is Enter, so all but its last line would run at once: asked every time
    const lines = item.command.split("\n").length, eachEnter = mode === "insert" && lines > 1;
    if (!r.typedOk || eachEnter) {
      const ok = await confirmModal(eachEnter ? "Insert will press Enter at each line break" : "Type into the remote desktop", h("div", {},
        h("p", {}, `This types the command into whichever window has focus on ${sess.id}${mode === "run" ? " and presses Enter" : ""}. Click into the right window first (for example an elevated PowerShell).`),
        eachEnter ? h("div", { class: "warnbox" }, `This command has ${lines} lines. In a remote desktop each line break is typed as the Enter key, so every line but the last runs as soon as it is typed; Insert holds back only the Enter after the last line.`) : null,
        h("pre", { class: "prompt-text" }, item.command),
        h("p", { class: "muted small" }, "Output isn't captured from a remote desktop: copy it there and use Clipboard → AI, or attach a screenshot. "
          + (eachEnter ? "Inserting a command of several lines is asked about every time." : "You won't be asked again for this session."))),
      mode === "run" ? "Type and press Enter" : eachEnter ? "Type it, line breaks as Enter" : "Type it", eachEnter ? "danger" : "primary");
      if (!ok) return;
      r.typedOk = true;
    }
    activateTab(sess.id);
    const now = await markStarted(item, mode === "run" ? "ran" : "inserted");
    await rdpType(r, now.command, mode === "run");
    return;
  }
  activateTab(sess.id);
  const t = S.terms[sess.id];
  if (!t?.ws) throw new Error("Terminal is not connected.");
  const now = await markStarted(item, mode === "run" ? "ran" : "inserted");
  markOutput(t, num);
  t.term.paste(now.command);
  if (mode === "run") termSend(t, { type: "input", data: "\r" });
  t.term.focus();
}

async function runGroup(group) {
  const nums = (await api("GET", `/api/queue/group/${encodeURIComponent(group)}`)).nums;
  if (!nums.length) return toast("Nothing pending in that group.");
  for (const n of nums) await saveRow(n);
  const items = nums.map((n) => S.state.queue.find((i) => i.num === n));
  if (items.some((i) => !i)) throw new Error("An item of that group is no longer in the queue.");
  if (items.some((i) => isWindowSession(i.session_id))) {
    throw new Error("This group includes a window session, whose commands you paste by hand: run its items one at a time.");
  }
  const sessionOf = (i) => (S.state.sessions || []).find((s) => s.id === i.session_id);
  const ready = () => {
    for (const i of items) {
      const sess = sessionOf(i), up = S.rdps[i.session_id] ? S.rdps[i.session_id].state === 3 : S.terms[i.session_id]?.ws;
      if (!sess || sess.exited || !up) throw new Error(`Session ${i.session_id} is not open or not connected.`);
      if (S.rdps[i.session_id]) rdpTypable(i.command, `The command of #${i.num}`);
    }
  };
  ready();
  // One click types several commands, into several sessions, and which ones is the model's
  // choice (it names the group): what is about to be typed, and where, is always shown first,
  // with what Run would have asked about for each item (its risk, the reviewer's "don't run", a
  // cut session, the first typing into a remote desktop). (Until Nov 2026 a group of read-only
  // items was typed with nothing shown.)
  const cautions = items.map((i) => [
    i.risk !== "read_only" ? i.risk : "",
    i.review?.status === "done" && i.review.level === "stop" ? "the reviewer said not to run it" : "",
    i.cuts_session ? `it ${i.cuts_session}` : "",
    S.rdps[i.session_id] && !S.rdps[i.session_id].typedOk ? "types into the remote desktop's focused window" : "",
  ].filter(Boolean));
  const danger = items.some((i, k) => i.risk !== "read_only" || cautions[k].includes("the reviewer said not to run it"));
  const ok = await confirmModal(`Run group ${group}`, h("div", { class: "group-run" },
    h("p", {}, items.length === 1 ? "This command will be typed into its session, with Enter:"
      : `These ${items.length} commands will be typed at the same moment, each into its session, with Enter:`),
    items.map((i, k) => h("div", { class: "group-item" },
      h("div", {}, h("b", {}, `#${i.num}`), ` into ${i.session_id}`, sessionOf(i)?.target ? ` (${sessionOf(i).target})` : ""),
      h("pre", { class: "prompt-text" }, i.command),
      cautions[k].length ? h("div", { class: "small warn" }, `⚠ ${cautions[k].join("; ")}`) : null))),
  items.length === 1 ? "Run it" : "Run all", danger ? "danger" : "primary");
  if (!ok) return;
  for (const i of items) if (S.rdps[i.session_id]) S.rdps[i.session_id].typedOk = true;
  ready();
  // record all start positions first, then type everything in one go so the starts line up; if
  // one item can't be started as it was shown, none is typed and the others are pending again
  for (const i of items) stillAsShown(i);
  const marked = await Promise.allSettled(items.map((i) => markStarted(i, "ran")));
  const failed = marked.find((m) => m.status === "rejected");
  if (failed) {
    await Promise.all(items.filter((_, k) => marked[k].status === "fulfilled")
      .map((i) => api("POST", `/api/queue/${i.num}`, { status: "pending" }).catch(() => {})));
    throw failed.reason;
  }
  const typing = [];
  for (const i of marked.map((m) => m.value)) {
    if (S.rdps[i.session_id]) { typing.push(rdpType(S.rdps[i.session_id], i.command, true)); continue; }
    const t = S.terms[i.session_id];
    markOutput(t, i.num);
    t.term.paste(i.command);
    termSend(t, { type: "input", data: "\r" });
  }
  await Promise.all(typing);
  toast(`Started ${items.length} probes together.`, "ok", 3000);
}

function watchItem(item) {
  const interval = h("input", { type: "number", value: 10, min: 1, style: "width:80px" });
  const count = h("input", { type: "number", value: 30, min: 1, max: 720, style: "width:80px" });
  modal({
    title: `Watch #${item.num}`,
    body: h("div", { class: "field" }, h("pre", { class: "prompt-text" }, item.command),
      h("div", { class: "row" }, h("label", {}, "every ", interval, " s"), h("label", {}, " for ", count, " samples")),
      h("div", { class: "muted small" }, "The command is wrapped in a bounded loop. When you send the result, iterations identical to the previous one are dropped, so the AI sees only what changed.")),
    buttons: [{ label: "Cancel" }, { label: "Make it a watch", kind: "primary",
      onClick: () => api("POST", `/api/queue/${item.num}/watch`, { interval: Number(interval.value), count: Number(count.value) }) }],
  });
}

async function secondOpinion(item) {
  const body = h("div", { class: "muted" }, h("span", { class: "spinner" }), " Asking the reviewer…");
  const m = modal({ title: `Second opinion on #${item.num}`, wide: true, body, buttons: [{ label: "Close" }] });
  try {
    const r = await api("POST", `/api/queue/${item.num}/review`);
    m.box.querySelector(".content").replaceChildren(h("pre", { class: "prompt-text" }, item.command),
      h("div", { class: "muted small" }, `Reviewer: ${r.model} (${r.tier})${r.different_model ? "" : " — same model as the proposer; set a different reviewer in Settings → Model"}`),
      h("div", { class: "pre" }, r.text));
  } catch (e) {
    m.box.querySelector(".content").replaceChildren(h("div", { class: "warnbox" }, e.message));
  }
}

// ------------------------------------------------------------------ recipes, rollback ledger, baselines

function activeSession() {
  return (S.state?.sessions || []).find((s) => s.id === S.activeSid && !s.exited) || null;
}

function osFamily(sess) {
  const t = `${sess?.kind || ""} ${sess?.shell || ""} ${sess?.os_hint || ""}`.toLowerCase();
  return sess?.kind === "winrm" || t.includes("windows") || t.includes("powershell") ? "windows" : "linux";
}

async function openRecipes() {
  hideMenus();
  const sess = activeSession();
  if (!sess) return toast("Open and select a session first.");
  const all = (await api("GET", "/api/recipes")).recipes;
  const fam = osFamily(sess);
  const list = h("div", { class: "recipe-list" });
  const search = h("input", { type: "text", placeholder: "Filter…" });
  const render = () => {
    const q = search.value.toLowerCase();
    const shown = all.filter((r) => (r.os === "any" || r.os === fam) && (!q || `${r.id} ${r.name} ${r.tags.join(" ")}`.toLowerCase().includes(q)));
    list.replaceChildren(...shown.map((r) => h("details", { class: "recipe" },
      h("summary", {}, h("b", {}, r.name), " ", h("span", { class: "muted small" }, `${r.id} · ${r.steps.length} step(s)${r.baseline ? " · baseline" : ""}${r.source !== "builtin" ? ` · ${r.source}` : ""}`)),
      r.description ? h("div", { class: "muted small" }, r.description) : null,
      h("ol", { class: "steps" }, r.steps.map((st) => h("li", {}, h("code", { class: "mono" }, st.command), h("div", { class: "muted small" }, `${st.purpose} · ${st.risk.replace("_", " ")}`)))),
      h("div", { class: "row" },
        h("button", { class: "small primary", onclick: () => guarded(async () => { await api("POST", `/api/recipes/${r.id}/queue`, { session_id: sess.id }); toast(`Queued ${r.name} for ${sess.id}.`, "ok"); }) }, `Queue for ${sess.id}`),
        r.install ? h("button", { class: "small", title: r.install, onclick: () => guarded(async () => { await api("POST", `/api/recipes/${r.id}/queue`, { session_id: sess.id, include_install: true }); toast(`Queued with install step.`, "ok"); }) }, "Queue with install") : null))));
    if (!shown.length) list.append(h("div", { class: "muted" }, "No recipes match."));
  };
  search.addEventListener("input", render);
  render();
  modal({ title: `Recipes for ${sess.id} (${fam})`, wide: true,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "muted small" }, "Each step lands in the queue as a normal item. Your own recipes go in ~/.config/datoolkit/recipes/*.toml."), search, list),
    buttons: [{ label: "Close" }] });
}

async function openRollbackLedger() {
  hideMenus();
  const items = (await api("GET", "/api/rollback")).items;
  if (!items.length) return toast("No state-changing commands have run in this case.");
  const checks = items.map((i) => h("input", { type: "checkbox", checked: i.has_rollback, disabled: !i.has_rollback }));
  modal({ title: "Rollback ledger", wide: true,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "muted small" }, "Changes that ran, newest first. Queuing rollbacks adds them as normal items in this order; nothing runs until you click Run."),
      ...items.map((i, idx) => h("label", { class: `result-block${i.has_rollback ? "" : " excluded"}` },
        h("div", { class: "head" }, checks[idx], h("b", {}, `#${i.num}`), h("span", { class: `badge risk ${i.risk}` }, i.risk.replace("_", " ")), h("span", { class: "muted" }, i.session_id), h("code", { class: "mono" }, i.command)),
        h("div", { class: "small" }, i.has_rollback ? `↩ ${i.rollback}` : "No rollback recorded for this item.")))),
    buttons: [{ label: "Close" }, { label: "Queue selected rollbacks", kind: "primary", onClick: async () => {
      const nums = items.filter((_, idx) => checks[idx].checked).map((i) => i.num);
      const r = await api("POST", "/api/rollback/queue", { nums });
      toast(`Queued ${r.items.length} rollback item(s).`, "ok");
    } }] });
}

async function baselineAction(act) {
  hideMenus();
  const sess = activeSession();
  if (!sess) return toast("Open and select a session first.");
  if (act === "queue") {
    const fam = osFamily(sess);
    await api("POST", `/api/recipes/baseline-${fam}/queue`, { session_id: sess.id });
    return toast(`Baseline snapshot queued for ${sess.id}. Run the items, then use Save baseline.`, "ok", 8000);
  }
  if (act === "save") {
    const r = await api("POST", "/api/baselines/save", { session_id: sess.id });
    return toast(`Baseline saved for ${r.host}: ${r.sections.join(", ")}`, "ok", 8000);
  }
  if (act === "diff") return pickBaseline(sess);
}

// The saved baselines of the session's host, newest first: diff against one, or delete one.
async function pickBaseline(sess) {
  let list = (await api("GET", `/api/baselines?session_id=${encodeURIComponent(sess.id)}`)).baselines;
  if (!list.length) return toast(`No saved baseline for ${sess.id}'s host. Queue the baseline snapshot on a healthy machine and save it first.`, "error", 8000);
  const rows = h("div", { class: "case-list" });
  const m = modal({ title: `Baselines · ${list[0].host}`, body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
    h("div", { class: "muted small" }, "Diff the items you ran in this session against a saved snapshot. Pick one taken while the machine was healthy."), rows),
    buttons: [{ label: "Close" }] });
  // A row says whose snapshot it is (the case it was taken in, that case's client and sensitivity)
  // where the server does, and one the server won't let this case use (b.refused, a sentence:
  // another client's, or taken in a case of a higher sensitivity) can't be diffed: its button is
  // off and the sentence is its tooltip and the line under the row. It can still be deleted.
  const draw = () => rows.replaceChildren(...list.map((b, i) => h("div", { class: `case-row${b.refused ? " refused" : ""}` },
    h("div", {}, h("b", {}, (b.taken || "").replace("T", " ")), i === 0 ? h("span", { class: "muted small" }, " · newest") : null,
      h("div", { class: "muted small" }, `${b.sections.length} section(s) · ${b.case_name ? `case ${b.case_name}` : b.case ? `case ${b.case} (deleted)` : "no case"}`
        + (b.client ? ` · client ${b.client}` : ""), b.sensitivity ? [" ", h("span", { class: `badge ${b.sensitivity}` }, b.sensitivity)] : null),
      b.refused ? h("div", { class: "small warn" }, b.refused) : null),
    h("div", { class: "row" },
      h("button", { type: "button", class: "small primary", disabled: !!b.refused, title: b.refused || "Diff what you ran in this session against this snapshot",
        onclick: () => guarded(async () => { await showBaselineDiff(sess, b.path); m.close(); }) }, "Diff"),
      h("button", { type: "button", class: "small ghost danger", title: "Delete this baseline from disk", onclick: () => guarded(async () => {
        if (!(await confirmModal("Delete baseline", `Delete the baseline of ${b.host} taken ${(b.taken || "").replace("T", " ")}? This can't be undone.`, "Delete", "danger"))) return;
        await api("POST", "/api/baselines/delete", { path: b.path });
        list = list.filter((x) => x.path !== b.path);
        if (!list.length) { m.close(); return toast(`Deleted the last baseline of ${b.host}.`, "ok"); }
        draw();
      }) }, "Delete")))));
  draw();
}

async function showBaselineDiff(sess, path) {
  const r = await api("POST", "/api/baselines/diff", { session_id: sess.id, baseline: path });
  const ta = h("textarea", { class: "mono", rows: 18, spellcheck: "false", value: r.text });
  const message = h("textarea", { rows: 2, placeholder: "Message for the AI (optional)", value: "Baseline diff for this host; changed sections are leads." });
  // where the snapshot came from, when the server says: the case it was taken in, that case's
  // client and its sensitivity (a baseline is its host's, whichever case saved it)
  const from = `${r.case_name ? ` in the case “${r.case_name}”` : ""}${r.client ? ` (client ${r.client})` : ""}`;
  modal({ title: `Baseline diff · ${r.host}`, wide: true, guard: true,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "muted small baseline-from" }, `Against the snapshot taken ${r.taken}${from}`,
        r.sensitivity ? [" ", h("span", { class: `badge ${r.sensitivity}` }, r.sensitivity)] : null,
        `. Changed: ${r.changed.join(", ") || "nothing"}. Unchanged: ${r.same.join(", ") || "nothing"}.`),
      ta, message),
    buttons: [{ label: "Close" }, { label: "Send to AI", kind: "primary",
      onClick: () => api("POST", "/api/send", { message: message.value.trim(), snippets: [{ session_id: sess.id, text: ta.value }] }) }] });
}

// ------------------------------------------------------------------ context view & timeline

async function openContextView() {
  hideMenus();
  const ctx = await api("GET", "/api/context");
  const checks = ctx.groups.map(() => h("input", { type: "checkbox" }));
  const m = modal({ title: "What the AI knows", wide: true,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "muted small" }, `About ${fmtTokens(ctx.total_tokens)} tokens will be sent on the next turn (estimate)`
        + (ctx.limit ? ` of ${fmtTokens(ctx.limit.tokens)} the model can take` : "")
        + ". Compact older exchanges into a summary, or tick exchanges to remove them; the chat and audit log keep everything."),
      compactPanel(ctx, () => m.close()),
      h("details", {}, h("summary", {}, `System prompt · ~${fmtTokens(ctx.system_tokens)} tokens`), h("pre", { class: "prompt-text", style: "max-height:30vh;overflow:auto" }, ctx.system)),
      ...ctx.groups.map((g, i) => h("label", { class: "result-block" }, h("div", { class: "head" }, checks[i], h("b", {}, exchangeLabel(ctx, i)),
        h("span", { class: "muted small" }, `~${fmtTokens(g.tokens)} tokens · ${g.messages} message(s)`)), h("div", { class: "small mono" }, g.summary)))),
    buttons: [{ label: "Close" }, { label: "Remove ticked", kind: "danger", onClick: async () => {
      const groups = ctx.groups.map((_, i) => i).filter((i) => checks[i].checked);
      if (!groups.length) throw new Error("Nothing ticked.");
      await api("POST", "/api/context/drop", { groups });
      toast(`Removed ${groups.length} exchange(s) from the AI's context.`, "ok");
    } }] });
}

// After a compaction the summary comes first, and the exchanges are numbered from 1 after it.
function exchangeLabel(ctx, i) {
  if (ctx.groups[i].compacted) return "Summary";
  return `Exchange ${i + 1 - ctx.groups.slice(0, i).filter((g) => g.compacted).length}`;
}

// Compaction: the chat model summarises exchanges 1..N; the later ones stay word for word.
function compactPanel(ctx, closeParent) {
  const n = ctx.groups.length;
  const undo = S.state.can_undo_compaction
    ? h("button", { class: "small", onclick: () => guarded(async () => {
      if (!await confirmModal("Undo compaction", "Put the original exchanges back in place of the latest summary? Anything after the summary stays.", "Undo")) return;
      await api("POST", "/api/context/compact/undo");
      closeParent();
      toast("The original exchanges are back in the AI's context.", "ok");
    }) }, "Undo last compaction") : null;
  const first = ctx.groups[0]?.compacted ? 1 : 0;           // a summary alone is never worth summarising again
  if (n - 1 <= first) return h("div", { class: "muted small" }, "Nothing to compact yet: the latest exchange always stays as it is. ", undo);
  const b = ctx.compact_budget;
  const sel = h("select", {}, ctx.groups.slice(first, n - 1).map((g, j) => h("option", { value: j + first }, exchangeLabel(ctx, j + first).replace("Exchange ", ""))));
  sel.value = String(Math.max(first, n - 3));               // keep the last two exchanges by default
  const est = h("span", { class: "muted small" });
  const figures = () => {
    const upto = Number(sel.value);
    const old = ctx.groups.slice(0, upto + 1).reduce((a, g) => a + g.tokens, 0);
    const summary = Math.max(b.min, Math.min(b.max, Math.round(old * b.ratio)));
    return { upto, old, summary, after: ctx.total_tokens - old + summary };
  };
  const update = () => {
    const f = figures();
    const little = f.summary >= f.old * 0.7;
    go.disabled = little;
    est.textContent = little ? `Only ~${fmtTokens(f.old)} tokens: too little for a summary to save much. Choose more exchanges, or remove them instead.`
      : `~${fmtTokens(f.old)} tokens become a summary of up to ~${fmtTokens(f.summary)}: about ${fmtTokens(f.after)} sent next turn`
      + (ctx.limit ? ` (${Math.round(100 * f.after / ctx.limit.tokens)}% of the window)` : "") + `, keeping ${n - 1 - f.upto} exchange(s) word for word.`;
  };
  sel.addEventListener("change", update);
  const go = h("button", { class: "primary small", onclick: () => guarded(async () => {
    const f = figures();
    const cost = ctx.cache
      ? `This request re-reads the conversation, from the prompt cache if it is still warm (otherwise at the full input price). Applying the summary changes the start of the conversation, so the next turn writes the new, shorter context to the cache again (${ctx.cache === "1h" ? "2×" : "1.25×"} the input price for that part, once).`
      : "This request re-reads the conversation, and the summary replaces part of it from the next turn on.";
    if (!await confirmModal("Compact the AI's context",
      h("div", {}, h("p", {}, `${ctx.model} will summarise ${f.upto === 0 ? exchangeLabel(ctx, 0).toLowerCase() : `${exchangeLabel(ctx, 0).toLowerCase()} to ${exchangeLabel(ctx, f.upto).toLowerCase()}`} (~${fmtTokens(f.old)} tokens). You see the summary, and can edit it, before anything changes.`),
        h("p", { class: "muted small" }, cost)), "Write summary")) return;
    closeParent();
    await openCompactPreview(f.upto);
  }) }, "Compact…");
  update();
  return h("div", { class: "result-block" },
    h("div", { class: "head" }, h("b", {}, "Compact"), h("span", {}, first ? "the summary and exchanges 1 to " : "exchanges 1 to "), sel, go, undo),
    est);
}

async function openCompactPreview(upto) {
  const m = modal({ title: "Compaction summary", wide: true, dismissable: false,
    body: h("div", { class: "muted" }, h("span", { class: "spinner" }), " Asking the AI to summarise…"),
    buttons: [{ label: "Cancel", onClick: async () => {      // stops the request at the provider too
      cancelled = true;
      await api("POST", "/api/context/compact/cancel");
      toast("Compaction cancelled; nothing was changed.");
    } }] });
  let r, cancelled = false;
  try {
    r = await api("POST", "/api/context/compact", { upto });
  } catch (e) {
    if (!cancelled) m.box.querySelector(".content").replaceChildren(h("div", { class: "warnbox" }, e.message));
    return;
  }
  m.close();
  const ta = h("textarea", { rows: 22, value: r.summary });
  modal({ title: "Compaction summary", wide: true, dismissable: false,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "muted small" }, `${r.model} summarised ${r.exchanges} exchange(s), ~${fmtTokens(r.summarised_tokens)} tokens, in ~${fmtTokens(r.summary_tokens)} tokens. `
        + `About ${fmtTokens(r.after_tokens)} tokens will be sent next turn${r.limit ? ` of ${fmtTokens(r.limit.tokens)}` : ""}; ${r.kept} exchange(s) stay word for word. `
        + "Check it keeps what matters, especially changes made to systems, and edit if needed."),
      r.tee_attested ? h("div", { class: "small" }, teeMark(r)) : null,
      r.tee_signature === "failed" ? h("div", { class: "warnbox" }, "This summary isn't what the attested enclave signed. Read it closely before you apply it, or cancel and compact again.") : null,
      r.truncated ? h("div", { class: "warnbox" }, "The summary was cut off at the model's output limit. Edit it, or cancel and compact fewer exchanges.") : null,
      ta),
    buttons: [{ label: "Cancel" }, { label: "Apply", kind: "primary", onClick: async () => {
      await api("POST", "/api/context/compact/apply", { summary: ta.value });
      toast("Context compacted.", "ok");
    } }] });
}

async function openTimeline() {
  hideMenus();
  const tl = await api("GET", "/api/case/timeline");
  if (!tl.events.length) return toast("No events yet.");
  // one [ts, offset] per terminal write, in order: a long session has far too many to spread
  const t0 = tl.events[0].ts, t1 = Math.max(tl.events[tl.events.length - 1].ts, ...Object.values(tl.sessions).map((x) => x.at(-1)?.[0] ?? 0));
  const slider = h("input", { type: "range", min: 0, max: 1000, value: 1000, style: "width:100%" });
  const clock = h("span", { class: "mono" });
  const evList = h("div", { class: "timeline" });
  const sids = Object.keys(tl.sessions);
  const sidSel = h("select", {}, sids.map((s) => h("option", { value: s }, s)));
  const termPre = h("pre", { class: "prompt-text", style: "max-height:35vh;overflow:auto;flex:1" });
  const transcripts = {};
  let playing = null;
  const at = () => t0 + (t1 - t0) * (Number(slider.value) / 1000);
  const render = async () => {
    const t = at();
    clock.textContent = new Date(t * 1000).toLocaleTimeString();
    evList.replaceChildren(...tl.events.filter((e) => e.ts <= t).slice(-60).map((e) =>
      h("div", { class: `tl-ev ${e.kind}` }, h("span", { class: "muted mono small" }, new Date(e.ts * 1000).toLocaleTimeString()), " ", e.text)));
    evList.scrollTop = evList.scrollHeight;
    const sid = sidSel.value;
    if (!sid) return;
    if (!transcripts[sid]) transcripts[sid] = new TextEncoder().encode((await api("GET", `/api/case/transcript?sid=${encodeURIComponent(sid)}`)).text);
    const times = tl.sessions[sid];
    let off = 0;
    for (const [ts, o] of times) { if (ts <= t) off = o; else break; }
    termPre.textContent = new TextDecoder().decode(transcripts[sid].subarray(Math.max(0, off - 24000), off)).slice(-6000);
    termPre.scrollTop = termPre.scrollHeight;
  };
  slider.addEventListener("input", render);
  sidSel.addEventListener("change", render);
  const play = h("button", { type: "button", onclick: () => {
    if (playing) { clearInterval(playing); playing = null; play.textContent = "▶ Play"; return; }
    if (Number(slider.value) >= 1000) slider.value = 0;
    play.textContent = "⏸ Pause";
    playing = setInterval(() => { slider.value = Math.min(1000, Number(slider.value) + 4); render(); if (Number(slider.value) >= 1000) play.click(); }, 200);
  } }, "▶ Play");
  modal({ title: `Timeline · ${tl.case.name}`, wide: true, onClose: () => playing && clearInterval(playing),
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "row" }, play, clock, h("span", { class: "spacer" }), sids.length ? h("label", {}, "Terminal ", sidSel) : null),
      slider,
      h("div", { class: "row", style: "align-items:stretch;gap:10px" }, h("div", { style: "flex:1;min-width:0" }, evList), sids.length ? termPre : null)),
    buttons: [{ label: "Close" }] });
  render();
}

async function openSimilar() {
  hideMenus();
  const q = h("input", { type: "text", placeholder: "Symptoms, host type, error text…", value: S.state.case?.name || "" });
  const list = h("div", { class: "case-list" });
  const run = async () => {
    list.replaceChildren(h("div", { class: "muted small" }, "Searching…"));
    let cases;
    try {
      cases = (await api("GET", `/api/search?q=${encodeURIComponent(q.value)}`)).cases;
    } catch (e) {
      list.replaceChildren(h("div", { class: "warnbox" }, `The search didn't run: ${e.message}`));
      return;
    }
    list.replaceChildren(...(cases.length ? cases.map((c) => h("div", { class: "case-row", style: "flex-direction:column;align-items:stretch" },
      h("div", { class: "row" }, h("b", {}, c.name), h("span", { class: `badge ${c.sensitivity}` }, c.sensitivity), c.client ? h("span", { class: "badge" }, c.client) : null,
        h("span", { class: "muted small" }, `${c.started.slice(0, 10)} · matched ${c.matched.join(", ")}`), h("span", { class: "spacer" }), c.has_runbook ? h("span", { class: "badge read_only" }, "runbook") : null),
      c.runbook_preview ? h("pre", { class: "prompt-text small", style: "max-height:120px;overflow:auto" }, c.runbook_preview) : null))
      : [h("div", { class: "muted small" }, "No similar cases.")]));
  };
  q.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); guarded(run); } });
  modal({ title: "Similar past cases", wide: true,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "muted small" }, "Your own search across every case, on this machine only: nothing here goes to the AI. The AI gets runbooks only from the open case's client, when its history is included."),
      h("div", { class: "row" }, q, h("button", { type: "button", onclick: () => guarded(run) }, "Search")), list),
    buttons: [{ label: "Close" }] });
  if (q.value) guarded(run);
}

// Ctrl+Shift+Enter: run the first pending read-only item whose session is open. Items flagged
// sensitive, or that the reviewer said not to run, need a deliberate click.
function runNextReadOnly() {
  const item = (S.state?.queue || []).find((i) => i.status === "pending" && i.risk === "read_only"
    && !i.sensitive?.length && i.review?.level !== "stop"
    && (S.state.sessions || []).some((s) => s.id === i.session_id && !s.exited));
  if (!item) return toast("No pending read-only command with an open session (sensitive ones need a click).");
  flashQueueItem(item.num);
  guarded(() => runItem(item.num, "run", { readOnly: true }));
}

// Alt+1…9 and Ctrl+Shift+1…9 switch tabs. In a terminal Alt+digit is the program's (a window in
// tmux, irssi or weechat, a digit argument in the shell), so there it goes to the program and
// Ctrl+Shift+digit, which no terminal program can be sent, is the one that switches. (Until Nov
// 2026 Alt+digit was taken from terminal programs.)
const altDigit = (e) => e.altKey && !e.ctrlKey && !e.metaKey && /^Digit[1-9]$/.test(e.code);
const inTerminal = (e) => !!e.target?.closest?.(".term-host:not(.rdp-host)");
function isGlobalShortcut(e) {
  if (altDigit(e)) return true;
  if (e.ctrlKey && e.shiftKey && (e.key === "Enter" || e.code === "KeyK" || /^Digit[1-9]$/.test(e.code))) return true;
  return false;
}

function globalKeys(e) {
  if (!isGlobalShortcut(e) || MODALS.length || (altDigit(e) && inTerminal(e))) return;
  e.preventDefault();
  if (e.repeat) return;           // a held Ctrl+Shift+Enter would run one command after another
  if (/^Digit[1-9]$/.test(e.code)) {
    const sessions = S.state?.sessions || [];
    const idx = Number(e.code.slice(5)) - 1;
    if (sessions[idx]) activateTab(sessions[idx].id);
  } else if (e.key === "Enter") runNextReadOnly();
  else if (e.code === "KeyK") {   // as Restore does, fitting the desktop again; then the chat box
    rdpMaximize(S.rdps[S.activeSid] || null, false);
    setChatCollapsed(false);
    $("#chat-input").focus();
  }
}

function skipItem(item) {
  const note = h("textarea", { rows: 3, placeholder: "Why? (optional, sent to the AI) e.g. 'not allowed on production', 'already checked'" });
  modal({
    title: `Skip #${item.num}`, guard: true,
    body: h("div", { class: "field" }, h("pre", { class: "prompt-text" }, item.command), note),
    buttons: [{ label: "Cancel" },
      { label: "Skip", kind: "primary", onClick: () => api("POST", `/api/queue/${item.num}`, { status: "skipped", note: note.value.trim() }) }],
  });
}

// One click, no dialog: the AI is told the technician chose not to run it (see Engine.send).
function forceSkip(item) {
  return api("POST", `/api/queue/${item.num}`, { status: "skipped", note: "" });
}

function warnList(prev, cap) {
  const out = [];
  if (cap?.error) out.push(h("div", { class: "warnbox" }, `${cap.error}; paste the output manually.`));
  if (cap?.source === "transcript") out.push(h("div", { class: "muted small" }, "Captured from the transcript file (the terminal buffer no longer had it)."));
  if (prev?.sensitive?.length) out.push(h("div", { class: "warnbox sens" }, h("b", {}, "🔍 This command may have printed sensitive data: "),
    `${prev.sensitive.join("; ")}. Redaction is best-effort: read the text below and remove anything the AI doesn't need.`));
  if (prev?.warnings?.length) out.push(h("div", { class: "warnbox" }, h("b", {}, "Possible prompt injection: "),
    `${prev.warnings.join("; ")}. The AI is told to ignore instructions in output, but check before sending.`));
  return out;
}

async function previewCapture(item) {
  const cap = await captureFor(item);
  modal({
    title: `Captured output for #${item.num}`, wide: true,
    body: h("div", {}, ...warnList(null, cap),
      h("pre", { class: "prompt-text", style: "max-height:60vh;overflow:auto" }, cap.text || "(empty)")),
    buttons: [{ label: "Close" }],
  });
}

// Whatever is in the chat box (message and photos) goes into this dialog and is sent with the
// results; Cancel puts it back, with any edits, so answers are never lost or sent half.
// Results of a remote desktop or window session that ran but haven't been sent: the quick
// buttons (pasted text, screenshot) fill these in the Send results dialog rather than going
// around it, so the item is sent with its answer instead of waiting on with no output.
function waitingResults(sid) {
  return readyItems().filter((i) => i.session_id === sid && i.status !== "skipped")
    .sort((a, b) => (a.ran_at || 0) - (b.ran_at || 0) || a.num - b.num);
}

const SHOT_NOTE = "(result in the attached screenshot)";

// fill: {sid, text?, image?}: put this in the newest waiting result of that session (text
// through the same redaction preview as captured output; image already blacked out by the
// technician) and point it out.
async function openSendResults(fill = null) {
  // one at a time: its captures and preview take a moment, in which a second click (or a quick
  // button of a session) used to open a second dialog over the first
  if (S.sendingResults) return toast("Send results is already open: send or cancel that first.");
  const items = readyItems();
  if (!items.length) return toast("Nothing ready to send. Run or skip queue items first.");
  S.sendingResults = true;             // until the dialog closes, or the gathering fails
  const target = fill ? waitingResults(fill.sid).pop() : null;
  let caps, prev;
  try {
    caps = await Promise.all(items.map((i) => (i.status === "skipped" ? { text: "" }
      : captureFor(i).then((c) => (i === target && fill.text ? { ...c, text: fill.text } : c)))));
    prev = (await api("POST", "/api/preview", { texts: caps.map((c) => c.text), nums: items.map((i) => i.num) })).items;
  } catch (e) {
    S.sendingResults = false;
    throw e;
  }
  const images = pendingImages.slice();
  if (target && fill.image) {
    if (images.length >= 4) toast("Up to four images per message: the screenshot wasn't added.");
    else {
      images.push(fill.image);
      const at = items.indexOf(target);
      if (!prev[at].text.trim()) prev[at].text = SHOT_NOTE;
    }
  }
  const thumbs = h("div", { class: "thumbs" }, images.map((d) => h("img", { src: d, class: "thumb" })));
  const addShot = (sid, ta) => guarded(async () => {
    needVision();
    if (images.length >= 4) throw new Error("Up to four images per message.");
    let raw;
    if (S.wins[sid]) raw = await winShot(sid);
    else {
      const r = S.rdps[sid];
      if (!r || r.state !== 3) throw new Error(`The remote desktop ${sid} is not connected.`);
      raw = r.client.getDisplay().flatten().toDataURL("image/png");
    }
    const shot = await redactImage(raw, `Screenshot of ${sid}: black out anything sensitive`);
    if (!shot) return;
    images.push(await shrinkImage(shot));
    thumbs.replaceChildren(...images.map((d) => h("img", { src: d, class: "thumb" })));
    if (ta && !ta.value.trim()) ta.value = SHOT_NOTE;
  });
  const blocks = items.map((item, idx) => {
    const include = h("input", { type: "checkbox", checked: true });
    const skipped = item.status === "skipped";
    const rdp = !!caps[idx].rdp, win = !!caps[idx].window;
    const ta = skipped ? null : h("textarea", { spellcheck: "false", value: prev[idx].text,
      placeholder: win ? "Output isn't captured from a window: paste it here, or attach a screenshot below."
        : rdp ? "Output isn't captured from a remote desktop: paste it here, or attach a screenshot below." : "" });
    const pasteCopied = () => guarded(async () => {
      let text = "";
      if (win) text = await clipRead().catch(() => "");
      else text = S.rdps[item.session_id]?.clipboard || "";
      if (!text) return toast(win ? "Your clipboard is empty: copy the output in the window first." : "Copy the output in the remote desktop first.");
      ta.value = (await api("POST", "/api/preview", { texts: [text], nums: [item.num] })).items[0].text;
      autosize(ta);
    });
    const rdpTools = rdp && !skipped ? h("div", { class: "row" },
      h("button", { type: "button", class: "small", "data-needs-vision": true, onclick: () => addShot(item.session_id, ta) },
        win ? "📸 Screenshot of the window" : "📸 Screenshot of the desktop"),
      h("button", { type: "button", class: "small", title: win ? "The text on your clipboard (copied in the window)" : "Text last copied in the remote desktop",
        onclick: pasteCopied }, "Copied text")) : null;
    const note = h("input", { type: "text", placeholder: "Note to the AI (optional)", value: item.note || "" });
    const info = [];
    if (prev[idx].redactions) info.push(`${prev[idx].redactions} redaction(s) applied`);
    if (prev[idx].truncated) info.push("truncated");
    if (prev[idx].collapsed) info.push(`${prev[idx].collapsed} unchanged watch iteration(s) dropped`);
    const block = h("div", { class: "result-block" },
      h("label", { class: "head" }, include, h("b", {}, `#${item.num}`),
        h("span", { class: `status ${item.status}` }, item.status.toUpperCase()),
        h("span", { class: "muted" }, item.session_id), h("code", { class: "mono" }, item.command)),
      ...warnList(prev[idx], caps[idx]),
      ta, rdpTools, info.length ? h("div", { class: "muted small" }, info.join(" · ")) : null, note);
    include.addEventListener("change", () => block.classList.toggle("excluded", !include.checked));
    if (ta) setTimeout(() => autosize(ta), 30);
    if (item === target) {
      block.classList.add("filled");
      setTimeout(() => block.scrollIntoView({ block: "nearest" }), 60);
    }
    return { item, include, ta, note };
  });
  const message = h("textarea", { rows: 2, placeholder: "Add a message for the AI (optional)", value: $("#chat-input").value });
  setTimeout(() => autosize(message), 30);
  const questions = openQuestions();
  setTimeout(renderVision, 0);
  let sent = false;
  modal({
    title: "Review results before sending", wide: true, guard: true,
    body: h("div", { style: "display:flex;flex-direction:column;gap:10px" },
      h("div", { class: "muted small" }, "This exact text is what the AI receives. Edit or untick anything that shouldn't be shared."),
      ...blocks.map((b) => b.include.closest(".result-block")), thumbs,
      questions.length ? h("div", { class: "field" }, h("span", {}, "The AI asked"), questionBlock(questions, true, () => message)) : null,
      h("div", { class: "field" }, h("span", {}, questions.length ? "Message (your answers go here)" : "Message"), message)),
    buttons: [{ label: "Cancel" }, {
      label: "Send to AI", kind: "primary", onClick: async () => {
        const results = blocks.filter((b) => b.include.checked)
          .map((b) => ({ num: b.item.num, text: b.ta ? b.ta.value : "", note: b.note.value.trim() }));
        if (!results.length && !message.value.trim()) throw new Error("Nothing selected.");
        await api("POST", "/api/send", { message: message.value.trim(), results, images });
        sent = true;
        composerSent(message.value.trim());
      },
    }],
    onClose: () => {
      S.sendingResults = false;
      if (sent) return;
      $("#chat-input").value = message.value;
      pendingImages.splice(0, pendingImages.length, ...images);
      renderAttachments();             // (saves the draft too)
    },
  });
}

async function sendSelection() {
  const r = S.rdps[S.activeSid];
  if (r) return sendRdpClipboard(r);
  const w = S.wins[S.activeSid];
  if (w) return sendWinClipboard(w);
  const t = S.terms[S.activeSid];
  const sel = t?.term.getSelection() || "";
  if (!sel.trim()) return toast("Select some text in the terminal first.");
  await sendExcerpt(S.activeSid, sel, `Send terminal excerpt from ${S.activeSid}`);
}

async function sendExcerpt(sid, text, title) {
  const prev = (await api("POST", "/api/preview", { texts: [text] })).items[0];
  const ta = h("textarea", { spellcheck: "false", class: "mono", rows: 12, value: prev.text });
  const message = h("textarea", { rows: 2, placeholder: "Add a message for the AI (optional)" });
  modal({
    title, wide: true, guard: true,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      prev.redactions || prev.truncated ? h("div", { class: "muted small" },
        [prev.redactions ? `${prev.redactions} redaction(s) applied` : "", prev.truncated ? "truncated" : ""].filter(Boolean).join(" · ")) : null,
      ...warnList(prev, null),
      ta, h("div", { class: "field" }, h("span", {}, "Message"), message)),
    buttons: [{ label: "Cancel" }, {
      label: "Send to AI", kind: "primary",
      onClick: () => api("POST", "/api/send", { message: message.value.trim(), snippets: [{ session_id: sid, text: ta.value }] }),
    }],
  });
}

// ------------------------------------------------------------------ credential prompts

function showCredentialPrompt(p) {
  const yesNo = /\(yes\/no/i.test(p.text);
  const input = yesNo ? null : h("input", { type: p.secret ? "password" : "text", autocomplete: "off" });
  const save = p.can_save ? h("input", { type: "checkbox" }) : null;
  let answered = false;
  const answer = (value, doSave = false) => {
    answered = true;
    return api("POST", `/api/prompts/${p.id}`, { answer: value, save: doSave });
  };
  // A prompt comes when the session asks, not when the technician does: while they are typing
  // (into the chat, a terminal, another dialog) its field is not given the keyboard, or the rest
  // of their sentence would go into a password box, masked, and Enter would send it.
  const typing = justTyped();
  const m = modal({
    title: `Session ${p.session_id} is asking`,
    dismissable: false, quiet: typing,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "prompt-text" }, p.text),
      typing && input ? h("div", { class: "muted small prompt-held" }, "You were typing when this came up, so nothing you type goes into it yet: click the field or press Tab to answer.") : null,
      yesNo && !/certificate/i.test(p.text) ? h("div", { class: "muted small" }, "Verify the fingerprint with the device owner or console before accepting.") : null,
      input, save ? h("label", { class: "check" }, save, "Save to keyring for this host") : null),
    buttons: yesNo
      ? [{ label: "Reject", onClick: () => answer("no") }, { label: "Accept", kind: "primary", onClick: () => answer("yes") }]
      : [{ label: "Cancel", onClick: () => answer(null) },
        { label: "OK", kind: "primary", onClick: () => answer(input.value, save?.checked) }],
    onClose: () => { if (!answered) api("POST", `/api/prompts/${p.id}`, { answer: null }).catch(() => {}); },
  });
  input?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); m.box.querySelector(".buttons button.primary").click(); }
  });
  S.promptModals[p.id] = m;
}

// ------------------------------------------------------------------ case

const SENS_LEVELS = [
  ["open", "Trial / non-confidential", "Any model, including Standard-tier cloud models (e.g. Claude Opus) and TEE models whose prompts pass the provider's gateway in the clear."],
  ["confidential", "Client data involved", "Only end-to-end encrypted models (sealed to an attested enclave, e.g. private/glm-5-3) or local models."],
  ["sovereign", "Data must not leave this network", "Only local models."],
];
let sensGroups = 0;

// Radio cards for a case's sensitivity, starting at `current`. Levels below `floor` can't be
// picked: a case's sensitivity only goes up. Each set is its own radio group, so a dialog
// stacked on another doesn't share its choice.
function sensitivityCards(current, floor = "open") {
  const group = `sens-${++sensGroups}`;
  const min = SENS_LEVELS.findIndex(([v]) => v === floor);
  return SENS_LEVELS.map(([value, title, desc], i) => h("label", { class: `radio-card${i < min ? " disabled" : ""}`,
    title: i < min ? "A case's sensitivity can only be raised" : null },
    h("input", { type: "radio", name: group, value, checked: value === current, disabled: i < min }),
    h("div", {}, h("div", {}, h("span", { class: `badge ${value}` }, value), " ", title), h("div", { class: "desc" }, desc))));
}

// The client a case belongs to, and whether the AI gets runbooks from that client's earlier
// cases (Settings → Clients explains the rule). A name typed under "New client…" is added to
// the list when the case is saved (ensureClient).
const NEW_CLIENT = "\u0000new";
function clientField(current = "", history = false) {
  const clients = S.state.config.clients || [];
  const sel = h("select", {}, h("option", { value: "" }, "No client"),
    ...clients.map((x) => h("option", { value: x, selected: x === current }, x)),
    h("option", { value: NEW_CLIENT }, "New client…"));
  const fresh = h("input", { type: "text", placeholder: "Client name", class: "hidden" });
  const hist = h("input", { type: "checkbox", checked: history });
  sel.addEventListener("change", () => { fresh.classList.toggle("hidden", sel.value !== NEW_CLIENT); if (sel.value === NEW_CLIENT) fresh.focus(); });
  const el = h("div", { class: "field" }, h("span", {}, "Client"), h("div", { class: "row" }, sel, fresh),
    h("label", { class: "check" }, hist, "Include this client's history: runbooks from its earlier cases of the same or a lower sensitivity go to the AI as leads"),
    h("div", { class: "muted small" }, "With no client, or with this unticked, the AI never sees another case's runbook. One client's cases never feed another's."));
  return { el, value: () => (sel.value === NEW_CLIENT ? fresh.value.trim() : sel.value),
    isNew: () => sel.value === NEW_CLIENT && !!fresh.value.trim(), history: () => hist.checked };
}
async function ensureClient(cf) {
  if (cf.isNew()) {
    const r = await api("POST", "/api/clients", { name: cf.value() });
    S.state.config.clients = r.clients;
  }
  return cf.value();
}

// Rename a case, change its notes, raise its sensitivity or change its client: the open case from
// the top bar, any other from the case list. Resolves with the saved {id, name, notes, sensitivity,
// client, history}, or null when cancelled.
function editCaseModal(c) {
  return new Promise((resolve) => {
    let saved = null;
    const isOpen = c.id === S.state.case?.id;
    const name = h("input", { type: "text", value: c.name });
    const notes = h("textarea", { rows: 4, value: c.notes || "", placeholder: "Site/client notes for the AI (optional): environment, known quirks, what's been tried…" });
    const cf = clientField(c.client || "", !!c.history);
    const cards = h("div", { class: "field" }, h("span", {}, "Sensitivity (can only be raised)"), sensitivityCards(c.sensitivity, c.sensitivity));
    const raiseNote = h("div", { class: "warnbox hidden" },
      "Raising the sensitivity can't be undone. It limits which models see this case from now on; what was already sent stays with the models it went to.",
      isOpen ? " If the selected model isn't allowed at the new level, you'll need to choose another." : "");
    const chosen = () => cards.querySelector("input:checked").value;
    cards.addEventListener("change", () => raiseNote.classList.toggle("hidden", chosen() === c.sensitivity));
    const save = async () => {
      if (!name.value.trim()) throw new Error("A case needs a name.");
      const client = await ensureClient(cf);
      saved = await api("POST", "/api/case/edit", { id: c.id, name: name.value.trim(), notes: notes.value.trim(), sensitivity: chosen(),
        client, history: cf.history() });
    };
    const m = modal({
      title: "Edit case", guard: true,
      body: h("div", { style: "display:flex;flex-direction:column;gap:10px" },
        h("label", { class: "field" }, h("span", {}, "Case name / ticket"), name),
        cf.el,
        h("label", { class: "field" }, h("span", {}, "Notes"), notes),
        cards, raiseNote,
        isOpen ? h("div", { class: "muted small" }, "The AI sees the new name and notes from your next message.") : null),
      buttons: [{ label: "Cancel" }, { label: "Save", kind: "primary", onClick: save }],
      onClose: () => resolve(saved),
    });
    name.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); m.box.querySelector(".buttons button.primary").click(); }
    });
    setTimeout(() => name.select(), 40);
  });
}

// first: offered at startup; closing it leaves the app usable without a case. reason: why
// it was opened instead of doing what was asked.
function openCaseModal(first, reason = "") {
  if ($("#modal-root .case-modal")) return;
  const st = S.state;
  const name = h("input", { type: "text", placeholder: "e.g. TKT-1042 Acme file server slow" });
  const notes = h("textarea", { rows: 3, placeholder: "Site/client notes for the AI (optional): environment, known quirks, what's been tried…" });
  const cf = clientField(st.case?.client || "", false);
  const body = h("div", { style: "display:flex;flex-direction:column;gap:10px", class: "case-modal" },
    reason ? h("div", { class: "warnbox" }, reason) : null,
    first ? h("div", { class: "muted small" }, "Setting up first? Choose Not now: Settings, providers, models and hosts work without a case. Start one later from “No case” in the top bar.") : null,
    h("label", { class: "field" }, h("span", {}, "Case name / ticket"), name),
    cf.el,
    h("div", { class: "field" }, h("span", {}, "Sensitivity"), sensitivityCards("open")),
    h("label", { class: "field" }, h("span", {}, "Notes"), notes),
    st.case && st.chat.length ? h("div", { class: "muted small" }, "The current case's log stays on disk and can be resumed later. Open sessions carry over; the conversation and queue start fresh.") : null);
  const resumeList = h("div", { class: "case-list" }, h("div", { class: "muted small" }, "Loading…"));
  // (the list of earlier cases is not part of the form: filtering or ticking it is no edit to lose)
  const filter = h("input", { type: "search", placeholder: "Filter by name, notes or date", "data-no-guard": "" });
  const selAll = h("input", { type: "checkbox", title: "Select every case shown", "data-no-guard": "" });
  const delSel = h("button", { type: "button", class: "small danger", disabled: true }, "Delete selected");
  const tools = h("div", { class: "row case-tools" }, h("label", { class: "check" }, selAll, "All"), filter, delSel);
  const resumeBox = h("details", { class: "resume" }, h("summary", {}, "Previous cases (open, edit or delete)"), tools, resumeList);
  body.append(resumeBox);
  let m;
  let cases = [];
  const chosen = new Set();
  const shown = () => {
    const q = filter.value.trim().toLowerCase();
    return q ? cases.filter((c) => `${c.name} ${c.notes} ${c.started} ${c.sensitivity} ${c.client || ""}`.toLowerCase().includes(q)) : cases;
  };
  const syncBulk = () => {
    const vis = shown();
    delSel.disabled = !chosen.size;
    delSel.textContent = chosen.size ? `Delete selected (${chosen.size})` : "Delete selected";
    selAll.checked = vis.length > 0 && vis.every((c) => chosen.has(c.id));
    selAll.indeterminate = !selAll.checked && vis.some((c) => chosen.has(c.id));
  };
  const remove = async (list) => {
    const what = list.length === 1 ? `the case "${list[0].name}"` : `${list.length} cases`;
    if (!(await confirmModal("Delete cases", h("div", {},
      h("p", {}, `Permanently delete ${what}? This removes the conversation, command queue, audit log, terminal transcripts, AI request log, images and any runbook from disk.`),
      list.length > 1 ? h("ul", { class: "small" }, ...list.slice(0, 12).map((c) => h("li", {}, c.name)), list.length > 12 ? h("li", {}, `…and ${list.length - 12} more`) : null) : null,
      h("p", { class: "muted small" }, "Exports you saved elsewhere are not touched. This can't be undone.")), "Delete", "danger"))) return;
    const r = await api("POST", "/api/cases/delete", { ids: list.map((c) => c.id) });
    for (const id of r.deleted) chosen.delete(id);
    cases = cases.filter((c) => !r.deleted.includes(c.id));
    draw();
    if (r.deleted.length) toast(`Deleted ${r.deleted.length} case(s).`, "ok");
    if (r.errors.length) toast(`Not deleted: ${r.errors.join("; ")}`, "error", 10000);
  };
  const draw = () => {
    const vis = shown();
    resumeList.replaceChildren(...(vis.length ? vis.map((c) => {
      const pick = h("input", { type: "checkbox", checked: chosen.has(c.id), title: "Select for deletion", "data-no-guard": "",
        onchange: (e) => { if (e.target.checked) chosen.add(c.id); else chosen.delete(c.id); syncBulk(); } });
      return h("div", { class: "case-row" },
        h("label", { class: "case-pick" }, pick,
          h("div", {}, h("b", {}, c.name), " ", h("span", { class: `badge ${c.sensitivity}` }, c.sensitivity),
            c.client ? h("span", { class: "badge", title: c.history ? "Its history feeds the AI" : "" }, c.client + (c.history ? " · history" : "")) : null,
            h("div", { class: "muted small" }, `${(c.started || c.id).replace("T", " ")} · ${c.resumable ? `${c.messages} message(s)` : "log only (no saved conversation)"}`))),
        h("div", { class: "row" },
          h("button", { type: "button", class: "small primary", onclick: () => guarded(async () => {
            await saveDraft();
            await api("POST", "/api/case/open", { id: c.id });
            m.close();
            toast(`Resumed ${c.name}.`, "ok");
          }) }, "Open"),
          h("button", { type: "button", class: "small ghost", title: "Rename this case, change its notes or raise its sensitivity", onclick: () => guarded(async () => {
            const r = await editCaseModal(c);
            if (r) { Object.assign(c, r); draw(); }
          }) }, "Edit"),
          h("button", { type: "button", class: "small ghost danger", title: "Delete this case from disk", onclick: () => guarded(() => remove([c])) }, "Delete")));
    }) : [h("div", { class: "muted small" }, cases.length ? "No case matches the filter." : "No previous cases.")]));
    syncBulk();
  };
  filter.addEventListener("input", draw);
  selAll.addEventListener("change", () => {
    for (const c of shown()) { if (selAll.checked) chosen.add(c.id); else chosen.delete(c.id); }
    draw();
  });
  delSel.addEventListener("click", () => guarded(() => remove(cases.filter((c) => chosen.has(c.id)))));
  resumeBox.addEventListener("toggle", async () => {
    if (!resumeBox.open) return;
    try {
      cases = (await api("GET", "/api/cases")).cases.filter((c) => c.id !== st.case?.id);
      draw();
    } catch (e) {
      resumeList.replaceChildren(h("div", { class: "warnbox" }, e.message));
    }
  });
  m = modal({
    title: first || !st.case ? "Start a case" : "New case", guard: true,
    body,
    buttons: [{ label: first ? "Not now" : "Cancel" }, {
      label: "Start case", kind: "primary", onClick: async () => {
        const sensitivity = body.querySelector("input[type=radio]:checked").value;
        const client = await ensureClient(cf);
        await saveDraft();
        await api("POST", "/api/case", { name: name.value.trim(), sensitivity, notes: notes.value.trim(), client, history: cf.history() });
      },
    }],
  });
  name.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); m.box.querySelector(".buttons button.primary").click(); }
  });
}

// ------------------------------------------------------------------ model picker

// One model picker for every place a model is chosen: search, provider switch, capability and
// tier badges, blocked models the case's sensitivity doesn't allow. `filter` narrows the list
// (the vision helper shows only vision models); `onPick(provider, model)` does the choosing.
function pickModel({ title, current = "", filter = null, filterNote = "", note = "", onPick, extraButtons = [] }) {
  const st = S.state;
  const providers = st.config.providers;
  if (!providers.length) {
    toast("Add an AI provider first.");
    return openSettings("providers");
  }
  const [curProv, curModel] = current.includes("|") ? current.split("|", 2) : ["", ""];
  let prov = curProv && providers.some((p) => p.name === curProv) ? curProv : (st.config.active_provider || providers[0].name);
  let models = [];
  const search = h("input", { type: "text", placeholder: "Filter models… (e.g. opus, glm, kimi, tee)" });
  const provSel = h("select", {}, providers.map((p) => h("option", { value: p.name, selected: p.name === prov }, p.name)));
  // The list is one stop for Tab; the arrow keys move through its rows and Enter or Space picks
  // the one with the focus. From the filter, the down arrow goes into the list. (Until Nov 2026 a
  // model could be chosen with the mouse only.)
  const listEl = h("div", { class: "model-list", role: "listbox", "aria-label": "Models" }, h("div", { class: "muted" }, "Loading…"));
  const rowsOf = () => listEl.querySelectorAll(".model-row");
  listEl.addEventListener("keydown", (e) => {
    const rows = [...rowsOf()], at = rows.indexOf(document.activeElement);
    const to = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: rows.length - 1 }[e.key];
    if (to !== undefined) {
      e.preventDefault();
      if (to < 0) search.focus(); else rows[Math.min(to, rows.length - 1)]?.focus();
    } else if ((e.key === "Enter" || e.key === " ") && at >= 0) {
      e.preventDefault();
      rows[at].click();
    }
  });
  const sens = st.case?.sensitivity || "open";
  const legend = {
    open: "Open case: all tiers allowed.",
    confidential: "Confidential case: only E2EE models with the highest privacy (NanoGPT's private/…, Tinfoil's) and Local models are allowed.",
    sovereign: "Sovereign case: only Local models are allowed.",
  }[sens];
  let m;
  const render = () => {
    const q = search.value.trim().toLowerCase();
    const recent = st.config.recent_models.filter((r) => r.startsWith(prov + "|")).map((r) => r.split("|")[1]);
    const pool = filter ? models.filter(filter) : models;
    const shown = pool.filter((x) => !q || x.id.toLowerCase().includes(q) || x.tier.includes(q) || (q === "tested" && x.tested));
    shown.sort((a, b) => (b.allowed - a.allowed) || ((recent.indexOf(a.id) + 1 || 99) - (recent.indexOf(b.id) + 1 || 99)) || a.id.localeCompare(b.id));
    listEl.replaceChildren(...shown.slice(0, 400).map((x, i) => h("div", {
      class: `model-row${x.allowed ? "" : " blocked"}${x.id === curModel && prov === curProv ? " current" : ""}`,
      title: x.allowed ? x.id : x.why || `Not permitted for a ${sens} case`,
      role: "option", tabindex: i ? -1 : 0, "aria-selected": String(x.id === curModel && prov === curProv), "aria-disabled": x.allowed ? null : "true",
      onclick: async () => {
        if (!x.allowed) return;
        await guarded(async () => { await onPick(prov, x.id); m.close(); });
      },
    }, h("span", { class: "id" }, x.id), recent.includes(x.id) ? h("span", { class: "muted small" }, "recent") : null,
    x.route ? h("span", { class: "cap", title: `Routed: ${x.route} (change it with the route button in the top bar, or under Settings → AI providers)` }, "⚡") : null,
    x.reasoning ? h("span", { class: "cap", title: `Reasoning model${x.efforts?.length ? `: effort ${x.efforts.join(" / ")}` : ""}` }, "🧠") : null,
    x.tested ? h("span", { class: "cap tested", title: `DA Toolkit's prompts were tested with this model (evaluation of ${S.state.model_notes?.evaluated || "2026-10-10"}). ${x.tested}` }, "✓ tested") : null,
    h("span", { class: `cap${x.vision ? "" : " off"}`, title: x.vision === true ? "Reads images" : x.vision === false ? "Text only: can't read images" : "Unknown whether it reads images (set it under Settings → AI providers)" },
      x.vision === true ? "👁" : x.vision === false ? "text only" : "?"),
    privacyChip(x.privacy),
    h("span", { class: `badge ${x.tier}` }, x.tier))));
    if (!shown.length) {
      listEl.append(h("div", { class: "muted" }, pool.length || !filter ? "No matching models." : `No ${filterNote || "matching"} models from ${prov}.`));
    } else if (shown.length > 400) {
      listEl.append(h("div", { class: "muted small" }, `${shown.length - 400} more: type to narrow the list.`));
    }
  };
  // Only the list last asked for is shown: one that comes back after another provider was chosen
  // (or Refresh was pressed again) is dropped. (Until Nov 2026 a slow list arrived under the
  // provider chosen since, and a click on one of its models chose it on that provider.)
  let loads = 0;
  const load = async (refresh) => {
    const asked = ++loads;
    listEl.replaceChildren(h("div", { class: "muted" }, "Loading…"));
    try {
      const got = (await api("GET", `/api/models?provider=${encodeURIComponent(prov)}&refresh=${refresh ? "true" : "false"}`)).models;
      if (asked !== loads) return;
      models = got;
      render();
    } catch (e) {
      if (asked === loads) listEl.replaceChildren(h("div", { class: "warnbox" }, e.message));
    }
  };
  search.addEventListener("input", render);
  search.addEventListener("keydown", (e) => { if (e.key === "ArrowDown") { e.preventDefault(); rowsOf()[0]?.focus(); } });
  provSel.addEventListener("change", () => { prov = provSel.value; load(false); });
  m = modal({
    title, wide: true,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      note ? h("div", { class: "small" }, note) : null,
      h("div", { class: "muted small" }, legend, " Tier is detected from the model id; override it in Settings → AI providers."),
      h("div", { class: "muted small" }, filter ? `Showing ${filterNote} models only.` : "👁 reads images · text only: needs a vision helper (Settings → Model) for screenshots and photos · 🧠 reasoning model · ✓ tested: the prompts were evaluated with it (hover for the verdict; filter by \"tested\")."),
      h("div", { class: "row" }, providers.length > 1 ? provSel : null, search,
        h("button", { type: "button", onclick: () => load(true) }, "Refresh")),
      listEl),
    buttons: [...extraButtons.map((b) => ({ ...b, onClick: async () => { await b.onClick(); } })), { label: "Close" }],
  });
  setTimeout(() => search.focus(), 40);
  load(false);
  return m;
}

// ------------------------------------------------------------------ routes

// Which host serves a model (llm/routing.py): the provider's own routing, the fastest first word,
// fastest overall, cheapest, or (NanoGPT) a host from its table. Any NanoGPT route but its own is
// billed pay-as-you-go, even for a model the subscription includes.
const ROUTE_LABELS = { "": "Provider's own routing", latency: "Fastest first word", speed: "Fastest overall", price: "Cheapest", host: "A specific host" };
function openRouteDialog(provName, model, onSaved) {
  const prov = S.state.config.providers.find((p) => p.name === provName);
  const nano = prov?.kind === "nanogpt";
  const cur = prov?.routes?.[model] || null;
  let priority = cur?.priority || "";
  let chosen = cur?.priority === "host" ? { id: cur.host, name: cur.host_name || cur.host, price: cur.price } : null;
  let hosts = null;
  const fp8 = h("input", { type: "checkbox", checked: cur ? cur.fp8 !== false : true });
  const table = h("div", { class: "host-table" });
  const opts = h("div", { class: "route-opts" });
  const kinds = nano ? ["", "latency", "speed", "price", "host"] : ["", "latency", "speed", "price"];
  const own = nano ? "NanoGPT's own routing (subscription)" : "OpenRouter's own routing";
  const ms = (v) => (typeof v === "number" ? `${(v / 1000).toFixed(1)} s` : "–");
  const num = (v, d = 1) => (typeof v === "number" ? v.toFixed(d) : "–");
  const renderOpts = () => opts.replaceChildren(...kinds.map((k) => h("label", { class: "check" },
    h("input", { type: "radio", name: "route", checked: priority === k, onchange: () => { priority = k; render(); } }),
    k ? ROUTE_LABELS[k] : own)));
  const choose = (x) => {
    if (!x.available || chosen?.id === x.id) return;
    chosen = { id: x.id, name: x.name, price: { input: x.input_price, output: x.output_price, cache_read: x.cache_read_price } };
    // drawn again with the keyboard left on the host just chosen
    const at = [...table.querySelectorAll("input[type=radio]")].indexOf(document.activeElement);
    renderHosts();
    if (at >= 0) table.querySelector("input:checked")?.focus();
  };
  const renderHosts = () => {
    if (priority !== "host") { table.replaceChildren(); return; }
    if (!hosts) { table.replaceChildren(h("div", { class: "muted small" }, "Loading NanoGPT's hosts for this model…")); return; }
    if (!hosts.supported || !hosts.hosts.length) { table.replaceChildren(h("div", { class: "muted small" }, "NanoGPT offers no choice of hosts for this model: its own routing serves it.")); return; }
    const rows = hosts.hosts.filter((x) => !fp8.checked || x.fp8_or_better);
    table.replaceChildren();
    add(table, h("table", { class: "hosts" },
      h("tr", {}, ["Host", "Precision", "Privacy", "First token", "Tokens/s", "$ in / out per M", "Cache"].map((t) => h("th", {}, t))),
      // a row is chosen with a click anywhere on it, or with its radio button from the keyboard
      ...rows.map((x) => h("tr", { class: `${chosen?.id === x.id ? "current" : ""}${x.available ? "" : " blocked"}`,
        title: x.available ? "Prefer this host" : "Not available now",
        onclick: () => choose(x) },
        h("td", {}, h("label", { class: "check" },
          h("input", { type: "radio", name: "route-host", checked: chosen?.id === x.id, disabled: !x.available, onchange: () => choose(x) }),
          x.name, hosts.official === x.id ? h("span", { class: "muted small" }, " (maker)") : null)),
        h("td", {}, x.quantization || "?"), h("td", {}, x.privacy_label), h("td", {}, ms(x.first_token_ms)),
        h("td", {}, num(x.tokens_per_second, 0)), h("td", {}, `${num(x.input_price, 2)} / ${num(x.output_price, 2)}`),
        h("td", {}, x.caching === true ? "yes" : x.caching === false ? "no" : "?")))),
      fp8.checked && rows.length < hosts.hosts.length ? h("div", { class: "muted small" }, `${hosts.hosts.length - rows.length} host(s) below FP8, or not saying, are hidden.`) : null,
      typeof hosts.auto_first_token_ms === "number" ? h("div", { class: "muted small" }, `NanoGPT's own routing measures ${ms(hosts.auto_first_token_ms)} to the first token, ${num(hosts.auto_tokens_per_second, 0)} tokens/s.`) : null);
  };
  const render = () => { renderOpts(); renderHosts(); };
  fp8.addEventListener("change", renderHosts);
  if (nano) api("GET", `/api/route/hosts?provider=${encodeURIComponent(provName)}&model=${encodeURIComponent(model)}`)
    .then((r) => { hosts = r; renderHosts(); }).catch((e) => { hosts = { hosts: [] }; table.replaceChildren(h("div", { class: "warnbox" }, e.message)); });
  render();
  modal({ title: `Route for ${model}`, wide: true, guard: true,
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "muted small" }, nano
        ? "NanoGPT runs most open models on several hosts and picks one. A route asks for another. A host is a preference, not a pin: if it is down, another serves the call. Any route but NanoGPT's own is billed pay-as-you-go, even for a model your subscription includes. Each reply's bill shows whether the route held (on the AI's message)."
        : "OpenRouter serves most models from several hosts. A route asks it to prefer the fastest or cheapest."),
      opts, h("label", { class: "check" }, fp8, " FP8 or better (leaves out hosts at lower precision, or that don't say: they measured worse)"),
      table,
      h("div", { class: "muted small" }, "The route applies to this model wherever it is used: chat, research, reviews, the vision helper. Private (end-to-end encrypted) and TEE models are never routed.")),
    buttons: [{ label: "Save", kind: "primary", onClick: async () => {
      if (priority === "host" && !chosen) throw new Error("Choose a host from the table.");
      const route = priority ? { priority, fp8: fp8.checked, ...(priority === "host" ? { host: chosen.id, host_name: chosen.name, price: chosen.price } : {}) } : null;
      await api("POST", "/api/route", { provider: provName, model, route });
      toast(route ? `Route saved: ${ROUTE_LABELS[priority]}.` : "Back to the provider's own routing.", "ok");
      onSaved?.(route);
    } }, { label: "Cancel" }] });
}

function openModelPicker() {
  const c = S.state.config;
  pickModel({ title: "Choose model", current: c.active_model ? `${c.active_provider}|${c.active_model}` : "",
    onPick: (prov, model) => api("POST", "/api/model", { provider: prov, model }) });
}

// A setting that holds a model ("provider|model"): shows the choice, opens the picker, and
// offers "none". Saves as soon as a model is picked.
function modelSetting({ key, value, noneLabel, pickTitle, filter, filterNote, note, onSaved }) {
  const shown = h("span", { class: "mono" }, value ? value.replace("|", " · ") : noneLabel);
  const save = async (v) => {
    await api("POST", "/api/settings", { [key]: v });
    shown.textContent = v ? v.replace("|", " · ") : noneLabel;
    toast("Saved.", "ok", 2000);
    onSaved?.(v);
  };
  return h("div", { class: "model-setting" }, shown, h("span", { class: "spacer" }),
    h("button", { type: "button", onclick: () => pickModel({ title: pickTitle, current: value, filter, filterNote, note,
      onPick: (prov, model) => save(`${prov}|${model}`) }) }, "Choose…"),
    h("button", { type: "button", class: "ghost", onclick: () => guarded(() => save("")) }, noneLabel.startsWith("None") ? "None" : "Clear"));
}

// ------------------------------------------------------------------ settings

function openSettings(tab = "providers") {
  let m = null;
  const tabs = h("div", { class: "tabs-inline" });
  const pane = h("div", { style: "display:flex;flex-direction:column;gap:10px" });
  // A pane is drawn from what is saved, so drawing one leaves nothing unsaved; a form's own Save
  // says the same (m.saved). Leaving a form with edits for another tab asks first, as closing does.
  const show = (name) => {
    for (const b of tabs.children) b.classList.toggle("active", b.dataset.tab === name);
    pane.replaceChildren(({ providers: providersPane, hosts: hostsPane, model: modelPane, tools: toolsPane, clients: clientsPane, general: generalPane })[name]());
    m?.saved();
  };
  // The state event from a save can arrive after the HTTP reply, so fetch the config before redrawing a list.
  const reshow = async (name) => {
    S.state.config = (await api("GET", "/api/state")).config;
    show(name);
  };
  for (const [key, label] of [["providers", "AI providers"], ["model", "Model"], ["hosts", "Hosts"], ["clients", "Clients"], ["tools", "Tool cache"], ["general", "General"]]) {
    tabs.append(h("button", { type: "button", "data-tab": key, onclick: async () => { if (await m.mayDiscard()) show(key); } }, label));
  }
  m = modal({ title: "Settings", wide: true, guard: true, body: h("div", {}, pane), buttons: [{ label: "Close" }] });
  m.box.insertBefore(tabs, m.box.querySelector(".content"));
  show(tab);

  function providersPane() {
    const provs = S.state.config.providers;
    const activeName = S.state.config.active_provider;
    const list = h("div", { class: "list" }, provs.length ? provs.map((p) => h("div", { class: "list-item" },
      h("div", { class: "grow" }, h("b", {}, p.name), " ", h("span", { class: `prov-chip k-${p.kind}`, title: p.api_effective === "anthropic" ? "Anthropic Messages API" : "OpenAI-compatible API" }, p.kind_label),
        p.name === activeName ? h("span", { class: "small", title: "The chat model is on this provider" }, " · in use") : null,
        "  ", h("span", { class: "muted small" }, p.shown_url || p.base_url)),
      h("span", { class: "small " + (p.has_key && !p.key_held ? "" : "muted"), title: p.key_held || null },
        p.key_held ? "🔑 key held to its old address" : p.has_key ? "🔑 key in keyring" : "no key"),
      h("button", { class: "small", onclick: () => pane.replaceChildren(providerForm(p)) }, "Edit"),
      h("button", { class: "small danger", onclick: async () => {
        if (await confirmModal("Delete provider", `Delete ${p.name} and its stored API key?`, "Delete", "danger")) {
          await guarded(async () => {
            await api("DELETE", `/api/providers/${encodeURIComponent(p.name)}`);
            await reshow("providers");
          });
        }
      } }, "Delete"))) : h("div", { class: "muted" }, "No providers yet."));
    const taken = (name) => provs.some((p) => p.name === name);
    const fresh = (name) => { let n = name, i = 2; while (taken(n)) n = `${name} ${i++}`; return n; };
    const preset = (label, name, base_url, api, extra = {}) => h("button", { ...extra,
      onclick: () => pane.replaceChildren(providerForm({ name: name ? fresh(name) : "", base_url, api, _new: true })) }, label);
    return h("div", { style: "display:flex;flex-direction:column;gap:10px" }, list,
      h("div", { class: "muted small" }, "Add as many as you like: the model picker lists each provider's models, and the top bar always shows which provider the chat model is on."),
      h("div", { class: "row wrap" },
        preset("Add NanoGPT", "NanoGPT", "https://nano-gpt.com/api/v1", "", { class: "primary" }),
        preset("Add Anthropic", "Anthropic", "https://api.anthropic.com", "anthropic", { title: "Anthropic's own API: Claude with its reasoning shown, prompt caching, and Anthropic's own web search if you choose it (Settings → General)" }),
        preset("Add Tinfoil", "Tinfoil", TINFOIL_BASE_URL, "", { title: `Tinfoil's own API, end-to-end encrypted (${TINFOIL_BASE_URL}): its address filled in, your Tinfoil key to type. Every model on it has the highest privacy (preliminary).` }),
        preset("Add Chutes", "Chutes", CHUTES_BASE_URL, "", { title: `Chutes (${CHUTES_BASE_URL}): every model it lists, its address filled in, your Chutes key to type. Its -TEE models are always sent end-to-end encrypted (partial privacy, preliminary); its others aren't private.` }),
        preset("Add OpenRouter", "OpenRouter", "https://openrouter.ai/api/v1", ""),
        preset("Add WaveSpeed", "WaveSpeed", "https://llm.wavespeed.ai/v1", ""),
        preset("Add local (Ollama / LM Studio / vLLM)", "Local", "http://localhost:11434/v1", "")),
      h("div", { class: "row wrap" },
        preset("Add other OpenAI-compatible", "", "", "openai"),
        preset("Add other Anthropic-compatible", "", "", "anthropic", { title: "A service that speaks Anthropic's Messages API (/v1/messages) at its own address" }),
        preset("Add training provider", "Training", "training://disk-full", "", { title: "A scripted fake model for practising the workflow. Nothing leaves this machine." })));
  }

  function providerForm(p) {
    const name = h("input", { type: "text", value: p.name, placeholder: "A name you'll recognise, e.g. Anthropic" });
    const url = h("input", { type: "text", value: p.base_url, placeholder: "https://…" });
    const apiSel = h("select", {}, [["", "Worked out from the address"], ["openai", "OpenAI-compatible (chat completions)"],
      ["anthropic", "Anthropic Messages API"], ["tinfoil", "Tinfoil, end-to-end encrypted"]].map(([v, l]) => h("option", { value: v, selected: v === (p.api || "") }, l)));
    const key = h("input", { type: "password", autocomplete: "off",
      placeholder: p.has_key ? "Stored in keyring — leave blank to keep" : "Paste API key (stored in the OS keyring)" });
    const models = [];                              // from the provider's model list, once loaded
    const datalist = h("datalist", { id: `models-${Math.random().toString(36).slice(2)}` });
    const def = h("input", { type: "text", value: p.default_model || "", list: datalist.id, placeholder: "Filled automatically on Test (Claude Opus 5.5 if available)" });
    const status = h("div", { class: "muted small" });
    // the saved key held to the address it was entered for: said, with the way to be asked again
    const held = h("div", { class: "muted small" });
    const showHeld = () => {
      const was = p.key_origin ?? originOf(p.base_url), now = originOf(p.base_url);
      held.replaceChildren(...(!p._new && p.has_key && was && !keyReaches(was, now)
        ? [`The saved API key is for ${shownOrigin(was)}, not sent to ${hostOf(p.base_url) || p.base_url}. Type the key again above for this address, or `,
          h("button", { type: "button", class: "small", onclick: () => guarded(async () => {
            await save(true);
            toast("Provider saved.", "ok");
          }) }, "Ask again"), "."]
        : p.key_held && !p._new && p.has_key && inTheClear(p.base_url) && p.key_in_clear !== originOf(p.base_url)
          // held back from plain http to another machine until agreed to once (nothing is grandfathered)
          ? [p.key_held, " ", h("button", { type: "button", class: "small", onclick: () => guarded(async () => {
              await save(true);
              toast("Provider saved.", "ok");
            }) }, "Send it unencrypted…")]
          : p.key_held ? [p.key_held] : []));
    };
    const apiNote = h("div", { class: "muted small" });
    const showApi = () => {
      // recognised by the address, however it got here (a preset, typed, an older config): Tinfoil's
      // host is spoken in Tinfoil's protocol whatever is chosen (llm/privacy.py, when in doubt, sealed)
      const service = kindOf(url.value, apiSel.value);
      if (service === "tinfoil") { apiNote.textContent = TINFOIL_NOTE; return; }
      if (service === "chutes") {
        apiNote.textContent = `${apiOf(url.value, apiSel.value) === "anthropic" ? "Sent as Anthropic's Messages API through Chutes' own proxy, the key as a bearer token. " : "Sent as OpenAI chat completions. "}${CHUTES_PROVIDER_NOTE}`;
        return;
      }
      const anth = apiSel.value === "anthropic" || (!apiSel.value && /(^|\.)anthropic\.com$/.test(hostOf(url.value)));
      const official = /(^|\.)anthropic\.com$/.test(hostOf(url.value));
      apiNote.textContent = anth ? (official
        ? "Anthropic's own API: Claude's reasoning is shown, the conversation is cached, and Claude can search the web itself if you choose that under Settings → General."
        : "Anthropic-compatible: sent as Anthropic's Messages API, without Anthropic's own extras (thinking display, its web search, betas). If the service has no model list, set the default model.")
        : "Sent as OpenAI chat completions.";
    };
    url.addEventListener("input", showApi);
    apiSel.addEventListener("change", showApi);
    showApi();

    // overrides, one row per model: tier, whether it reads images, its context window, its route
    const rows = h("tbody");
    const routable = () => ["nanogpt", "openrouter"].includes(p.kind || kindOf(url.value));
    const routes = { ...(p.routes || {}) };
    const models_ = new Set([...Object.keys(p.tier_overrides || {}), ...Object.keys(p.vision_overrides || {}),
      ...Object.keys(p.context_overrides || {}), ...Object.keys(routes)]);
    const info = (id) => models.find((m) => m.id === id);
    const addRow = (id = "") => {
      const model = h("input", { type: "text", value: id, list: datalist.id, placeholder: "model id", class: "mono" });
      const tier = h("select", {});
      const vision = h("select", {});
      const ctx = h("input", { type: "text", value: p.context_overrides?.[id] ? String(p.context_overrides[id]) : "", placeholder: "auto",
        list: "ctx-sizes", class: "ctx", title: "Tokens: 32768, 32k or 1M. Match the server's setting (e.g. Ollama's num_ctx)." });
      const ctxNote = h("span", { class: "muted small" });
      const routeBtn = h("button", { type: "button", class: "small" });
      const fill = () => {
        const m = info(model.value.trim());
        // (`id` is the model this row was made for; `named`, below, the one in its box now. Until
        // Nov 2026 both were called id, and the first use of it here threw for any provider that
        // had overrides: its form didn't open, and "Add a model" added nothing.)
        const t = tier.options.length ? tier.value : (p.tier_overrides?.[id] || "");
        tier.replaceChildren(...[["", `Auto${m ? ` (${m.tier_auto})` : ""}`], ["standard", "Standard"], ["tee", "TEE (attested)"], ["local", "Local (own hardware)"]]
          .map(([v, l]) => h("option", { value: v, selected: v === t }, l)));
        const vv = vision.options.length ? vision.value : (p.vision_overrides?.[id] || "");
        const auto = m ? (m.vision_auto === true ? "yes" : m.vision_auto === false ? "no" : "unknown") : "";
        vision.replaceChildren(...[["", `Auto${auto ? ` (${auto})` : ""}`], ["yes", "Yes"], ["no", "No"]]
          .map(([v, l]) => h("option", { value: v, selected: v === vv }, l)));
        ctx.placeholder = "auto";
        const n = parseTokens(ctx.value);
        ctxNote.textContent = ctx.value.trim() ? (n >= 1024 ? `= ${n.toLocaleString()} tokens` : "⚠ not a token count")
          : m ? (m.context_auto ? `detected: ${fmtTokens(m.context_auto)}` : "not reported") : "";
        const r = routes[model.value.trim()];
        routeBtn.textContent = r ? `⚡ ${ROUTE_LABELS[r.priority]}` : "Route…";
        // as routing.routable: Standard-tier models of a NanoGPT or OpenRouter provider (a tier set
        // here counts: one marked TEE or Local is never routed)
        const named = model.value.trim();
        const effTier = tier.value || m?.tier_auto || (/^(private|TEE)\//i.test(named) ? "e2ee" : "standard");
        routeBtn.disabled = !routable() || !named || /^private\//i.test(named) || effTier !== "standard";
        routeBtn.title = routeBtn.disabled ? "Routes apply to Standard-tier NanoGPT and OpenRouter models, never to private/, TEE or Local ones" : "Choose which host serves this model";
      };
      model.addEventListener("input", fill);
      ctx.addEventListener("input", fill);
      tier.addEventListener("change", fill);
      routeBtn.addEventListener("click", async () => {
        const m = model.value.trim();
        if (p._new) { toast("Save the provider first.", "info"); return; }
        openRouteDialog(p.name, m, (r) => { if (r) routes[m] = r; else delete routes[m]; fill(); });
      });
      const tr = h("tr", {}, h("td", {}, model), h("td", {}, tier), h("td", {}, vision), h("td", {}, ctx, " ", ctxNote),
        h("td", {}, routeBtn), h("td", {}, h("button", { type: "button", class: "small ghost", title: "Remove this row", "aria-label": "Remove this row", onclick: () => tr.remove() }, "✕")));
      tr._get = () => ({ model: model.value.trim(), tier: tier.value, vision: vision.value, context: ctx.value.trim() });
      tr._fill = fill;
      fill();
      rows.append(tr);
      return model;
    };
    for (const id of models_) addRow(id);
    const loadBtn = h("button", { type: "button", class: "small", onclick: () => guarded(async () => {
      if (p._new) throw new Error("Save & test the provider first.");
      status.textContent = "Loading models…";
      let got;
      try {
        got = (await api("GET", `/api/models?provider=${encodeURIComponent(p.name)}&refresh=false`)).models;
      } catch (e) {
        status.textContent = `✗ The model list couldn't be loaded: ${e.message}`;
        return;
      }
      models.splice(0, models.length, ...got);
      datalist.replaceChildren(...got.map((m) => h("option", { value: m.id })));
      for (const tr of rows.children) tr._fill();
      status.textContent = `${got.length} models listed: pick one in a row's model box.`;
    }) }, "Load the model list");
    const table = h("table", { class: "overrides" },
      h("thead", {}, h("tr", {}, ["Model", "Tier", "Reads images", "Context window", "Route", ""].map((t) => h("th", {}, t)))), rows);
    const sizes = h("datalist", { id: "ctx-sizes" }, ["8k", "16k", "32k", "64k", "128k", "200k", "256k", "1M"].map((v) => h("option", { value: v })));

    const payload = () => {
      const tier_overrides = {}, vision_overrides = {}, context_overrides = {}, keptRoutes = {};
      for (const tr of rows.children) {
        const r = tr._get();
        if (!r.model) continue;
        if (r.tier) tier_overrides[r.model] = r.tier;
        if (r.vision) vision_overrides[r.model] = r.vision;
        if (r.context) context_overrides[r.model] = r.context;
        if (routes[r.model]) keptRoutes[r.model] = routes[r.model];
      }
      return { provider: { name: name.value.trim(), base_url: url.value.trim(), api: apiSel.value, default_model: def.value.trim(),
        tier_overrides, vision_overrides, context_overrides, routes: keptRoutes },
        api_key: key.value.trim() || null, original_name: p._new ? null : p.name };
    };
    // `ask`: an action that sends the key at once (Save & test) or Ask again: asked even where a No was kept
    const save = async (ask = false) => {
      const body = payload();
      // the saved key goes only to the address it was entered for: changed without a new key, asked,
      // once for an address (a No kept: p.key_declined)
      const here = originOf(body.provider.base_url);
      const was = p.key_origin ?? originOf(p.base_url);
      if (!p._new && p.has_key && !body.api_key && !keyReaches(was, here) && (ask || here !== p.key_declined)) {
        body.use_saved_key = await askUseSaved("API key", hostOf(body.provider.base_url) || body.provider.base_url);
      }
      const keyOrigin = body.api_key || body.use_saved_key ? here : p.key_origin ?? was;
      // a key going over plain http to another machine: asked first, No the default, saving nothing;
      // asked again for another key, or once the address isn't the one agreed to
      const sends = !!(body.api_key || (p.has_key && keyOrigin === here));
      if (sends && inTheClear(body.provider.base_url) && (body.api_key || p.key_in_clear !== here)) {
        const where = hostOf(body.provider.base_url);
        if (!(await askInTheClear(where))) {
          status.textContent = `Not saved: the key would go unencrypted to ${where}.`;
          throw new Error(`Not saved: the API key would cross the network unencrypted to ${where}. Use its https:// address, leave the key blank if it needs none, or save again and choose to send it.`);
        }
        body.send_in_clear = true;
      }
      await api("POST", "/api/providers", body);
      p = { ...p, ...body.provider, has_key: p.has_key || !!body.api_key, key_origin: keyOrigin, _new: false,
        key_declined: body.use_saved_key === false ? here : body.use_saved_key || body.api_key ? "" : p.key_declined,
        key_in_clear: body.send_in_clear ? here : sends && inTheClear(body.provider.base_url) ? p.key_in_clear : "",
        key_held: "" };
      key.value = "";
      showHeld();
      m.saved();
      return body.provider.name;
    };
    showHeld();
    return h("div", { style: "display:flex;flex-direction:column;gap:10px" }, datalist, sizes,
      h("div", { class: "row" }, h("label", { class: "field" }, h("span", {}, "Name"), name),
        h("label", { class: "field", style: "flex:2" }, h("span", {}, "Base URL (https://, or http:// only on this machine and its local network)"), url)),
      h("div", { class: "row" }, h("label", { class: "field" }, h("span", {}, "API"), apiSel), h("div", { class: "field", style: "flex:2" }, apiNote)),
      h("label", { class: "field" }, h("span", {}, "API key"), key),
      h("label", { class: "field" }, h("span", {}, "Default model"), def),
      h("h3", {}, "Model overrides"),
      h("div", { class: "muted small" }, "For a model whose tier, image support or context window DA Toolkit gets wrong, or that the provider doesn't report (local models, mostly). Leave a column on Auto to keep what is detected (shown in brackets once the model list is loaded)."),
      table,
      h("div", { class: "row" }, h("button", { type: "button", class: "small", onclick: () => addRow().focus() }, "Add a model"), loadBtn),
      h("div", { class: "muted small" }, "Tiers: STANDARD = normal cloud; TEE = attested before anything is sent (Intel TDX quote, Intel's revocation lists and TCB, NVIDIA's GPU verdict; for most TEE models what is attested is RedPill's gateway, which passes each request on to the machine that runs the model) and each reply's signed record checked where its provider signs one (Chutes signs none), but the prompt passes NanoGPT's gateway in the clear (TEE/, phala/), and Chutes' -TEE models, sealed end to end to an attested Chutes instance whose key rests on software Chutes signs: both partial privacy; E2EE = the highest privacy, sealed on this machine to an attested enclave whose software is measured (NanoGPT private/… models and every model of a Tinfoil provider, attested with Tinfoil's verifier; never set by hand); LOCAL = your own hardware (localhost/private IP URLs). Marking a cloud model Local lets Confidential and Sovereign cases use it: only do so for a model that really runs on your own hardware."),
      held, status,
      h("div", { class: "row" },
        h("button", { onclick: () => guarded(() => reshow("providers")) }, "Back"),
        h("span", { class: "spacer" }),
        h("button", { onclick: () => guarded(async () => {
          const n = await save(true);         // it sends the key at once: asked, whatever No was kept
          status.textContent = "Testing…";
          try {
            const got = (await api("GET", `/api/models?provider=${encodeURIComponent(n)}&refresh=true`)).models;
            models.splice(0, models.length, ...got);
            datalist.replaceChildren(...got.map((m) => h("option", { value: m.id })));
            for (const tr of rows.children) tr._fill();
            const freshP = S.state.config.providers.find((x) => x.name === n);
            if (freshP?.default_model && !def.value) def.value = freshP.default_model;
            if (freshP) p = { ...p, kind: freshP.kind };
            status.textContent = `✓ Connected: ${got.length} models available.` + (def.value ? ` Default: ${def.value}` : "");
          } catch (e) { status.textContent = `✗ ${e.message}`; }
        }) }, "Save & test"),
        h("button", { class: "primary", onclick: () => guarded(async () => {
          await save();
          toast("Provider saved.", "ok");
          await reshow("providers");
        }) }, "Save")));
  }

  function hostsPane() {
    const hosts = S.state.config.hosts;
    const list = h("div", { class: "list" }, hosts.length ? hosts.map((x) => h("div", { class: "list-item" },
      h("div", { class: "grow" }, h("b", {}, x.name), "  ",
        h("span", { class: "muted small" }, `${x.kind.toUpperCase()} ${x.user ? x.user + "@" : ""}${x.host}${x.port ? ":" + x.port : ""} · ${x.auth}${x.os_hint ? " · " + x.os_hint : ""}`)),
      x.has_password ? h("span", { class: "small", title: x.password_held || "Password in the keyring" },
        x.password_held ? "🔑 held to its old address" : "🔑") : null,
      x.kind === "rdp" ? h("span", { class: "small", title: x.pinned ? `Pinned certificate SHA-256 ${x.pinned}` : "No certificate pinned yet" }, x.pinned ? "📌 cert pinned" : "") : null,
      h("button", { class: "small", onclick: () => pane.replaceChildren(hostForm(x)) }, "Edit"),
      h("button", { class: "small danger", onclick: async () => {
        if (await confirmModal("Delete host", `Delete ${x.name} and any stored password?`, "Delete", "danger")) {
          await guarded(async () => {
            await api("DELETE", `/api/hosts/${encodeURIComponent(x.name)}`);
            await reshow("hosts");
          });
        }
      } }, "Delete"))) : h("div", { class: "muted" }, "No saved hosts yet."));
    return h("div", { style: "display:flex;flex-direction:column;gap:10px" }, list,
      h("div", { class: "row" },
        h("button", { class: "primary", onclick: () => pane.replaceChildren(hostForm({ kind: "ssh", auth: "agent", _new: true })) }, "Add SSH host"),
        h("button", { onclick: () => pane.replaceChildren(hostForm({ kind: "winrm", auth: "ntlm", winrm_ssl: true, winrm_cert_validation: true, winrm_plain_basic: false, _new: true })) }, "Add WinRM host"),
        h("button", { title: "Remote desktop through Apache Guacamole's guacd on this machine; if it's missing, opening the host says how to install it",
          onclick: () => pane.replaceChildren(hostForm({ kind: "rdp", auth: "password", rdp_security: "any", rdp_layout: "en-us-qwerty", _new: true })) }, "Add RDP host")));
  }

  function hostForm(x) {
    const ssh = x.kind === "ssh";
    const rdp = x.kind === "rdp";
    // the certificate is checked by DA Toolkit and pinned: RDP always, WinRM over HTTPS when the CA check is off
    const pinnable = rdp || (x.kind === "winrm" && x.winrm_ssl !== false && x.winrm_cert_validation === false);
    const layouts = ["en-us-qwerty", "en-gb-qwerty", "de-de-qwertz", "de-ch-qwertz", "fr-fr-azerty", "fr-be-azerty", "fr-ch-qwertz",
      "it-it-qwerty", "es-es-qwerty", "es-latam-qwerty", "pt-br-qwerty", "sv-se-qwerty", "da-dk-qwerty", "no-no-qwerty", "hu-hu-qwertz", "ja-jp-qwerty", "tr-tr-qwerty", "failsafe"];
    const f = {
      name: h("input", { type: "text", value: x.name || "", placeholder: "e.g. acme-fs01" }),
      host: h("input", { type: "text", value: x.host || "", placeholder: "hostname or IP" }),
      port: h("input", { type: "number", value: x.port || "", placeholder: ssh ? "22" : rdp ? "3389" : (x.winrm_ssl === false ? "5985" : "5986") }),
      user: h("input", { type: "text", value: x.user || "", placeholder: ssh ? "username" : rdp ? "DOMAIN\\user or user" : "DOMAIN\\user, or user@domain (Kerberos)" }),
      rdp_security: h("select", {}, [["any", "Negotiate (any)"], ["nla", "NLA"], ["tls", "TLS"], ["rdp", "Legacy RDP security"]]
        // a host saved with Extended NLA (offered before; no guacd can do it) opens on NLA here
        .map(([v, l]) => h("option", { value: v, selected: v === (x.rdp_security === "nla-ext" ? "nla" : x.rdp_security || "any") }, l))),
      rdp_layout: h("select", {}, layouts.map((v) => h("option", { value: v, selected: v === (x.rdp_layout || "en-us-qwerty") }, v))),
      auth: h("select", {}, (ssh ? [["agent", "SSH agent / default keys"], ["key", "Key file"], ["password", "Password"]]
        : [["ntlm", "NTLM"], ["kerberos", "Kerberos"], ["negotiate", "Negotiate"], ["basic", "Basic (HTTPS only!)"]])
        .map(([v, l]) => h("option", { value: v, selected: v === x.auth }, l))),
      password: h("input", { type: "password", autocomplete: "off",
        placeholder: x.has_password ? "Stored in keyring — leave blank to keep" : "Optional; stored in the OS keyring. Leave blank to be asked each time." }),
      key_file: h("input", { type: "text", value: x.key_file || "", placeholder: "~/.ssh/id_ed25519" }),
      jump: h("input", { type: "text", value: x.jump || "", placeholder: "user@bastion (optional)" }),
      ssh_options: h("textarea", { rows: 2, class: "mono", value: (x.ssh_options || []).join("\n"),
        placeholder: "One -o option per line, e.g. KexAlgorithms=+diffie-hellman-group14-sha1" }),
      winrm_ssl: h("input", { type: "checkbox", checked: x.winrm_ssl !== false }),
      winrm_cert_validation: h("input", { type: "checkbox", checked: x.winrm_cert_validation !== false }),
      winrm_plain_basic: h("input", { type: "checkbox", checked: x.winrm_plain_basic === true }),
      os_hint: h("input", { type: "text", value: x.os_hint || "", placeholder: ssh ? "e.g. Ubuntu 24.04 / Cisco IOS-XE / RouterOS 7" : "e.g. Windows Server 2022" }),
    };
    const field = (label, el, style) => h("label", { class: "field", style }, h("span", {}, label), el);
    // `ask`: Ask again, asked even where a No was kept for the address
    const saveHost = async (ask = false) => {
      // the saved password goes only to the host it was entered for: one whose address changed,
      // without a new password typed, is asked about
      const port = f.port.value ? Number(f.port.value) : null;
      const here = hostOrigin(x.kind, f.host.value, port, f.winrm_ssl.checked, f.jump.value);
      const was = x.password_for ?? hostOrigin(x.kind, x.host, x.port, x.winrm_ssl, x.jump);
      // asked once for an address: a No is kept (password_declined), as a provider's key's
      const useSaved = !x._new && x.has_password && !f.password.value && here !== was && (ask || here !== x.password_declined)
        ? await askUseSaved("password", (ssh && f.jump.value.trim() ? `${f.host.value.trim()} via ${f.jump.value.trim()}` : f.host.value.trim()) || here)
        : undefined;
      await api("POST", "/api/hosts", {
        use_saved_password: useSaved,
        host: {
          name: f.name.value.trim(), kind: x.kind, host: f.host.value.trim(), port,
          user: f.user.value.trim(), auth: rdp ? "password" : f.auth.value, key_file: f.key_file.value.trim(), jump: f.jump.value.trim(),
          rdp_security: f.rdp_security.value, rdp_layout: f.rdp_layout.value,
          ssh_options: f.ssh_options.value.split("\n"), winrm_ssl: f.winrm_ssl.checked,
          winrm_cert_validation: f.winrm_cert_validation.checked, winrm_plain_basic: f.winrm_plain_basic.checked,
          os_hint: f.os_hint.value.trim(),
        },
        password: f.password.value || null, original_name: x._new ? null : x.name,
      });
      toast("Host saved.", "ok");
      await reshow("hosts");
    };
    // the saved password held to the address it was entered for: said, with the way to be asked again
    const savedFor = x.password_for ?? hostOrigin(x.kind, x.host, x.port, x.winrm_ssl, x.jump);
    const held = !x._new && x.has_password && savedFor !== hostOrigin(x.kind, x.host, x.port, x.winrm_ssl, x.jump)
      ? h("div", { class: "muted small" }, `The saved password is for ${savedFor}, not given to ${x.host}: you are asked for it when you connect. Type it again above for this address, or `,
        h("button", { type: "button", class: "small", onclick: () => guarded(() => saveHost(true)) }, "Ask again"), ".")
      : null;
    return h("div", { style: "display:flex;flex-direction:column;gap:10px" },
      h("div", { class: "row" }, field("Name", f.name), field("Host", f.host, "flex:2"), field("Port", f.port)),
      h("div", { class: "row" }, field("User", f.user), rdp ? field("Security", f.rdp_security) : field(ssh ? "Authentication" : "Auth method", f.auth)),
      rdp ? field("Keyboard layout on the remote machine", f.rdp_layout) : null,
      field("Password", f.password), held,
      ssh ? h("div", { class: "row" }, field("Key file", f.key_file), field("Jump host", f.jump)) : null,
      ssh ? field("Extra SSH options", f.ssh_options) : null,
      ssh || rdp ? null : h("div", { class: "row" },
        h("label", { class: "check" }, f.winrm_ssl, "HTTPS (5986)"),
        h("label", { class: "check" }, f.winrm_cert_validation, "Validate certificate (system CA store)"),
        h("label", { class: "check" }, f.winrm_plain_basic, "Allow Basic over plain HTTP")),
      ssh || rdp ? null : h("div", { class: "muted small" },
        "Plain HTTP is accepted only for this machine and its local network, and Basic authentication over it only with the box ticked: the password then crosses the network in the clear (NTLM and Kerberos encrypt it themselves). With \"Validate certificate\" unticked, DA Toolkit checks the certificate itself: you verify it on first connection and it is pinned, as for RDP."),
      field("OS / device hint for the AI", f.os_hint),
      pinnable ? h("div", { class: "muted small" }, x.pinned
        ? `Pinned certificate SHA-256: ${x.pinned}. A different certificate blocks the connection until you forget this pin.`
        : "No certificate pinned yet: you'll be shown the server's certificate on first connection and asked to trust it.") : null,
      pinnable && x.pinned ? h("button", { class: "small", style: "align-self:flex-start", onclick: () => guarded(async () => {
        if (!(await confirmModal("Forget pinned certificate", `Forget the pinned certificate for ${x.name}? Only do this if you know why it changed (server rebuilt, certificate renewed).`, "Forget", "danger"))) return;
        await api("POST", `/api/hosts/${encodeURIComponent(x.name)}/forget-pin`);
        x.pinned = "";
        toast("Pin removed. You'll be asked to verify the certificate on the next connection.", "ok");
        pane.replaceChildren(hostForm(x));
      }) }, "Forget pinned certificate") : null,
      // the form then says there is none, with whatever else was typed into it left as it is
      x.has_password ? h("button", { class: "small", style: "align-self:flex-start", onclick: (e) => guarded(async () => {
        await api("POST", `/api/hosts/${encodeURIComponent(x.name)}/forget-password`);
        x.has_password = false;
        f.password.placeholder = "Optional; stored in the OS keyring. Leave blank to be asked each time.";
        e.target.remove();
        toast("Password removed from keyring.", "ok");
      }) }, "Forget stored password") : null,
      h("div", { class: "row" },
        h("button", { onclick: () => guarded(() => reshow("hosts")) }, "Back"), h("span", { class: "spacer" }),
        h("button", { class: "primary", onclick: () => guarded(() => saveHost()) }, "Save")));
  }

  function toolsPane() {
    const box = h("div", { style: "display:flex;flex-direction:column;gap:10px" });
    const list = h("div", { class: "case-list" });
    const sess = activeSession();
    const load = async () => {
      const tools = (await api("GET", "/api/tools")).tools;
      list.replaceChildren(...(tools.length ? tools.map((t) => h("div", { class: "case-row" },
        h("div", {}, h("b", {}, t.name), " ", h("span", { class: `badge ${t.status === "ok" ? "read_only" : "disruptive"}` }, t.status),
          h("div", { class: "muted small" }, `${t.file} · ${t.os} · ${(t.size / 1048576).toFixed(1)} MB · sha256 ${t.sha256.slice(0, 12)}…`),
          t.notes ? h("div", { class: "small" }, t.notes) : null, t.run ? h("div", { class: "small mono" }, `run: ${t.run}`) : null),
        h("div", { class: "row" },
          h("button", { class: "small primary", disabled: !sess || t.status !== "ok", title: sess ? `Queue a transfer to ${sess.id}` : "Select a session first",
            onclick: () => guarded(async () => { const r = await api("POST", `/api/tools/${encodeURIComponent(t.name)}/transfer`, { session_id: sess.id }); toast(`Transfer queued as #${r.nums.join(", #")}. Expected sha256 ${r.expected_sha256.slice(0, 12)}…`, "ok", 8000); }) }, "Send to session"),
          h("button", { class: "small ghost", onclick: () => guarded(async () => { if (await confirmModal("Remove tool", `Remove ${t.name} from the cache?`, "Remove", "danger")) { await api("DELETE", `/api/tools/${encodeURIComponent(t.name)}`); load(); } }) }, "Remove"))))
        : [h("div", { class: "muted small" }, "No tools cached yet.")]));
    };
    const f = { path: h("input", { type: "text", placeholder: "/path/to/WizTree64.exe" }), name: h("input", { type: "text", placeholder: "WizTree" }),
      os: h("select", {}, ["windows", "linux", "any"].map((o) => h("option", { value: o }, o))),
      notes: h("input", { type: "text", placeholder: "Where it came from, licence, what it does" }),
      run: h("input", { type: "text", placeholder: "How to run it once copied, e.g. & $env:TEMP\\WizTree64.exe /export=C:\\wiztree.csv /admin=1" }) };
    box.append(h("div", { class: "muted small" }, "Vetted portable CLI tools, hashed and version-pinned. \"Send to session\" queues an scp (SSH hosts, from a local shell) or an inline PowerShell write (WinRM, under 4 MB); the hash is checked on arrival. Nothing runs without your click."),
      list, h("h3", {}, "Add a tool"),
      h("div", { class: "row" }, h("label", { class: "field" }, h("span", {}, "File on this machine"), f.path), h("label", { class: "field" }, h("span", {}, "Name"), f.name), h("label", { class: "field" }, h("span", {}, "OS"), f.os)),
      h("label", { class: "field" }, h("span", {}, "Notes"), f.notes), h("label", { class: "field" }, h("span", {}, "Run command"), f.run),
      h("div", { class: "row" }, h("span", { class: "spacer" }), h("button", { class: "primary", onclick: () => guarded(async () => {
        await api("POST", "/api/tools", { path: f.path.value.trim(), name: f.name.value.trim(), os: f.os.value, notes: f.notes.value, run: f.run.value });
        toast("Tool added.", "ok"); f.path.value = f.name.value = ""; m.saved(); load();
      }) }, "Add")));
    load();
    return box;
  }

  function helperAttestation(redraw) {
    const v = visionState();
    const lab = v.mode === "helper" ? attestLabel(S.state.helper_attestation) : null;
    if (!lab) return h("span", {});
    const att = S.state.helper_attestation;
    return h("div", { class: `vision-now ${lab.cls === "ok" ? "native" : lab.cls === "bad" ? "none" : "helper"}` },
      h("b", {}, `Vision helper ${v.helper}: ${lab.text}`), h("div", { class: "muted small pre" }, lab.title),
      att.status === "verified" || att.status === "failed" ? h("button", { type: "button", class: "small", onclick: () => guarded(async () => {
        const r = await api("POST", "/api/attest", { slot: "helper" });
        toast(r.status === "verified" ? `Vision helper ${r.kind === "tee" ? `(${r.headline || "TEE attested"})` : "attested"}: ${r.summary}` : r.status === "retired" ? `${r.error}; nothing is sent to it.` : `Attestation ${r.kind === "tee" ? "refused" : "failed"}: ${r.error}`, r.status === "verified" ? "ok" : "error", 10000);
        redraw();
      }) }, "Re-check") : null);
  }

  function modelPane() {
    const g = S.state.config.settings.generation || {};
    const num = (key, attrs = {}) => h("input", { type: "number", value: g[key] ?? "", placeholder: "model default", ...attrs });
    const f = {
      temperature: num("temperature", { step: 0.05, min: 0, max: 2 }),
      top_p: num("top_p", { step: 0.05, min: 0, max: 1 }),
      max_tokens: num("max_tokens", { step: 256, min: 1 }),
      frequency_penalty: num("frequency_penalty", { step: 0.1, min: -2, max: 2 }),
      presence_penalty: num("presence_penalty", { step: 0.1, min: -2, max: 2 }),
      seed: num("seed", { step: 1, min: 0 }),
      reasoning_effort: h("select", {}, [["", "model default"], ["none", "none (no reasoning)"], ["minimal", "minimal"], ["low", "low"],
        ["medium", "medium"], ["high", "high"], ["xhigh", "extra high"], ["max", "max"]].map(([v, l]) => h("option", { value: v, selected: (g.reasoning_effort || "") === v }, l))),
    };
    const field = (label, el, hint) => h("label", { class: "field" }, h("span", {}, label), el, hint ? h("div", { class: "muted small" }, hint) : null);
    const helper = modelSetting({ key: "vision_model", value: S.state.config.settings.vision_model || "",
      noneLabel: "None (image features off for text-only models)", pickTitle: "Choose a vision helper",
      filter: (m) => m.vision === true, filterNote: "vision",
      note: "The vision helper describes each image for a chat model that can't read images. Only models that read images are listed.",
      onSaved: () => setTimeout(drawImages, 300) });
    // What a model chosen here (it saves itself) changes is drawn again by itself, once the state
    // that follows the save has come: the rest of the tab is left as it is, typed into or not.
    // (Until Nov 2026 the whole tab was drawn again from what was saved, and generation settings
    // and model instructions typed but not saved yet were lost without a word.)
    const imagesNow = h("div", { style: "display:flex;flex-direction:column;gap:10px" });
    function drawImages() {
      const v = visionState();
      imagesNow.replaceChildren(h("div", { class: `vision-now ${v.mode}` }, v.mode === "native" ? `The current model (${v.model}) reads images directly.`
        : v.mode === "helper" ? `The current model (${v.model}) can't read images; ${v.helper} describes them for it.`
        : `Image features are off: ${v.why}`),
      helperAttestation(drawImages));
    }
    drawImages();
    // (these three save themselves as they are changed)
    const promptCache = h("select", { "data-no-guard": "",
      onchange: (e) => guarded(async () => { await api("POST", "/api/settings", { prompt_cache: e.target.value }); toast("Saved.", "ok", 2000); }) },
      [["1h", "On, kept for 1 hour"], ["5m", "On, kept for 5 minutes"], ["off", "Off"]]
        .map(([val, l]) => h("option", { value: val, selected: val === (S.state.config.settings.prompt_cache || "1h") }, l)));
    const autoReview = h("select", { "data-no-guard": "",
      onchange: (e) => guarded(async () => { await api("POST", "/api/settings", { auto_review: e.target.value }); toast("Saved.", "ok", 2000); }) },
      [["off", "Off"], ["disruptive", "Disruptive commands"], ["flagged", "Everything flagged (modifying, disruptive or sensitive)"]]
        .map(([val, l]) => h("option", { value: val, selected: val === (S.state.config.settings.auto_review || "off") }, l)));
    const reviewHint = h("div", { class: "muted small" });
    const drawReview = () => {
      autoReview.disabled = !S.state.config.settings.review_model;
      reviewHint.textContent = S.state.config.settings.review_model
        ? "Asked in the background as each command is queued; the verdict shows on the item. It only adds warnings: it never lowers a risk level or clears a flag. Each review is one request to the reviewer model."
        : "Choose a reviewer model first: automatic reviews never fall back to the chat model.";
    };
    drawReview();
    // off by default: the one lookup that goes to api.redpill.ai directly (llm/tee.py served_by)
    const teeNames = h("input", { type: "checkbox", class: "tee-upstreams", "data-no-guard": "", checked: S.state.config.settings.tee_name_upstreams === true,
      onchange: (e) => guarded(async () => { await api("POST", "/api/settings", { tee_name_upstreams: e.target.checked }); toast("Saved.", "ok", 2000); }) });
    const save = async () => {
      const generation = Object.fromEntries(Object.entries(f).map(([k, el]) => [k, el.value]));
      await api("POST", "/api/settings", { generation });
      m.saved();
      toast("Model settings saved.", "ok");
    };
    return h("div", { style: "display:flex;flex-direction:column;gap:10px" },
      h("h3", {}, "Generation"),
      h("div", { class: "muted small" }, "Sent with every request. Blank means the model's own default. Reasoning effort only goes to reasoning models, moved to the nearest level each model accepts (e.g. Kimi and GLM take low / high / max)."),
      h("div", { class: "row" }, field("Temperature", f.temperature, "0 = focused, 1 = varied. 0.3 suits diagnostics."),
        field("Reasoning effort", f.reasoning_effort, "Higher thinks longer: slower and more tokens.")),
      h("div", { class: "row" }, field("Max output tokens", f.max_tokens), field("Top-p", f.top_p)),
      h("div", { class: "row" }, field("Frequency penalty", f.frequency_penalty), field("Presence penalty", f.presence_penalty), field("Seed", f.seed)),
      h("div", { class: "row" }, h("span", { class: "spacer" }),
        h("button", { type: "button", onclick: () => { for (const [k, el] of Object.entries(f)) el.value = { temperature: 0.3, reasoning_effort: "medium" }[k] ?? ""; } }, "Reset to defaults")),
      field("Prompt caching", promptCache, "For Claude models through NanoGPT or Anthropic (Open cases): each request reuses the conversation the previous one sent, at a tenth of the input price. Writing the cache costs extra (1.25× for 5 minutes, 2× for 1 hour), so 1 hour suits the minutes spent running commands between replies. Other models cache automatically where their provider does."),
      h("h3", {}, "Model-specific instructions"),
      modelNotes(),
      h("h3", {}, "Images"),
      imagesNow,
      field("Vision helper", helper, "Used only when the chat model can't read images: it describes each image once (text exactly, then the rest), and the chat model gets the description. That adds a request per image, so replies with images take longer. It must be allowed by the case's sensitivity. With no helper, image features are disabled for text-only models."),
      h("h3", {}, "Research agent"),
      field("Research model", modelSetting({ key: "research_model", value: S.state.config.settings.research_model || "",
        noneLabel: "Automatic (Claude Sonnet 5.5 on the search provider)", pickTitle: "Choose the research model",
        note: "The research agent searches the web and reads pages for the chat model, then reports with quotes and sources. It needs tool calling and a long context; a fast model suits it." }),
        "It reads only the AI's brief, never the case, and is gated like web search (Settings → General): Sovereign cases never research and Confidential cases always ask. Its searches and page fetches are paid with the search provider's NanoGPT key; pages that block the normal fetch are retried in stealth mode (5× the price)."),
      h("h3", {}, "Second opinion"),
      field("Reviewer model", modelSetting({ key: "review_model", value: S.state.config.settings.review_model || "",
        noneLabel: "Clear (use the chat model)", pickTitle: "Choose the second-opinion reviewer",
        note: "The reviewer sees only the command and case notes, never the proposer's reasoning. A different model gives a more independent opinion; a fast, cheap one suits automatic reviews.",
        onSaved: () => setTimeout(drawReview, 300) }),
        "It must be allowed by the case's sensitivity. With none set, the chat model answers the 2nd opinion button."),
      h("label", { class: "field" }, h("span", {}, "Automatic review"), autoReview, reviewHint),
      h("h3", {}, "TEE models"),
      h("label", { class: "check" }, teeNames, "Name the provider behind each TEE reply"),
      h("div", { class: "muted small tee-upstreams-note" }, TEE_UPSTREAMS_NOTE),
      h("div", { class: "row" }, h("span", { class: "spacer" }), h("button", { class: "primary", onclick: () => guarded(save) }, "Save generation settings")));
  }

  function modelNotes() {
    const s = S.state.config.settings;
    const notes = S.state.model_notes || { builtin: [], active: "" };
    const rows = h("div", { style: "display:flex;flex-direction:column;gap:8px" });
    const addRow = (r = { match: "", text: "" }) => {
      const match = h("input", { type: "text", value: r.match, placeholder: "Part of the model id, e.g. glm or qwen3.8", style: "max-width:22em" });
      const text = h("textarea", { rows: 3, placeholder: "Instructions added to the system prompt for matching models" }, r.text);
      const row = h("div", { class: "model-note", style: "display:flex;flex-direction:column;gap:4px" },
        h("div", { class: "row" }, match, h("span", { class: "spacer" }), h("button", { type: "button", class: "small", onclick: () => row.remove() }, "Remove")), text);
      row._get = () => ({ match: match.value.trim(), text: text.value.trim() });
      rows.append(row);
    };
    (s.model_prompts || []).forEach(addRow);
    const builtin = h("input", { type: "checkbox", checked: s.builtin_model_prompts !== false });
    const save = async () => {
      await api("POST", "/api/settings", { builtin_model_prompts: builtin.checked,
        model_prompts: [...rows.children].map((r) => r._get()).filter((r) => r.match || r.text) });
      toast("Model instructions saved.", "ok");
      setTimeout(drawInUse, 300);      // what applies now; the rows, and the rest of the tab, as they are
    };
    const inUse = h("div", { style: "display:flex;flex-direction:column;gap:8px" });
    const drawInUse = () => {
      const now = S.state.model_notes || { active: "" };
      inUse.replaceChildren(h("div", { class: "muted small" }, S.state.config.active_model
        ? (now.active ? `In use for ${S.state.config.active_model}:` : `None apply to ${S.state.config.active_model}.`) : "No chat model chosen."),
      ...(now.active ? [h("div", { class: "muted small pre" }, now.active)] : []));
    };
    drawInUse();
    return h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", { class: "muted small" }, "Added to the end of the system prompt when the chat model's id contains the match (case doesn't matter). Use them to correct a model's habits, e.g. one that describes commands instead of queueing them."),
      h("label", { class: "check" }, builtin, " Use DA Toolkit's built-in notes for models that need them"),
      notes.builtin.length ? h("details", {}, h("summary", { class: "small" }, `Built-in notes (${notes.builtin.length})`),
        ...notes.builtin.map((n) => h("div", { class: "small" }, h("b", {}, n.match), h("div", { class: "muted pre" }, n.text)))) : null,
      rows,
      h("div", { class: "row" }, h("button", { type: "button", onclick: () => addRow() }, "Add instruction"), h("span", { class: "spacer" }),
        h("button", { type: "button", class: "primary", onclick: () => guarded(save) }, "Save instructions")),
      inUse);
  }

  function clientsPane() {
    const clients = S.state.config.clients || [];
    const name = h("input", { type: "text", placeholder: "Client name, e.g. Acme Pty Ltd" });
    const add = async () => {
      if (!name.value.trim()) throw new Error("Give the client a name.");
      await api("POST", "/api/clients", { name: name.value.trim() });
      await reshow("clients");
    };
    name.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); guarded(add); } });
    const rows = h("div", { class: "case-list" }, ...(clients.length ? clients.map((c) => h("div", { class: "case-row" },
      h("b", {}, c),
      h("div", { class: "row" },
        h("button", { type: "button", class: "small", onclick: () => guarded(async () => {
          const to = await textModal("Rename client", `New name for ${c} (its cases follow it)`, c);
          if (to === null || to === c) return;
          const r = await api("POST", `/api/clients/${encodeURIComponent(c)}`, { name: to });
          toast(`Renamed to ${to}; ${r.cases} case(s) follow it.`, "ok");
          await reshow("clients");
        }) }, "Rename"),
        h("button", { type: "button", class: "small ghost danger", onclick: () => guarded(async () => {
          if (!(await confirmModal("Delete client", `Delete ${c}? Its cases stay on disk as they are, but belong to no client any more, so none of them feeds the AI a runbook again.`, "Delete", "danger"))) return;
          const r = await api("DELETE", `/api/clients/${encodeURIComponent(c)}`);
          toast(r.cases ? `Deleted ${c}; ${r.cases} case(s) now belong to no client.` : `Deleted ${c}.`, "ok");
          await reshow("clients");
        }) }, "Delete"))))
      : [h("div", { class: "muted" }, "No clients yet.")]));
    return h("div", { style: "display:flex;flex-direction:column;gap:10px" },
      h("div", { class: "muted small" }, "A case can belong to a client (chosen when it starts, or under ✎). Only a case that does, and has \"Include this client's history\" ticked, gets runbooks from that client's earlier cases into the AI's context, and only from cases of the same or a lower sensitivity. Nothing from one client's cases ever reaches another client's."),
      rows,
      h("div", { class: "row" }, name, h("button", { type: "button", class: "primary", onclick: () => guarded(add) }, "Add client")));
  }

  function generalPane() {
    const s = S.state.config.settings;
    const num = (v) => h("input", { type: "number", value: v });
    const f = { capture_max_lines: num(s.capture_max_lines), capture_max_chars: num(s.capture_max_chars),
      scrollback: num(s.scrollback), font_size: num(s.font_size), context_warn_tokens: num(s.context_warn_tokens || 100000),
      companion_port: num(s.companion_port || 48443) };
    const sel = (value, opts) => h("select", {}, opts.map(([v, l]) => h("option", { value: v, selected: v === value }, l)));
    const nanos = S.state.config.providers.filter((p) => /(^|\.)nano-gpt\.com$/.test((() => { try { return new URL(p.base_url).hostname; } catch { return ""; } })()));
    const search = {
      search_mode: sel(s.search_mode || "ask", [["ask", "Ask me before each search"], ["auto", "Search without asking (Open cases only)"], ["off", "Off"]]),
      search_provider: sel(s.search_provider || "perplexity", [["perplexity", "perplexity: best sources, $0.005 (recommended)"],
        ["valyu", "valyu: clean prose, $0.015 (the fallback)"], ["tavily", "tavily: thin snippets, $0.01"],
        ["kagi", "kagi: good links, little text, $0.025"], ["linkup", "linkup: long text, may drift language, $0.006"],
        ["brave", "brave: short snippets, $0.005"], ["sofya", "sofya: page extracts, $0.005"],
        ["firecrawl", "firecrawl: whole pages, $0.0105"], ["exa", "exa: titles only, $0.005"]]),
      search_links_provider: sel(s.search_links_provider || "kagi", [["kagi", "kagi: best links, $0.025 (recommended)"],
        ["brave", "brave: fast links, $0.005"], ["perplexity", "perplexity"], ["valyu", "valyu"], ["tavily", "tavily"],
        ["linkup", "linkup"], ["sofya", "sofya"], ["firecrawl", "firecrawl"], ["exa", "exa: titles only"]]),
      search_via: sel(s.search_via || "", [["", nanos.length ? `First NanoGPT provider (${nanos[0].name})` : "No NanoGPT provider configured"], ...nanos.map((p) => [p.name, p.name])]),
      search_engine: sel(s.search_engine || "nanogpt", [["nanogpt", "NanoGPT: the AI asks, you approve each query (gated)"],
        ["native", "Anthropic's own search, for Claude on an Anthropic provider (no approval per query)"]]),
    };
    const uiMode = sel(s.ui_mode || "window", [["window", "The app window (needs WebKitGTK)"], ["browser", "My default web browser"]]);
    const testQ = h("input", { type: "text", "data-no-guard": "", placeholder: "Test query, e.g. OPNsense 25.1 release notes" });
    const testOut = h("div", { class: "muted small" });
    return h("div", { style: "display:flex;flex-direction:column;gap:10px" },
      h("div", { class: "row" },
        h("label", { class: "field" }, h("span", {}, "Max lines per result"), f.capture_max_lines),
        h("label", { class: "field" }, h("span", {}, "Max characters per result"), f.capture_max_chars)),
      h("div", { class: "row" },
        h("label", { class: "field" }, h("span", {}, "Terminal scrollback (new sessions)"), f.scrollback),
        h("label", { class: "field" }, h("span", {}, "Terminal font size (new sessions)"), f.font_size)),
      h("div", { class: "row" },
        h("label", { class: "field" }, h("span", {}, "Warn when prompt tokens exceed"), f.context_warn_tokens),
        h("label", { class: "field" }, h("span", {}, "Phone companion port (HTTPS)"), f.companion_port)),
      h("div", { class: "muted small" }, "The phone companion always uses this port, so a firewall only needs this one open (e.g. sudo ufw allow <port>/tcp). Changing it while the companion runs restarts it, and phones pair again."),
      h("div", { class: "row" },
        h("label", { class: "field" }, h("span", {}, "Open DA Toolkit in"), uiMode), h("span", { class: "field" })),
      h("div", { class: "muted small" }, "Takes effect the next time DA Toolkit starts. Without WebKitGTK it uses the browser anyway and says what to install. From a terminal, --browser or --window overrides this for one run."),
      h("h3", {}, "Web search"),
      h("div", { class: "row" }, h("label", { class: "field", style: "flex:2" }, h("span", {}, "Searches for the chat model"), search.search_engine), h("span", { class: "field" })),
      h("div", { class: "muted small" }, "Anthropic's own search runs inside Claude's request on Anthropic's side: Claude searches as it works and reads the results itself, so no query can be shown to you first. It is used only when the chat model is a Claude model on an Anthropic provider (https://api.anthropic.com), and only for Open cases, up to 4 searches a request; each search is billed by Anthropic. Otherwise, and for Confidential cases, the gated NanoGPT search below is used (Sovereign cases never search). Research (reading whole pages) always goes through the gated research agent."),
      h("div", { class: "grid2" },
        h("label", { class: "field" }, h("span", {}, "AI web searches and research"), search.search_mode),
        h("label", { class: "field" }, h("span", {}, "Search provider (answers)"), search.search_provider),
        h("label", { class: "field" }, h("span", {}, "Link finder (research agent)"), search.search_links_provider),
        h("label", { class: "field" }, h("span", {}, "Paid with the key of"), search.search_via)),
      h("div", { class: "muted small" }, "Searches go through NanoGPT to the provider in the clear, whatever the chat model's tier, and are billed to that NanoGPT key. Sovereign cases never search; Confidential cases always ask. Each query is redacted first and you can edit it before it runs. The same setting gates the research agent (its brief, searches and page fetches); see Settings → Model. The research agent searches with the answers provider when it wants a question answered with sources, and with the link finder when it wants the best pages to read itself. Confidential cases search only with Linkup (zero data retention), with no fallback; elsewhere a provider failing on NanoGPT's side falls back to Valyu."),
      h("div", { class: "row" }, testQ, h("button", { type: "button", onclick: () => guarded(async () => {
        testOut.textContent = "Searching…";
        try {
          await api("POST", "/api/settings", Object.fromEntries(Object.entries(search).map(([k, el]) => [k, el.value])));
          const r = await api("POST", "/api/web-search-test", { query: testQ.value });
          testOut.replaceChildren(`✓ ${r.provider}: ${r.count} result(s)${typeof r.cost === "number" ? `, cost $${r.cost.toFixed(3)}` : ""}. ${r.note ? r.note + "." : ""}`,
            ...r.results.map((x) => h("div", {}, `· ${x.title || "(untitled)"} ${x.url}`)));
        } catch (e) { testOut.textContent = `✗ ${e.message}`; }
      }) }, "Save & test search")),
      testOut,
      h("div", { class: "muted small" }, "Shortcuts: Alt+1…9 or Ctrl+Shift+1…9 switch session tabs (inside a terminal Alt+digit goes to the program, so use Ctrl+Shift+digit there) · Ctrl+Shift+Enter runs the next pending read-only command · Ctrl+Shift+K focuses the chat · Ctrl+Shift+C/V copy/paste in the terminal."),
      h("div", { class: "muted small" }, `Case logs are stored under ${S.state.case ? S.state.case.dir.replace(/\/[^/]+$/, "") : "~/.local/share/datoolkit/cases"}.`),
      // which DA Toolkit this is, for a bug report (also datoolkit --version, and each case's audit log)
      h("div", { class: "muted small", id: "app-version" }, `DA Toolkit ${S.state.version || ""}`),
      h("div", { class: "row" }, h("span", { class: "spacer" }), h("button", { class: "primary", onclick: () => guarded(async () => {
        await api("POST", "/api/settings", { ...Object.fromEntries(Object.entries(f).map(([k, el]) => [k, Number(el.value)])),
          ...Object.fromEntries(Object.entries(search).map(([k, el]) => [k, el.value])), ui_mode: uiMode.value });
        m.saved();
        toast("Settings saved.", "ok");
      }) }, "Save")));
  }
}

// ------------------------------------------------------------------ phone companion

function renderPhoneBtn() {
  const b = $("#phone-btn");
  b.textContent = S.phoneRunning ? (S.phones ? `📱 ${S.phones}` : "📱 on") : "📱";
  b.setAttribute("aria-label", `Phone companion${S.phoneRunning ? (S.phones ? `: on, ${S.phones} page${S.phones > 1 ? "s" : ""} open` : ": on, no phone connected") : ""}`);
  b.classList.toggle("on", !!S.phoneRunning);
}

// A phone that scanned the connect code asks to pair: allowed only here, and only if it shows the
// same four digits (a code photographed and claimed from somewhere else shows others). Refuse has
// the focus. Each phone is then given a token of its own (companion.py).
const askedClaims = new Set();
function askToPair(claim) {
  if (!claim || askedClaims.has(claim.id)) return;
  askedClaims.add(claim.id);
  let allow = false;
  const typing = justTyped();        // asked while the technician types: no button is given their next key
  const { box } = modal({
    title: "Allow this phone?", quiet: typing,
    body: h("div", {}, h("p", {}, `${claim.name} scanned the connect code and asks to follow the case. Allow it only if its screen shows this number:`),
      h("div", { class: "check-code" }, claim.check),
      h("p", { class: "small muted" }, "A number that differs, or a phone you didn't just scan with: refuse.")),
    buttons: [{ label: "Refuse" }, { label: "Allow", kind: "primary", onClick: () => { allow = true; } }],
    onClose: () => guarded(async () => {
      await api("POST", `/api/phone/claims/${encodeURIComponent(claim.id)}`, { allow });
      S.phoneDialog?.refresh();
    }),
  });
  if (!typing) setTimeout(() => box.querySelector(".buttons button")?.focus(), 40);
}

// Pairing takes two scans (see companion.py): the first opens a page with no secret so the
// certificate's fingerprint can be checked on the phone; only then is the connect code shown, a
// pairing code good once and for five minutes, which the phone claims and this asks about. A phone
// already paired needs neither again while the companion runs. One that hasn't accepted this
// certificate (new, or its browser forgot) gets the browser's warning at the connect step, before
// anything is claimed, and is sent back to step 1.
// "2026-11-24 14:48" on this computer's clock, from a time the server gives in UTC (companion.py
// paired_at). (Until Nov 2026 the UTC time was shown as it was, an hour or more out, unmarked.)
function localTime(iso) {
  const t = new Date(iso || "");
  if (isNaN(t)) return "";
  const two = (n) => String(n).padStart(2, "0");
  return `${t.getFullYear()}-${two(t.getMonth() + 1)}-${two(t.getDate())} ${two(t.getHours())}:${two(t.getMinutes())}`;
}

async function openPhone() {
  let info = await api("GET", "/api/phone");
  let step = 1;
  const body = h("div", { class: "phone" });
  const act = (action, confirmText) => guarded(async () => {
    if (confirmText && !(await confirmModal("Phone companion", confirmText, "Continue", "danger"))) return;
    info = await api("POST", `/api/phone/${action}`);
    if (action !== "token") step = 1;
    render();
  });
  const fp = () => {
    const pairs = (info.fingerprint || "").split(":");
    const rows = [];
    for (let i = 0; i < pairs.length; i += 8) rows.push(pairs.slice(i, i + 8).join(":"));
    return h("div", { class: "fingerprint" }, rows.map((r) => h("div", {}, r)));
  };
  const qr = (src, caption, isUrl = true) => h("div", { class: "qr" }, h("img", { src, alt: "QR code" }),
    h("div", { class: `small muted${isUrl ? " mono url" : ""}` }, caption));
  function render() {
    S.phoneRunning = info.running; S.phones = info.phones; renderPhoneBtn();
    if (!info.running) {
      body.replaceChildren(h("div", { class: "phone" },
        h("p", {}, "Follow the case on your phone: the AI's last message, the hypotheses and the queue, with \"I ran it\" and \"Skip\" for commands you type at a console away from this machine. It can also send the AI a photo (of a screen, say) with your description. The phone can't reach a terminal, run anything or change settings."),
        h("p", {}, `It is served over HTTPS on port ${info.port} of this machine (change it in Settings → General). With a firewall on, open that port once, e.g. `, h("code", {}, `sudo ufw allow ${info.port}/tcp`), "."),
        info.fingerprint ? h("div", {}, h("div", { class: "small muted" }, `This install's certificate (SHA-256, expires ${info.expires}):`), fp()) : null,
        h("div", { class: "row" }, h("span", { class: "spacer" }), h("button", { class: "primary", onclick: () => act("start") }, "Start"))));
      return;
    }
    const devices = info.devices || [];
    const head = h("div", {}, h("div", { class: "row small" }, h("span", {}, `Serving on ${info.ip}:${info.port}`), h("span", { class: "muted" },
      info.phones ? ` · ${info.phones} page${info.phones > 1 ? "s" : ""} open` : " · no phone connected"), h("span", { class: "spacer" }),
      h("button", { class: "small", title: "Make a new certificate; every phone checks the new fingerprint again and pairs again",
        onclick: () => act("certificate", "Make a new certificate? Every phone will have to accept it, check its fingerprint and pair again.") }, "New certificate"),
      h("button", { class: "small danger", title: "Stop the companion; every phone pairs again next time", onclick: () => act("stop") }, "Stop")),
      devices.length ? h("div", { class: "phone-devices" }, h("div", { class: "small muted" }, "Paired phones (each has a token of its own):"),
        devices.map((d) => h("div", { class: "row small" }, h("span", {}, `${d.name}${d.connected ? " · connected" : ""}`),
          h("span", { class: "muted" }, ` · paired ${localTime(d.paired_at)}`), h("span", { class: "spacer" }),
          h("button", { class: "small danger", title: "Its token stops working; it would have to pair again",
            onclick: () => guarded(async () => { info = await api("DELETE", `/api/phone/devices/${encodeURIComponent(d.id)}`); render(); }) }, "Disconnect")))) : null,
      (info.claims || []).map((c) => h("div", { class: "warnbox" }, `${c.name} is waiting to be allowed (it shows ${c.check}). `,
        h("button", { class: "small", onclick: () => askToPair(c) }, "Answer"))));
    if (step === 1) {
      body.replaceChildren(head,
        h("h3", {}, "Step 1 of 2: check the certificate"),
        h("div", { class: "phone-step" }, qr(info.pair_qr, info.pair_url), h("div", {},
          h("p", {}, "Scan this with the phone. The browser warns that the connection isn't private: accept it, then open the certificate details (the page on the phone says where) and compare its SHA-256 fingerprint with this one:"),
          fp(),
          h("p", { class: "small" }, "Check every pair, not just the first and last few: someone in the middle can make a certificate whose ends match."),
          h("p", { class: "small muted" }, "Phone already paired? Its browser has accepted this certificate, so skip to step 2. If it warns there after all, come back here."),
          h("div", { class: "row" }, h("button", { class: "danger", onclick: () => act("stop") }, "It doesn't match: stop"),
            h("span", { class: "spacer" }), h("button", { onclick: () => { step = 2; render(); } }, "Already paired: skip"),
            h("button", { class: "primary", onclick: () => { step = 2; render(); } }, "Fingerprint matches")))));
    } else if (!info.connect_qr) {        // none open, or the last one used or out of date: a new one
      body.replaceChildren(head, h("p", { class: "muted" }, "Making a connect code…"));
      api("POST", "/api/phone/token").then((made) => { info = made; render(); }, (e) => {
        body.replaceChildren(head, h("div", { class: "warnbox" }, `No connect code could be made: ${e.message}`),
          h("div", { class: "row" }, h("button", { type: "button", onclick: () => render() }, "Try again")));
      });
    } else {
      body.replaceChildren(head,
        h("h3", {}, "Step 2 of 2: connect"),
        h("div", { class: "phone-step" }, qr(info.connect_qr, "A pairing code, good once and for five minutes: don't share or photograph it", false), h("div", {},
          h("p", {}, "Scan this with the phone and open it in the browser you checked the certificate in. The phone then shows a number, and this computer asks whether to allow it: allow it only if the numbers match."),
          h("div", { class: "warnbox" }, h("b", {}, "If the browser warns that the connection isn't private, don't continue. "),
            "Close that page and check the certificate (step 1) first. The browser warns when this phone has never accepted this certificate, when it has forgotten it (browsers do after a while), and when someone is in the middle: it's the same warning, so treat it the same way."),
          h("p", { class: "small muted" }, "Each phone is given a token of its own when you allow it, and can be disconnected by itself above. Phones pair again when the companion starts again."),
          h("div", { class: "row" }, h("button", { onclick: () => { step = 1; render(); } }, "Check the certificate (step 1)"),
            h("span", { class: "spacer" }), h("button", { title: "A new pairing code: this one stops working", onclick: () => act("token") }, "New code")))));
    }
  }
  render();
  S.phoneDialog = { refresh: async () => { info = await api("GET", "/api/phone"); render(); } };
  modal({ title: "Phone companion", body, wide: true, buttons: [{ label: "Close" }], onClose: () => { S.phoneDialog = null; } });
}

// ------------------------------------------------------------------ export

// Save a file where the technician chooses: the native Save dialog in the app window, the
// browser's download otherwise. Returns the path (app window), "downloaded", or null.
async function saveFile(name, blob) {
  if (DESKTOP) {
    const res = await fetch(`/api/desktop/save?name=${encodeURIComponent(name)}`, { method: "POST", headers: { "X-Token": TOKEN }, body: blob });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || data.detail || `${res.status} ${res.statusText}`);
    const path = data.path;
    if (path) toast(`Saved: ${path}`, "ok", 8000);
    return path || null;
  }
  const url = URL.createObjectURL(blob);
  const a = h("a", { href: url, download: name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
  return "downloaded";
}

function openFullExport() {
  const terms = h("input", { type: "checkbox" });
  modal({ title: "Full export",
    body: h("div", { style: "display:flex;flex-direction:column;gap:8px" },
      h("div", {}, "A ZIP with everything the AI was sent and everything it returned:"),
      h("ul", { class: "small" },
        h("li", {}, "every model request, in order: the system prompt (in full whenever it changed), the messages sent, the model's reasoning and its reply with tool calls"),
        h("li", {}, "the images exactly as the model received them"),
        h("li", {}, "the Markdown transcript and any ticket summary, client update or runbook"),
        h("li", {}, "raw data: request log, conversation, chat, queue, hypotheses and the audit log")),
      h("label", { class: "check" }, terms, "Also include the raw terminal transcripts (unredacted: everything the terminals showed)"),
      h("div", { class: "muted small" }, "Cases started before this version have no request log; their earlier conversation is reconstructed and marked as such.")),
    buttons: [{ label: "Cancel" }, { label: "Export…", kind: "primary", onClick: async () => {
      const r = await fetch(`/api/export/full?terminals=${terms.checked}`, { headers: { "X-Token": TOKEN } });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `${r.status} ${r.statusText}`);
      const name = (r.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/)?.[1] || "full-export.zip";
      const where = await saveFile(name, await r.blob());
      if (!where) return true;          // cancelled: keep the dialog open
    } }] });
}

// What these menus offer that belongs to a case: with none open, each offers to start one, as
// + Session does. (Until Nov 2026 each answered its own way: a toast, a dialog that said
// "No case.", a context view of the empty prompt, the folder nothing at all.)
const CASE_ACTS = ["markdown", "full", "summary", "client", "runbook", "context", "timeline", "folder"];

async function doExport(act) {
  hideMenus();
  if (CASE_ACTS.includes(act) && !S.state?.case) return openCaseModal(false, "That belongs to a case: start one first, or open a previous one.");
  if (act === "markdown") {
    const r = await guarded(() => api("POST", "/api/export/markdown"));
    if (r) await guarded(() => saveFile(r.filename, new Blob([r.content], { type: "text/markdown" })));
  } else if (act === "full") {
    openFullExport();
  } else if (act === "folder") {
    await guarded(() => api("POST", "/api/open-folder"));
  } else if (act === "timeline") {
    await guarded(openTimeline);
  } else if (act === "context") {
    await guarded(openContextView);
  } else if (act === "similar") {
    await guarded(openSimilar);
  } else if (act === "summary" || act === "client" || act === "runbook") {
    const titles = { summary: "Ticket summary", client: "Client update", runbook: "Runbook" };
    // closed before the AI is done, it is stopped: nothing it writes after that is saved
    let asking = true;
    const m = modal({ title: titles[act], wide: true, body: h("div", { class: "muted" }, h("span", { class: "spinner" }), " Asking the AI… (closing this stops it)"),
      buttons: [{ label: "Close" }], onClose: () => { if (asking) api("POST", "/api/export/stop").catch(() => {}); } });
    try {
      const r = await api("POST", `/api/export/${act}`).finally(() => { asking = false; });
      if (m.closed) return;
      const ta = h("textarea", { rows: 18, value: r.text });
      const file = { summary: "ticket-summary", client: "client-update", runbook: "runbook" }[act];
      const content = m.box.querySelector(".content");
      content.replaceChildren();
      add(content, r.tee_attested ? h("div", { class: "small" }, teeMark(r)) : null, ta,
        h("div", { class: "muted small" }, `A copy is in the case folder: ${r.path}`),
        h("div", { class: "row" },
          h("button", { class: "primary", onclick: () => guarded(async () => { await clipWrite(ta.value); toast("Copied.", "ok"); }) }, "Copy"),
          h("button", { onclick: () => guarded(() => saveFile(`${S.state.case.id}-${file}.md`, new Blob([ta.value], { type: "text/markdown" }))) }, "Save as…")));
    } catch (e) {
      m.box.querySelector(".content").replaceChildren(h("div", { class: "warnbox" }, e.message));
    }
  }
}

// ------------------------------------------------------------------ layout & wiring

const MENUS = [...document.querySelectorAll(".menu")];     // the page's own, as it starts
function hideMenus() { for (const m of MENUS) m.classList.add("hidden"); }

// A menu opens under its button, to the side the stylesheet gives it, unless that would put part
// of it outside the window (the top bar wraps in a narrow one, so a button can be anywhere).
function toggleMenu(menu) {
  const wasHidden = menu.classList.contains("hidden");
  hideMenus();
  if (!wasHidden) return;
  menu.classList.remove("hidden");
  menu.style.left = menu.style.right = "";
  const at = menu.getBoundingClientRect();
  if (at.left < 4) { menu.style.left = "0"; menu.style.right = "auto"; }
  else if (at.right > window.innerWidth - 4) { menu.style.left = "auto"; menu.style.right = "0"; }
}

// ---- layout: pane sizes and collapsed panes, kept in the config (Engine.save_layout) so they
// survive a restart; the page's own storage doesn't (private in the app window, a new origin
// per launch in the browser). Applied once from the first state, then owned by the page.
const layout = { chat_w: null, queue_h: null, chat_collapsed: false, queue_collapsed: false, loaded: false };
// The queue leaves 400px to the top bar and the workspace, where the chat log needs room to read
// in: in the app window at its smallest (900×600) it is 200px high at most.
const QUEUE_H = 240;                  // the stylesheet's --queue-h
const clampChatW = (px) => Math.max(280, Math.min(px, window.innerWidth - 320));
const clampQueueH = (px) => Math.max(90, Math.min(px, window.innerHeight - 400));

function saveLayout(changes) {
  Object.assign(layout, changes);
  api("POST", "/api/layout", changes).catch(() => { /* a size that isn't saved is no reason to interrupt */ });
}

function applyLayout() {
  const root = document.documentElement;
  if (layout.chat_w) root.style.setProperty("--chat-w", `${clampChatW(layout.chat_w)}px`);
  root.style.setProperty("--queue-h", `${clampQueueH(layout.queue_h || QUEUE_H)}px`);
  document.body.classList.toggle("chat-collapsed", layout.chat_collapsed);
  document.body.classList.toggle("queue-collapsed", layout.queue_collapsed);
  const ct = $("#chat-toggle"), qt = $("#queue-toggle");
  ct.textContent = layout.chat_collapsed ? "»" : "«";
  ct.title = layout.chat_collapsed ? "Show the chat (Ctrl+Shift+K)" : "Hide the chat, to give the terminal more room";
  qt.textContent = layout.queue_collapsed ? "▸" : "▾";
  qt.title = layout.queue_collapsed ? "Show the queue list" : "Hide the queue list, to give the terminal more room";
  ct.setAttribute("aria-label", layout.chat_collapsed ? "Show the chat" : "Hide the chat");
  ct.setAttribute("aria-expanded", String(!layout.chat_collapsed));
  qt.setAttribute("aria-label", layout.queue_collapsed ? "Show the queue list" : "Hide the queue list");
  qt.setAttribute("aria-expanded", String(!layout.queue_collapsed));
  if (!layout.chat_collapsed) $("#chat-strip .unread").classList.add("hidden");
}

function loadLayout(saved) {
  if (layout.loaded) return;
  Object.assign(layout, saved || {}, { loaded: true });
  applyLayout();
}

function setChatCollapsed(collapsed) {
  if (layout.chat_collapsed === collapsed) return;
  saveLayout({ chat_collapsed: collapsed });
  applyLayout();
  if (!collapsed) { const log = $("#chat-log"); log.scrollTop = log.scrollHeight; }   // hidden, it lost its place
}

function setQueueCollapsed(collapsed) {
  saveLayout({ queue_collapsed: collapsed });
  applyLayout();
  if (!collapsed) requestAnimationFrame(fitCommandBoxes);     // built while hidden, its rows had no size to measure
}

// a new AI message while the chat is hidden: a dot on the strip
function chatActivity() {
  if (layout.chat_collapsed) $("#chat-strip .unread").classList.remove("hidden");
}

function setupSplitters() {
  const root = document.documentElement;
  const drag = (el, onMove, key, prop) => el.addEventListener("mousedown", (e) => {
    e.preventDefault();
    let px = null;
    const move = (ev) => { px = Math.round(onMove(ev)); root.style.setProperty(prop, `${px}px`); fitTerm(S.terms[S.activeSid]); };
    const up = () => {
      document.removeEventListener("mousemove", move);
      document.removeEventListener("mouseup", up);
      if (px !== null) saveLayout({ [key]: px });
      fitTerm(S.terms[S.activeSid], true);
    };
    document.addEventListener("mousemove", move);
    document.addEventListener("mouseup", up);
  });
  drag($("#split-v"), (ev) => clampChatW(ev.clientX), "chat_w", "--chat-w");
  drag($("#split-h"), (ev) => clampQueueH(window.innerHeight - ev.clientY), "queue_h", "--queue-h");
  $("#chat-toggle").addEventListener("click", () => setChatCollapsed(!layout.chat_collapsed));
  $("#chat-strip").addEventListener("click", () => setChatCollapsed(false));
  $("#queue-toggle").addEventListener("click", () => setQueueCollapsed(!layout.queue_collapsed));
  let resized = null;
  window.addEventListener("resize", () => {       // keep saved sizes in range, and command boxes as tall as their text
    clearTimeout(resized);
    resized = setTimeout(() => { applyLayout(); fitCommandBoxes(); }, 100);
  });
  // a font that arrives after the rows were measured changes how their text wraps
  document.fonts?.ready?.then(fitCommandBoxes).catch(() => {});
  document.fonts?.addEventListener?.("loadingdone", fitCommandBoxes);
  let pending = null;
  new ResizeObserver(() => {
    clearTimeout(pending);
    pending = setTimeout(() => {
      fitTerm(S.terms[S.activeSid], true);
    }, 60);
  }).observe($("#terms"));
}

function init() {
  setupSplitters();
  $("#chat-form").addEventListener("submit", sendChat);
  $("#chat-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) sendChat(e);
    else chatHistoryKey(e);
  });
  $("#chat-input").addEventListener("input", saveDraftSoon);
  document.addEventListener("keydown", globalKeys);
  // DAToolkit's own shortcuts still work while the remote desktop has the keyboard
  $("#terms").addEventListener("keydown", (e) => {
    if (!e.target.closest?.(".rdp-view") || !isGlobalShortcut(e)) return;
    e.stopPropagation();
    const r = S.rdps[S.activeSid];
    // Alt has already gone to the remote desktop; another key between its press and release
    // keeps Windows from opening the focused window's menu bar when it is let go
    if (e.altKey && r?.state === 3) { r.client.sendKeyEvent(1, 0xFFE3); r.client.sendKeyEvent(0, 0xFFE3); }
    globalKeys(e);
  }, true);
  setInterval(tickElapsed, 10000);
  setInterval(() => { if (S.state?.busy) renderStatus(); }, 1000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) document.title = "DA Toolkit"; });
  $("#shot-btn").addEventListener("click", () => guarded(attachScreenshot));
  $("#tab-shot-btn").addEventListener("click", () => guarded(attachScreenshot));
  $("#stop-btn").addEventListener("click", () => guarded(() => api("POST", "/api/stop")));
  $("#case-btn").addEventListener("click", () => openCaseModal(false));
  for (const sel of ["#case-edit-btn", "#sens-badge"]) {
    $(sel).addEventListener("click", () => S.state.case && guarded(() => editCaseModal(S.state.case)));
  }
  $("#model-btn").addEventListener("click", openModelPicker);
  $("#route-btn").addEventListener("click", () => {
    const act = S.state.active;
    if (act?.routable) openRouteDialog(act.provider, act.model);
  });
  $("#attest-btn").addEventListener("click", () => guarded(async () => {
    const r = await api("POST", "/api/attest");
    toast(r.status === "verified" ? `${r.kind === "tee" ? r.headline || "TEE attested" : "Enclave attested"}: ${r.summary}` : r.status === "retired" ? `${r.error}; nothing is sent to it.` : `Attestation ${r.kind === "tee" ? "refused" : "failed"}: ${r.error}`, r.status === "verified" ? "ok" : "error", 10000);
  }));
  $("#settings-btn").addEventListener("click", () => openSettings());
  $("#phone-btn").addEventListener("click", () => guarded(openPhone));
  // the app window quits when it is closed; a browser tab doesn't, so the browser gets a Quit button
  $("#quit-btn").classList.toggle("hidden", DESKTOP);
  $("#quit-btn").addEventListener("click", () => guarded(async () => {
    if (!(await confirmModal("Quit DA Toolkit", "Quit DA Toolkit? Open sessions are closed and the phone companion stops.", "Quit", "danger"))) return;
    await api("POST", "/api/quit");
    S.ended = true;
    document.body.replaceChildren(h("div", { class: "quit-note" }, h("h2", {}, "DA Toolkit has quit."), h("p", {}, "You can close this tab.")));
  }));
  const started = () => {        // what needs the token
    api("GET", "/api/phone").then((i) => { S.phoneRunning = i.running; S.phones = i.phones; renderPhoneBtn(); },
      (e) => { if (e.status === 403) noAccess(TOKEN_REFUSED); });
    connectEvents();
  };
  if (LAUNCH) {
    launchToken(LAUNCH).then((t) => { TOKEN = t; started(); }, (e) => {
      S.ended = true;
      document.body.replaceChildren(h("div", { class: "quit-note", role: "alert" }, h("h2", {}, "This link can't open DA Toolkit."), h("p", {}, e.message)));
    });
  }
  $("#vision-btn").addEventListener("click", () => openSettings("model"));
  $("#export-btn").addEventListener("click", (e) => { e.stopPropagation(); toggleMenu($("#export-menu")); });
  $("#export-menu").addEventListener("click", (e) => { const a = e.target.closest("button")?.dataset.act; if (a) doExport(a); });
  $("#context-btn").addEventListener("click", (e) => { e.stopPropagation(); toggleMenu($("#context-menu")); });
  $("#context-menu").addEventListener("click", (e) => { const a = e.target.closest("button")?.dataset.act; if (a) doExport(a); });
  $("#new-session-btn").addEventListener("click", (e) => {
    e.stopPropagation();
    if (!S.state.case) return openCaseModal(false, "Sessions belong to a case: start one first.");
    renderSessionMenu();
    toggleMenu($("#session-menu"));
  });
  document.addEventListener("click", (e) => { if (!e.target.closest(".menu")) hideMenus(); });
  // Escape closes an open menu, as a click outside it does; with none open it is left to whatever
  // has the focus (a terminal's program). (Until Nov 2026 a menu stayed open through Escape.)
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || MODALS.length || MENUS.every((m) => m.classList.contains("hidden"))) return;
    e.preventDefault();
    hideMenus();
  });
  // both carry whatever is typed in the chat box as the message sent with the results
  $("#send-results-btn").addEventListener("click", () => guarded(() => openSendResults()));
  $("#chat-results-btn").addEventListener("click", () => guarded(() => openSendResults()));
  $("#tools-btn").addEventListener("click", (e) => { e.stopPropagation(); toggleMenu($("#tools-menu")); });
  $("#tools-menu").addEventListener("click", (e) => {
    const a = e.target.closest("button")?.dataset.act;
    if (a === "recipes") guarded(openRecipes);
    else if (a === "rollback") guarded(openRollbackLedger);
    else if (a?.startsWith("baseline-")) guarded(() => baselineAction(a.slice(9)));
  });
  $("#attach-btn").addEventListener("click", () => $("#photo-input").click());
  $("#photo-input").addEventListener("change", async (e) => { const files = [...e.target.files]; e.target.value = ""; for (const f of files) await guarded(() => attachPhoto(f)); });
  $("#chat-input").addEventListener("paste", async (e) => {
    const items = [...(e.clipboardData?.items || [])];
    if (items.some((it) => it.type === "text/plain")) return;      // spreadsheet cells, also offered as a picture
    const files = items.filter((it) => it.type.startsWith("image/")).map((it) => it.getAsFile());
    for (const f of files) await guarded(() => attachPhoto(f));
  });
  $("#hyp-toggle").addEventListener("click", () => $("#hyp-list").classList.toggle("hidden"));
  $("#send-selection-btn").addEventListener("click", () => guarded(sendSelection));
  $("#show-done").addEventListener("change", renderQueue);
  if (!LAUNCH && !TOKEN) noAccess(NO_TOKEN);
  else if (!LAUNCH) started();
}

init();
