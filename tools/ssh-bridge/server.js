#!/usr/bin/env node
/*
 * Local SSH-over-WebSocket bridge for the website.
 *
 *   node tools/ssh-bridge/server.js
 *   open http://127.0.0.1:8765/
 *
 * It serves the repo static files on 127.0.0.1:8765 (same-origin with the
 * WebSocket endpoint, avoiding HTTPS mixed-content issues) and exposes
 * /ssh?host=...&port=...&user=...&pass=...&cols=...&rows=...
 * which opens an SSH shell on the board and pipes it to the browser.
 * It also exposes /api/tf/status (POST JSON) and /api/tf/upload (POST raw
 * file body) to inspect /mnt/tf and stream uploads to the board over SFTP.
 * SSH and TF APIs only accept loopback Origin headers (local pages + CLI).
 *
 * Credentials are not hardcoded. Optional local config is read from
 * $HIEQ_BRIDGE_CONFIG or ~/.hieq/ssh-bridge.json (host, port, user, key).
 * The SSH private key defaults to ~/.ssh/hieq_board_ed25519 and can be
 * overridden with BOARD_KEY. Empty request fields fall back to this local
 * config. Env: BRIDGE_PORT=8765, BRIDGE_HOST=127.0.0.1, BOARD_HOST,
 * BOARD_PORT, BOARD_USER, BOARD_KEY.
 */
'use strict';
const http = require('http');
const fs = require('fs');
const os = require('os');
const path = require('path');
const url = require('url');
const { WebSocketServer } = require('ws');
const { Client } = require('ssh2');

const ROOT = path.resolve(__dirname, '..', '..');
const LISTEN_HOST = process.env.BRIDGE_HOST || '127.0.0.1';
const LISTEN_PORT = parseInt(process.env.BRIDGE_PORT || process.argv[2] || '8765', 10) || 8765;
function loadBridgeConfig() {
  const files = [];
  if (process.env.HIEQ_BRIDGE_CONFIG) files.push(process.env.HIEQ_BRIDGE_CONFIG);
  files.push(path.join(os.homedir(), '.hieq', 'ssh-bridge.json'));
  for (const fp of files) {
    try {
      if (!fs.existsSync(fp)) continue;
      const obj = JSON.parse(fs.readFileSync(fp, 'utf8'));
      if (obj && typeof obj === 'object') return obj;
    } catch (e) {
      console.error('[bridge] config read failed:', fp, e.message);
    }
  }
  return {};
}
const LOCAL_CFG = loadBridgeConfig();
const DEF_HOST = String(process.env.BOARD_HOST || LOCAL_CFG.host || '').trim();
const DEF_PORT = parseInt(process.env.BOARD_PORT || LOCAL_CFG.port || '22', 10) || 22;
const DEF_USER = String(process.env.BOARD_USER || LOCAL_CFG.user || '').trim();
const DEF_PASS = process.env.BOARD_PASS != null
  ? String(process.env.BOARD_PASS)
  : (LOCAL_CFG.pass != null ? String(LOCAL_CFG.pass) : '');
const KEY_FILE = String(process.env.BOARD_KEY || LOCAL_CFG.key || LOCAL_CFG.privateKey ||
  path.join(os.homedir(), '.ssh', 'hieq_board_ed25519')).trim();
let BOARD_KEY = null;
try {
  if (KEY_FILE && fs.existsSync(KEY_FILE)) BOARD_KEY = fs.readFileSync(KEY_FILE);
} catch (e) {
  console.error('[bridge] SSH key read failed:', KEY_FILE, e.message);
}
const posix = path.posix;
const TF_BASE = '/mnt/tf';
const FAT32_MAX_SIZE = 4 * 1024 * 1024 * 1024 - 1;

function isLoopbackOrigin(origin) {
  if (!origin) return true; // non-browser local clients (curl / tests)
  try {
    const u = new URL(origin);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
    const h = u.hostname;
    return h === '127.0.0.1' || h === 'localhost' || h === '::1' || h === '[::1]';
  } catch (e) { return false; }
}
function sendJson(res, status, obj) {
  if (!res || res.writableEnded || res.headersSent) return;
  const body = Buffer.from(JSON.stringify(obj));
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': body.length,
    'Cache-Control': 'no-store'
  });
  res.end(body);
}
function readJson(req, limit) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0, done = false;
    req.on('data', d => {
      if (done) return;
      size += d.length;
      if (size > limit) { done = true; reject(new Error('请求体过大')); return; }
      chunks.push(d);
    });
    req.on('end', () => {
      if (done) return; done = true;
      try {
        const txt = Buffer.concat(chunks).toString('utf8');
        resolve(txt ? JSON.parse(txt) : {});
      } catch (e) { reject(new Error('JSON 格式错误')); }
    });
    req.on('error', e => { if (done) return; done = true; reject(e); });
    req.on('aborted', () => { if (done) return; done = true; reject(new Error('请求已中断')); });
  });
}
function enrichSshError(err, cfg) {
  let msg = (err && err.message) || String(err || 'SSH 连接失败');
  if (/All configured authentication methods failed/i.test(msg)) msg = 'SSH 认证失败（用户名或密码错误）';
  else if (/ENOTFOUND|getaddrinfo/i.test(msg)) msg = '无法解析主机名 ' + cfg.host;
  else if (/ECONNREFUSED|ETIMEDOUT|EHOSTUNREACH|ENETUNREACH|Timed out|timed out/i.test(msg)) {
    msg = '无法连接板子 SSH（' + cfg.host + ':' + cfg.port + '）：' + msg;
  }
  const e = new Error(msg);
  e.cause = err;
  return e;
}
function firstNonEmpty() {
  for (let i = 0; i < arguments.length; i++) {
    const v = arguments[i];
    if (v != null && String(v).trim() !== '') return String(v).trim();
  }
  return '';
}
function sshCfgFrom(src) {
  const o = src || {};
  const password = (o.pass != null && String(o.pass) !== '') ? String(o.pass)
    : ((o.password != null && String(o.password) !== '') ? String(o.password) : DEF_PASS);
  return {
    host: firstNonEmpty(o.host, DEF_HOST),
    port: clampInt(o.port, DEF_PORT, 1, 65535),
    username: firstNonEmpty(o.user, o.username, DEF_USER),
    password,
    privateKey: BOARD_KEY || undefined
  };
}
function assertSshCfg(cfg) {
  if (!cfg.host) throw new Error('未配置 SSH 地址（请在 ~/.hieq/ssh-bridge.json 配置）');
  if (!cfg.username) throw new Error('未配置 SSH 用户（请在 ~/.hieq/ssh-bridge.json 配置）');
  if (!cfg.privateKey && !cfg.password) throw new Error('未配置 SSH 密钥或密码');
}
function openBoard(cfg) {
  return new Promise((resolve, reject) => {
    const conn = new Client();
    let settled = false;
    const fail = (err) => { if (settled) return; settled = true; reject(enrichSshError(err, cfg)); };
    try { assertSshCfg(cfg); } catch (e) { fail(e); return; }
    conn.on('ready', () => {
      if (settled) return;
      settled = true;
      resolve(conn);
    });
    conn.on('keyboard-interactive', (name, instr, lang, prompts, finish) => {
      try { finish((prompts || []).map(() => cfg.password)); } catch (e) {}
    });
    conn.on('error', (err) => { fail(err); });
    try {
      const opts = {
        host: cfg.host, port: cfg.port, username: cfg.username,
        tryKeyboard: true, readyTimeout: 10000, keepaliveInterval: 15000, keepaliveCountMax: 3
      };
      if (cfg.privateKey) opts.privateKey = cfg.privateKey;
      if (cfg.password) opts.password = cfg.password;
      conn.connect(opts);
    } catch (e) { fail(e); }
  });
}
function getSftp(conn) {
  return new Promise((resolve, reject) => conn.sftp((err, sftp) => err ? reject(err) : resolve(sftp)));
}
function sshExec(conn, cmd, timeoutMs) {
  timeoutMs = timeoutMs || 8000;
  return new Promise((resolve, reject) => {
    let done = false;
    const timer = setTimeout(() => {
      if (done) return; done = true;
      reject(new Error('板子命令执行超时'));
    }, timeoutMs);
    conn.exec(cmd, (err, stream) => {
      if (err) { clearTimeout(timer); if (!done) { done = true; reject(err); } return; }
      let out = '', errout = '';
      stream.on('data', d => { out += d.toString(); });
      if (stream.stderr) stream.stderr.on('data', d => { errout += d.toString(); });
      stream.on('close', code => {
        if (done) return; done = true; clearTimeout(timer);
        resolve({ code, stdout: out, stderr: errout });
      });
      stream.on('error', e => {
        if (done) return; done = true; clearTimeout(timer); reject(e);
      });
    });
  });
}
function sftpCall(sftp, method, ...args) {
  return new Promise((resolve, reject) => {
    try {
      sftp[method](...args, (err, result) => err ? reject(err) : resolve(result));
    } catch (e) { reject(e); }
  });
}
function sftpNoEnt(err) {
  return !!err && (err.code === 2 || /no such file/i.test(String(err.message || '')));
}
function statIsDir(st) {
  if (!st) return false;
  if (typeof st.isDirectory === 'function') return st.isDirectory();
  return (Number(st.mode) & 0o170000) === 0o040000;
}
function sanitizeName(raw, fallback) {
  let s = String(raw == null ? '' : raw).normalize('NFC');
  s = s.replace(/[\\/]/g, '_').replace(/[\x00-\x1f\x7f<>:"|?*]/g, '_');
  s = s.replace(/^[.\s]+|[.\s]+$/g, '');
  if (!s) s = fallback || '';
  const cps = Array.from(s);
  if (cps.length > 200) s = cps.slice(0, 200).join('');
  return s;
}
function sanitizeSubdir(raw) {
  let s = String(raw == null ? '' : raw).trim().replace(/\\/g, '/');
  if (s === TF_BASE) s = '';
  else if (s.indexOf(TF_BASE + '/') === 0) s = s.slice(TF_BASE.length + 1);
  else s = s.replace(/^\/+|\/+$/g, '');
  if (!s) return '';
  const out = [];
  for (const p of s.split('/')) {
    if (!p) continue;
    if (p === '.' || p === '..') throw new Error('子目录不能包含 . 或 ..');
    const q = sanitizeName(p, '');
    if (!q) throw new Error('子目录名无效');
    out.push(q);
  }
  return out.join('/');
}
async function tfVolume(conn) {
  const r = await sshExec(conn,
    "findmnt -n -o SOURCE,FSTYPE,TARGET --mountpoint /mnt/tf 2>/dev/null; echo '---'; df -B1 --output=avail,size /mnt/tf 2>/dev/null | tail -1");
  const parts = String(r.stdout || '').split('---');
  const mline = String(parts[0] || '').trim().split(/\s+/).filter(Boolean);
  let source = '', fstype = '', mount = '', mounted = false;
  if (mline.length >= 3) {
    mount = mline[mline.length - 1];
    fstype = mline[mline.length - 2];
    source = mline.slice(0, mline.length - 2).join(' ');
    mounted = (mount === TF_BASE);
  }
  const nums = String(parts[1] || '').trim().split(/\s+/).map(Number);
  let avail = null, size = null;
  if (nums.length >= 2 && nums.every(n => Number.isFinite(n))) { avail = nums[0]; size = nums[1]; }
  return {
    mounted, source, fstype, mount, avail, size,
    used: (avail != null && size != null) ? Math.max(0, size - avail) : null
  };
}
async function ensureSftpDir(sftp, rel) {
  await sftpCall(sftp, 'stat', TF_BASE);
  if (!rel) return;
  let cur = TF_BASE;
  for (const seg of rel.split('/')) {
    cur = posix.join(cur, seg);
    let exists = false;
    try {
      const st = await sftpCall(sftp, 'stat', cur);
      if (!statIsDir(st)) throw new Error('同名路径不是文件夹：' + cur);
      exists = true;
    } catch (e) {
      if (!sftpNoEnt(e)) throw e;
    }
    if (exists) continue;
    try { await sftpCall(sftp, 'mkdir', cur); }
    catch (e) {
      if (e.code !== 4) throw e; // 4 = failure（并发创建时再 stat 确认）
    }
    const st = await sftpCall(sftp, 'stat', cur);
    if (!statIsDir(st)) throw new Error('无法创建文件夹：' + cur);
  }
}
function splitNameExt(name) {
  const i = name.lastIndexOf('.');
  if (i <= 0 || i === name.length - 1) return { stem: name, ext: '' };
  return { stem: name.slice(0, i), ext: name.slice(i) };
}
async function chooseUniqueName(sftp, dirAbs, baseName) {
  const { stem, ext } = splitNameExt(baseName);
  for (let n = 0; n < 1000; n++) {
    const candidate = n === 0 ? baseName : (stem + ' (' + n + ')' + ext);
    try { await sftpCall(sftp, 'stat', posix.join(dirAbs, candidate)); }
    catch (e) { if (sftpNoEnt(e)) return candidate; throw e; }
  }
  throw new Error('同名文件太多，请勾选覆盖或改名');
}
async function listTfDir(sftp, dirAbs) {
  let items;
  try { items = await sftpCall(sftp, 'readdir', dirAbs); }
  catch (e) { if (sftpNoEnt(e)) return []; throw e; }
  const out = [];
  for (const it of items) {
    const n = it.filename;
    if (!n || n === '.' || n === '..' || n.indexOf('.hieq-upload-') === 0) continue;
    const a = it.attrs || {};
    const isDir = typeof a.isDirectory === 'function' ? a.isDirectory() : ((Number(a.mode) & 0o170000) === 0o040000);
    out.push({ name: n, isDir, size: Number(a.size) || 0, mtime: Number(a.mtime) || 0 });
  }
  out.sort((a, b) => (a.isDir === b.isDir) ? a.name.localeCompare(b.name) : (a.isDir ? -1 : 1));
  return out;
}
async function handleTfStatus(req, res) {
  let body;
  try { body = await readJson(req, 64 * 1024); }
  catch (e) { sendJson(res, 400, { ok: false, error: e.message }); return; }
  const cfg = sshCfgFrom(body);
  let dirRel;
  try { dirRel = sanitizeSubdir(body.dir); }
  catch (e) { sendJson(res, 400, { ok: false, error: e.message }); return; }
  let conn = null;
  try {
    conn = await openBoard(cfg);
    const vol = await tfVolume(conn);
    let entries = [], dirExists = true;
    const dirAbs = posix.join(TF_BASE, dirRel);
    if (vol.mounted) {
      const sftp = await getSftp(conn);
      try {
        const st = await sftpCall(sftp, 'stat', dirAbs);
        if (!statIsDir(st)) throw new Error('目标路径不是文件夹');
        entries = await listTfDir(sftp, dirAbs);
      } catch (e) {
        if (sftpNoEnt(e)) { dirExists = false; entries = []; }
        else throw e;
      }
    }
    sendJson(res, 200, {
      ok: true,
      mounted: vol.mounted,
      source: vol.source, fstype: vol.fstype, mount: vol.mount,
      avail: vol.avail, size: vol.size, used: vol.used,
      dir: dirRel, dirAbs, dirExists, entries,
      maxFileSize: vol.fstype === 'vfat' ? FAT32_MAX_SIZE : null
    });
  } catch (e) {
    sendJson(res, 502, { ok: false, error: (e && e.message) || String(e) });
  } finally {
    try { if (conn) conn.end(); } catch (e) {}
  }
}

async function handleTfUpload(req, res, parsed) {
  const q = parsed.query || {};
  const cfg = sshCfgFrom({ host: q.host, port: q.port, user: q.user, pass: q.pass });
  let dirRel;
  try { dirRel = sanitizeSubdir(q.dir); }
  catch (e) { try { req.resume(); } catch (_) {} sendJson(res, 400, { ok: false, error: e.message }); return; }
  const baseName = sanitizeName(q.name, 'file');
  if (!baseName) {
    try { req.resume(); } catch (_) {}
    sendJson(res, 400, { ok: false, error: '文件名无效' });
    return;
  }
  const overwrite = q.overwrite === '1' || q.overwrite === 'true';
  const clHeader = req.headers['content-length'];
  const declared = (clHeader != null && /^\d+$/.test(String(clHeader))) ? Number(clHeader) : 0;
  if (declared > FAT32_MAX_SIZE) {
    try { req.resume(); } catch (_) {}
    sendJson(res, 413, { ok: false, error: 'FAT32 单个文件不能超过 4 GB' });
    return;
  }
  let conn = null, sftp = null, tmpPath = null;
  const cleanupTmp = async () => {
    if (!tmpPath || !sftp) return;
    const p = tmpPath; tmpPath = null;
    for (let i = 0; i < 3; i++) {
      try { await sftpCall(sftp, 'unlink', p); return; }
      catch (e) {
        if (sftpNoEnt(e)) return;
        await new Promise(r => setTimeout(r, 180));
      }
    }
  };
  try {
    conn = await openBoard(cfg);
    const vol = await tfVolume(conn);
    if (!vol.mounted) {
      try { req.resume(); } catch (_) {}
      sendJson(res, 503, { ok: false, error: 'TF 卡未挂载到 /mnt/tf' });
      return;
    }
    if (vol.fstype === 'vfat' && declared > 0 && vol.avail != null && declared > vol.avail) {
      try { req.resume(); } catch (_) {}
      sendJson(res, 507, { ok: false, error: 'TF 卡剩余空间不足（可用 ' + vol.avail + ' 字节）' });
      return;
    }
    const dirAbs = posix.join(TF_BASE, dirRel);
    sftp = await getSftp(conn);
    await ensureSftpDir(sftp, dirRel);
    let finalName = baseName;
    let existing = null;
    try { existing = await sftpCall(sftp, 'stat', posix.join(dirAbs, baseName)); }
    catch (e) { if (!sftpNoEnt(e)) throw e; }
    if (existing && statIsDir(existing)) throw new Error('目标位置存在同名文件夹：' + baseName);
    if (!overwrite) finalName = existing ? await chooseUniqueName(sftp, dirAbs, baseName) : baseName;
    const finalPath = posix.join(dirAbs, finalName);
    const tmpName = '.hieq-upload-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 8) + '.part';
    tmpPath = posix.join(dirAbs, tmpName);
    let bytes = 0;
    await new Promise((resolve, reject) => {
      let finished = false;
      let failure = null;
      let closeTimer = null;
      const ws = sftp.createWriteStream(tmpPath, { flags: 'w' });
      const fail = (err) => {
        if (finished || failure) return;
        failure = err instanceof Error ? err : new Error(String(err));
        try { req.unpipe(ws); } catch (e) {}
        try { ws.destroy(); } catch (e) {}
        // 万一写流没有触发 close，也要保证请求能结束并清理临时文件
        if (!closeTimer) {
          closeTimer = setTimeout(() => {
            if (finished) return;
            finished = true;
            reject(failure);
          }, 1500);
        }
      };
      ws.on('error', fail);
      req.on('aborted', () => fail(new Error('上传被客户端中断')));
      req.on('error', fail);
      req.on('data', chunk => { bytes += chunk.length; });
      req.on('close', () => { if (!req.complete) fail(new Error('上传被客户端中断')); });
      ws.on('close', () => {
        if (finished) return;
        finished = true;
        if (closeTimer) clearTimeout(closeTimer);
        if (failure) reject(failure); else resolve();
      });
      req.pipe(ws);
    });
    if (declared > 0 && bytes !== declared) {
      throw new Error('上传字节数与声明不一致（收到 ' + bytes + ' / ' + declared + '）');
    }
    if (overwrite && existing) {
      await sftpCall(sftp, 'unlink', finalPath);
    }
    await sftpCall(sftp, 'rename', tmpPath, finalPath);
    tmpPath = null;
    sendJson(res, 200, {
      ok: true, path: finalPath, name: finalName, size: bytes,
      renamed: finalName !== baseName, dir: dirRel
    });
  } catch (e) {
    await cleanupTmp();
    try { req.resume(); } catch (_) {}
    let msg = (e && e.message) || String(e);
    if (/permission denied|EACCES|EPERM/i.test(msg)) {
      msg = '写入被拒绝（Permission denied）：请确认 SSH 用户为 root，且 TF 卡未只读挂载';
    }
    console.error('[tf-upload]', new Date().toISOString(), dirRel || '/', baseName, msg);
    sendJson(res, 502, { ok: false, error: msg });
  } finally {
    try { if (conn) conn.end(); } catch (e) {}
  }
}

async function handleTfApi(req, res, parsed) {
  if (!isLoopbackOrigin(req.headers.origin)) {
    try { req.resume(); } catch (_) {}
    sendJson(res, 403, { ok: false, error: '仅允许本机页面访问该接口' });
    return;
  }
  if (req.method !== 'POST') {
    try { req.resume(); } catch (_) {}
    sendJson(res, 405, { ok: false, error: 'Method Not Allowed' });
    return;
  }
  if (parsed.pathname === '/api/tf/status') {
    await handleTfStatus(req, res);
    return;
  }
  if (parsed.pathname === '/api/tf/upload') {
    await handleTfUpload(req, res, parsed);
    return;
  }
  try { req.resume(); } catch (_) {}
  sendJson(res, 404, { ok: false, error: 'Not Found' });
}

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.htm': 'text/html; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.mjs': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.txt': 'text/plain; charset=utf-8',
  '.md': 'text/markdown; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.webp': 'image/webp',
  '.ico': 'image/x-icon',
  '.ttf': 'font/ttf',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.wasm': 'application/wasm',
  '.map': 'application/json',
  '.log': 'text/plain; charset=utf-8',
  '.bin': 'application/octet-stream'
};

function serveStatic(req, res) {
  if (req.url === '/health' || req.url === '/api/bridge-health') {
    res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
    res.end(JSON.stringify({ ok: true, service: 'hieq-ssh-bridge' }));
    return;
  }
  if (req.method !== 'GET' && req.method !== 'HEAD') {
    res.writeHead(405, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end('Method Not Allowed');
    return;
  }
  let pathname;
  try { pathname = decodeURIComponent(url.parse(req.url).pathname || '/'); }
  catch (e) { res.writeHead(400); res.end('Bad Request'); return; }
  if (pathname === '/') pathname = '/index.html';
  const fp = path.resolve(ROOT, '.' + pathname);
  if (fp !== ROOT && !fp.startsWith(ROOT + path.sep)) {
    res.writeHead(403); res.end('Forbidden'); return;
  }
  fs.stat(fp, (err, st) => {
    if (err || !st.isFile()) {
      res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
      res.end('Not Found: ' + pathname);
      return;
    }
    const headers = {
      'Content-Type': MIME[path.extname(fp).toLowerCase()] || 'application/octet-stream',
      'Content-Length': st.size,
      'Cache-Control': 'no-store'
    };
    res.writeHead(200, headers);
    if (req.method === 'HEAD') { res.end(); return; }
    fs.createReadStream(fp).on('error', () => { try { res.destroy(); } catch (e) {} }).pipe(res);
  });
}

const server = http.createServer((req, res) => {
  let parsed;
  try { parsed = url.parse(req.url, true); }
  catch (e) { res.writeHead(400); res.end('Bad Request'); return; }
  if (parsed.pathname && parsed.pathname.indexOf('/api/tf/') === 0) {
    handleTfApi(req, res, parsed).catch(e => {
      try { req.resume(); } catch (_) {}
      sendJson(res, 500, { ok: false, error: (e && e.message) || String(e) });
    });
    return;
  }
  serveStatic(req, res);
});
server.requestTimeout = 0; // 允许大文件慢慢传到板子 TF 卡（W5500 带宽有限）
const wss = new WebSocketServer({ noServer: true, maxPayload: 4 * 1024 * 1024 });

server.on('upgrade', (req, socket, head) => {
  let parsed;
  try { parsed = url.parse(req.url, true); } catch (e) { socket.destroy(); return; }
  if (parsed.pathname !== '/ssh') { socket.destroy(); return; }
  if (!isLoopbackOrigin(req.headers.origin)) {
    try { socket.write('HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n'); } catch (e) {}
    socket.destroy();
    return;
  }
  wss.handleUpgrade(req, socket, head, (ws) => handleSsh(ws, parsed.query || {}));
});

function clampInt(v, def, lo, hi) {
  const n = parseInt(v, 10);
  if (!isFinite(n)) return def;
  return Math.max(lo, Math.min(hi, n));
}

function handleSsh(ws, q) {
  const cfg = sshCfgFrom(q);
  const host = cfg.host;
  const port = cfg.port;
  const username = cfg.username;
  const password = cfg.password;
  const privateKey = cfg.privateKey;
  let cols = clampInt(q.cols, 100, 20, 300);
  let rows = clampInt(q.rows, 30, 5, 120);

  let stream = null;
  let closed = false;
  const pending = [];
  const conn = new Client();

  const wsOpen = () => ws.readyState === 1;
  const sendJson = (obj) => { try { if (wsOpen()) ws.send(JSON.stringify(obj)); } catch (e) {} };
  const cleanup = () => {
    if (closed) return;
    closed = true;
    try { if (stream) stream.end(); } catch (e) {}
    try { conn.end(); } catch (e) {}
    try { if (ws.readyState === 0 || ws.readyState === 1) ws.close(); } catch (e) {}
  };
  try { assertSshCfg(cfg); }
  catch (e) { sendJson({ t: 'error', message: (e && e.message) || String(e) }); setTimeout(cleanup, 80); return; }

  const handleMessage = (data, isBinary) => {
    if (isBinary) { try { stream.write(data); } catch (e) {} return; }
    const txt = data.toString();
    if (txt.charAt(0) === '{') {
      try {
        const m = JSON.parse(txt);
        if (m && m.t === 'resize') {
          cols = clampInt(m.cols, cols, 20, 300);
          rows = clampInt(m.rows, rows, 5, 120);
          try { stream.setWindow(rows, cols, 0, 0); } catch (e) {}
          return;
        }
      } catch (e) {}
    }
    try { stream.write(txt); } catch (e) {}
  };
  ws.on('message', (data, isBinary) => {
    if (!stream) { pending.push([data, isBinary]); if (pending.length > 64) pending.shift(); return; }
    handleMessage(data, isBinary);
  });
  ws.on('close', cleanup);
  ws.on('error', cleanup);
  ws.on('pong', () => {});

  conn.on('ready', () => {
    conn.shell({ term: 'xterm-256color', cols, rows }, (err, st) => {
      if (err) {
        sendJson({ t: 'error', message: 'SSH shell 启动失败：' + err.message });
        setTimeout(cleanup, 80);
        return;
      }
      stream = st;
      st.on('data', (d) => { try { if (wsOpen()) ws.send(d, { binary: true }); } catch (e) {} });
      if (st.stderr) st.stderr.on('data', (d) => { try { if (wsOpen()) ws.send(d, { binary: true }); } catch (e) {} });
      st.on('close', () => {
        try { if (wsOpen()) ws.close(1000, 'shell closed'); } catch (e) {}
        cleanup();
      });
      for (const [d, b] of pending.splice(0)) { try { handleMessage(d, b); } catch (e) {} }
      if (wsOpen()) ws.send(JSON.stringify({ t: 'ready' }));
    });
  });
  conn.on('keyboard-interactive', (name, instr, lang, prompts, finish) => {
    try { finish((prompts || []).map(() => password)); } catch (e) {}
  });
  conn.on('error', (err) => {
    let msg = (err && err.message) || String(err);
    if (/All configured authentication methods failed/i.test(msg)) msg = 'SSH 认证失败（用户或密钥不正确）';
    else if (/ECONNREFUSED|ETIMEDOUT|EHOSTUNREACH|ENETUNREACH|Timed out|timed out/i.test(msg)) msg = '无法连接板子 SSH（' + host + ':' + port + '）：' + msg;
    sendJson({ t: 'error', message: msg });
    setTimeout(cleanup, 80);
  });
  conn.on('close', () => { setTimeout(cleanup, 60); });

  try {
    const opts = {
      host, port, username, tryKeyboard: true,
      readyTimeout: 10000, keepaliveInterval: 15000, keepaliveCountMax: 3
    };
    if (privateKey) opts.privateKey = privateKey;
    if (password) opts.password = password;
    conn.connect(opts);
  } catch (e) {
    sendJson({ t: 'error', message: 'SSH 连接失败：' + ((e && e.message) || e) });
    cleanup();
  }
}

server.on('error', (err) => {
  console.error('HTTP server error:', err.message);
  process.exit(1);
});
server.listen(LISTEN_PORT, LISTEN_HOST, () => {
  console.log('HiEQ SSH bridge listening:');
  console.log(`  page : http://${LISTEN_HOST}:${LISTEN_PORT}/`);
  console.log(`  ws   : ws://${LISTEN_HOST}:${LISTEN_PORT}/ssh`);
  console.log(`  board: ${DEF_HOST && DEF_USER ? DEF_HOST + ':' + DEF_PORT : 'not configured'}${BOARD_KEY ? ' (key auth)' : ''}`);
  console.log('Keep this window open while using the FPGA terminal / NPU pages.');
});
