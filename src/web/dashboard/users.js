// Finding an account, and everything an admin can do to one.

import { api, get } from "./api.js";
import { actionTable } from "./log.js";
import { auditTable, LIMIT_NAMES, limitField, limitValue } from "./manage.js";
import { ask, button, bytes, day, dayEnd, facts, field, h, head, number, shown, table, when } from "./ui.js";

const PAGE = 50;

function status(u) {
  if (u.delete_after) return h("span", { className: "bad" }, `being deleted, ${when(u.delete_after)}`);
  if (u.suspended) return h("span", { className: "warn" }, "suspended");
  return "active";
}

const called = (u) => u.email || u.display_name || u.id;

export async function users() {
  const results = h("div", {});
  let turn = 0;
  async function show(search, offset) {
    const mine = ++turn;
    const page = await get("/admin/users", { search, offset, limit: PAGE });
    if (mine !== turn) return;
    const move = (label, to) => button(label, () => show(search, to).catch(fail));
    results.replaceChildren(
      table(["Account", "Plan", "State", ["Items", "num"], ["Files", "num"], ["Devices", "num"], "Joined"],
        page.users.map((u) => [
          h("a", { href: `#/users/${u.id}` }, called(u)), u.plan, status(u), number(u.items), bytes(u.storage_bytes),
          number(u.devices), when(u.created_at),
        ]), search ? "No account matches. Search by email, name, account id or device id." : "Nobody has signed up yet."),
      h("div", { className: "actions more" },
        h("span", { className: "muted" }, `${number(page.total)} in total`),
        offset > 0 && move("Previous", offset - PAGE),
        offset + PAGE < page.total && move("Next", offset + PAGE)));
  }
  const fail = (error) => results.replaceChildren(h("p", { className: "note error", role: "alert" }, error.message));
  await show("", 0);
  return [
    head("Users"),
    h("form", {
      className: "filters",
      onsubmit(event) {
        event.preventDefault();
        show(new FormData(event.target).get("search").trim(), 0).catch(fail);
      },
    }, field({ name: "search", label: "Email, name, account id or device id", type: "search", optional: true }),
    h("div", {}, h("button", {}, "Search"))),
    results,
  ];
}

export async function user({ can, reload }, id) {
  const u = await get(`/admin/users/${id}`);
  const path = `/admin/users/${id}`;
  const change = (options) => () => ask({ ...options, save: async (values) => { await options.save(values); await reload(); } });
  const actions = [];

  if (can("support")) {
    actions.push(u.suspended
      ? button("Restore", change({
        title: `Restore ${called(u)}`, about: "They can sign in and sync again.", confirm: "Restore",
        save: (v) => api("POST", `${path}/restore`, v),
      }))
      : button("Suspend", change({
        title: `Suspend ${called(u)}`, about: "Their devices are cut off now, and they cannot sign in until you restore the account. Nothing is deleted.",
        confirm: "Suspend", danger: true, save: (v) => api("POST", `${path}/suspend`, v),
      })));
    actions.push(button("Sign out everywhere", change({
      title: `Sign out ${called(u)}`, about: "Every device signs out now and needs the password again.", confirm: "Sign out", danger: true,
      save: (v) => api("POST", `${path}/sign-out`, v),
    })));
    if (u.email && u.email_confirmed !== true) {
      actions.push(button("Resend confirmation", change({
        title: "Resend the confirmation email", about: `Supabase sends it to ${u.email}.`, confirm: "Resend", reason: false,
        save: () => api("POST", `${path}/resend-confirmation`),
      })));
    }
  }
  if (can("operate")) {
    actions.push(button("Send a notice", () => { location.hash = `#/notices/${u.id}`; }));
    actions.push(button("Change plan", async () => {
      const plans = await get("/admin/plans");
      change({
        title: "Change plan", confirm: "Change plan",
        fields: [
          { name: "plan", label: "Plan", value: u.plan, options: plans.map((p) => [p.key, p.name]) },
          { name: "until", label: "Last day", type: "date", value: day(u.plan_until), optional: true, hint: "Empty means it does not end." },
        ],
        save: (v) => api("PUT", `${path}/plan`, { ...v, until: dayEnd(v.until) }),
      })();
    }));
    actions.push(u.delete_after
      ? button("Cancel deletion", change({
        title: "Cancel the deletion", about: "The account opens again and nothing is lost.", confirm: "Keep the account",
        save: (v) => api("POST", `${path}/deletion/cancel`, v),
      }))
      : button("Delete account", async () => {
        const gone = await get(`${path}/deletion`);
        change({
          title: `Delete ${called(u)}`, confirm: "Delete account", danger: true,
          about: [
            "The account closes now. It is erased for good after the waiting period, and you can cancel until then.",
            `This erases ${number(gone.items)} items and closes ${number(gone.spaces_closed)} groups they own, which ${number(gone.members_affected)} other people use.`,
          ],
          fields: [{ name: "typed", label: `Type ${called(u)} to confirm`, autocomplete: "off" }],
          save: ({ typed, reason }) => {
            if (typed !== called(u)) throw new Error("That does not match the account.");
            return api("POST", `${path}/deletion`, { reason });
          },
        })();
      }, "danger"));
  }

  const limit = (l) => [
    can("support") && button("Change", change({
      title: LIMIT_NAMES[l.key] ?? l.key, about: "For this account only. It wins over the plan.", confirm: "Change limit",
      fields: [
        limitField(l.key, l.value),
        { name: "expires", label: "Last day", type: "date", value: day(l.expires_at), optional: true, hint: "Empty means it does not end." },
      ],
      save: (v) => api("PUT", `${path}/limits/${l.key}`, {
        value: limitValue(l.key, v[l.key]), expires_at: dayEnd(v.expires), reason: v.reason,
      }),
    })),
    can("support") && l.source === "account" && button("Remove", change({
      title: "Remove this account's own limit", about: "The limit of their plan applies again.", confirm: "Remove limit",
      save: (v) => api("POST", `${path}/limits/${l.key}/clear`, v),
    })),
  ];

  return [
    head(called(u), ...actions),
    facts([
      ["Account id", h("code", {}, u.id)],
      ["Name", u.display_name || "none"],
      ["Email", u.email ? `${u.email} (${u.email_confirmed == null ? "Supabase did not say if it is confirmed" : u.email_confirmed ? "confirmed" : "not confirmed"})` : "none"],
      ["State", u.suspended_reason ? h("span", {}, status(u), `: ${u.suspended_reason}`) : status(u)],
      ["Plan", `${u.plan_name}${u.plan_until ? `, until ${when(u.plan_until)}` : ""}${u.plan_in_grace ? ", ended and in its grace period" : ""}`],
      ["Items", number(u.items)],
      ["File storage", bytes(u.storage_bytes)],
      ["Joined", when(u.created_at)],
      ["Last sync", when(u.last_sync_at)],
    ]),
    h("h2", {}, "Limits"),
    table(["Limit", ["Value", "num"], "From", ""], u.limits.map((l) => [
      LIMIT_NAMES[l.key] ?? l.key, shown(l.key, l.value),
      l.source === "account" ? `this account: ${l.reason}${l.expires_at ? ` (until ${when(l.expires_at)})` : ""}` : l.source,
      h("div", { className: "actions" }, limit(l)),
    ])),
    h("h2", {}, "Devices"),
    table(["Device", "System", "App", "State", "Last seen", ""], u.device_list.map((d) => [
      d.device_name || "no name", d.platform, d.app_version || "unknown",
      d.revoked ? h("span", { className: "muted" }, "signed out") : d.online ? h("span", { className: "good" }, "online") : "offline",
      when(d.last_seen_at),
      h("div", { className: "actions" }, can("support") && !d.revoked && button("Sign out", change({
        title: `Sign out ${d.device_name || "this device"}`, about: "It signs out now and needs the password again.", confirm: "Sign out", danger: true,
        save: (v) => api("POST", `${path}/sign-out`, { ...v, device_id: d.id }),
      }))),
    ]), "No devices."),
    h("h2", {}, "Recent refusals"),
    actionTable(u.recent_refusals, "The server has not refused anything from this account lately."),
    h("p", { className: "more" }, h("a", { href: `#/log?user_id=${u.id}` }, "Everything this account did in the sync log")),
    h("h2", {}, "What admins did"),
    auditTable(u.admin_history),
  ];
}
