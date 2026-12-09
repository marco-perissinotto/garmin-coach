// Runs the dashboard page's script against a minimal DOM (no browser, no dependency) and prints what it built as JSON.
// Used by tests/test_dashboard.py: `node --check` only proves the script parses; this proves it runs to the end for a
// given payload, and lets a test read what a card contains. Usage: node dom_stub.js page.html
"use strict";
const fs = require("fs");
const html = fs.readFileSync(process.argv[2], "utf8");
const data = /<script id="data" type="application\/json">([\s\S]*?)<\/script>/.exec(html)[1];
const script = html.split("<script>")[1].split("</script>")[0];

class Node {}
class El extends Node {
  constructor(tag) {
    super();
    this.tagName = tag; this.attrs = {}; this.children = []; this.parentNode = null; this.listeners = {};
    this.style = { cssText: "" }; this.dataset = {}; this.className = ""; this.hidden = false; this._text = "";
    this.classList = { add: c => { this.className += " " + c; }, remove: () => {}, contains: c => this.className.split(" ").includes(c) };
  }
  get id() { return this.attrs.id; }
  get isConnected() { for (let e = this; e; e = e.parentNode) if (e.root) return true; return false; }
  get clientWidth() { return 800; }
  get offsetWidth() { return 120; }
  get offsetHeight() { return 40; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 200 }; }
  set textContent(v) { this.children = []; this._text = String(v); }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(" "); }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === "hidden") this.hidden = true; }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  append(...kids) { for (const k of kids) { const n = k instanceof Node ? k : new Text(k); if (n.parentNode) n.remove(); n.parentNode = this; this.children.push(n); } }
  replaceChildren(...kids) { for (const c of this.children) c.parentNode = null; this.children = []; this._text = ""; this.append(...kids); }
  remove() { if (this.parentNode) { this.parentNode.children = this.parentNode.children.filter(c => c !== this); this.parentNode = null; } }
  select() {}
  all(out = []) { for (const c of this.children) if (c instanceof El) { out.push(c); c.all(out); } return out; }
  matches(sel) { return sel[0] === "." ? this.className.split(" ").includes(sel.slice(1)) : sel[0] === "#" ? this.id === sel.slice(1) : this.tagName === sel; }
  querySelectorAll(sel) { return this.all().filter(e => e.matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
class Text extends Node {
  constructor(v) { super(); this.textContent = String(v); this.parentNode = null; }
  remove() { El.prototype.remove.call(this); }
}

const root = new El("html"); root.root = true;
const body = new El("body"), app = new El("main"), toast = new El("div"), blob = new El("script");
app.attrs.id = "app"; toast.attrs.id = "toast"; blob.attrs.id = "data"; blob._text = data;
root.append(body); body.append(app, toast, blob);
const frames = [];
Object.assign(globalThis, {
  Node,
  document: { documentElement: root, body, createElement: t => new El(t), createElementNS: (_, t) => new El(t), createTextNode: v => new Text(v),
    getElementById: id => root.all().find(e => e.id === id) || null, querySelector: s => root.querySelector(s), execCommand: () => true },
  window: { addEventListener: () => {} },
  localStorage: { getItem: () => null, setItem: () => {} },
  requestAnimationFrame: fn => frames.push(fn),
});

// The tooltips of a chart's last `n` points, newest first, as the keyboard shows them: focus on the plot, then the left
// arrow. Each is {text, note}: the whole tooltip and its note row (null without one).
function tips(svg, n) {
  const hit = svg.querySelectorAll("rect").find(r => r.attrs.tabindex != null), seen = [];
  if (!hit) return seen;
  const fire = (type, ev) => { for (const fn of hit.listeners[type] || []) fn({ preventDefault() {}, ...ev }); };
  const read = () => {
    const tip = svg.parentNode.querySelector(".tip"), note = tip && tip.querySelector(".n");
    seen.push({ text: tip && tip.style.display === "block" ? tip.textContent : null, note: note ? note.textContent : null });
  };
  fire("focus"); read();
  for (let k = 1; k < n; k++) { fire("keydown", { key: "ArrowLeft" }); read(); }
  fire("blur");
  return seen;
}

const out = { error: null, decimal: (1.5).toLocaleString("it-IT") };
try {
  new Function(script)();
  while (frames.length) frames.shift()();  // the charts are drawn on the first frame
  for (const e of root.all()) if (e._table) e._table();  // every table view, as if each «Tabella» button were pressed
  const card = root.all().find(e => e.id === "body");
  out.ids = root.all().map(e => e.id).filter(Boolean);
  out.charts = root.querySelectorAll("svg").length;
  out.text = app.textContent;
  if (card) {
    out.body = card.textContent;
    const svg = card.querySelector("svg");  // the weight chart: its y tick labels and where its points sit
    out.bodyTicks = svg.querySelectorAll("text").filter(t => t.attrs["text-anchor"] === "end").map(t => t.textContent);
    out.bodyPoints = svg.querySelectorAll("circle").map(c => +c.attrs.cy);
    out.bodyPlot = svg.querySelectorAll("rect").map(r => [+r.attrs.y, +r.attrs.y + +r.attrs.height])[0];
    out.bodyMarks = svg.querySelectorAll("circle").filter(c => c.attrs.r === "2").length;  // the cores on the noted days
    out.bodyTips = tips(svg, 5);  // read last: the tooltip's text is inside the card
  }
  const health = root.all().find(e => e.id === "health"), other = health && health.querySelector("svg");
  out.otherTips = other ? tips(other, 1) : [];  // a chart that passes no note (HRV)
} catch (e) {
  out.error = String(e && e.stack || e);
}
process.stdout.write(JSON.stringify(out));
