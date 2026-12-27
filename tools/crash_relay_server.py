#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Lightweight standalone receiver + admin dashboard for 1Cat Studio anonymous crash reports.

Endpoints (designed to mount under Caddy `/api/diag/crash-reports*` and `/api/diag/admin/crash-*`):
- `POST /api/diag/crash-reports`              : Public anonymous intake (<=64 KB, IP rate-limited)
- `GET  /api/diag/crash-reports/health`       : Health check
- `GET  /api/diag/admin/crash-reports`        : Admin JSON summary (Bearer ONECAT_DIAG_ADMIN_TOKEN)
- `GET  /api/diag/admin/crash-reports/<fp>`   : Admin sample details for one fingerprint
- `GET  /api/diag/admin/crash-dashboard`      : Self-contained dark HTML dashboard (token via query/header)

Zero third-party dependencies (Python 3.10+ stdlib + SQLite WAL).
"""

from __future__ import annotations

import collections
import hmac
import html
import json
import os
import secrets
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

BIND_HOST = os.environ.get("CRASH_RELAY_HOST", "127.0.0.1")
BIND_PORT = int(os.environ.get("CRASH_RELAY_PORT", "8094"))
DB_PATH = Path(os.environ.get("CRASH_RELAY_DB", "/var/lib/onecat-diag/crash_reports.db"))
RETENTION_DAYS = int(os.environ.get("CRASH_RELAY_RETENTION_DAYS", "30"))
ADMIN_TOKEN = os.environ.get("ONECAT_DIAG_ADMIN_TOKEN", "").strip()
MAX_BODY_BYTES = 65536
IP_LIMIT_PER_MIN = 30

_ip_lock = threading.Lock()
_ip_hits: dict[str, collections.deque[float]] = {}
_db_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS crash_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_id TEXT UNIQUE NOT NULL,
            received_at REAL NOT NULL,
            client_ts REAL NOT NULL,
            install_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            error_kind TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            studio_version TEXT NOT NULL,
            runtime_kind TEXT NOT NULL,
            runtime_version TEXT NOT NULL,
            model_key TEXT NOT NULL,
            gpu_summary TEXT NOT NULL,
            driver_version TEXT,
            error TEXT NOT NULL,
            log_tail TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_crash_fp ON crash_reports(fingerprint, received_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_crash_received ON crash_reports(received_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_crash_event ON crash_reports(event_type, received_at)")
    return conn


def _check_ip_rate(ip: str) -> bool:
    now = time.monotonic()
    with _ip_lock:
        dq = _ip_hits.setdefault(ip, collections.deque())
        while dq and now - dq[0] > 60.0:
            dq.popleft()
        if len(dq) >= IP_LIMIT_PER_MIN:
            return False
        dq.append(now)
        if len(_ip_hits) > 4096:
            stale = [k for k, v in _ip_hits.items() if not v or now - v[-1] > 120.0]
            for k in stale:
                _ip_hits.pop(k, None)
    return True


def _prune_old(conn: sqlite3.Connection) -> None:
    cutoff = time.time() - RETENTION_DAYS * 86400
    conn.execute("DELETE FROM crash_reports WHERE received_at < ?", (cutoff,))


def _insert_report(data: dict[str, Any]) -> bool:
    report_id = str(data.get("report_id") or secrets.token_hex(16))[:64]
    install_id = str(data.get("install_id") or "unknown")[:64]
    event_type = str(data.get("event_type") or "unknown")[:64]
    error_kind = str(data.get("error_kind") or "unknown")[:64]
    fingerprint = str(data.get("fingerprint") or "unknown")[:64]
    studio_version = str(data.get("studio_version") or "unknown")[:32]
    rt = data.get("runtime") if isinstance(data.get("runtime"), dict) else {}
    rt_kind = str(rt.get("kind") or "unknown")[:32]
    rt_ver = str(rt.get("version") or "unknown")[:64]
    mdl = data.get("model") if isinstance(data.get("model"), dict) else {}
    if mdl.get("catalog_id"):
        model_key = str(mdl["catalog_id"])[:120]
    else:
        model_key = f"custom:{mdl.get('architecture') or 'unknown'}:{mdl.get('quantization') or 'unknown'}"[:120]
    hw = data.get("hardware") if isinstance(data.get("hardware"), dict) else {}
    gpus = hw.get("gpus") if isinstance(hw.get("gpus"), list) else []
    gpu_names = sorted({str(g.get("name") or "?")[:48] for g in gpus if isinstance(g, dict)})
    gpu_summary = f"{len(gpus)}x {'/'.join(gpu_names) or 'none'}"[:120]
    driver_version = str(hw.get("driver_version") or "")[:32] or None
    error = str(data.get("error") or "")[:2000]
    log_tail = str(data.get("log_tail") or "")[:20000]
    now = time.time()
    raw_ts = data.get("ts")
    try:
        client_ts = float(raw_ts) if raw_ts is not None else now
        if not (client_ts == client_ts and abs(client_ts) != float("inf")):
            client_ts = now
    except (TypeError, ValueError):
        client_ts = now

    with _db_lock:
        conn = _connect()
        try:
            _prune_old(conn)
            conn.execute(
                """
                INSERT OR IGNORE INTO crash_reports (
                    report_id, received_at, client_ts, install_id, event_type, error_kind,
                    fingerprint, studio_version, runtime_kind, runtime_version, model_key,
                    gpu_summary, driver_version, error, log_tail, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report_id,
                    now,
                    client_ts,
                    install_id,
                    event_type,
                    error_kind,
                    fingerprint,
                    studio_version,
                    rt_kind,
                    rt_ver,
                    model_key,
                    gpu_summary,
                    driver_version,
                    error,
                    log_tail,
                    json.dumps(data, ensure_ascii=False),
                ),
            )
            conn.commit()
            return True
        finally:
            conn.close()


def _query_summary(days: int = 7, event_type: str = "", limit: int = 50) -> dict[str, Any]:
    since = time.time() - max(1, min(90, days)) * 86400
    params: list[Any] = [since]
    where = "WHERE received_at >= ?"
    if event_type:
        where += " AND event_type = ?"
        params.append(event_type)

    with _db_lock:
        conn = _connect()
        try:
            totals = conn.execute(
                f"SELECT COUNT(*) AS total_reports, COUNT(DISTINCT install_id) AS affected_hosts, COUNT(DISTINCT fingerprint) AS unique_fingerprints FROM crash_reports {where}",
                params,
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT
                    fingerprint,
                    event_type,
                    error_kind,
                    COUNT(*) AS hits,
                    COUNT(DISTINCT install_id) AS hosts,
                    MAX(received_at) AS last_seen,
                    MIN(received_at) AS first_seen,
                    GROUP_CONCAT(DISTINCT runtime_version) AS runtimes,
                    GROUP_CONCAT(DISTINCT model_key) AS models,
                    GROUP_CONCAT(DISTINCT gpu_summary) AS gpus,
                    MAX(error) AS sample_error
                FROM crash_reports
                {where}
                GROUP BY fingerprint, event_type, error_kind
                ORDER BY hosts DESC, hits DESC, last_seen DESC
                LIMIT ?
                """,
                [*params, max(1, min(200, limit))],
            ).fetchall()
            return {
                "days": days,
                "retention_days": RETENTION_DAYS,
                "total_reports": totals["total_reports"],
                "affected_hosts": totals["affected_hosts"],
                "unique_fingerprints": totals["unique_fingerprints"],
                "groups": [dict(r) for r in rows],
            }
        finally:
            conn.close()


def _query_fingerprint(fp: str, limit: int = 20) -> list[dict[str, Any]]:
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(
                """
                SELECT report_id, received_at, install_id, event_type, error_kind,
                       studio_version, runtime_kind, runtime_version, model_key,
                       gpu_summary, driver_version, error, log_tail, payload_json
                FROM crash_reports
                WHERE fingerprint = ?
                ORDER BY received_at DESC
                LIMIT ?
                """,
                (fp, max(1, min(50, limit))),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["payload"] = json.loads(d.pop("payload_json"))
                except Exception:
                    d["payload"] = {}
                out.append(d)
            return out
        finally:
            conn.close()


_conn_sem = threading.BoundedSemaphore(64)


class CrashRelayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10

    def handle(self) -> None:
        if not _conn_sem.acquire(blocking=False):
            return
        try:
            super().handle()
        finally:
            _conn_sem.release()

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _client_ip(self) -> str:
        peer = self.client_address[0] if self.client_address else "unknown"
        if peer in {"127.0.0.1", "::1"}:
            real_ip = (self.headers.get("X-Real-IP") or "").strip()
            if real_ip:
                return real_ip
            xff_parts = [p.strip() for p in (self.headers.get("X-Forwarded-For") or "").split(",") if p.strip()]
            if xff_parts:
                return xff_parts[-1]
        return peer

    def _send_json(self, code: int, obj: Any) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, code: int, doc: str) -> None:
        body = doc.encode("utf-8")
        self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _is_admin(self, qs: dict[str, list[str]]) -> bool:
        if not ADMIN_TOKEN:
            return False
        auth = (self.headers.get("Authorization") or "").strip()
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not tok:
            tok = (qs.get("token") or [""])[0].strip()
        return bool(tok) and hmac.compare_digest(tok, ADMIN_TOKEN)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path.rstrip("/") != "/api/diag/crash-reports":
            self._send_json(404, {"error": "not found"})
            return
        if not _check_ip_rate(self._client_ip()):
            self._send_json(429, {"error": "rate limit exceeded"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"error": "invalid content-length"})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "payload too large"})
            return
        raw = self.rfile.read(length)
        try:
            def _reject_constant(tok: str) -> None:
                raise ValueError(f"invalid constant: {tok}")

            payload = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except Exception:
            self._send_json(400, {"error": "invalid json"})
            return
        if not isinstance(payload, dict) or not payload.get("fingerprint") or not payload.get("event_type"):
            self._send_json(422, {"error": "missing required fields"})
            return
        _insert_report(payload)
        self._send_json(201, {"ok": True})

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        qs = parse_qs(parsed.query)

        if path in {"/api/diag/crash-reports/health", "/health"}:
            self._send_json(200, {"status": "ok", "retention_days": RETENTION_DAYS})
            return

        if not self._is_admin(qs):
            self._send_json(401, {"error": "unauthorized"})
            return

        if path == "/api/diag/admin/crash-reports":
            try:
                days = int((qs.get("days") or ["7"])[0])
            except ValueError:
                self._send_json(400, {"error": "invalid days"})
                return
            ev = (qs.get("event_type") or [""])[0].strip()
            self._send_json(200, _query_summary(days=days, event_type=ev))
            return

        if path.startswith("/api/diag/admin/crash-reports/"):
            fp = path.split("/")[-1]
            self._send_json(200, {"fingerprint": fp, "samples": _query_fingerprint(fp)})
            return

        if path == "/api/diag/admin/crash-dashboard":
            try:
                days = int((qs.get("days") or ["7"])[0])
            except ValueError:
                self._send_json(400, {"error": "invalid days"})
                return
            summary = _query_summary(days=days)
            rows_html = []
            for g in summary["groups"]:
                fp = html.escape(str(g["fingerprint"]))
                rows_html.append(
                    f"<tr>"
                    f"<td><code>{fp}</code></td>"
                    f"<td>{html.escape(str(g['event_type']))}</td>"
                    f"<td><b>{html.escape(str(g['error_kind']))}</b></td>"
                    f"<td>{g['hosts']} / {g['hits']}</td>"
                    f"<td>{html.escape(str(g['runtimes'] or '-'))}</td>"
                    f"<td>{html.escape(str(g['models'] or '-'))}</td>"
                    f"<td>{html.escape(str(g['gpus'] or '-'))}</td>"
                    f"<td style='max-width:420px;word-break:break-word'>{html.escape(str(g['sample_error'] or '')[:200])}</td>"
                    f"</tr>"
                )
            doc = f"""<!doctype html><html><head><meta charset="utf-8"><title>1Cat Studio Crash Telemetry</title>
<style>body{{background:#0d1117;color:#e6edf3;font:14px/1.5 -apple-system,sans-serif;padding:24px}}
table{{width:100%;border-collapse:collapse;margin-top:16px}}th,td{{border-bottom:1px solid #30363d;padding:8px 10px;text-align:left;vertical-align:top}}
th{{color:#8b949e;font-weight:600}}code{{background:#161b22;padding:2px 6px;border-radius:4px}}</style></head>
<body><h1>1Cat Studio · 引擎异常聚合看板（近 {days} 天）</h1>
<p>总上报：{summary['total_reports']} · 影响匿名设备：{summary['affected_hosts']} · 独立错误指纹：{summary['unique_fingerprints']}</p>
<table><thead><tr><th>Fingerprint</th><th>Event</th><th>Kind</th><th>Hosts/Hits</th><th>Runtime</th><th>Model</th><th>GPU</th><th>Sample Error</th></tr></thead>
<tbody>{''.join(rows_html) or '<tr><td colspan="8">暂无异常记录</td></tr>'}</tbody></table></body></html>"""
            self._send_html(200, doc)
            return

        self._send_json(404, {"error": "not found"})


class _DaemonThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True


def main() -> None:
    _connect().close()
    server = _DaemonThreadingHTTPServer((BIND_HOST, BIND_PORT), CrashRelayHandler)
    print(f"1Cat Crash Relay listening on http://{BIND_HOST}:{BIND_PORT} (db={DB_PATH})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
