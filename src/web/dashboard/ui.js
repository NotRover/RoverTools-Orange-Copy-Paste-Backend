// The pieces every screen is built from. Text always goes in as text, never as HTML,
// because names and reasons come from other people.

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value == null || value === false) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key in el) el[key] = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  el.append(...children.flat().filter((c) => c != null && c !== false));
  return el;
}

function svg(tag, attributes, ...children) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attributes)) el.setAttribute(key, value);
  el.append(...children);
  return el;
}

// ── Numbers and times ───────────────────────────────────────────────────────

export const number = (n) => n.toLocaleString();

export function bytes(n) {
  const units = ["bytes", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
  return `${n.toLocaleString(undefined, { maximumFractionDigits: n < 10 && i ? 1 : 0 })} ${units[i]}`;
}

export const when = (ms) => (ms ? new Date(ms).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "never");

export function age(seconds) {
  for (const [name, size] of [["day", 86400], ["hour", 3600], ["minute", 60]]) {
    const n = Math.floor(seconds / size);
    if (n) return `${n} ${name}${n === 1 ? "" : "s"}`;
  }
  return "under a minute";
}

export const since = (ms) => age((Date.now() - ms) / 1000);

/** A limit or setting as a person reads it. */
export function shown(key, value) {
  if (value === true) return "on";
  if (value === false) return "off";
  if (value === "") return "any";
  if (typeof value !== "number") return String(value);
  return key.endsWith("_bytes") ? bytes(value) : number(value);
}

// ── Blocks ──────────────────────────────────────────────────────────────────

export const card = (label, value, ...rest) =>
  h("div", { className: "card" }, h("div", { className: "muted small" }, label), h("div", { className: "value" }, value), ...rest);

export const head = (title, ...actions) =>
  h("div", { className: "head" }, h("h1", {}, title), h("div", { className: "actions" }, ...actions));

/** `columns`: a heading, or [heading, "num"] to line numbers up on the right. */
export function table(columns, rows, empty) {
  if (!rows.length) return h("p", { className: "note muted" }, empty);
  const kinds = columns.map((c) => (Array.isArray(c) ? c : [c, ""]));
  return h("div", { className: "scroll" }, h("table", {},
    h("thead", {}, h("tr", {}, kinds.map(([name, kind]) => h("th", { className: kind }, name)))),
    h("tbody", {}, rows.map((row) => h("tr", {}, row.map((cell, i) => h("td", { className: kinds[i][1] }, cell ?? "")))))));
}

export const facts = (pairs) =>
  h("dl", { className: "note" }, pairs.flatMap(([name, value]) => [h("dt", {}, name), h("dd", {}, value ?? "")]));

export const button = (label, onclick, className = "") => h("button", { type: "button", className, onclick }, label);

/** Pages through a list: `load(before)` returns { rows, next }. */
export function pages(columns, load, empty) {
  const box = h("div", {});
  const all = [];
  async function more(before) {
    const { rows, next } = await load(before);
    all.push(...rows);
    const button = next && h("button", { className: "more", onclick: () => run(button, () => more(next)) }, "Load more");
    box.replaceChildren(table(columns, all, empty), ...(button ? [button] : []));
  }
  return more(null).then(() => box);
}

async function run(control, work) {
  control.disabled = true;
  try {
    await work();
  } catch (error) {
    control.after(h("p", { className: "error", role: "alert" }, error.message));
    control.remove();
  }
}

// ── Charts ──────────────────────────────────────────────────────────────────

/** Percent in use over time. `points` are [ms, percent], oldest first. */
export function chart(name, points) {
  if (points.length < 2) return h("p", { className: "muted small" }, "The chart starts after a few minutes.");
  const first = points[0][0], last = points.at(-1)[0];
  const x = (at) => (100 * (at - first)) / (last - first);
  // A gap, such as a deploy, is a gap in the line and not a straight line across it.
  const path = points.map(([at, v], i) =>
    `${i && at - points[i - 1][0] < 200_000 ? "L" : "M"}${x(at).toFixed(2)} ${(100 - v).toFixed(1)}`).join("");
  const cursor = svg("line", { class: "cursor", y1: 0, y2: 100, visibility: "hidden" });
  const tip = h("div", { className: "tip", hidden: true });
  const time = (ms) => new Date(ms).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  const values = points.map((p) => p[1]);
  const drawing = svg("svg", {
    viewBox: "0 0 100 100", preserveAspectRatio: "none", role: "img",
    "aria-label": `${name}: ${values.at(-1)}% now, from ${Math.min(...values)}% to ${Math.max(...values)}% since ${time(first)}`,
  },
  ...[0, 50, 100].map((y) => svg("line", { class: "grid", x1: 0, x2: 100, y1: y, y2: y })),
  svg("path", { class: "path", d: path }), cursor);
  const box = h("div", {
    className: "chart",
    onpointermove(event) {
      const area = drawing.getBoundingClientRect();
      const at = first + ((event.clientX - area.left) / area.width) * (last - first);
      const near = points.reduce((a, b) => (Math.abs(b[0] - at) < Math.abs(a[0] - at) ? b : a));
      cursor.setAttribute("x1", x(near[0]));
      cursor.setAttribute("x2", x(near[0]));
      cursor.setAttribute("visibility", "visible");
      tip.hidden = false;
      tip.textContent = `${near[1]}% at ${time(near[0])}`;
      const left = (x(near[0]) / 100) * area.width;
      tip.style.left = `${Math.max(0, Math.min(left - tip.offsetWidth / 2, area.width - tip.offsetWidth))}px`;
    },
    onpointerleave() {
      tip.hidden = true;
      cursor.setAttribute("visibility", "hidden");
    },
  }, drawing, tip);
  return h("div", {}, box, h("div", { className: "ends" }, h("span", {}, time(first)), h("span", {}, time(last))));
}

// ── Formatted text ──────────────────────────────────────────────────────────

const inline = (text) => text.split(/(\*\*[^*]+\*\*|\[[^\]]+\]\(https:\/\/[^\s)]+\))/).map((part) => {
  const link = part.match(/^\[([^\]]+)\]\((https:\/\/[^\s)]+)\)$/);
  if (link) return h("a", { href: link[2], target: "_blank", rel: "noopener noreferrer" }, link[1]);
  return part.startsWith("**") && part.endsWith("**") && part.length > 4 ? h("strong", {}, part.slice(2, -2)) : part;
});

/** A notice's details, as the app draws them (`FormattedText.tsx` there). */
export function formatted(text) {
  const box = h("div", { className: "formatted" });
  for (const line of text.split("\n").map((l) => l.trim()).filter(Boolean)) {
    if (/^#{1,6} /.test(line)) box.append(h("h3", {}, ...inline(line.replace(/^#+ /, ""))));
    else if (/^[-*] /.test(line)) {
      if (box.lastElementChild?.tagName !== "UL") box.append(h("ul", {}));
      box.lastElementChild.append(h("li", {}, ...inline(line.slice(2))));
    } else box.append(h("p", {}, ...inline(line)));
  }
  return box;
}

// ── Asking before a change ──────────────────────────────────────────────────

/** A field: { name, label, type, value, options, hint, optional, ... }. Extra keys go on the control. */
export function field({ name, label, type = "text", value = "", options, hint, optional, ...rest }) {
  const control = options
    ? h("select", { name, ...rest }, options.map(([v, text]) => h("option", { value: v, selected: v === value }, text)))
    : rest.rows ? h("textarea", { name, value, required: !optional, ...rest })
    : h("input", { name, type, value, required: !optional, ...rest });
  return h("label", {}, label, control, hint && h("span", { className: "muted small" }, hint));
}

/**
 * Opens a dialog and runs `save(values)` when it is confirmed. The dialog stays open and
 * says why if that fails. Everything that changes something goes through here, and asks
 * for a reason unless `reason` is false.
 */
export function ask({ title, about = [], fields = [], confirm, danger, reason = true, save }) {
  const problem = h("p", { className: "error", role: "alert", hidden: true });
  const go = h("button", { className: danger ? "danger" : "main" }, confirm);
  const dialog = h("dialog", { onclose: () => dialog.remove() },
    h("form", {
      className: "stack",
      async onsubmit(event) {
        event.preventDefault();
        go.disabled = true;
        problem.hidden = true;
        try {
          await save(Object.fromEntries([...new FormData(event.target)].map(([k, v]) => [k, v.trim()])));
          dialog.close();
        } catch (error) {
          problem.textContent = error.message;
          problem.hidden = false;
          go.disabled = false;
        }
      },
    },
    h("h2", {}, title),
    [about].flat().map((line) => (typeof line === "string" ? h("p", {}, line) : line)),
    fields.map(field),
    reason && field({
      name: "reason", label: "Reason", minLength: 3, maxLength: 500, autocomplete: "off",
      hint: "Saved in the audit log.",
    }),
    problem,
    h("div", { className: "actions" }, button("Cancel", () => dialog.close()), go)));
  document.body.append(dialog);
  dialog.showModal();
}

/** The end of a day picked in a date field, or null for an empty one. */
export const dayEnd = (value) => (value ? new Date(`${value}T23:59:59`).getTime() : null);
export const day = (ms) => (ms ? new Date(ms - new Date(ms).getTimezoneOffset() * 60_000).toISOString().slice(0, 10) : "");
