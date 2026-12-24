// Notices: what was sent, and writing a new one with a preview of how the app shows it.

import { api, get } from "./api.js";
import { ask, button, dayEnd, field, formatted, h, head, table, when } from "./ui.js";

const LEVELS = [
  ["normal", "Normal: a line under News in their notifications"],
  ["important", "Important: also a bar at the top until they close it"],
  ["critical", "Critical: also a pop-up they have to close"],
];
const levelOf = (n) => n.data.level ?? "normal";
const MAX_WIDTH = 1200;
const MAX_IMAGE_BYTES = 1024 * 1024; // the server's limit

export async function notices({ can, reload }) {
  const list = await get("/admin/announcements");
  const ended = (n) => n.expires_at && n.expires_at < Date.now();
  return [
    head("Notices", can("operate") && button("Write a notice", () => { location.hash = "#/notices/everyone"; }, "main")),
    table(["Notice", "Level", "To", "Sent", "Ends", ""], list.map((n) => [
      h("div", {}, h("strong", {}, n.title), n.body && h("div", { className: "muted" }, n.body)),
      levelOf(n),
      n.user_id ? h("a", { className: "mono", href: `#/users/${n.user_id}` }, n.user_id.slice(0, 8)) : "everyone",
      when(n.created_at),
      ended(n) ? h("span", { className: "muted" }, "ended") : n.expires_at ? when(n.expires_at) : "after 30 days",
      h("div", { className: "actions" }, can("operate") && button("Delete", () => ask({
        title: `Delete "${n.title}"`, confirm: "Delete notice", danger: true, reason: false,
        about: "Devices that have not received it yet never will. Devices that have it keep it, without its picture.",
        async save() { await api("DELETE", `/admin/announcements/${n.id}`); await reload(); },
      }), "danger")),
    ]), "No notices yet."),
  ];
}

/** Shrinks a picture to what the app can show, as a data URL. */
async function shrink(file) {
  const picture = new Image();
  picture.src = await new Promise((done, failed) => {
    const reader = new FileReader();
    reader.onload = () => done(reader.result);
    reader.onerror = failed;
    reader.readAsDataURL(file);
  });
  await picture.decode().catch(() => { throw new Error("That file is not a picture this browser can open."); });
  const scale = Math.min(1, MAX_WIDTH / picture.naturalWidth);
  const canvas = h("canvas", { width: Math.round(picture.naturalWidth * scale), height: Math.round(picture.naturalHeight * scale) });
  canvas.getContext("2d").drawImage(picture, 0, 0, canvas.width, canvas.height);
  const url = canvas.toDataURL("image/webp", 0.85);
  if (atob(url.split(",")[1]).length > MAX_IMAGE_BYTES) throw new Error("That picture is over 1 MB. Use a smaller one.");
  return url;
}

function preview(n, image) {
  const title = () => h("strong", {}, n.title || "Title");
  const full = h("div", { className: "opened" },
    image && h("img", { src: image, alt: "" }), h("h2", {}, n.title || "Title"),
    n.body && h("p", {}, n.body), formatted(n.details),
    h("div", { className: "actions" }, h("span", { className: "ok" }, n.level === "critical" ? "Got it" : "Close")));
  return [
    n.level === "important" && h("h2", {}, "Bar at the top"),
    n.level === "important" && h("div", { className: "bar" },
      h("span", {}, title(), ` ${n.body}`), h("span", { className: "link" }, "Read more")),
    h("h2", {}, "Under News"),
    h("div", { className: "note" }, title(), n.body && h("div", { className: "muted" }, n.body)),
    h("h2", {}, n.level === "critical" ? "Pop-up" : "When they open it"),
    full,
  ];
}

/** `to` is an account id, or "everyone". */
export async function writeNotice(_context, to) {
  const user = to === "everyone" ? null : await get(`/admin/users/${to}`);
  const name = user ? user.display_name || user.email || user.id : "everyone";
  let image = null;
  const shown = h("div", { className: "preview" });
  const problem = h("p", { className: "error", role: "alert", hidden: true });
  const values = () => Object.fromEntries([...new FormData(form)].filter(([k]) => k !== "picture").map(([k, v]) => [k, v.trim()]));
  const draw = () => shown.replaceChildren(...preview(values(), image).filter(Boolean));
  const say = (text) => { problem.textContent = text; problem.hidden = !text; };

  const form = h("form", {
    className: "stack",
    oninput: draw,
    onsubmit(event) {
      event.preventDefault();
      const n = values();
      const end = dayEnd(n.ends);
      if (end && end < Date.now()) return say("The last day has passed.");
      say("");
      ask({
        title: `Send to ${name}?`, confirm: "Send notice", reason: false,
        about: ["It goes out now. A device that has it keeps it, even if you delete it here."],
        async save() {
          await api("POST", "/admin/announcements", {
            title: n.title, body: n.body, level: n.level, details: n.details, user_id: user?.id ?? null,
            image: image?.split(",")[1] ?? null, ttl_ms: end && end - Date.now(),
          });
          location.hash = "#/notices";
        },
      });
    },
  },
  field({ name: "level", label: "Level", options: LEVELS, value: "normal" }),
  field({ name: "title", label: "Title", maxLength: 200, autocomplete: "off" }),
  field({ name: "body", label: "Short message", rows: 2, maxLength: 2000, optional: true, hint: "Shown in the list, the bar and the desktop notification." }),
  field({
    name: "details", label: "Details", rows: 9, maxLength: 10_000, optional: true,
    hint: "Shown when they open it. ## heading, - list, **bold**, [link](https://example.com)",
  }),
  field({
    name: "picture", label: "Picture", type: "file", accept: "image/png,image/jpeg,image/webp", optional: true,
    async onchange(event) {
      const [file] = event.target.files;
      say("");
      try {
        image = file ? await shrink(file) : null;
      } catch (error) {
        image = null;
        event.target.value = "";
        say(error.message);
      }
      draw();
    },
  }),
  field({ name: "ends", label: "Last day", type: "date", optional: true, hint: "Empty stops it after 30 days." }),
  problem,
  h("div", { className: "actions" }, h("button", { className: "main" }, "Send...")));
  draw();
  return [
    head(`Notice to ${name}`),
    h("div", { className: "compose" }, form, h("section", { ariaLabel: "Preview" }, h("p", { className: "muted small" }, "Preview. App versions up to 0.7.1 show only the title and the short message."), shown)),
  ];
}
