// Calling the admin API. Cloudflare Access signs you in before this page loads, and adds
// proof of that to every call, so the page has no sign-in of its own.

export class ApiError extends Error {
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

const SENTENCES = {
  access_required: "Cloudflare did not confirm your sign-in. Reload the page.",
  access_not_set_up: "Set CLOUDFLARE_ACCESS_TEAM and CLOUDFLARE_ACCESS_AUD in .env on the server, then deploy.",
  access_unreachable: "The server could not reach Cloudflare to check your sign-in. Try again in a minute.",
  email_not_allowed: "Your email is not in ADMIN_EMAILS in .env on the server.",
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
  let detail = body?.detail;
  // Cloudflare Access answers for us when its sign-in has run out.
  if (response.status === 401 && !detail) {
    throw new ApiError(0, "access_expired", "Your Cloudflare sign-in has ended. Reload the page to sign in again.");
  }
  // FastAPI lists every field it refused.
  if (Array.isArray(detail)) detail = detail.map((d) => `${d.loc.at(-1)}: ${d.msg}`).join(". ");
  let message = SENTENCES[detail] ?? detail ?? `The server answered ${response.status}.`;
  if (response.status === 429) message = "Too many requests. Wait a minute, or 15 minutes after refused ones.";
  throw new ApiError(response.status, detail, message);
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

/** The admin API, at `/internal/v1`. */
export function api(method, path, body) {
  return send(`/internal/v1${path}`, {
    method,
    headers: { ...OURS, "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
}

export const get = (path, query = {}) => {
  const filled = Object.entries(query).filter(([, v]) => v !== "" && v != null);
  return api("GET", filled.length ? `${path}?${new URLSearchParams(filled)}` : path);
};

/** Public, and the one call that does not count towards the admin limit. */
export const health = () => send("/internal/healthz", { headers: OURS });

/** Cloudflare's own sign-out for this address. */
export const signOut = () => location.assign("/cdn-cgi/access/logout");
