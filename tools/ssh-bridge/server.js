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
 *
 * Env defaults: BRIDGE_PORT=8765, BRIDGE_HOST=127.0.0.1,
 *               BOARD_HOST=192.168.31.132, BOARD_PORT=22,
 *               BOARD_USER=root, BOARD_PASS=root
 */
'use strict';
const http = require('http');
const fs = require('fs');
const path = require('path');
const url = require('url');
const { WebSocketServer } = require('ws');
const { Client } = require('ssh2');

const ROOT = path.resolve(__dirname, '..', '..');
const LISTEN_HOST = process.env.BRIDGE_HOST || '127.0.0.1';
const LISTEN_PORT = parseInt(process.env.BRIDGE_PORT || process.argv[2] || '8765', 10) || 8765;
const DEF_HOST = process.env.BOARD_HOST || '192.168.31.132';
const DEF_PORT = parseInt(process.env.BOARD_PORT || '22', 10) || 22;
const DEF_USER = process.env.BOARD_USER || 'root';
const DEF_PASS = process.env.BOARD_PASS || 'root';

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
    res.end(JSON.stringify({ ok: true, service: 'hieq-ssh-bridge', board: `${DEF_HOST}:${DEF_PORT}` }));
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

const server = http.createServer(serveStatic);
const wss = new WebSocketServer({ noServer: true, maxPayload: 4 * 1024 * 1024 });

server.on('upgrade', (req, socket, head) => {
  let parsed;
  try { parsed = url.parse(req.url, true); } catch (e) { socket.destroy(); return; }
  if (parsed.pathname !== '/ssh') { socket.destroy(); return; }
  wss.handleUpgrade(req, socket, head, (ws) => handleSsh(ws, parsed.query || {}));
});

function clampInt(v, def, lo, hi) {
  const n = parseInt(v, 10);
  if (!isFinite(n)) return def;
  return Math.max(lo, Math.min(hi, n));
}

function handleSsh(ws, q) {
  const host = String(q.host || DEF_HOST).trim() || DEF_HOST;
  const port = clampInt(q.port, DEF_PORT, 1, 65535);
  const username = String(q.user || DEF_USER).trim() || DEF_USER;
  const password = q.pass != null ? String(q.pass) : DEF_PASS;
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
    if (/All configured authentication methods failed/i.test(msg)) msg = 'SSH 认证失败（用户名或密码错误）';
    else if (/ECONNREFUSED|ETIMEDOUT|EHOSTUNREACH|ENETUNREACH|Timed out|timed out/i.test(msg)) msg = '无法连接板子 SSH（' + host + ':' + port + '）：' + msg;
    sendJson({ t: 'error', message: msg });
    setTimeout(cleanup, 80);
  });
  conn.on('close', () => { setTimeout(cleanup, 60); });

  try {
    conn.connect({
      host, port, username, password,
      tryKeyboard: true,
      readyTimeout: 10000,
      keepaliveInterval: 15000,
      keepaliveCountMax: 3
    });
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
  console.log(`  board: ${DEF_USER}@${DEF_HOST}:${DEF_PORT}`);
  console.log('Keep this window open while using the FPGA terminal / NPU pages.');
});
