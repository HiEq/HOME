/* ============================================================
   /api/stats —— 网站总访问 / 近 15 分钟访客计数（Cloudflare Pages Functions + D1）
   ------------------------------------------------------------
   GET  /api/stats                只读总数与在线人数
   POST /api/stats {visitor,presence?}
        - 普通访问：总访问 +1，并刷新该访客的 last_seen
        - presence=true：只刷新在线状态（用于长时间停留的标签页心跳）
   访客 ID 是浏览器 localStorage 里的随机串，不含个人信息。
   需要的绑定：
     DB (D1 database，也兼容 STATS_DB / TELEMETRY_DB 变量名)
   表结构见 tools/d1-schema.sql
   ============================================================ */
/* 旧站使用 CountAPI（key: hieq-dieshot-site-views）的历史访问量，最终值为 27473。
   切换到 D1 后新库从 0 开始，这里把历史值加回去，避免页脚总数看起来倒退；
   D1 里只累计新版上线之后的访问。 */
const LEGACY_VIEWS = 27473;

/* 低频网站流量摘要（按分钟聚合），供板端 /api/edge/summary 拉取做异常推理。
   不保存 IP / UA / 路径等原始访问信息，只累计计数。 */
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

const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
  'Access-Control-Allow-Headers': 'Content-Type',
  'Access-Control-Max-Age': '86400'
};
function json(data, status) {
  return new Response(JSON.stringify(data), {
    status: status || 200,
    headers: Object.assign({
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store'
    }, CORS)
  });
}
function getDb(env) {
  return (env && (env.DB || env.STATS_DB || env.TELEMETRY_DB)) || null;
}
function isCrawler(request) {
  const ua = String(request.headers.get('User-Agent') || '');
  return /bot|crawl|spider|slurp|headless|phantom|puppeteer|playwright|python|okhttp|axios|curl\/|wget\/|postman|insomnia|go-http|libwww|feedfetcher|monitor/i.test(ua);
}
/* 简单的边缘内存限速：同一 IP 1.5 秒内只允许一次总访问 +1（在线心跳不受限） */
const lastHit = new Map();
function allowView(ip, now) {
  const last = lastHit.get(ip) || 0;
  if (now - last < 1500) return false;
  lastHit.set(ip, now);
  if (lastHit.size > 2000) {
    for (const [k, t] of lastHit) {
      if (now - t > 60000) lastHit.delete(k);
    }
  }
  return true;
}
async function readCounts(db, now) {
  const viewsRow = await db.prepare("SELECT value FROM site_stats WHERE key='views'").first();
  const onlineRow = await db.prepare('SELECT COUNT(*) AS c FROM site_visitors WHERE last_seen >= ?')
    .bind(now - 900).first();
  return {
    views: (Number(viewsRow && viewsRow.value) || 0) + LEGACY_VIEWS,
    online: Number(onlineRow && onlineRow.c) || 0
  };
}

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS });
}

export async function onRequestGet({ env }) {
  const db = getDb(env);
  if (!db) return json({ ok: false, error: 'stats db not configured' }, 503);
  try {
    const counts = await readCounts(db, Math.floor(Date.now() / 1000));
    return json({ ok: true, views: counts.views, online: counts.online });
  } catch (e) {
    return json({ ok: false, error: 'stats query failed: ' + ((e && e.message) || e) }, 502);
  }
}

export async function onRequestPost({ env, request }) {
  const db = getDb(env);
  if (!db) return json({ ok: false, error: 'stats db not configured' }, 503);

  let body = {};
  try { body = await request.json(); } catch (e) { return json({ ok: false, error: 'bad json' }, 400); }
  const visitor = String(body && body.visitor || '');
  if (!/^[A-Za-z0-9_-]{8,80}$/.test(visitor)) return json({ ok: false, error: 'bad visitor' }, 400);
  const presence = body && body.presence === true;
  const now = Math.floor(Date.now() / 1000);
  const bucket = now - (now % 60);

  try {
    const crawler = isCrawler(request);
    const edgeOk = await ensureEdgeSchema(db);
    if (crawler) {
      if (edgeOk) {
        try {
          await db.prepare(EDGE_UPSERT).bind(bucket, 1, 0, 0, 1, 0).run();
        } catch (e) {}
      }
      const counts = await readCounts(db, now);
      return json({ ok: true, views: counts.views, online: counts.online, skipped: true });
    }
    const ip = request.headers.get('CF-Connecting-IP') || 'unknown';
    const countView = !presence && allowView(ip, now);
    const stmts = [];
    if (countView) {
      stmts.push(db.prepare("INSERT INTO site_stats(key,value) VALUES('views',1) ON CONFLICT(key) DO UPDATE SET value=value+1"));
    }
    stmts.push(db.prepare('INSERT INTO site_visitors(id,last_seen) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET last_seen=excluded.last_seen').bind(visitor, now));
    if (edgeOk) {
      stmts.push(db.prepare(EDGE_UPSERT).bind(bucket, 1, countView ? 1 : 0, presence ? 1 : 0, 0, 0));
      if (Math.random() < 0.002) {
        stmts.push(db.prepare('DELETE FROM edge_traffic_minute WHERE bucket < ?').bind(now - 30 * 86400));
      }
    }
    if (stmts.length) await db.batch(stmts);
    if (Math.random() < 0.01) {
      await db.prepare('DELETE FROM site_visitors WHERE last_seen < ?').bind(now - 86400).run();
    }
    const counts = await readCounts(db, now);
    return json({ ok: true, views: counts.views, online: counts.online, skipped: false });
  } catch (e) {
    return json({ ok: false, error: 'stats update failed: ' + ((e && e.message) || e) }, 502);
  }
}

export function onRequest() {
  return json({ ok: false, error: 'method not allowed' }, 405);
}
