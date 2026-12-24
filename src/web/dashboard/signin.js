// Signing in with Google. The admin API decides who may come in.

import { fromGoogle, get, keep, session, signOut, toGoogle } from "./api.js";
import { button, h } from "./ui.js";

const place = (...content) => document.body.replaceChildren(h("div", { className: "signin" }, ...content));

/** `problem` is why the last try ended here, if it did. */
export function signIn(done, problem) {
  const said = h("p", { className: "error", role: "alert", hidden: !problem }, problem ?? "");
  const go = button("Sign in with Google", async () => {
    go.disabled = true;
    try {
      await toGoogle();
    } catch (error) {
      said.textContent = error.message;
      said.hidden = false;
      go.disabled = false;
    }
  }, "main");
  place(h("form", { className: "stack" },
    h("h1", {}, "Orange Copy Paste admin"),
    h("p", { className: "muted" }, "Only for the people who run this server. You need an allowed Google account."),
    said, h("div", { className: "actions" }, go)));
}

/** Back from Google. False when this is not a return from Google. */
export async function resume(done) {
  try {
    const s = await fromGoogle();
    if (!s) return false;
    keep(s);
  } catch (error) {
    signIn(done, error.message);
    return true;
  }
  await done();
  return true;
}

/** Signed in, but nobody has made this account an admin yet. */
export function notAdmin(done) {
  // The middle part of the token, which holds the account id. Shown, never trusted.
  const body = session().access.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
  const id = JSON.parse(atob(body)).sub;
  place(h("div", { className: "note" },
    h("h1", {}, "This account is not an admin yet"),
    h("p", {}, "To make it the first admin, run this on the server, in the folder the backend runs from:"),
    h("p", {}, h("code", {}, `docker compose -f docker-compose.prod.yml exec api python -m src.admin.grant ${id} operate "Your Name"`)),
    h("p", {}, "If there is already an admin, they can add you on the Admins screen with this account id: ", h("code", {}, id)),
    h("div", { className: "actions more" },
      button("Check again", async () => { await get("/admin/me").then(done, () => done()); }, "main"),
      button("Sign out", async () => { await signOut(); signIn(done); }))));
}
