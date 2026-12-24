// Plans, settings, admins, the audit log and email.

import { api, get } from "./api.js";
import { ask, button, facts, field, h, head, number, pages, shown, table, when } from "./ui.js";

// ── Limits, shared with the Users screen ────────────────────────────────────

export const LIMIT_NAMES = {
  max_entries_per_user: "Items one account may keep",
  default_blob_quota_bytes: "File storage for one account",
};

const MB = 1024 * 1024;
const inMb = (key) => key.endsWith("_bytes");

/** Sizes are typed in MB. Everything else is a whole number. */
export const limitField = (key, value, extra = {}) => ({
  name: key, type: "number", label: `${LIMIT_NAMES[key] ?? key}${inMb(key) ? ", in MB" : ""}`,
  value: value == null ? "" : inMb(key) ? value / MB : value, step: inMb(key) ? "any" : 1, min: 0, ...extra,
});
export const limitValue = (key, typed) => (inMb(key) ? Math.round(Number(typed) * MB) : Number(typed));

const then = (reload, save) => async (values) => { await save(values); await reload(); };

// ── Plans ───────────────────────────────────────────────────────────────────

export async function plans({ can, reload }) {
  const [list, all] = await Promise.all([get("/admin/plans"), get("/admin/settings")]);
  const limits = all.filter((s) => s.per_account);
  const edit = (plan) => () => ask({
    title: plan ? `Change the ${plan.name} plan` : "Add a plan",
    about: plan ? `This changes the limits of ${number(plan.accounts)} accounts now.` : [],
    confirm: plan ? "Change plan" : "Add plan",
    fields: [
      !plan && {
        name: "key", label: "Key", maxLength: 32, pattern: "[a-z0-9\\-]+", title: "Lowercase letters, digits and hyphens",
        hint: "Lowercase letters, digits and hyphens. It cannot be changed later.",
      },
      { name: "name", label: "Name", value: plan?.name, maxLength: 64 },
      ...limits.map((s) => limitField(s.key, plan?.limits[s.key], {
        optional: true, hint: `Empty uses the server setting, now ${shown(s.key, s.value)}.`,
      })),
    ].filter(Boolean),
    save: then(reload, (v) => {
      if (!plan && list.some((p) => p.key === v.key)) throw new Error("There is already a plan with that key.");
      return api("PUT", `/admin/plans/${plan?.key ?? v.key}`, {
        name: v.name, reason: v.reason,
        limits: Object.fromEntries(limits.filter((s) => v[s.key] !== "").map((s) => [s.key, limitValue(s.key, v[s.key])])),
      });
    }),
  });
  return [
    head("Plans", can("operate") && button("Add a plan", edit(null), "main")),
    table(["Plan", "Key", ["Accounts", "num"], "Limits", ""], list.map((p) => [
      p.name, h("code", {}, p.key), number(p.accounts),
      Object.entries(p.limits).map(([k, v]) => h("div", {}, `${LIMIT_NAMES[k] ?? k}: ${shown(k, v)}`)).concat(
        Object.keys(p.limits).length ? [] : [h("span", { className: "muted" }, "the server settings")]),
      h("div", { className: "actions" }, can("operate") && button("Change", edit(p))),
    ]), "There are no plans."),
  ];
}

// ── Settings ────────────────────────────────────────────────────────────────

function settingField(s) {
  const base = { name: "value", label: s.about, value: String(s.value) };
  if (s.choices.length) return { ...base, options: s.choices.map((c) => [c, c]) };
  if (typeof s.value === "boolean") return { ...base, options: [["true", "on"], ["false", "off"]] };
  if (typeof s.value === "number") return { ...base, type: "number", min: s.low, max: s.high, step: 1, hint: `From ${number(s.low)} to ${number(s.high)}.` };
  return { ...base, optional: true, hint: "A version such as 1.4.0. Empty allows any." };
}

export async function settings({ can, reload }) {
  const list = await get("/admin/settings");
  const parse = (s, typed) => (typeof s.value === "boolean" ? typed === "true" : typeof s.value === "number" ? Number(typed) : typed);
  const put = (s, value, reason) => api("PUT", `/admin/settings/${s.key}`, { value, reason });
  return [
    head("Settings"),
    h("p", { className: "muted more" }, "A change applies at once. A locked setting is set in .env on the server and can only be changed there."),
    h("div", { className: "more" }, table(["Setting", ["Now", "num"], ["Default", "num"], ""], list.map((s) => [
      h("div", {}, s.about, h("div", { className: "muted mono" }, s.key)),
      h("span", { title: String(s.value) }, shown(s.key, s.value)), h("span", { className: "muted" }, shown(s.key, s.default)),
      s.locked ? h("span", { className: "muted" }, "locked") : h("div", { className: "actions" },
        can("operate") && button("Change", () => ask({
          title: s.key, confirm: "Change setting", fields: [settingField(s)],
          save: then(reload, (v) => put(s, parse(s, v.value), v.reason)),
        })),
        can("operate") && s.value !== s.default && button("Use default", () => ask({
          title: s.key, about: `${s.about}: back to ${shown(s.key, s.default)}.`, confirm: "Use default",
          save: then(reload, (v) => put(s, null, v.reason)),
        }))),
    ]))),
  ];
}

// ── Admins ──────────────────────────────────────────────────────────────────

const ROLES = [
  ["view", "view: look only"],
  ["support", "support: also help one account"],
  ["operate", "operate: also change plans, settings and admins, and delete accounts"],
];

export async function admins({ can, reload }) {
  const list = await get("/admin/admins");
  const edit = (a) => () => ask({
    title: a ? `Change ${a.name}` : "Add an admin", confirm: a ? "Change admin" : "Add admin",
    about: a ? [] : "First add their Google email to ADMIN_EMAILS in .env on the server. Then they sign in here once, and that screen shows their account id.",
    fields: [
      !a && { name: "id", label: "Account id", pattern: "[0-9a-fA-F\\-]{36}", title: "A full id, 36 characters", autocomplete: "off" },
      { name: "name", label: "Name", value: a?.name, maxLength: 128 },
      { name: "role", label: "Role", value: a?.role ?? "view", options: ROLES },
    ].filter(Boolean),
    save: then(reload, ({ id, ...v }) => {
      if (!a && list.some((other) => other.user_id === id.toLowerCase())) throw new Error("They are already an admin.");
      return api("PUT", `/admin/admins/${a?.user_id ?? id}`, v);
    }),
  });
  return [
    head("Admins", can("operate") && button("Add an admin", edit(null), "main")),
    table(["Name", "Role", "Account id", "Since", ""], list.map((a) => [
      a.name, a.role, h("code", {}, a.user_id), when(a.created_at),
      h("div", { className: "actions" }, can("operate") && [
        button("Change", edit(a)),
        button("Remove", () => ask({
          title: `Remove ${a.name}`, about: "They lose access to this dashboard now.", confirm: "Remove admin", danger: true,
          save: then(reload, (v) => api("POST", `/admin/admins/${a.user_id}/remove`, v)),
        }), "danger"),
      ]),
    ]), "There are no named admins."),
  ];
}

// ── Audit log ───────────────────────────────────────────────────────────────

const AUDIT = ["When", "Who", "What", "On", "Change", "Reason"];
const ACCOUNT = /^[0-9a-f-]{36}$/;

function difference({ before, after }) {
  const text = (v) => (v == null ? "nothing" : typeof v === "object" ? JSON.stringify(v)
    : v > 1e12 ? when(v) : String(v)); // only a time is that large
  return [...new Set([...Object.keys(before ?? {}), ...Object.keys(after ?? {})])]
    .filter((k) => text(before?.[k]) !== text(after?.[k]))
    .map((k) => h("div", { className: "mono" }, before ? `${k}: ${text(before[k])} to ${text(after?.[k])}` : `${k}: ${text(after[k])}`));
}

const auditRow = (r) => [
  when(r.at), r.actor, h("span", { className: "mono" }, r.action),
  r.target && (r.action.startsWith("user.") && ACCOUNT.test(r.target)
    ? h("a", { className: "mono", href: `#/users/${r.target}`, title: r.target }, r.target.slice(0, 8)) : h("code", {}, r.target)),
  h("div", {}, difference(r)), r.reason,
];

export const auditTable = (records) => table(AUDIT, records.map(auditRow), "Nothing yet.");

export async function audit() {
  const results = h("div", {});
  const show = async (query) => results.replaceChildren(await pages(AUDIT, async (before) => {
    const page = await get("/admin/audit", { ...query, before });
    return { rows: page.records.map(auditRow), next: page.next_before };
  }, "Nothing matches."));
  await show({});
  return [
    head("Audit log"),
    h("form", {
      className: "filters",
      onsubmit(event) {
        event.preventDefault();
        const query = Object.fromEntries([...new FormData(event.target)].map(([k, v]) => [k, v.trim()]));
        show(query).catch((error) => results.replaceChildren(h("p", { className: "note error", role: "alert" }, error.message)));
      },
    },
    field({ name: "actor_name", label: "Admin's name, in full", optional: true }),
    field({ name: "target", label: "Account id, setting or plan", optional: true, autocomplete: "off" }),
    h("div", {}, h("button", {}, "Search"))),
    results,
  ];
}

// ── Email ───────────────────────────────────────────────────────────────────

export async function email({ can }) {
  const e = await get("/admin/email");
  const outcome = h("p", { className: "more", role: "status" });
  return [
    head("Email", can("operate") && button("Send a test email", () => ask({
      title: "Send a test email", confirm: "Send", reason: false, fields: [{ name: "to", label: "To", type: "email" }],
      async save({ to }) {
        const r = await api("POST", "/admin/email/test", { to });
        if (!r.sent) throw new Error(`Not sent. ${r.error}`);
        outcome.textContent = `Sent to ${to}.`;
      },
    }), "main")),
    facts([
      ["State", e.configured ? h("span", { className: "good" }, "ready") : h("span", { className: "bad" }, "not set up")],
      ["Provider", e.provider],
      ["From", e.email_from],
      ...(e.provider === "smtp"
        ? [["Mail server", `${e.smtp_host}:${e.smtp_port}`], ["Login", e.smtp_credentials_set ? "set" : "missing"]]
        : [["Brevo key", e.brevo_api_key_set ? "set" : "missing"]]),
    ]),
    h("p", { className: "muted more" }, "This is for space invites. Supabase sends the sign-up and password emails."),
    outcome,
  ];
}
