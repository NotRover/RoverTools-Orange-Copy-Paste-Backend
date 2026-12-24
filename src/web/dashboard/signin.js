// Google, then a code from an authenticator app. The first time, setting that app up.
//
// The sign-in is only kept once the code is accepted: the admin API refuses any other.

import { auth, fromGoogle, get, keep, session, signOut, toGoogle } from "./api.js";
import { button, field, h } from "./ui.js";

const place = (...content) => document.body.replaceChildren(h("div", { className: "signin" }, ...content));

function step({ title, about = [], fields, confirm, next, back }) {
  const problem = h("p", { className: "error", role: "alert", hidden: true });
  const go = h("button", { className: "main" }, confirm);
  place(h("form", {
    className: "stack",
    async onsubmit(event) {
      event.preventDefault();
      go.disabled = true;
      problem.hidden = true;
      try {
        await next(Object.fromEntries(new FormData(event.target)));
      } catch (error) {
        problem.textContent = error.code === "mfa_verification_failed"
          ? "That code is not right. Wait for the next one and try again." : error.message;
        problem.hidden = false;
        go.disabled = false;
      }
    },
  }, h("h1", {}, title), ...about, fields.map(field), problem,
  h("div", { className: "actions" }, go, button("Start again", back))));
  document.querySelector("input")?.focus();
}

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
    h("p", { className: "muted" }, "Only for the people who run this server. You need an allowed Google account and your authenticator app."),
    said, h("div", { className: "actions" }, go)));
}

/** Back from Google: ask for the code. False when this is not a return from Google. */
export async function resume(done) {
  let s;
  try {
    s = await fromGoogle();
    if (!s) return false;
    const factors = (s.user.factors ?? []).filter((f) => f.factor_type === "totp");
    const ready = factors.find((f) => f.status === "verified");
    if (ready) enterCode(s.access_token, ready.id, done);
    else {
      // Left over from a setup that was not finished. Its key can no longer be shown.
      for (const f of factors) await auth("DELETE", `/factors/${f.id}`, { token: s.access_token });
      await setUp(s.access_token, done);
    }
  } catch (error) {
    signIn(done, error.message);
  }
  return true;
}

async function verify(token, factor, code) {
  const challenge = await auth("POST", `/factors/${factor}/challenge`, { token, body: {} });
  keep(await auth("POST", `/factors/${factor}/verify`, {
    token, body: { challenge_id: challenge.id, code: code.replace(/\s/g, "") },
  }));
}

const CODE = {
  name: "code", label: "6-digit code", inputMode: "numeric", autocomplete: "one-time-code",
  pattern: "[0-9 ]{6,7}", title: "Six digits",
};

function enterCode(token, factor, done) {
  step({
    title: "Enter your code",
    about: [h("p", { className: "muted" }, "Open your authenticator app and type the code it shows.")],
    fields: [CODE],
    confirm: "Continue",
    next: async ({ code }) => { await verify(token, factor, code); await done(); },
    back: () => signIn(done),
  });
}

async function setUp(token, done) {
  const factor = await auth("POST", "/factors", {
    token, body: { factor_type: "totp", friendly_name: "Admin dashboard", issuer: "Orange Copy Paste admin" },
  });
  step({
    title: "Set up two-factor sign-in",
    about: [
      h("p", { className: "muted" }, "Scan this with an authenticator app, then type the code it shows."),
      h("img", {
        className: "qr", alt: "QR code for your authenticator app",
        src: `data:image/svg+xml,${encodeURIComponent(factor.totp.qr_code)}`,
      }),
      h("p", { className: "small" }, "No camera? Type this key into the app: ", h("code", {}, factor.totp.secret)),
    ],
    fields: [CODE],
    confirm: "Turn on and continue",
    next: async ({ code }) => { await verify(token, factor.id, code); await done(); },
    back: () => signIn(done),
  });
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
