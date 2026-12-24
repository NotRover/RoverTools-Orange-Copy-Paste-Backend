// Signing in with Supabase, and calling the admin API with that sign-in.
//
// The session is kept in sessionStorage: it survives a reload and ends with the tab.

const KEY = "admin-session";
const PKCE = "admin-sign-in";
let config = null;
let refreshing = null;

export class ApiError extends Error {
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

const SENTENCES = {
  google_required: "Sign in with Google.",
  email_not_allowed: "This email is not allowed here. The person who runs the server can add it to ADMIN_EMAILS.",
  not_an_admin: "This account is not an admin.",
  second_factor_required: "Sign in again. A sign-in lasts 12 hours.",
  role_too_low: "Your role does not allow this.",
  docker_not_set_up: "Container details are off on this server. Set DOCKER_API_URL to turn them on.",
  docker_unreachable: "Docker did not answer. Check that the dockerproxy container is running.",
  server_stats_unavailable: "Server figures need Linux, so there are none here.",
};

async function read(response) {
  const text = await response.text();
  let body = null;
  try {
    body = text ? JSON.parse(text) : null;
  } catch { /* a proxy's own error page */ }
  if (response.ok) return body;
  let detail = body?.detail ?? body?.msg ?? body?.message ?? body?.error_description;
  // Cloudflare Access answers for us when its own sign-in has run out. Ours says why.
  if (response.status === 401 && !detail) {
    throw new ApiError(0, "access_expired", "Your Cloudflare sign-in has ended. Reload the page to sign in again.");
  }
  // FastAPI lists every field it refused.
  if (Array.isArray(detail)) detail = detail.map((d) => `${d.loc.at(-1)}: ${d.msg}`).join(". ");
  const code = body?.error_code ?? detail;
  let message = SENTENCES[code] ?? detail ?? `The server answered ${response.status}.`;
  if (response.status === 429) message = "Too many requests. Wait a minute, or 15 minutes after failed sign-ins.";
  throw new ApiError(response.status, code, message);
}

async function send(url, options) {
  let response;
  try {
    response = await fetch(url, options);
  } catch {
    throw new ApiError(0, "offline", "Cannot reach the server. Check your connection and try again.");
  }
  return read(response);
}

// Makes Cloudflare Access answer a call with 401 when its sign-in has ended.
const OURS = { "X-Requested-With": "XMLHttpRequest" };

async function supabase() {
  config ??= await send("/.well-known/orange-copy-paste.json", { headers: OURS });
  return `${config.supabase_url.replace(/\/$/, "")}/auth/v1`;
}

/** Supabase's own API, at `/auth/v1`. */
export async function auth(method, path, { body, token } = {}) {
  const base = await supabase();
  const headers = { apikey: config.supabase_anon_key, "Content-Type": "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;
  return send(`${base}${path}`, {
    method, headers, body: body && JSON.stringify(body),
  });
}

const base64url = (raw) => btoa(String.fromCharCode(...new Uint8Array(raw))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");

/** Leaves for Google. It comes back with a one-time code that only this tab can use (PKCE). */
export async function toGoogle() {
  const base = await supabase();
  const secret = base64url(crypto.getRandomValues(new Uint8Array(32)));
  sessionStorage.setItem(PKCE, secret);
  const query = new URLSearchParams({
    provider: "google",
    redirect_to: location.origin + location.pathname,
    code_challenge: base64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(secret))),
    code_challenge_method: "s256",
    prompt: "select_account",
  });
  location.assign(`${base}/authorize?${query}`);
}

/** The session Google came back with, or null when this is not a return from Google. */
export async function fromGoogle() {
  const query = new URLSearchParams(location.search);
  const secret = sessionStorage.getItem(PKCE);
  sessionStorage.removeItem(PKCE);
  if (!query.has("code") && !query.has("error")) return null;
  history.replaceState(null, "", location.pathname); // the code works once; do not keep it
  if (query.has("error")) throw new ApiError(400, "google_failed", query.get("error_description") ?? "Google did not sign you in.");
  if (!secret) throw new ApiError(400, "google_failed", "That sign-in was started in another tab. Try again here.");
  return auth("POST", "/token?grant_type=pkce", { body: { auth_code: query.get("code"), code_verifier: secret } });
}

export function session() {
  return JSON.parse(sessionStorage.getItem(KEY) ?? "null");
}

export function keep(s) {
  sessionStorage.setItem(KEY, JSON.stringify({
    access: s.access_token, refresh: s.refresh_token, ends: Date.now() + s.expires_in * 1000,
  }));
}

export function forget() {
  sessionStorage.removeItem(KEY);
}

export async function signOut() {
  const s = session();
  forget();
  if (s) await auth("POST", "/logout?scope=local", { token: s.access }).catch(() => {});
}

/** A refresh token works once, so calls made together share one refresh. */
function renew(refresh) {
  refreshing ??= auth("POST", "/token?grant_type=refresh_token", { body: { refresh_token: refresh } })
    .then(keep)
    .catch((error) => {
      if (error.status >= 400 && error.status < 429) forget();
      throw error;
    })
    .finally(() => { refreshing = null; });
  return refreshing;
}

/** The admin API, at `/internal/v1`. */
export async function api(method, path, body) {
  if (session() && session().ends < Date.now() + 60_000) await renew(session().refresh);
  const s = session();
  if (!s) throw new ApiError(401, "signed_out", "Sign in again.");
  try {
    return await send(`/internal/v1${path}`, {
      method,
      headers: { ...OURS, Authorization: `Bearer ${s.access}`, "Content-Type": "application/json" },
      body: body && JSON.stringify(body),
    });
  } catch (error) {
    if (error.status === 401) forget();
    throw error;
  }
}

export const get = (path, query = {}) => {
  const filled = Object.entries(query).filter(([, v]) => v !== "" && v != null);
  return api("GET", filled.length ? `${path}?${new URLSearchParams(filled)}` : path);
};

/** Public, and the one call that does not count towards the admin limit. */
export const health = () => send("/internal/healthz", { headers: OURS });
