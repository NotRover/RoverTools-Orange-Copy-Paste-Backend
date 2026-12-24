// The frame around every screen: sign-in, navigation and which screen is open.

import { get, session, signOut } from "./api.js";
import { actionLog, trace } from "./log.js";
import { admins, audit, email, plans, settings } from "./manage.js";
import { notices, writeNotice } from "./notices.js";
import { docker, overview } from "./server.js";
import { notAdmin, resume, signIn } from "./signin.js";
import { button, h, head } from "./ui.js";
import { user, users } from "./users.js";

// path: [name in the menu, screen, seconds between refreshes]
const SCREENS = {
  overview: ["Overview", overview, 30],
  users: ["Users", users],
  notices: ["Notices", notices],
  docker: ["Docker", docker, 30],
  plans: ["Plans", plans],
  settings: ["Settings", settings],
  log: ["Sync log", actionLog],
  admins: ["Admins", admins],
  audit: ["Audit log", audit],
  email: ["Email", email],
};
const DETAIL = { users: user, notices: writeNotice, log: trace };

const RANK = { view: 1, support: 2, operate: 3 };
// Refusals that only a new sign-in can clear. The code is good for 12 hours.
const AGAIN = ["email_not_allowed", "google_required", "second_factor_required"];
let me = null;
let timer = null;
let turn = 0;

/** What a screen gets: who is asking, and a way to draw itself again. */
const context = () => ({ me, can: (role) => RANK[me.role] >= RANK[role], reload: open });

async function open({ quiet = false } = {}) {
  clearTimeout(timer);
  const mine = ++turn;
  const [path, id] = location.hash.replace(/^#\/?/, "").split("?")[0].split("/");
  const name = path in SCREENS ? path : "overview";
  const [title, list, seconds] = SCREENS[name];
  const main = document.querySelector("main");
  for (const link of document.querySelectorAll(".side a")) {
    link.toggleAttribute("aria-current", link.hash === `#/${name}`);
  }
  document.title = `${title} - Orange Copy Paste admin`;
  if (!quiet) main.replaceChildren(head(title), h("p", { className: "muted" }, "Loading"));
  let content;
  try {
    content = id ? await DETAIL[name](context(), decodeURIComponent(id)) : await list(context());
  } catch (error) {
    if (mine !== turn) return;
    if (!session()) return start();
    if (AGAIN.includes(error.code)) return signInAgain(error);
    content = [head(title), h("p", { className: "note error", role: "alert" }, error.message), h("p", { className: "more" }, button("Try again", () => open()))];
  }
  if (mine !== turn) return; // another screen was opened meanwhile
  main.replaceChildren(...[content].flat().filter(Boolean));
  if (seconds) timer = setTimeout(refresh, seconds * 1000);
}

function refresh() {
  // Not while nobody is looking, and not under a dialog or a pointer reading a chart.
  if (document.hidden || document.querySelector("dialog[open], .chart:hover")) timer = setTimeout(refresh, 5000);
  else open({ quiet: true });
}

async function signInAgain(error) {
  turn += 1; // drop whatever is still loading
  await signOut();
  signIn(start, error.message);
}

async function start() {
  clearTimeout(timer);
  turn += 1;
  if (!session()) return (await resume(start)) || signIn(start);
  try {
    me = await get("/admin/me");
  } catch (error) {
    if (!session()) return signIn(start);
    if (error.code === "not_an_admin") return notAdmin(start);
    if (AGAIN.includes(error.code)) return signInAgain(error);
    document.body.replaceChildren(h("div", { className: "signin" },
      h("p", { className: "note error", role: "alert" }, error.message),
      h("div", { className: "actions more" },
        button("Try again", start), button("Sign out", async () => { await signOut(); start(); }))));
    return;
  }
  document.body.replaceChildren(h("div", { className: "frame" },
    h("nav", { className: "side", ariaLabel: "Screens" },
      h("strong", {}, "Orange admin"),
      Object.entries(SCREENS).map(([path, [title]]) => h("a", { href: `#/${path}` }, title)),
      h("div", { className: "who small" },
        h("div", {}, me.name, h("span", { className: "muted" }, ` (${me.role})`)),
        button("Sign out", async () => { await signOut(); start(); }))),
    h("main", {})));
  await open();
}

addEventListener("hashchange", () => { if (document.querySelector("main")) open(); });
start();
