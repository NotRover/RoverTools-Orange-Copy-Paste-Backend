// The Overview and Docker screens.

import { get, health } from "./api.js";
import { age, bytes, card, chart, h, head, number, since, table } from "./ui.js";

/** A part that fails says so in its own place, and the rest of the page still shows. */
const part = (promise, draw) => promise.then(draw, (error) => {
  if (error.status === 401) throw error;
  return h("p", { className: "note muted" }, error.message);
});

const level = (percent) => (percent >= 90 ? "bad" : percent >= 80 ? "warn" : "");
const note = (...text) => h("div", { className: "muted small" }, ...text);

function meter(name, percent, detail, points) {
  const value = percent == null ? "-" : h("span", { className: level(percent) }, `${Math.round(percent)}%`);
  return card(name, value, note(detail), chart(name, points));
}

function server(s) {
  const points = (key) => s.history.map((p) => [p.at, p[key]]);
  const memory = (100 * s.memory_used) / s.memory_total;
  const disk = (100 * s.disk_used) / s.disk_total;
  const hourly = s.history.filter((_, i) => (s.history.length - 1 - i) % 60 === 0).reverse();
  return h("div", {},
    h("div", { className: "cards wide" },
      meter("CPU", s.cpu_percent, `${s.cpu_count} cores, all together`, points("cpu")),
      meter("Memory", memory, `${bytes(s.memory_used)} of ${bytes(s.memory_total)}`, points("memory")),
      meter("Disk", disk, `${bytes(s.disk_used)} of ${bytes(s.disk_total)}`, points("disk"))),
    h("div", { className: "cards more" },
      card("Load", s.load[0].toFixed(2), note(`${s.load[1].toFixed(2)} over 5 minutes, ${s.load[2].toFixed(2)} over 15`)),
      card("Swap", s.swap_total ? bytes(s.swap_used) : "none", note(s.swap_total ? `of ${bytes(s.swap_total)}` : "")),
      card("Up for", age(s.uptime_seconds))),
    h("details", {}, h("summary", {}, "Last 24 hours as a table"),
      table(["Time", ["CPU", "num"], ["Memory", "num"], ["Disk", "num"]],
        hourly.map((p) => [new Date(p.at).toLocaleString(), `${p.cpu}%`, `${p.memory}%`, `${p.disk}%`]), "No history yet.")));
}

const ms = (n) => (n == null ? "-" : n < 1000 ? `${n} ms` : `${(n / 1000).toFixed(1)} s`);

function sync(s) {
  const problems = [
    ...s.refused.map((r) => ["The server refused", r]), ...s.rejected.map((r) => ["A device could not use", r]),
  ].sort((a, b) => b[1].count - a[1].count);
  return h("div", {},
    h("div", { className: "cards" },
      card("Accepted", number(s.accepted)),
      card("Typical delivery", ms(s.apply_ms_p50), note(`95% are under ${ms(s.apply_ms_p95)}`)),
      card("Not confirmed", number(s.unconfirmed), note("sent, no answer from the device")),
      card("Live connections", number(s.live_connections))),
    problems.length > 0 && h("div", { className: "more" },
      table(["What happened", "Action", "Reason", ["Count", "num"]],
        problems.map(([what, r]) => [what, r.action, r.reason || "none given", number(r.count)]))));
}

export async function overview() {
  const [state, totals, machine, day] = await Promise.all([
    part(health(), (s) => card("Health", h("span", { className: s.status === "ok" ? "good" : "bad" }, s.status === "ok" ? "OK" : "Problem"),
      note(`Database ${s.db}, Redis ${s.redis}`))),
    part(get("/stats"), (s) => [
      card("Users", number(s.users_total), note(`${number(s.devices_online)} of ${number(s.devices_active)} devices online`)),
      card("Items", number(s.entries_total - s.entries_deleted), note(`and ${number(s.entries_deleted)} deleted, not yet cleared`)),
      card("File storage", bytes(s.storage_bytes_used), note(`${number(s.blobs_confirmed)} files`)),
    ]),
    part(get("/admin/server"), server),
    part(get("/admin/health/sync"), sync),
  ]);
  return [
    head("Overview"),
    h("div", { className: "cards" }, state, totals),
    h("h2", {}, "Server"), machine,
    h("h2", {}, "Sync, last 24 hours"), day,
  ];
}

export async function docker() {
  const { containers, images } = await get("/admin/docker");
  const state = (c) => {
    const fine = c.state === "running" && c.health !== "unhealthy";
    return h("span", { className: fine ? "good" : "bad" }, c.health ? `${c.state}, ${c.health}` : c.state);
  };
  return [
    head("Docker"),
    h("h2", {}, "Containers"),
    table(["Name", "Image", "State", ["Up for", "num"], ["Restarts", "num"], ["CPU", "num"], ["Memory", "num"]],
      containers.map((c) => [
        c.name, h("span", { className: "mono" }, c.image), state(c), c.started_at ? since(c.started_at) : "-", number(c.restarts),
        c.cpu_percent == null ? "-" : `${c.cpu_percent}%`, c.memory_bytes == null ? "-" : bytes(c.memory_bytes),
      ]), "There are no containers."),
    h("p", { className: "muted small more" }, "100% CPU is one whole core."),
    h("h2", {}, "Images"),
    table(["Tag", "Id", ["Size", "num"], ["Age", "num"], "In use"],
      images.map((i) => [
        h("span", { className: "mono" }, i.tags.join(", ") || "no tag"), h("span", { className: "mono" }, i.id),
        bytes(i.size_bytes), since(i.created_at), i.in_use ? "yes" : h("span", { className: "muted" }, "no"),
      ]), "There are no images."),
  ];
}
