"use strict";

// Everything from the palace is untrusted text: it only ever reaches the page
// through textContent or an input's value, never as HTML.

const PAGE_SIZE = 50;
const SEARCH_LIMIT = 50;
const TOKEN_KEY = "mempalace-token";
const $ = (id) => document.getElementById(id);

const state = {
  view: "home", // home | browse | search | trash | graph
  wing: null,
  room: null,
  query: "",
  offset: 0,
  taxonomy: {},
  selected: new Set(),
  open: null, // the drawer shown on the right
  dirty: false,
  readOnly: false,
};
let listTicket = 0;
let detailTicket = 0;

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.filter((c) => c !== null && c !== undefined));
  return node;
}

// --- talking to the server --------------------------------------------------

class ServerError extends Error {}

async function post(path, body) {
  const headers = { "Content-Type": "application/json" };
  const token = sessionStorage.getItem(TOKEN_KEY);
  if (token) headers.Authorization = `Bearer ${token}`;
  let response;
  try {
    response = await fetch(path, { method: "POST", headers, body: JSON.stringify(body) });
  } catch {
    throw new ServerError("The MemPalace server is not answering. Is it still running?");
  }
  if (response.status === 401) {
    sessionStorage.removeItem(TOKEN_KEY);
    await signIn();
    return post(path, body);
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    /* an error page, reported below */
  }
  if (!response.ok || data === null) {
    throw new ServerError((data && data.error) || `The server answered ${response.status}.`);
  }
  return data;
}

const api = (name, body = {}) => post(`/ui/api/${name}`, body);

async function tool(name, args = {}) {
  const reply = await post("/mcp", {
    jsonrpc: "2.0",
    id: 1,
    method: "tools/call",
    params: { name: `mempalace_${name}`, arguments: args },
  });
  if (reply.error) throw new ServerError(reply.error.message);
  const result = JSON.parse(reply.result.content[0].text);
  if (result.error) {
    throw new ServerError([result.error, result.details, result.hint].filter(Boolean).join(" "));
  }
  if (result.success === false) throw new ServerError("The server could not do that.");
  return result;
}

let signingIn = null;
function signIn() {
  signingIn ??= ask({
    title: "Sign in",
    text: "Run “mempalace ui” in a terminal to open this page signed in, or paste the server's token here.",
    fields: [{ name: "token", label: "Token", type: "password" }],
    confirm: "Sign in",
    required: true,
  }).then((values) => {
    signingIn = null;
    sessionStorage.setItem(TOKEN_KEY, values.token.trim());
  });
  return signingIn;
}

async function useLaunchCode() {
  const match = /^#code=([\w-]+)$/.exec(location.hash);
  if (!match) return;
  history.replaceState(null, "", location.pathname);
  try {
    const { token } = await post("/ui/api/session", { code: match[1] });
    if (token) sessionStorage.setItem(TOKEN_KEY, token);
  } catch (error) {
    // A reload of a used link is fine while the tab is still signed in.
    if (!sessionStorage.getItem(TOKEN_KEY)) toast(error.message);
  }
}

// --- small UI pieces --------------------------------------------------------

let toastTimer;
function toast(message, action) {
  clearTimeout(toastTimer);
  const box = $("toast");
  box.replaceChildren(el("span", { textContent: message }));
  if (action) {
    box.append(
      el("button", {
        type: "button",
        textContent: action.label,
        onclick: () => {
          box.replaceChildren();
          action.run();
        },
      }),
    );
  }
  toastTimer = setTimeout(() => box.replaceChildren(), action ? 12000 : 6000);
}

/** Run a click's work, and show what went wrong rather than losing it. */
const guarded = (work) => async (...args) => {
  try {
    await work(...args);
  } catch (error) {
    console.error(error);
    toast(error.message);
  }
};

/** Show a dialog. Resolves to its field values, or null when cancelled. */
function ask({ title, text, fields = [], confirm, danger = false, required = false }) {
  const dialog = $("dialog");
  const form = $("dialog-form");
  const inputs = fields.map((field) =>
    el("input", {
      name: field.name,
      type: field.type || "text",
      value: field.value || "",
      required: true,
      autocomplete: "off",
    }),
  );
  // `list` is a read-only property, so it has to be set as an attribute.
  fields.forEach((field, i) => field.list && inputs[i].setAttribute("list", field.list));
  form.replaceChildren(
    el("h2", { textContent: title }),
    el("p", { textContent: text }),
    ...fields.map((field, i) => el("label", {}, field.label, inputs[i])),
    el(
      "div",
      { class: "actions" },
      required
        ? null
        : el("button", { type: "button", textContent: "Cancel", onclick: () => dialog.close("") }),
      el("button", {
        type: "submit",
        value: "ok",
        class: danger ? "danger" : "primary",
        textContent: confirm,
      }),
    ),
  );
  return new Promise((resolve) => {
    dialog.returnValue = "";
    dialog.oncancel = (event) => required && event.preventDefault();
    dialog.onclose = () => {
      const ok = dialog.returnValue === "ok";
      resolve(ok ? Object.fromEntries(inputs.map((i) => [i.name, i.value])) : null);
    };
    dialog.showModal();
  });
}

async function mayLeave() {
  if (!state.dirty) return true;
  const answer = await ask({
    title: "Discard your changes?",
    text: "This memory has edits you haven't saved.",
    confirm: "Discard changes",
    danger: true,
  });
  if (answer) state.dirty = false;
  return Boolean(answer);
}

function formatDate(value) {
  const date = new Date(value);
  return value && !Number.isNaN(date.getTime())
    ? date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })
    : "";
}

const plural = (n, word) => `${n.toLocaleString()} ${n === 1 ? word : word.replace(/y$/, "ie") + "s"}`;

/** A long memory is stored in pieces; show and edit the whole one. */
function wholeId(id, metadata) {
  const meta = metadata || {};
  return meta.parent_drawer_id || meta.parent_entry_id || id;
}

/** A stable colour class per wing, so a wing looks the same everywhere. */
function wingClass(wing) {
  let hash = 0;
  for (const ch of String(wing || "")) hash = (hash * 31 + ch.codePointAt(0)) >>> 0;
  return `w${hash % 8}`;
}

function relativeDate(value) {
  const date = new Date(value);
  if (!value || Number.isNaN(date.getTime())) return "";
  const days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(date).setHours(0, 0, 0, 0)) / 86400000);
  if (days === 0) return "Today";
  if (days === 1) return "Yesterday";
  return date.toLocaleDateString(undefined, { month: "short", day: "numeric", ...(date.getFullYear() === new Date().getFullYear() ? {} : { year: "numeric" }) });
}

/** The first line of a memory reads as its title; the rest as its summary. */
function headline(text) {
  const clean = (text || "").trim() || "(empty)";
  const cut = clean.search(/\n|(?<=[.!?])\s/);
  if (cut > 0 && cut <= 90) return [clean.slice(0, cut).trim(), clean.slice(cut).trim()];
  if (clean.length <= 70) return [clean, ""];
  const space = clean.lastIndexOf(" ", 70);
  const at = space > 30 ? space : 70;
  return [`${clean.slice(0, at)}…`, `…${clean.slice(at).trim()}`];
}

// --- wings and rooms --------------------------------------------------------

async function openMap() {
  if (!(await mayLeave())) return;
  Object.assign(state, { view: "home", wing: null, room: null, offset: 0 });
  $("search").value = "";
  closeDetail();
  drawTree();
  await loadList();
}

async function loadTree() {
  state.taxonomy = (await tool("get_taxonomy")).taxonomy || {};
  drawTree();
}

function drawTree() {
  const row = (label, count, current, className, go) =>
    el(
      "button",
      { type: "button", class: className, "aria-current": String(current), onclick: guarded(go) },
      el("i", { class: "dot" }),
      el("span", { textContent: label }),
      count === null ? null : el("span", { class: "count", textContent: count.toLocaleString() }),
    );
  const browsing = state.view === "browse";
  const wings = Object.entries(state.taxonomy).sort(([a], [b]) => a.localeCompare(b));
  const rows = [
    row("Everything", null, browsing && !state.wing, "wing all", () => browse(null, null)),
    el("p", { class: "label", textContent: "Wings" }),
  ];
  for (const [wing, rooms] of wings) {
    const total = Object.values(rooms).reduce((sum, n) => sum + n, 0);
    const here = state.wing === wing;
    rows.push(row(wing, total, browsing && here && !state.room, `wing ${wingClass(wing)}`, () => browse(wing, null)));
    if (!here) continue;
    for (const [room, n] of Object.entries(rooms).sort(([a], [b]) => a.localeCompare(b))) {
      rows.push(row(room, n, browsing && state.room === room, "room", () => browse(wing, room)));
    }
  }
  if (wings.length) rows.push(el("p", { class: "note", textContent: "Counts are stored pieces." }));
  $("tree").replaceChildren(...rows);
  const options = (names) => names.map((value) => el("option", { value }));
  $("wing-names").replaceChildren(...options(wings.map(([wing]) => wing)));
  const rooms = new Set(wings.flatMap(([, r]) => Object.keys(r)));
  $("room-names").replaceChildren(...options([...rooms].sort()));
  for (const [id, view] of [["map-button", ["home"]], ["home-button", ["browse", "search"]], ["graph-button", ["web", "graph"]], ["trash-button", ["trash"]]]) {
    $(id).setAttribute("aria-current", String(view.includes(state.view)));
  }
}

// --- the list ---------------------------------------------------------------

async function browse(wing, room, offset = 0) {
  if (!(await mayLeave())) return;
  Object.assign(state, { view: "browse", wing, room, offset });
  $("search").value = "";
  closeDetail();
  drawTree();
  await loadList();
}

async function loadList() {
  const ticket = ++listTicket;
  state.selected.clear();
  drawBulk();
  $("entity-form").hidden = state.view !== "graph";
  document.body.classList.toggle("on-map", state.view === "home");
  document.body.classList.toggle("on-web", state.view === "web");
  $("graph-tabs").hidden = !["web", "graph"].includes(state.view);
  $("tab-web").setAttribute("aria-pressed", String(state.view === "web"));
  $("tab-facts").setAttribute("aria-pressed", String(state.view === "graph"));
  $("prev").textContent = state.view === "graph" ? "Previous" : "Newer";
  $("next").textContent = state.view === "graph" ? "Next" : "Older";
  $("pager").hidden = true;
  $("list-count").textContent = "";
  $("list").replaceChildren(el("p", { class: "empty", textContent: "Loading…" }));
  const show = { browse: loadBrowse, search: loadSearch, trash: loadTrash, graph: loadGraph, web: loadWeb, home: loadHome }[state.view];
  try {
    const draw = await show();
    if (ticket === listTicket) draw();
  } catch (error) {
    if (ticket !== listTicket) return;
    $("list").replaceChildren(
      el("p", { class: "empty", textContent: error.message }),
      el("div", { class: "empty" }, el("button", { type: "button", textContent: "Try again", onclick: loadList })),
    );
  }
}

// --- tunnels and halls on the map ------------------------------------------

/** Lines drawn at once before the map shows only the wing in focus. */
const MAX_LINES = 40;
const HALL_PAGE = 20;
const MAX_TUNNEL_ROWS = 50;

let tunnels = [];
let mapFocus = null;
const planWatch = new ResizeObserver(() => paintTunnels());

/** Tunnels may name a wing with hyphens or spaces where drawers use underscores. */
const wingKey = (name) => String(name || "").trim().toLowerCase().replace(/[- ]/g, "_");

function knownWing(name) {
  const key = wingKey(name);
  return Object.keys(state.taxonomy).find((wing) => wingKey(wing) === key) || null;
}

/** Saved tunnels as pairs of ends, keeping those between two wings on the map. */
function readTunnels(records) {
  return (Array.isArray(records) ? records : []).flatMap((record) => {
    const ends = [record.source, record.target].map((end) => ({ wing: knownWing(end?.wing), room: String(end?.room || "") }));
    if (!ends[0].wing || !ends[1].wing || ends[0].wing === ends[1].wing) return [];
    return [{ ends, label: record.label || "", kind: record.kind || "explicit" }];
  });
}

/** One entry per pair of wings, with how many tunnels join them. */
function wingPairs() {
  const pairs = new Map();
  for (const { ends } of tunnels) {
    const wings = [ends[0].wing, ends[1].wing].sort();
    const key = JSON.stringify(wings);
    pairs.set(key, { wings, count: (pairs.get(key)?.count || 0) + 1 });
  }
  return [...pairs.values()];
}

function paintTunnels() {
  const plan = document.querySelector(".plan");
  if (!plan) return;
  const halls = new Map([...plan.querySelectorAll(".hall")].map((hall) => [hall.dataset.wing, hall]));
  const pairs = wingPairs();
  const mine = pairs.filter((pair) => pair.wings.includes(mapFocus));
  const joined = new Set(mine.flatMap((pair) => pair.wings));
  for (const [wing, hall] of halls) {
    hall.classList.toggle("focus", wing === mapFocus);
    hall.classList.toggle("dim", mine.length > 0 && !joined.has(wing));
  }
  const drawn = pairs.length > MAX_LINES ? mine : pairs;
  const box = plan.getBoundingClientRect();
  const place = (wing) => {
    const rect = halls.get(wing).getBoundingClientRect();
    return { x: rect.left + rect.width / 2 - box.left, top: rect.top - box.top, bottom: rect.bottom - box.top };
  };
  // Lines start and end on the edges of wings, so they run through the gaps
  // between them rather than over their names.
  const route = (from, to) => {
    const [a, b] = [from, to].sort((p, q) => p.top - q.top);
    if (b.top < a.bottom) return `M${a.x} ${a.top} C${a.x} ${a.top - 28} ${b.x} ${b.top - 28} ${b.x} ${b.top}`;
    const middle = (a.bottom + b.top) / 2;
    return `M${a.x} ${a.bottom} C${a.x} ${middle} ${b.x} ${middle} ${b.x} ${b.top}`;
  };
  const layer = svg("svg", { class: "tunnels", "aria-hidden": "true" });
  for (const { wings, count } of drawn) {
    if (!halls.has(wings[0]) || !halls.has(wings[1])) continue;
    const path = svg("path", { d: route(...wings.map(place)) });
    if (wings.includes(mapFocus)) path.setAttribute("class", "on");
    else if (mine.length) path.setAttribute("class", "off");
    path.style.strokeWidth = `${Math.min(6, 1.5 + Math.log2(count))}px`;
    layer.append(path);
  }
  plan.querySelector(".tunnels")?.remove();
  plan.append(layer);
}

async function openWing(wing) {
  const ticket = ++detailTicket;
  mapFocus = wing;
  paintTunnels();
  const halls = await tool("list_hallways", { wing, limit: HALL_PAGE, offset: 0 });
  if (ticket !== detailTicket || state.view !== "home") return;
  drawWing(wing, halls);
}

/** Automatic tunnels end on a name ("entity:Ana", "topic:backups"), not a room. */
const endName = (room) => room.replace(/^(entity|topic):/, "");

/** A room that exists opens as that room; a topic or entity end opens its wing. */
function tunnelEnd({ wing, room }) {
  const real = Object.hasOwn(state.taxonomy[wing] || {}, room);
  return el("button", {
    type: "button",
    class: `end ${wingClass(wing)}`,
    textContent: endName(room) === room ? `${wing} / ${room}` : wing,
    onclick: guarded(() => browse(wing, real ? room : null)),
  });
}

function drawWing(wing, first) {
  const mine = tunnels
    .filter(({ ends }) => ends.some((end) => end.wing === wing))
    .map((t) => ({ ...t, ends: t.ends[0].wing === wing ? t.ends : [t.ends[1], t.ends[0]] }));
  const kinds = { explicit: "saved by hand", topic: "shared topic", entity: "shared name" };
  const tunnelRows = mine.slice(0, MAX_TUNNEL_ROWS).map(({ ends, label, kind }) =>
    el(
      "li",
      {},
      el("span", { class: "from", textContent: `${endName(ends[0].room)} ⇄` }),
      tunnelEnd(ends[1]),
      el("span", { class: "why", textContent: [kinds[kind] || kind, kind === "explicit" && label].filter(Boolean).join(" · ") }),
    ),
  );
  // "general" and "diary" turn up in most wings, so sharing them says nothing.
  const same = Object.keys(state.taxonomy[wing] || {})
    .filter((room) => room !== "general" && room !== "diary")
    .sort()
    .flatMap((room) => {
      const others = Object.keys(state.taxonomy).filter((other) => other !== wing && Object.hasOwn(state.taxonomy[other], room));
      if (!others.length) return [];
      return [
        el(
          "li",
          {},
          el("span", { class: "from", textContent: room }),
          ...others.slice(0, 8).map((other) => el("button", { type: "button", class: `end ${wingClass(other)}`, textContent: other, onclick: guarded(() => browse(other, room)) })),
          others.length > 8 ? el("span", { class: "why", textContent: `and ${others.length - 8} more` }) : null,
        ),
      ];
    });

  const list = el("ul", { class: "links" });
  const more = el("button", { type: "button", textContent: "Show more" });
  let shown = 0;
  const light = (rooms) => {
    for (const tile of document.querySelectorAll(".hall.focus .room-tile")) tile.classList.toggle("lit", rooms.includes(tile.dataset.room));
  };
  const add = ({ hallways, total }) => {
    for (const hall of hallways) {
      const rooms = hall.rooms || [];
      const row = el(
        "button",
        {
          type: "button",
          class: "hall-link",
          onclick: guarded(() => {
            state.wing = wing;
            state.room = null;
            $("search").value = `${hall.entity_a} ${hall.entity_b}`.slice(0, 250);
            return search($("search").value);
          }),
          onmouseenter: () => light(rooms),
          onmouseleave: () => light([]),
          onfocus: () => light(rooms),
          onblur: () => light([]),
        },
        el("strong", { textContent: `${hall.entity_a} — ${hall.entity_b}` }),
        el("span", {
          class: "why",
          textContent: [`together ${plural(hall.co_occurrence_count || 0, "time")}`, rooms.join(", ")].filter(Boolean).join(" · "),
        }),
      );
      list.append(el("li", {}, row));
    }
    shown += hallways.length;
    more.hidden = !hallways.length || shown >= total;
  };
  more.addEventListener(
    "click",
    guarded(async () => add(await tool("list_hallways", { wing, limit: HALL_PAGE, offset: shown }))),
  );
  add(first);

  const section = (title, hint, rows, empty) => [
    el("h3", { textContent: title }),
    el("p", { class: "why", textContent: rows.length ? hint : empty }),
    rows.length ? el("ul", { class: "links" }, ...rows) : null,
  ];
  $("detail").replaceChildren(
    el(
      "div",
      { class: "wingpanel" },
      el("h2", { class: wingClass(wing) }, el("i", { class: "dot" }), wing),
      el(
        "div",
        { class: "actions" },
        el("button", { type: "button", class: "primary", textContent: "See memories", onclick: guarded(() => browse(wing, null)) }),
        backButton(),
      ),
      ...section("Tunnels", "Links from this wing to other wings.", tunnelRows, "No saved tunnels lead out of this wing."),
      mine.length > MAX_TUNNEL_ROWS ? el("p", { class: "why", textContent: `and ${mine.length - MAX_TUNNEL_ROWS} more` }) : null,
      ...(same.length ? section("Same room in other wings", "Rooms with one name in several wings.", same, "") : []),
      el("h3", { textContent: "Halls" }),
      el("p", { class: "why", textContent: first.total ? `Things that come up together inside this wing (${first.total.toLocaleString()}). Pick one to search for it.` : "No halls in this wing yet. They are built when files or sessions are mined." }),
      list,
      more,
    ),
  );
  document.body.classList.add("reading");
  $("detail").focus({ preventScroll: true });
}

// --- the palace as one network ---------------------------------------------

/** Facts read for the network, a page of the server's largest size at a time. */
const WEB_FACT_PAGES = 10;
/** Names drawn besides the wings; the best connected are kept. */
const WEB_NAMES = 140;
/** Up to this many nodes every name is written; beyond it, on hover. */
const WEB_LABELS = 60;

const web = { nodes: new Map(), edges: [], show: { tunnels: true, facts: true, rooms: false }, data: null, focus: null, view: null };

async function openWeb() {
  if (!(await mayLeave())) return;
  Object.assign(state, { view: "web", wing: null, room: null, offset: 0 });
  $("search").value = "";
  closeDetail();
  drawTree();
  await loadList();
}

async function readFacts() {
  const facts = [];
  let total = 0;
  for (let page = 0; page < WEB_FACT_PAGES; page++) {
    const result = await tool("kg_timeline", { limit: 100, offset: page * 100 });
    facts.push(...result.timeline);
    total = result.total;
    if (!result.timeline.length || facts.length >= total) break;
  }
  return { facts, total };
}

async function loadWeb() {
  $("list-title").textContent = "How your palace connects";
  const [records, graph] = await Promise.all([tool("list_tunnels"), readFacts()]);
  return () => {
    web.data = { tunnels: readTunnels(records), ...graph };
    drawWeb();
  };
}

/**
 * Wings, the names that join them, and current facts, as one set of nodes. A
 * fact about something named like a wing lands on that wing.
 */
function buildWeb() {
  const nodes = new Map();
  const edges = new Map();
  const wingNode = (wing) => {
    const id = `w:${wingKey(wing)}`;
    if (!nodes.has(id)) {
      const size = Object.values(state.taxonomy[wing] || {}).reduce((sum, n) => sum + n, 0);
      nodes.set(id, { id, label: wing, wing, size });
    }
    return nodes.get(id);
  };
  const named = (name) => {
    const wing = knownWing(name);
    if (wing) return wingNode(wing);
    const id = `n:${name.trim().toLowerCase()}`;
    if (!nodes.has(id)) nodes.set(id, { id, label: name });
    return nodes.get(id);
  };
  const join = (from, to, kind, text) => {
    if (from === to) return;
    const [a, b] = kind === "fact" || from.id < to.id ? [from, to] : [to, from];
    const key = JSON.stringify([kind, a.id, b.id]);
    if (!edges.has(key)) edges.set(key, { from: a, to: b, kind, texts: [] });
    if (text && !edges.get(key).texts.includes(text)) edges.get(key).texts.push(text);
  };

  if (web.show.tunnels) {
    for (const { ends, label, kind } of web.data.tunnels) {
      const [a, b] = ends.map((end) => wingNode(end.wing));
      if (endName(ends[0].room) === ends[0].room) {
        join(a, b, "tunnel", label || `${ends[0].room} ⇄ ${ends[1].room}`);
      } else {
        // An automatic tunnel is a name two wings share: draw it once, between them.
        const shared = named(endName(ends[0].room));
        join(a, shared, "tunnel", kind === "topic" ? "shared topic" : "shared name");
        join(b, shared, "tunnel", kind === "topic" ? "shared topic" : "shared name");
      }
    }
  }
  if (web.show.facts) {
    const today = new Date().toISOString().slice(0, 10);
    for (const fact of web.data.facts) {
      if ((fact.valid_to && fact.valid_to < today) || (fact.valid_from && fact.valid_from > today)) continue;
      join(named(fact.subject), named(fact.object), "fact", relation(fact.predicate));
    }
  }
  if (web.show.rooms) {
    const rooms = new Map();
    for (const [wing, inside] of Object.entries(state.taxonomy)) {
      for (const room of Object.keys(inside)) {
        if (room !== "general" && room !== "diary") rooms.set(room, [...(rooms.get(room) || []), wing]);
      }
    }
    for (const [room, wings] of rooms) {
      if (wings.length < 2) continue;
      const id = `r:${room}`;
      nodes.set(id, { id, label: room, room: true });
      for (const wing of wings) join(wingNode(wing), nodes.get(id), "room", "same room name");
    }
  }

  const all = [...edges.values()];
  const degree = new Map();
  for (const { from, to } of all) {
    degree.set(from, (degree.get(from) || 0) + 1);
    degree.set(to, (degree.get(to) || 0) + 1);
  }
  const names = [...degree.keys()].filter((node) => !node.wing).sort((a, b) => degree.get(b) - degree.get(a));
  const dropped = new Set(names.slice(WEB_NAMES));
  web.edges = all.filter(({ from, to }) => !dropped.has(from) && !dropped.has(to));
  web.nodes = new Map();
  for (const edge of web.edges) {
    for (const node of [edge.from, edge.to]) web.nodes.set(node.id, node);
  }
  return { hidden: dropped.size };
}

/** A small force layout: nodes push apart, links pull together. */
function layOut(nodes, edges) {
  nodes.forEach((node, i) => {
    const angle = i * 2.39996;
    const radius = 30 * Math.sqrt(i + 1);
    Object.assign(node, { x: radius * Math.cos(angle), y: radius * Math.sin(angle) });
  });
  const ideal = 90;
  for (let step = 0; step < 300; step++) {
    const heat = 30 * (1 - step / 300) + 0.5;
    for (const node of nodes) Object.assign(node, { dx: -node.x * 0.08, dy: -node.y * 0.11 });
    for (let i = 0; i < nodes.length; i++) {
      for (let j = i + 1; j < nodes.length; j++) {
        const a = nodes[i];
        const b = nodes[j];
        const x = a.x - b.x || 0.1;
        const y = a.y - b.y || 0.1;
        const apart = x * x + y * y;
        // Only near neighbours push, so unlinked groups do not drift far off.
        if (apart > 90000) continue;
        const push = (ideal * ideal) / Math.max(apart, 100);
        a.dx += x * push;
        a.dy += y * push;
        b.dx -= x * push;
        b.dy -= y * push;
      }
    }
    for (const { from, to } of edges) {
      const x = from.x - to.x;
      const y = from.y - to.y;
      const pull = Math.hypot(x, y) / ideal / 4;
      from.dx -= x * pull;
      from.dy -= y * pull;
      to.dx += x * pull;
      to.dy += y * pull;
    }
    for (const node of nodes) {
      const far = Math.hypot(node.dx, node.dy) || 1;
      node.x += (node.dx / far) * Math.min(far, heat);
      node.y += (node.dy / far) * Math.min(far, heat);
    }
  }
}

function setView(picture, view) {
  web.view = view;
  picture.setAttribute("viewBox", view.join(" "));
}

/** Show everything, but never blow a small network up past its own size. */
function fitWeb(picture) {
  const nodes = [...web.nodes.values()];
  const xs = nodes.map((node) => node.x);
  const ys = nodes.map((node) => node.y);
  const width = Math.max(Math.max(...xs) - Math.min(...xs) + 160, picture.clientWidth || 600);
  const height = Math.max(Math.max(...ys) - Math.min(...ys) + 100, picture.clientHeight || 400);
  setView(picture, [(Math.max(...xs) + Math.min(...xs) - width) / 2, (Math.max(...ys) + Math.min(...ys) - height) / 2, width, height]);
}

function zoomWeb(picture, factor, at = [0.5, 0.5]) {
  const [x, y, width, height] = web.view;
  const scale = Math.min(Math.max(factor, 120 / width), 20000 / width);
  setView(picture, [x + width * at[0] * (1 - scale), y + height * at[1] * (1 - scale), width * scale, height * scale]);
}

function drawWeb() {
  const { hidden } = buildWeb();
  web.focus = null;
  if (document.body.classList.contains("reading")) closeDetail();
  const nodes = [...web.nodes.values()];
  const lonely = Object.keys(state.taxonomy).filter((wing) => !web.nodes.has(`w:${wingKey(wing)}`));
  const toggle = (key, label) => {
    const box = el("input", { type: "checkbox", checked: web.show[key], onchange: () => {
      web.show[key] = box.checked;
      drawWeb();
    } });
    return el("label", { class: `key key-${key}` }, box, el("i", {}), label);
  };
  const notes = [
    web.data.total > web.data.facts.length ? `Only the oldest ${web.data.facts.length.toLocaleString()} of ${web.data.total.toLocaleString()} facts are drawn.` : "",
    hidden ? `${hidden.toLocaleString()} less connected names are left out.` : "",
    lonely.length ? `Not connected: ${lonely.slice(0, 12).join(", ")}${lonely.length > 12 ? ` and ${lonely.length - 12} more` : ""}.` : "",
  ].filter(Boolean);
  $("list-count").textContent = nodes.length ? `${plural(nodes.length, "node")}, ${plural(web.edges.length, "link")}` : "";
  const tools = el(
    "div",
    { class: "webtools" },
    toggle("tunnels", "Tunnels"),
    toggle("facts", "Facts"),
    toggle("rooms", "Same room names"),
  );
  const foot = notes.length ? el("p", { class: "webnote", textContent: notes.join(" ") }) : null;
  if (!nodes.length) {
    $("list").replaceChildren(tools, el("p", { class: "empty", textContent: "Nothing is connected yet. Tunnels come from mining or are added by hand, and facts from the knowledge graph." }), ...(foot ? [foot] : []));
    return;
  }
  layOut(nodes, web.edges);

  const picture = svg("svg", { class: `web${nodes.length > WEB_LABELS ? " quiet" : ""}`, role: "group", "aria-label": "Network of wings, shared names and facts" });
  picture.append(
    svg("defs", {}, svg("marker", { id: "arrow", viewBox: "0 0 10 10", refX: "9", refY: "5", markerWidth: "8", markerHeight: "8", markerUnits: "userSpaceOnUse", orient: "auto" }, svg("path", { d: "M0 0L10 5L0 10z" }))),
  );
  const radius = (node) => (node.wing ? Math.min(30, 11 + Math.log2(1 + node.size) * 1.4) : 7);
  for (const edge of web.edges) {
    const { from, to } = edge;
    const length = Math.hypot(to.x - from.x, to.y - from.y) || 1;
    // Stop at the rim of each circle so an arrowhead stays visible.
    const trim = (node, sign) => [node.x + (sign * (to.x - from.x) * radius(node)) / length, node.y + (sign * (to.y - from.y) * radius(node)) / length];
    const [x1, y1] = trim(from, 1);
    const [x2, y2] = trim(to, -1);
    const line = svg("line", { x1, y1, x2, y2, class: edge.kind });
    if (edge.kind === "fact") line.setAttribute("marker-end", "url(#arrow)");
    edge.line = line;
    const words = edge.texts.slice(0, 2).join(", ") + (edge.texts.length > 2 ? ` +${edge.texts.length - 2}` : "");
    edge.word = svg("text", { x: (x1 + x2) / 2, y: (y1 + y2) / 2 + (edge.kind === "fact" ? 12 : -5), class: `word${web.edges.length > 14 ? " later" : ""}` }, words);
    picture.append(line);
  }
  picture.append(...web.edges.map((edge) => edge.word));
  for (const node of nodes) {
    const kind = node.wing ? `wing ${wingClass(node.wing)}` : node.room ? "room-name" : "name";
    const shape = svg(
      "g",
      { class: `node ${kind}`, transform: `translate(${node.x} ${node.y})`, tabindex: "0", role: "button", "aria-label": node.label },
      svg("circle", { r: radius(node) }),
      svg("text", { y: radius(node) + 14 }, node.label.length > 28 ? `${node.label.slice(0, 27)}…` : node.label),
    );
    shape.addEventListener("click", () => focusNode(node));
    shape.addEventListener("keydown", (event) => event.key === "Enter" && focusNode(node));
    node.shape = shape;
    picture.append(shape);
  }

  // Drag the background to move, wheel to zoom.
  let held = null;
  picture.addEventListener("pointerdown", (event) => {
    if (event.target.closest(".node")) return;
    held = [event.clientX, event.clientY];
    picture.setPointerCapture(event.pointerId);
  });
  picture.addEventListener("pointermove", (event) => {
    if (!held) return;
    const [x, y, width, height] = web.view;
    const scale = Math.max(width / picture.clientWidth, height / picture.clientHeight);
    setView(picture, [x - (event.clientX - held[0]) * scale, y - (event.clientY - held[1]) * scale, width, height]);
    held = [event.clientX, event.clientY];
  });
  for (const end of ["pointerup", "pointercancel"]) picture.addEventListener(end, () => (held = null));
  picture.addEventListener("wheel", (event) => {
    event.preventDefault();
    const box = picture.getBoundingClientRect();
    zoomWeb(picture, event.deltaY > 0 ? 1.15 : 1 / 1.15, [(event.clientX - box.left) / box.width, (event.clientY - box.top) / box.height]);
  }, { passive: false });

  const button = (label, name, go) => el("button", { type: "button", textContent: label, "aria-label": name, onclick: go });
  tools.append(
    el("span", { class: "zoom" }, button("+", "Zoom in", () => zoomWeb(picture, 1 / 1.3)), button("−", "Zoom out", () => zoomWeb(picture, 1.3)), button("Fit", "Show everything", () => fitWeb(picture))),
  );
  $("list").replaceChildren(tools, picture, ...(foot ? [foot] : []));
  fitWeb(picture);
}

function lightWeb() {
  const near = new Set([web.focus]);
  for (const edge of web.edges) {
    const on = edge.from === web.focus || edge.to === web.focus;
    if (on) near.add(edge.from).add(edge.to);
    edge.line.classList.toggle("on", on);
    edge.line.classList.toggle("off", Boolean(web.focus) && !on);
    edge.word.classList.toggle("on", on);
    edge.word.classList.toggle("off", Boolean(web.focus) && !on);
  }
  for (const node of web.nodes.values()) {
    node.shape.classList.toggle("on", Boolean(web.focus) && near.has(node));
    node.shape.classList.toggle("off", Boolean(web.focus) && !near.has(node));
  }
}

function focusNode(node) {
  detailTicket++;
  web.focus = node;
  lightWeb();
  const rows = web.edges
    .filter((edge) => edge.from === node || edge.to === node)
    .map((edge) => {
      const other = edge.from === node ? edge.to : edge.from;
      const arrow = edge.kind !== "fact" ? "⇄" : edge.from === node ? "→" : "←";
      return el(
        "li",
        {},
        el("span", { class: "from", textContent: arrow }),
        el("button", { type: "button", class: `end ${other.wing ? wingClass(other.wing) : ""}`, textContent: other.label, onclick: () => focusNode(other) }),
        el("span", { class: "why", textContent: `${edge.kind === "fact" ? "fact" : edge.kind === "room" ? "room" : "tunnel"} · ${edge.texts.join(", ")}` }),
      );
    });
  const action = (label, go, className = "") => el("button", { type: "button", class: className, textContent: label, onclick: guarded(go) });
  $("detail").replaceChildren(
    el(
      "div",
      { class: "wingpanel" },
      el("h2", { class: node.wing ? wingClass(node.wing) : "" }, el("i", { class: "dot" }), node.label),
      el(
        "div",
        { class: "actions" },
        node.wing ? action("See memories", () => browse(node.wing, null), "primary") : action("Search memories", () => {
          state.wing = null;
          state.room = null;
          $("search").value = node.label.slice(0, 250);
          return search($("search").value);
        }, "primary"),
        action("Facts", async () => {
          await openGraph();
          await openEntity(node.label);
        }),
        backButton(),
      ),
      el("h3", { textContent: "Connected to" }),
      el("ul", { class: "links" }, ...rows),
    ),
  );
  document.body.classList.add("reading");
}

const ROOM_TILES = 8;

/**
 * The opening screen: the palace as a floor plan, each wing a hall sized by
 * how full it is. It needs only the counts, so it stays quick on a big palace.
 */
const loadHome = async () => {
  // The map still works without tunnels, so a failed read only leaves them off.
  const records = await tool("list_tunnels").catch(() => []);
  return () => drawPlan(readTunnels(records));
};

function drawPlan(found) {
  tunnels = found;
  const size = (rooms) => Object.values(rooms).reduce((sum, n) => sum + n, 0);
  const wings = Object.entries(state.taxonomy)
    .map(([wing, rooms]) => [wing, rooms, size(rooms)])
    .sort((a, b) => b[2] - a[2]);
  $("list-title").textContent = "Your palace";
  $("list-count").textContent = wings.length ? `${wings.length} ${wings.length === 1 ? "wing" : "wings"}` : "";
  if (!wings.length) {
    $("list").replaceChildren(el("p", { class: "empty", textContent: "This palace has no memories yet." }));
    return;
  }
  const tile = (label, count, grow, go, className = "") => {
    const button = el(
      "button",
      { type: "button", class: `room-tile ${className}`, "data-room": label, onclick: guarded(go) },
      el("span", { textContent: label }),
      el("b", { textContent: count.toLocaleString() }),
    );
    button.style.flexGrow = String(Math.sqrt(grow));
    return button;
  };
  const halls = wings.map(([wing, rooms, total]) => {
    const count = tunnels.filter(({ ends }) => ends.some((end) => end.wing === wing)).length;
    const sorted = Object.entries(rooms).sort((a, b) => b[1] - a[1]);
    // A wing with many rooms shows the fullest ones and folds the rest into one tile.
    const shown = sorted.length > ROOM_TILES + 1 ? sorted.slice(0, ROOM_TILES) : sorted;
    const rest = sorted.slice(shown.length);
    const hall = el(
      "section",
      { class: `hall ${wingClass(wing)}`, "data-wing": wing },
      el(
        "button",
        { type: "button", class: "hall-name", onclick: guarded(() => browse(wing, null)) },
        el("strong", { textContent: wing }),
        el("span", { textContent: `${total.toLocaleString()} pieces` }),
      ),
      el(
        "div",
        { class: "rooms" },
        ...shown.map(([room, n]) => tile(room, n, n, () => browse(wing, room))),
        rest.length ? tile(`${rest.length} more rooms`, size(Object.fromEntries(rest)), 1, () => browse(wing, null), "more") : null,
      ),
      el(
        "button",
        { type: "button", class: "hall-links", onclick: guarded(() => openWing(wing)) },
        el("span", { textContent: "Halls and tunnels" }),
        el("span", { textContent: count ? plural(count, "tunnel") : "" }),
      ),
    );
    hall.style.flexGrow = String(Math.sqrt(total));
    return hall;
  });
  const plan = el("div", { class: `plan${tunnels.length ? " linked" : ""}` }, ...halls);
  $("list").replaceChildren(plan);
  planWatch.disconnect();
  planWatch.observe(plan);
  paintTunnels();
}

async function loadBrowse() {
  const args = { sort: "recent", limit: PAGE_SIZE, offset: state.offset };
  if (state.wing) args.wing = state.wing;
  if (state.room) args.room = state.room;
  $("list-title").textContent = [state.wing || "All memories", state.room].filter(Boolean).join(" / ");
  const result = await tool("list_drawers", args);
  return () => {
    // Deleting the last page's rows can leave the offset past the end.
    if (!result.drawers.length && state.offset > 0) {
      state.offset = Math.max(0, state.offset - PAGE_SIZE);
      loadList();
      return;
    }
    $("list-count").textContent = plural(result.total, "memory");
    const seen = new Set();
    const rows = result.drawers
      .map((d) => ({
        id: wholeId(d.drawer_id, d.metadata),
        text: d.content_preview,
        wing: d.wing,
        room: d.room,
        date: (d.metadata || {}).filed_at,
      }))
      .filter((d) => !seen.has(d.id) && seen.add(d.id));
    drawRows(rows, "Nothing here.", true);
    drawPager(result);
  };
}

function drawPager({ count, total }) {
  const last = state.offset + count;
  $("pager").hidden = total <= PAGE_SIZE;
  $("page").textContent = `${(state.offset + 1).toLocaleString()}–${last.toLocaleString()}`;
  $("prev").disabled = state.offset === 0;
  $("next").disabled = last >= total;
}

const turnPage = (step) =>
  state.view === "graph"
    ? openGraph(Math.max(0, state.offset + step))
    : browse(state.wing, state.room, Math.max(0, state.offset + step));

async function loadSearch() {
  const args = { query: state.query, limit: SEARCH_LIMIT };
  if (state.wing) args.wing = state.wing;
  if (state.room) args.room = state.room;
  const scope = [state.wing, state.room].filter(Boolean).join(" / ");
  $("list-title").textContent = scope ? `Results in ${scope}` : "Results everywhere";
  const result = await tool("search", args);
  return () => {
    const rows = result.results.map((hit) => ({
      id: hit.drawer_id,
      text: hit.text,
      wing: hit.wing,
      room: hit.room,
      date: hit.filed_at || hit.created_at,
    }));
    $("list-count").textContent = plural(rows.length, "match").replace("matchs", "matches");
    drawRows(rows, "No memories matched.", false);
    if (scope) {
      $("list").prepend(
        el(
          "div",
          { class: "empty" },
          el("button", {
            type: "button",
            textContent: "Search everywhere instead",
            onclick: guarded(() => search(state.query, true)),
          }),
        ),
      );
    }
  };
}

async function search(query, everywhere = false) {
  if (!(await mayLeave())) return;
  if (everywhere || state.view === "trash" || state.view === "graph") Object.assign(state, { wing: null, room: null });
  Object.assign(state, { view: "search", query, offset: 0 });
  closeDetail();
  drawTree();
  await loadList();
}

function drawRows(rows, emptyText, selectable) {
  if (!rows.length) {
    $("list").replaceChildren(el("p", { class: "empty", textContent: emptyText }));
    return;
  }
  $("list").replaceChildren(
    ...rows.map((row) => {
      const item = el("div", { class: "item" });
      item.dataset.id = row.id;
      if (selectable && !state.readOnly) {
        item.append(
          el("input", {
            type: "checkbox",
            "aria-label": "Select this memory",
            onchange: (event) => {
              if (event.target.checked) state.selected.add(row.id);
              else state.selected.delete(row.id);
              drawBulk();
            },
          }),
        );
      }
      const [title, rest] = headline(row.text);
      item.append(
        el(
          "button",
          { type: "button", onclick: guarded(() => openDrawer(row.id)) },
          el("span", { class: "title", textContent: title }),
          el("time", { textContent: relativeDate(row.date) }),
          el("span", { class: "preview", textContent: rest }),
          el(
            "span",
            { class: `where ${wingClass(row.wing)}` },
            el("i", { class: "dot" }),
            `${row.wing} / ${row.room}`,
          ),
        ),
      );
      return item;
    }),
  );
  markOpen();
}

function drawBulk() {
  $("bulk").hidden = state.selected.size === 0;
  $("bulk-count").textContent = `${state.selected.size} selected`;
}

function markOpen() {
  for (const item of document.querySelectorAll(".item")) {
    item.classList.toggle("open", Boolean(state.open) && item.dataset.id === state.open.drawer_id);
  }
}

// --- one memory -------------------------------------------------------------

function closeDetail() {
  detailTicket++;
  state.open = null;
  state.dirty = false;
  document.body.classList.remove("reading");
  $("detail").replaceChildren();
  mapFocus = null;
  paintTunnels();
  if (web.focus) {
    web.focus = null;
    lightWeb();
  }
  markOpen();
}

async function openDrawer(id) {
  if (!(await mayLeave())) return;
  const ticket = ++detailTicket;
  let drawer = await tool("get_drawer", { drawer_id: id });
  const whole = wholeId(drawer.drawer_id, drawer.metadata);
  if (whole !== drawer.drawer_id) drawer = await tool("get_drawer", { drawer_id: whole });
  if (ticket !== detailTicket) return;
  state.open = drawer;
  drawDetail();
  markOpen();
  document.body.classList.add("reading");
  $("detail").scrollTop = 0;
  $("detail").focus();
}

const backButton = () =>
  el("button", {
    type: "button",
    id: "back",
    textContent: "Back",
    onclick: guarded(async () => (await mayLeave()) && closeDetail()),
  });

function drawDetail() {
  const drawer = state.open;
  const meta = drawer.metadata || {};
  state.dirty = false;
  const actions = el("div", { class: "actions" }, backButton());
  if (!state.readOnly) {
    actions.append(
      el("button", { type: "button", textContent: "Edit", onclick: drawEditor }),
      el("button", { type: "button", textContent: "Move", onclick: guarded(() => moveDrawers([drawer.drawer_id])) }),
      el("button", {
        type: "button",
        class: "danger",
        textContent: "Delete",
        onclick: guarded(() => deleteDrawers([drawer.drawer_id])),
      }),
    );
  }
  const facts = Object.entries({
    Filed: formatDate(meta.filed_at),
    Changed: meta.last_modified !== meta.filed_at ? formatDate(meta.last_modified) : "",
    "Filed by": meta.added_by || meta.agent,
    Source: meta.source_file,
    "Stored pieces": drawer.chunks,
    ID: drawer.drawer_id,
  }).filter(([, value]) => value);
  const history = el(
    "details",
    {},
    el("summary", { textContent: "Earlier versions" }),
    el("div", {}),
  );
  history.addEventListener("toggle", guarded(() => history.open && loadHistory(history.lastChild)));
  $("detail").replaceChildren(
    el(
      "div",
      { class: "toolbar" },
      el("h2", { class: wingClass(drawer.wing) }, el("i", { class: "dot" }), `${drawer.wing} / ${drawer.room}`),
      actions,
    ),
    el(
      "div",
      { class: "doc" },
      el("p", { class: "text", textContent: drawer.content }),
      el(
        "aside",
        {},
    el(
      "details",
      { open: true },
      el("summary", { textContent: "About this memory" }),
      el("dl", {}, ...facts.flatMap(([k, v]) => [el("dt", { textContent: k }), el("dd", { textContent: String(v) })])),
      meta.source_file
        ? el("p", {
            class: "note",
            textContent:
              "This came from a file. Changing or deleting it here leaves the file alone, and mining that file again can bring the original text back.",
          })
        : null,
    ),
    history,
      ),
    ),
  );
}

async function loadHistory(box) {
  const drawer = state.open;
  const { versions } = await api("history", { drawer_id: drawer.drawer_id });
  if (state.open !== drawer) return;
  // A move also records the text it rewrote; only show text that differs.
  const older = versions.filter((v, i) => v.content !== (i ? versions[i - 1].content : drawer.content));
  box.replaceChildren(
    ...(older.length
      ? older.map((version) =>
          el(
            "div",
            { class: "version" },
            el("p", { class: "note", textContent: `Replaced ${formatDate(version.recorded_at)}` }),
            el("p", { class: "text", textContent: version.content }),
            state.readOnly
              ? null
              : el(
                  "div",
                  { class: "actions" },
                  el("button", {
                    type: "button",
                    textContent: "Use this version",
                    onclick: guarded(() => saveText(version.content)),
                  }),
                ),
          ),
        )
      : [el("p", { class: "note", textContent: "This memory's text has not been edited." })]),
  );
}

function drawEditor() {
  const drawer = state.open;
  const area = el("textarea", { value: drawer.content, "aria-label": "Memory text" });
  // The browser turns every line ending into \n, so compare against that and
  // put the original style back on save.
  const before = area.value;
  const save = el("button", {
    type: "button",
    class: "primary",
    textContent: "Save",
    disabled: true,
    onclick: guarded(async () => {
      save.disabled = true;
      try {
        const windows = /\r\n/.test(drawer.content) && !/(^|[^\r])\n/.test(drawer.content);
        await saveText(windows ? area.value.replace(/\n/g, "\r\n") : area.value);
      } finally {
        save.disabled = !state.dirty;
      }
    }),
  });
  area.addEventListener("input", () => {
    state.dirty = area.value !== before;
    save.disabled = !state.dirty || !area.value.trim();
  });
  $("detail").replaceChildren(
    el("h2", { textContent: `Editing ${drawer.wing} / ${drawer.room}` }),
    el(
      "div",
      { class: "actions" },
      save,
      el("button", {
        type: "button",
        textContent: "Cancel",
        onclick: guarded(async () => (await mayLeave()) && drawDetail()),
      }),
    ),
    area,
    drawer.content.includes("\uFFFD")
      ? el("p", {
          class: "note",
          textContent: "The � marks are bytes this page cannot show. Saving would replace them with �.",
        })
      : null,
    el("p", { class: "note", textContent: "The current text is kept under “Earlier versions”." }),
  );
  area.focus();
}

async function saveText(content) {
  const drawer = state.open;
  const now = await tool("get_drawer", { drawer_id: drawer.drawer_id });
  if (now.content !== drawer.content) {
    const go = await ask({
      title: "This memory changed while you had it open",
      text: "Something else edited it. Saving replaces that newer text, which stays under “Earlier versions”.",
      confirm: "Save mine",
    });
    if (!go) return;
  }
  await tool("update_drawer", { drawer_id: drawer.drawer_id, content });
  state.dirty = false;
  toast("Saved.");
  await openDrawer(drawer.drawer_id);
  await refresh();
}

// --- moving and deleting ----------------------------------------------------

/** Reload the list and counts without closing the open memory. */
async function refresh() {
  await Promise.all([loadTree(), loadList()]);
}

async function moveDrawers(ids) {
  const from = ids.length === 1 && state.open ? state.open : { wing: state.wing, room: state.room };
  const target = await ask({
    title: ids.length === 1 ? "Move this memory" : `Move ${plural(ids.length, "memory")}`,
    text: "Pick a wing and room, or type a new name.",
    fields: [
      { name: "wing", label: "Wing", value: from.wing, list: "wing-names" },
      { name: "room", label: "Room", value: from.room, list: "room-names" },
    ],
    confirm: "Move",
  });
  if (!target) return;
  const failures = [];
  for (const id of ids) {
    try {
      await tool("update_drawer", { drawer_id: id, wing: target.wing.trim(), room: target.room.trim() });
    } catch (error) {
      failures.push(error.message);
    }
  }
  const moved = ids.length - failures.length;
  toast(
    failures.length
      ? `Moved ${moved} of ${ids.length}. ${failures[0]}`
      : `Moved ${plural(moved, "memory")} to ${target.wing.trim()} / ${target.room.trim()}.`,
  );
  if (state.open && ids.includes(state.open.drawer_id)) await openDrawer(state.open.drawer_id);
  await refresh();
}

async function deleteDrawers(ids) {
  if (ids.length > 1) {
    const sure = await ask({
      title: `Delete ${plural(ids.length, "memory")}?`,
      text: "They go to the trash, where you can restore them.",
      confirm: "Delete",
      danger: true,
    });
    if (!sure) return;
  }
  const { deleted, errors } = await api("delete", { drawer_ids: ids });
  if (state.open && deleted.includes(state.open.drawer_id)) closeDetail();
  toast(
    errors.length
      ? `Moved ${deleted.length} of ${ids.length} to the trash. ${errors[0].error}`
      : `Moved ${plural(deleted.length, "memory")} to the trash.`,
    deleted.length ? { label: "Undo", run: guarded(() => undoDelete(deleted)) } : null,
  );
  await refresh();
}

async function undoDelete(ids) {
  const wanted = new Set(ids);
  const { items } = await api("trash/list");
  // Newest first, so the first match per id is the delete being undone.
  for (const item of items) {
    if (wanted.delete(item.drawer_id)) await api("trash/restore", { trash_id: item.trash_id });
  }
  toast(`Restored ${plural(ids.length - wanted.size, "memory")}.`);
  await refresh();
}

// --- trash ------------------------------------------------------------------

async function openTrash() {
  if (!(await mayLeave())) return;
  Object.assign(state, { view: "trash", wing: null, room: null });
  $("search").value = "";
  closeDetail();
  drawTree();
  await loadList();
}

async function loadTrash() {
  $("list-title").textContent = "Trash";
  const { items } = await api("trash/list");
  return () => {
    $("list-count").textContent = plural(items.length, "memory");
    if (!items.length) {
      $("list").replaceChildren(
        el("p", { class: "empty", textContent: "Memories you delete on this page wait here until you remove them for good." }),
      );
      return;
    }
    const rows = items.map((item) =>
      el(
        "div",
        { class: "item" },
        el(
          "button",
          { type: "button", onclick: () => drawTrashItem(item) },
          el("span", { class: "preview", textContent: item.preview.trim() || "(empty)" }),
          el("span", {
            class: "where",
            textContent: `${item.wing} / ${item.room} · deleted ${formatDate(item.deleted_at)}`,
          }),
        ),
      ),
    );
    if (!state.readOnly) {
      rows.unshift(
        el(
          "div",
          { class: "empty" },
          el("button", {
            type: "button",
            class: "danger",
            textContent: "Empty trash",
            onclick: guarded(() => purge({ all: true }, `Delete ${plural(items.length, "memory")} forever?`)),
          }),
        ),
      );
    }
    $("list").replaceChildren(...rows);
  };
}

function drawTrashItem(item) {
  document.body.classList.add("reading");
  const actions = el("div", { class: "actions" }, backButton());
  if (!state.readOnly) {
    actions.append(
      el("button", {
        type: "button",
        class: "primary",
        textContent: "Restore",
        onclick: guarded(async () => {
          await api("trash/restore", { trash_id: item.trash_id });
          closeDetail();
          toast(`Restored to ${item.wing} / ${item.room}.`);
          await refresh();
        }),
      }),
      el("button", {
        type: "button",
        class: "danger",
        textContent: "Delete forever",
        onclick: guarded(() => purge({ trash_id: item.trash_id }, "Delete this memory forever?")),
      }),
    );
  }
  $("detail").replaceChildren(
    el("h2", { textContent: `${item.wing} / ${item.room}` }),
    actions,
    el("p", { class: "text", textContent: item.preview }),
    item.chars > item.preview.length
      ? el("p", { class: "note", textContent: `The first part of ${item.chars.toLocaleString()} characters. Restoring brings back all of it.` })
      : null,
  );
  $("detail").focus();
}

async function purge(body, title) {
  const sure = await ask({
    title,
    text: "This cannot be undone.",
    confirm: "Delete forever",
    danger: true,
  });
  if (!sure) return;
  await api("trash/purge", body);
  closeDetail();
  await loadList();
}

// --- knowledge graph (look only) --------------------------------------------

const MAP_LIMIT = 14;

async function openGraph(offset = 0) {
  if (!(await mayLeave())) return;
  Object.assign(state, { view: "graph", wing: null, room: null, offset });
  $("search").value = "";
  closeDetail();
  drawTree();
  await loadList();
}

/** "since …", "until …" or both, from whichever dates a fact has. */
function factDates(fact) {
  const from = fact.valid_from ? `since ${fact.valid_from}` : "";
  const to = fact.valid_to ? `until ${fact.valid_to}` : "";
  return [from, to].filter(Boolean).join(", ");
}

const relation = (predicate) => predicate.replaceAll("_", " ");

async function loadGraph() {
  $("list-title").textContent = "Knowledge graph";
  const result = await tool("kg_timeline", { limit: PAGE_SIZE, offset: state.offset });
  return () => {
    $("list-count").textContent = plural(result.total, "fact");
    const rows = result.timeline.map((fact) =>
      el(
        "div",
        { class: "item" },
        el(
          "button",
          { type: "button", onclick: guarded(() => openEntity(fact.subject)) },
          el("span", {
            class: "preview",
            textContent: `${fact.subject} ${relation(fact.predicate)} ${fact.object}`,
          }),
          el("span", { class: "where", textContent: factDates(fact) || "no dates" }),
        ),
      ),
    );
    if (!rows.length) {
      rows.push(el("p", { class: "empty", textContent: "No facts have been recorded in this palace yet." }));
    }
    if (result.notice) rows.unshift(el("p", { class: "empty", textContent: result.notice }));
    $("list").replaceChildren(...rows);
    drawPager(result);
  };
}

async function openEntity(name) {
  const ticket = ++detailTicket;
  const result = await tool("kg_query", { entity: name });
  if (ticket !== detailTicket || state.view !== "graph") return;
  document.body.classList.add("reading");
  const entityLink = (label) =>
    el("button", { type: "button", class: "link", textContent: label, onclick: guarded(() => openEntity(label)) });
  const parts = [el("h2", { textContent: result.entity }), el("div", { class: "actions" }, backButton())];
  if (!result.count) {
    const others = result.candidates || [];
    parts.push(
      el("p", { textContent: others.length ? "No facts under that exact name. Did you mean:" : "No facts about this name." }),
      el("ul", { class: "facts" }, ...others.map((other) => el("li", {}, entityLink(other.name)))),
    );
  } else {
    parts.push(drawMap(result.entity, result.active_facts));
  }
  for (const [title, facts] of [
    ["True now", result.active_facts],
    ["No longer true", result.historical_facts],
    ["Not true yet", result.future_facts],
  ]) {
    if (!facts.length) continue;
    parts.push(
      el("h2", { textContent: title }),
      el(
        "ul",
        { class: "facts" },
        ...facts.map((fact) => {
          const outgoing = fact.direction === "outgoing";
          const detail = [factDates(fact), fact.source_file && `from ${fact.source_file}`].filter(Boolean);
          return el(
            "li",
            {},
            outgoing ? fact.subject : entityLink(fact.subject),
            ` ${relation(fact.predicate)} `,
            outgoing ? entityLink(fact.object) : fact.object,
            detail.length ? el("span", { class: "where", textContent: detail.join(" · ") }) : null,
          );
        }),
      ),
    );
  }
  $("detail").replaceChildren(...parts.filter(Boolean));
  $("detail").scrollTop = 0;
  $("detail").focus();
}

function svg(tag, attributes, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

/** The entity in the middle, and what it is connected to now around it. */
function drawMap(name, facts) {
  const neighbours = new Map();
  for (const fact of facts) {
    const other = fact.direction === "outgoing" ? fact.object : fact.subject;
    if (other === name) continue;
    neighbours.set(other, [...(neighbours.get(other) || []), relation(fact.predicate)]);
  }
  if (!neighbours.size) return null;
  const shown = [...neighbours].slice(0, MAP_LIMIT);
  const short = (text, n) => (text.length > n ? `${text.slice(0, n - 1)}…` : text);
  const [cx, cy] = [340, 200];
  const lines = [];
  const nodes = [];
  shown.forEach(([other, relations], i) => {
    const angle = (2 * Math.PI * i) / shown.length - Math.PI / 2;
    const [x, y] = [cx + 250 * Math.cos(angle), cy + 145 * Math.sin(angle)];
    lines.push(svg("line", { x1: cx, y1: cy, x2: x, y2: y }));
    const node = svg(
      "g",
      { role: "button", tabindex: "0", "aria-label": `Open ${other}` },
      svg("title", {}, `${other}: ${relations.join(", ")}`),
      svg("circle", { cx: x, cy: y, r: 8 }),
      svg("text", { x, y: y + 24 }, short(other, 18)),
      svg("text", { x, y: y + 38, class: "relation" }, short(relations.join(", "), 24)),
    );
    const go = guarded(() => openEntity(other));
    node.addEventListener("click", go);
    node.addEventListener("keydown", (event) => event.key === "Enter" && go());
    nodes.push(node);
  });
  const map = svg(
    "svg",
    { class: "map", viewBox: "0 0 680 400", "aria-label": `What ${name} is connected to` },
    ...lines,
    svg("g", { class: "centre" }, svg("circle", { cx, cy, r: 12 }), svg("text", { x: cx, y: cy + 30 }, short(name, 24))),
    ...nodes,
  );
  if (neighbours.size === shown.length) return map;
  return el(
    "div",
    {},
    map,
    el("p", { class: "note", textContent: `Showing ${shown.length} of ${neighbours.size} connections. All of them are listed below.` }),
  );
}

// --- start ------------------------------------------------------------------

$("search-form").addEventListener(
  "submit",
  guarded(async (event) => {
    event.preventDefault();
    const query = $("search").value.trim();
    if (query) await search(query);
  }),
);
$("trash-button").addEventListener("click", guarded(openTrash));
$("home-button").addEventListener("click", guarded(() => browse(null, null)));
$("map-button").addEventListener("click", guarded(openMap));
// Keys work only when nothing is being typed and no dialog is up.
document.addEventListener(
  "keydown",
  guarded(async (event) => {
    if (event.metaKey || event.ctrlKey || event.altKey || $("dialog").open) return;
    if (event.target.matches("input, textarea")) {
      if (event.key === "Escape") event.target.blur();
      return;
    }
    if (event.key === "/") {
      event.preventDefault();
      $("search").focus();
      return;
    }
    if (event.key === "Escape" && (state.view === "home" || state.view === "web")) closeDetail();
    if (event.key !== "j" && event.key !== "k") return;
    const items = [...document.querySelectorAll(".item[data-id]")];
    if (!items.length) return;
    const at = items.findIndex((item) => item.classList.contains("open"));
    const next = items[Math.min(items.length - 1, Math.max(0, at + (event.key === "j" ? 1 : -1)))];
    next.scrollIntoView({ block: "nearest" });
    await openDrawer(next.dataset.id);
  }),
);
$("graph-button").addEventListener("click", guarded(openWeb));
$("tab-web").addEventListener("click", guarded(openWeb));
$("tab-facts").addEventListener("click", guarded(() => openGraph()));
$("entity-form").addEventListener(
  "submit",
  guarded(async (event) => {
    event.preventDefault();
    const name = $("entity").value.trim();
    if (name) await openEntity(name);
  }),
);
$("prev").addEventListener("click", guarded(() => turnPage(-PAGE_SIZE)));
$("next").addEventListener("click", guarded(() => turnPage(PAGE_SIZE)));
$("bulk-move").addEventListener("click", guarded(() => moveDrawers([...state.selected])));
$("bulk-delete").addEventListener("click", guarded(() => deleteDrawers([...state.selected])));
$("bulk-clear").addEventListener("click", () => {
  state.selected.clear();
  for (const box of document.querySelectorAll(".item input")) box.checked = false;
  drawBulk();
});
window.addEventListener("beforeunload", (event) => state.dirty && event.preventDefault());

guarded(async () => {
  await useLaunchCode();
  const info = await api("info");
  state.readOnly = info.read_only;
  if (info.read_only) {
    $("banner").textContent = "This server is read-only. You can look, but not change anything.";
    $("banner").hidden = false;
  }
  await loadTree();
  await loadList();
})();
