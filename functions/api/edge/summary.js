/* ============================================================
   /api/edge/summary —— 板端拉取网站每分钟流量摘要（Cloudflare Pages Functions + D1）
   ------------------------------------------------------------
   GET /api/edge/summary?since=<minute-bucket>
        Authorization: Bearer <TELEMETRY_TOKEN>
        返回 bucket 大于 since 的分钟聚合计数（最多 500 行）；不带 since 时
        返回最近 180 分钟。只包含计数，不包含 IP / UA / 路径等原始访问信息。
   需要的绑定 / 环境变量：
     DB               D1 database（兼容 STATS_DB / TELEMETRY_DB）
     TELEMETRY_TOKEN  Secret（与 /api/telemetry 共用）
   ============================================================ */
const enc = new TextEncoder();
const EDGE_SCHEMA_SQL = "CREATE TABLE IF NOT EXISTS edge_traffic_minute (bucket INTEGER PRIMARY KEY, hits INTEGER NOT NULL DEFAULT 0, views INTEGER NOT NULL DEFAULT 0, presence INTEGER NOT NULL DEFAULT 0, bots INTEGER NOT NULL DEFAULT 0, telemetry INTEGER NOT NULL DEFAULT 0)";
let edgeSchemaReady = false;

function json(data, status) {
  return new Response(JSON.stringify(data), {
    status: status || 200,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store'
    }
  });
}
function getDb(env) {
  return (env && (env.DB || env.STATS_DB || env.TELEMETRY_DB)) || null;
}
function timingSafeEqual(a, b) {
  const x = enc.encode(String(a)), y = enc.encode(String(b));
  const len = Math.max(x.length, y.length);
  let diff = x.length ^ y.length;
  for (let i = 0; i < len; i++) diff |= (x[i] || 0) ^ (y[i] || 0);
  return diff === 0;
}
async function ensureEdgeSchema(db) {
  if (edgeSchemaReady) return true;
  try {
    await db.prepare(EDGE_SCHEMA_SQL).run();
    edgeSchemaReady = true;
    return true;
  } catch (e) { return false; }
}

export async function onRequestGet({ env, request }) {
  const db = getDb(env);
  if (!db) return json({ ok: false, error: 'stats db not configured' }, 503);
  const want = String(env.TELEMETRY_TOKEN || env.TELEMETRY_SECRET || '');
  if (!want) return json({ ok: false, error: 'telemetry token not configured' }, 503);

  const auth = String(request.headers.get('Authorization') || '');
  const got = auth.toLowerCase().startsWith('bearer ')
    ? auth.slice(7).trim()
    : String(request.headers.get('X-Telemetry-Token') || '').trim();
  if (!got || !timingSafeEqual(got, want)) return json({ ok: false, error: 'unauthorized' }, 401);

  const now = Math.floor(Date.now() / 1000);
  const completeBefore = now - (now % 60);
  let since;
  let initial = false;
  try {
    const u = new URL(request.url);
    const raw = u.searchParams.get('since');
    if (raw == null || raw === '') {
      since = Math.floor((now - 180 * 60) / 60) * 60;
      initial = true;
    } else {
      const n = parseInt(raw, 10);
      if (!Number.isFinite(n) || n < 0) return json({ ok: false, error: 'bad since' }, 400);
      since = Math.floor(n / 60) * 60;
    }
  } catch (e) {
    since = Math.floor((now - 180 * 60) / 60) * 60;
    initial = true;
  }

  try {
    if (!(await ensureEdgeSchema(db))) return json({ ok: false, error: 'edge schema failed' }, 502);
    const res = await db.prepare(
      'SELECT bucket AS t, hits, views, presence, bots, telemetry FROM edge_traffic_minute WHERE bucket > ? AND bucket < ? ORDER BY bucket ASC LIMIT 500'
    ).bind(since, completeBefore).all();
    const rows = (res && res.results ? res.results : []).map((r) => ({
      t: Number(r.t) || 0,
      hits: Number(r.hits) || 0,
      views: Number(r.views) || 0,
      presence: Number(r.presence) || 0,
      bots: Number(r.bots) || 0,
      telemetry: Number(r.telemetry) || 0
    }));
    const cursor = rows.length ? rows[rows.length - 1].t : since;
    if (initial && Math.random() < 0.05) {
      try {
        await db.prepare('DELETE FROM edge_traffic_minute WHERE bucket < ?').bind(now - 30 * 86400).run();
      } catch (e) {}
    }
    return json({
      ok: true,
      now,
      cursor,
      initial,
      rows
    });
  } catch (e) {
    return json({ ok: false, error: 'edge summary query failed: ' + ((e && e.message) || e) }, 502);
  }
}

export function onRequest() {
  return json({ ok: false, error: 'method not allowed' }, 405);
}
