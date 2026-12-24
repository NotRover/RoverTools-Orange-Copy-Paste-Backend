// The sync log, and following one item to every device it reached.

import { get } from "./api.js";
import { bytes, facts, field, h, head, number, pages, table, when } from "./ui.js";

const COLUMNS = ["When", "Action", "Result", ["Size", "num"], "Account", "Item", ""];
const id = (value, href) => (value ? h(href ? "a" : "span", { className: "mono", title: value, ...(href && { href }) }, value.slice(0, 8)) : "");

const result = (a) => (a.result === "accepted"
  ? h("span", { className: "good" }, "accepted") : h("span", { className: "bad" }, `refused: ${a.reason ?? "no reason"}`));

const row = (a) => [
  when(a.at), `${a.action} ${a.entry_type}`, result(a), bytes(a.size_bytes), id(a.user_id, `#/users/${a.user_id}`), id(a.item_id),
  h("a", { href: `#/log/${a.trace_id}` }, "Follow"),
];

export const actionTable = (actions, empty) => table(COLUMNS, actions.map(row), empty);

const FILTERS = ["user_id", "device_id", "item_id", "trace_id", "result"];

export async function actionLog() {
  const asked = new URLSearchParams(location.hash.split("?")[1]);
  const query = Object.fromEntries(FILTERS.map((f) => [f, asked.get(f) ?? ""]));
  const uuid = { optional: true, pattern: "[0-9a-fA-F-]{36}", title: "A full id, 36 characters", autocomplete: "off" };
  const found = await pages(COLUMNS, async (before) => {
    const page = await get("/admin/actions", { ...query, before });
    return { rows: page.actions.map(row), next: page.next_before };
  }, "Nothing matches. The log only goes back as far as the trace_action_days setting.");
  return [
    head("Sync log"),
    h("form", {
      className: "filters",
      onsubmit(event) {
        event.preventDefault();
        const filled = [...new FormData(event.target)].map(([k, v]) => [k, v.trim()]).filter(([, v]) => v);
        location.hash = `#/log?${new URLSearchParams(filled)}`;
      },
    },
    field({ name: "user_id", label: "Account id", value: query.user_id, ...uuid }),
    field({ name: "device_id", label: "Device id", value: query.device_id, ...uuid }),
    field({ name: "item_id", label: "Item id", value: query.item_id, optional: true, maxLength: 36, autocomplete: "off" }),
    field({ name: "trace_id", label: "Trace id", value: query.trace_id, ...uuid }),
    field({ name: "result", label: "Result", value: query.result, options: [["", "any"], ["accepted", "accepted"], ["refused", "refused"]] }),
    h("div", {}, h("button", {}, "Search"))),
    found,
  ];
}

export async function trace(_, traceId) {
  const actions = await get(`/admin/traces/${traceId}`);
  return [
    head("Trace"),
    h("p", { className: "muted" }, "Trace ", h("code", {}, traceId)),
    actions.map(({ action: a, devices, others }) => [
      h("h2", {}, `${a.action} ${a.entry_type}, ${when(a.at)}`),
      facts([
        ["Result", result(a)],
        ["Account", h("a", { href: `#/users/${a.user_id}` }, h("code", {}, a.user_id))],
        ["Item", h("code", {}, a.item_id)],
        ["Sent by device", a.device_id ? h("code", {}, a.device_id) : "unknown"],
        ["Size", bytes(a.size_bytes)],
        ["Time to reach the server", a.ms == null ? "not reported" : `${number(a.ms)} ms`],
        ["Groups", a.space_ids.length ? a.space_ids.map((s) => h("div", {}, h("code", {}, s))) : "none"],
      ]),
      h("h2", {}, "Where it went"),
      table(["Device", "State", "Reason", ["Time", "num"]], devices.map((d) => [
        d.device_name || d.device_id, h("span", { className: { applied: "good", rejected: "bad" }[d.state] ?? "" }, d.state),
        d.reason ?? "", d.ms == null ? "-" : `${number(d.ms)} ms`,
      ]), "No devices to show. Devices added later or signed out since are left out."),
      others.reached > 0 && h("p", { className: "more" },
        `Other people's devices in its groups: reached ${others.reached}, saved on ${others.applied}, could not be used on ${others.rejected}.`),
    ]).flat(),
  ].flat();
}
