/* ============================================================
   /api/telemetry —— 开发板硬件遥测（Cloudflare Pages Functions + D1）
   ------------------------------------------------------------
   GET  /api/telemetry?limit=120   公开读取最新快照 + 历史（只读、无需登录）
   POST /api/telemetry             开发板推送遥测
        Authorization: Bearer <TELEMETRY_TOKEN>
        Body: 精简 JSON（见下）
   需要的绑定 / 环境变量：
     DB               D1 database（兼容 STATS_DB / TELEMETRY_DB）
     TELEMETRY_TOKEN  Secret（随机长串；板端推送脚本用同一个值）
   表结构见 tools/d1-schema.sql
   只保存白名单里的数值字段，不保存 IP、主机名、SSH 凭据等隐私信息。
   ============================================================ */
const CORS_GET = { 'Access-Control-Allow-Origin': '*' };
/* 设备遥测白名单：P2 硬件状态（NPU2 / VPU1 / HDMA / PS / XADC）。 */
const NUM_FIELDS = [
  'hw', 'leg', 'nid',
  'pl', 'nu', 'to', 'st', 'ws', 'irq', 'err', 'jobs',
  'cyc', 'feed', 'ab', 'wb', 'cb', 'rb', 'wr', 'di', 'dc',
  'f0', 'f1', 'thr1', 'pll', 'iopll',
  'cpu', 'cpuf', 'mem', 'memu', 'memt', 'temp', 'up',
  'vint', 'vaux', 'vbram', 'l1', 'l5', 'l15',
  'vid', 'vst', 'virq', 'vcyc', 'vin', 'vout', 'vjobs', 'verr', 'von',
  'did', 'dgs', 'dirq', 'ds0', 'ds1', 'dl0', 'dl1',
  'dd0', 'dd1', 'dc0', 'dc1', 'dsp0', 'dsp1', 'don'
];
const enc = new TextEncoder();

function json(data, status, cors) {
  return new Response(JSON.stringify(data), {
    status: status || 200,
    headers: Object.assign({
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store'
    }, cors ? CORS_GET : {})
  });
}
function getDb(env) {
  return (env && (env.DB || env.STATS_DB || env.TELEMETRY_DB)) || null;
}
const EDGE_UPSERT = "INSERT INTO edge_traffic_minute(bucket,hits,views,presence,bots,telemetry) VALUES(?,?,?,?,?,?) ON CONFLICT(bucket) DO UPDATE SET hits=hits+excluded.hits, views=views+excluded.views, presence=presence+excluded.presence, bots=bots+excluded.bots, telemetry=telemetry+excluded.telemetry";
let edgeSchemaReady = false;
async function ensureEdgeSchema(db) {
  if (edgeSchemaReady) return true;
  try {
    await db.prepare("CREATE TABLE IF NOT EXISTS edge_traffic_minute (bucket INTEGER PRIMARY KEY, hits INTEGER NOT NULL DEFAULT 0, views INTEGER NOT NULL DEFAULT 0, presence INTEGER NOT NULL DEFAULT 0, bots INTEGER NOT NULL DEFAULT 0, telemetry INTEGER NOT NULL DEFAULT 0)").run();
    edgeSchemaReady = true;
    return true;
  } catch (e) { return false; }
}
function timingSafeEqual(a, b) {
  const x = enc.encode(String(a)), y = enc.encode(String(b));
  const len = Math.max(x.length, y.length);
  let diff = x.length ^ y.length;
  for (let i = 0; i < len; i++) diff |= (x[i] || 0) ^ (y[i] || 0);
  return diff === 0;
}
function sanitizeTelemetry(body) {
  const out = {};
  for (const k of NUM_FIELDS) {
    if (!Object.prototype.hasOwnProperty.call(body, k)) continue;
    const v = body[k];
    if (v === null || v === '') { out[k] = null; continue; }
    const n = Number(v);
    if (Number.isFinite(n)) out[k] = Math.round(n * 1000) / 1000;
  }
  return out;
}

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS_GET });
}

export async function onRequestGet({ env, request }) {
  const db = getDb(env);
  if (!db) return json({ ok: false, error: 'telemetry db not configured' }, 503, true);
  let limit = 120;
  try {
    const u = new URL(request.url);
    const raw = parseInt(u.searchParams.get('limit') || '', 10);
    if (Number.isFinite(raw)) limit = Math.max(1, Math.min(240, raw));
  } catch (e) {}
  try {
    const res = await db.prepare('SELECT ts, data FROM telemetry ORDER BY ts DESC LIMIT ?').bind(limit).all();
    const list = (res && res.results ? res.results : []).slice().reverse().map((r) => {
      let d = {};
      try { d = JSON.parse(r.data) || {}; } catch (e) {}
      return Object.assign({ ts: Number(r.ts) || 0 }, d);
    });
    const latest = list.length ? list[list.length - 1] : null;
    return json({
      ok: true,
      serverNow: Math.floor(Date.now() / 1000),
      latest: latest,
      history: list
    }, 200, true);
  } catch (e) {
    return json({ ok: false, error: 'telemetry query failed: ' + ((e && e.message) || e) }, 502, true);
  }
}

export async function onRequestPost({ env, request }) {
  const db = getDb(env);
  if (!db) return json({ ok: false, error: 'telemetry db not configured' }, 503);
  const want = String(env.TELEMETRY_TOKEN || env.TELEMETRY_SECRET || '');
  if (!want) return json({ ok: false, error: 'telemetry token not configured' }, 503);

  const auth = String(request.headers.get('Authorization') || '');
  const got = auth.toLowerCase().startsWith('bearer ')
    ? auth.slice(7).trim()
    : String(request.headers.get('X-Telemetry-Token') || '').trim();
  if (!got || !timingSafeEqual(got, want)) return json({ ok: false, error: 'unauthorized' }, 401);

  let raw = '';
  try { raw = await request.text(); } catch (e) { return json({ ok: false, error: 'read failed' }, 400); }
  if (raw.length > 4096) return json({ ok: false, error: 'payload too large' }, 413);
  let body = null;
  try { body = JSON.parse(raw || '{}'); } catch (e) { return json({ ok: false, error: 'bad json' }, 400); }
  if (!body || typeof body !== 'object' || Array.isArray(body)) return json({ ok: false, error: 'bad payload' }, 400);
  const data = sanitizeTelemetry(body);
  if (!Object.keys(data).length) return json({ ok: false, error: 'no telemetry fields' }, 400);

  const now = Math.floor(Date.now() / 1000);
  try {
    await db.prepare('INSERT OR REPLACE INTO telemetry(ts, data) VALUES(?, ?)')
      .bind(now, JSON.stringify(data)).run();
    try {
      if (await ensureEdgeSchema(db)) {
        const bucket = now - (now % 60);
        await db.prepare(EDGE_UPSERT).bind(bucket, 0, 0, 0, 0, 1).run();
      }
    } catch (e) {}
    /* 偶尔清理 7 天前的历史，避免无限增长（约每 300 次推送清理一次） */
    if (Math.random() < 0.0035) {
      await db.prepare('DELETE FROM telemetry WHERE ts < ?').bind(now - 7 * 86400).run();
    }
    return json({ ok: true, ts: now, fields: Object.keys(data).length });
  } catch (e) {
    return json({ ok: false, error: 'telemetry store failed: ' + ((e && e.message) || e) }, 502);
  }
}

export function onRequest() {
  return json({ ok: false, error: 'method not allowed' }, 405);
}
