/**
 * booking-relay (Cloudflare Worker) — bridge between the GitHub Actions booking check and press-bot.
 *
 * Auth: a GitHub Actions OIDC token (RS256, verified against GitHub's JWKS) whose claims match
 *       GH_REPOSITORY + GH_REPOSITORY_ID + GH_REF and audience OIDC_AUDIENCE — so GitHub needs NO stored secret.
 *       The press-bot PUBLISH_SECRET is also accepted (admin / box use).
 * Routes:
 *   GET  /health
 *   POST /publish        -> forwards the JSON body to press-bot /publish (service binding PRESS) with PUBLISH_SECRET
 *   GET  /state/<key>    -> KV value (keys: state, wc_stale_ids)
 *   PUT  /state/<key>    -> validated write; previous value kept at <key>.prev; refuses a "state" that drops
 *                           more than 10% of counties (anti-wipe) unless X-Force: 1 with the admin secret.
 * Cron: watchdog every 5 min -> workflow_dispatch of booking-check.yml if it is idle (needs secret GH_DISPATCH_TOKEN).
 * Bindings: STATE_KV (KV booking-monitor-state), PRESS (service -> press-bot), PUBLISH_SECRET (secret),
 *           GH_REPOSITORY, GH_REPOSITORY_ID, GH_REF, OIDC_AUDIENCE (plain text).
 */
const GH_ISS = "https://token.actions.githubusercontent.com";
const STATE_KEYS = new Set(["state", "wc_stale_ids"]);
let jwksCache = null;
let jwksAt = 0;

function json(status, body) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json; charset=utf-8" } });
}

function timingSafeEqual(a, b) {
  const enc = new TextEncoder();
  const l = enc.encode(String(a ?? "")), r = enc.encode(String(b ?? ""));
  const n = Math.max(l.length, r.length);
  let d = l.length ^ r.length;
  for (let i = 0; i < n; i++) d |= (i < l.length ? l[i] : 0) ^ (i < r.length ? r[i] : 0);
  return d === 0;
}

function b64urlBytes(s) {
  s = s.replace(/-/g, "+").replace(/_/g, "/");
  while (s.length % 4) s += "=";
  const bin = atob(s);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}
const b64urlJson = (s) => JSON.parse(new TextDecoder().decode(b64urlBytes(s)));

async function jwks(force) {
  if (!force && jwksCache && Date.now() - jwksAt < 3600_000) return jwksCache;
  const r = await fetch(`${GH_ISS}/.well-known/jwks`, { cf: { cacheTtl: 600 } });
  if (!r.ok) throw new Error(`jwks HTTP ${r.status}`);
  jwksCache = (await r.json()).keys || [];
  jwksAt = Date.now();
  return jwksCache;
}

async function verifyGithubOidc(token, env) {
  const parts = token.split(".");
  if (parts.length !== 3) return { ok: false, why: "not a JWT" };
  let header, claims;
  try { header = b64urlJson(parts[0]); claims = b64urlJson(parts[1]); } catch { return { ok: false, why: "bad JWT encoding" }; }
  if (header.alg !== "RS256") return { ok: false, why: "alg" };
  let keys = await jwks(false);
  let jwk = keys.find((k) => k.kid === header.kid);
  if (!jwk) { keys = await jwks(true); jwk = keys.find((k) => k.kid === header.kid); }
  if (!jwk) return { ok: false, why: "unknown kid" };
  const key = await crypto.subtle.importKey("jwk", { kty: jwk.kty, n: jwk.n, e: jwk.e, alg: "RS256", ext: true },
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["verify"]);
  const valid = await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, b64urlBytes(parts[2]),
    new TextEncoder().encode(`${parts[0]}.${parts[1]}`));
  if (!valid) return { ok: false, why: "signature" };
  const now = Math.floor(Date.now() / 1000);
  const aud = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
  if (claims.iss !== GH_ISS) return { ok: false, why: "iss" };
  if (!aud.includes(env.OIDC_AUDIENCE)) return { ok: false, why: "aud" };
  if (typeof claims.exp !== "number" || claims.exp < now - 30) return { ok: false, why: "expired" };
  if (typeof claims.nbf === "number" && claims.nbf > now + 60) return { ok: false, why: "nbf" };
  if (claims.repository !== env.GH_REPOSITORY) return { ok: false, why: "repository" };
  if (String(claims.repository_id) !== String(env.GH_REPOSITORY_ID)) return { ok: false, why: "repository_id" };
  if (claims.ref !== env.GH_REF) return { ok: false, why: "ref" };
  return { ok: true, who: `gha:${claims.repository}@${claims.ref}#${claims.run_id || "?"}` };
}

async function authorize(request, env) {
  const m = (request.headers.get("Authorization") || "").match(/^Bearer\s+(.+)$/i);
  const token = m ? m[1].trim() : "";
  if (!token) return { ok: false, admin: false, why: "missing bearer" };
  if (env.PUBLISH_SECRET && timingSafeEqual(token, env.PUBLISH_SECRET)) return { ok: true, admin: true, who: "admin" };
  if (token.split(".").length === 3) {
    try { return { ...(await verifyGithubOidc(token, env)), admin: false }; } catch (e) { return { ok: false, admin: false, why: `oidc: ${e.message}` }; }
  }
  return { ok: false, admin: false, why: "bad token" };
}

async function handlePublish(request, env) {
  const body = await request.text();
  const r = await env.PRESS.fetch(new Request("https://press-bot/publish", {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${env.PUBLISH_SECRET}`, "User-Agent": "booking-relay/1.0" },
    body,
  }));
  return new Response(await r.text(), { status: r.status, headers: { "Content-Type": r.headers.get("Content-Type") || "application/json" } });
}

async function handleState(request, env, key, auth) {
  if (!STATE_KEYS.has(key)) return json(404, { ok: false, error: "unknown state key" });
  if (request.method === "GET") {
    const v = await env.STATE_KV.get(key, "text");
    if (v == null) return json(404, { ok: false, error: "no value" });
    return new Response(v, { headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" } });
  }
  if (request.method !== "PUT") return json(405, { ok: false, error: "method" });
  const text = await request.text();
  let parsed;
  try { parsed = JSON.parse(text); } catch { return json(400, { ok: false, error: "body is not JSON" }); }
  if (parsed === null || typeof parsed !== "object") return json(400, { ok: false, error: "body must be a JSON object/array" });
  const prev = await env.STATE_KV.get(key, "text");
  if (key === "state") {
    if (!parsed.counties || typeof parsed.counties !== "object") return json(400, { ok: false, error: "state.counties missing" });
    const n = Object.keys(parsed.counties).length;
    let before = 0;
    if (prev) { try { before = Object.keys(JSON.parse(prev).counties || {}).length; } catch { before = 0; } }
    const force = request.headers.get("X-Force") === "1" && auth.admin;
    if (!force && before && n < Math.floor(before * 0.9)) return json(409, { ok: false, error: `refusing: counties ${before} -> ${n}` });
  }
  if (prev) await env.STATE_KV.put(`${key}.prev`, prev);
  await env.STATE_KV.put(key, text, { metadata: { by: auth.who, at: new Date().toISOString(), bytes: text.length } });
  return json(200, { ok: true, key, bytes: text.length });
}

// ---- Watchdog: keeps the GitHub Actions booking check on a 30-minute beat -------------------------------
// GitHub's own `schedule:` cron is best-effort (hours late on quiet repos). This Cron Trigger (see wrangler.toml)
// re-dispatches booking-check.yml when nothing is queued/running and the last run began >= 28 min ago.
// Needs the Worker secret GH_DISPATCH_TOKEN (fine-grained PAT: this repo only, Actions: read+write). No secret => no-op.
const GH_API = "https://api.github.com";
async function watchdog(env) {
  if (!env.GH_DISPATCH_TOKEN) return { skipped: "no GH_DISPATCH_TOKEN secret" };
  const repo = env.GH_REPOSITORY, wf = "booking-check.yml";
  const h = { Authorization: `Bearer ${env.GH_DISPATCH_TOKEN}`, Accept: "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "booking-relay-watchdog" };
  const r = await fetch(`${GH_API}/repos/${repo}/actions/workflows/${wf}/runs?per_page=5`, { headers: h });
  if (!r.ok) return { error: `list runs HTTP ${r.status}` };
  const runs = (await r.json()).workflow_runs || [];
  if (runs.some((x) => x.status !== "completed")) return { skipped: "a run is queued or in progress" };
  const last = runs[0] && Date.parse(runs[0].created_at);
  if (last && Date.now() - last < 28 * 60_000) return { skipped: "last run is recent" };
  const d = await fetch(`${GH_API}/repos/${repo}/actions/workflows/${wf}/dispatches`, {
    method: "POST", headers: { ...h, "Content-Type": "application/json" },
    body: JSON.stringify({ ref: env.GH_REF.replace(/^refs\/heads\//, ""), inputs: { mode: "publish" } }),
  });
  return d.status === 204 ? { dispatched: true } : { error: `dispatch HTTP ${d.status}` };
}

export default {
  async scheduled(event, env, ctx) {
    try { console.log(JSON.stringify({ event: "watchdog", ...(await watchdog(env)) })); }
    catch (e) { console.log(JSON.stringify({ event: "watchdog", error: String(e && e.message || e) })); }
  },
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";
    if (path === "/" || path === "/health") return json(200, { ok: true, service: "booking-relay", version: 1 });
    const auth = await authorize(request, env);
    if (!auth.ok) return json(401, { ok: false, error: "unauthorized", why: auth.why });
    if (path === "/publish" && request.method === "POST") return handlePublish(request, env);
    const sm = path.match(/^\/state\/([\w.-]+)$/);
    if (sm) return handleState(request, env, sm[1], auth);
    return json(404, { ok: false, error: "not found" });
  },
};
