#!/usr/bin/env python3
"""
Agent Quota Hub - Lightweight multi-account quota dashboard & push API.
Zero external dependencies (Python 3.9+ stdlib + SQLite WAL).
"""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
STATIC_DIR = BASE_DIR / "static"
DB_PATH = DATA_DIR / "quota.db"
ENV_PATH = BASE_DIR / ".env"


def load_env(path: Path) -> Dict[str, str]:
    env: Dict[str, str] = {}
    if not path.exists():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        env[k] = v
    return env


FILE_ENV = load_env(ENV_PATH)


def cfg(key: str, default: str = "") -> str:
    return os.environ.get(key, FILE_ENV.get(key, default))


BIND_HOST = cfg("BIND_HOST", "172.18.0.1")
PORT = int(cfg("PORT", "18090"))
PUSH_TOKEN = cfg("PUSH_TOKEN", "")
DASHBOARD_PASSWORD = cfg("DASHBOARD_PASSWORD", "")
SESSION_SECRET = cfg("SESSION_SECRET", "") or hashlib.sha256(
    (PUSH_TOKEN + DASHBOARD_PASSWORD + "quota-hub-v1").encode("utf-8")
).hexdigest()
STALE_SECONDS = int(cfg("STALE_SECONDS", "90"))
HISTORY_RETENTION_DAYS = int(cfg("HISTORY_RETENTION_DAYS", "14"))
HISTORY_MIN_INTERVAL = int(cfg("HISTORY_MIN_INTERVAL", "60"))

DB_LOCK = threading.Lock()
WRITE_COUNTER = 0


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_conn() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db() -> None:
    with DB_LOCK:
        conn = get_conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    account_id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    agent TEXT NOT NULL DEFAULT '',
                    host TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ok',
                    quotas_json TEXT NOT NULL DEFAULT '[]',
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    reported_at TEXT NOT NULL DEFAULT '',
                    last_seen_ts REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS quota_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL,
                    ts REAL NOT NULL,
                    w5h_used REAL,
                    w7d_used REAL,
                    quotas_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_history_acc_ts
                    ON quota_history(account_id, ts);
                """
            )
            conn.commit()
        finally:
            conn.close()


def clamp_pct(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if f < 0:
        f = 0.0
    if f > 100:
        f = 100.0
    return round(f, 2)


def normalize_quota_item(raw: Dict[str, Any], default_window: str = "") -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    window = str(raw.get("window") or default_window or "").strip()
    if not window:
        return None

    label_map = {
        "5h": "5小时额度",
        "7d": "7天额度",
        "76d": "76天额度",
        "30d": "30天额度",
        "1d": "24小时额度",
    }
    label = str(raw.get("label") or label_map.get(window.lower(), f"{window} 额度")).strip()

    used = raw.get("used")
    limit = raw.get("limit")
    unit = str(raw.get("unit") or "").strip()
    used_pct = clamp_pct(raw.get("used_percent"))
    rem_pct = clamp_pct(raw.get("remaining_percent"))

    if used_pct is None and rem_pct is not None:
        used_pct = round(100.0 - rem_pct, 2)
    elif used_pct is None and used is not None and limit is not None:
        try:
            lim_f = float(limit)
            if lim_f > 0:
                used_pct = clamp_pct((float(used) / lim_f) * 100.0)
        except (TypeError, ValueError):
            pass

    if rem_pct is None and used_pct is not None:
        rem_pct = round(100.0 - used_pct, 2)

    item: Dict[str, Any] = {
        "window": window,
        "label": label,
        "used_percent": used_pct if used_pct is not None else 0.0,
        "remaining_percent": rem_pct if rem_pct is not None else 100.0,
    }
    if used is not None:
        item["used"] = used
    if limit is not None:
        item["limit"] = limit
    if unit:
        item["unit"] = unit
    reset_at = raw.get("reset_at")
    if reset_at:
        item["reset_at"] = str(reset_at)
    return item


def normalize_account_payload(item: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(item, dict):
        return None, "Account payload must be a JSON object"
    account_id = str(item.get("account_id") or item.get("id") or "").strip()
    if not account_id or len(account_id) > 128:
        return None, "Missing or invalid account_id"

    label = str(item.get("label") or item.get("name") or account_id).strip()[:128]
    agent = str(item.get("agent") or item.get("provider") or "agent").strip()[:64]
    host = str(item.get("host") or "").strip()[:128]
    note = str(item.get("note") or "").strip()[:256]
    status = str(item.get("status") or "ok").strip()[:32]
    reported_at = str(item.get("reported_at") or now_iso()).strip()[:64]
    meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}

    quotas: List[Dict[str, Any]] = []
    raw_quotas = item.get("quotas")
    if isinstance(raw_quotas, list):
        for q in raw_quotas:
            nq = normalize_quota_item(q)
            if nq:
                quotas.append(nq)

    # Support convenient shorthand keys like quota_5h / quota_7d / quota_76d
    for key, win in (("quota_5h", "5h"), ("quota_7d", "7d"), ("quota_76d", "76d")):
        if isinstance(item.get(key), dict) and not any(q["window"].lower() == win for q in quotas):
            nq = normalize_quota_item(item[key], default_window=win)
            if nq:
                quotas.append(nq)

    return {
        "account_id": account_id,
        "label": label,
        "agent": agent,
        "host": host,
        "note": note,
        "status": status,
        "quotas": quotas,
        "meta": meta,
        "reported_at": reported_at,
    }, None


def extract_primary_windows(quotas: List[Dict[str, Any]]) -> Tuple[Optional[float], Optional[float]]:
    w5h: Optional[float] = None
    w7d: Optional[float] = None
    for q in quotas:
        w = q.get("window", "").lower()
        if w in ("5h", "5hr", "5hours") and w5h is None:
            w5h = q.get("used_percent")
        elif w in ("7d", "7day", "7days", "76d", "weekly") and w7d is None:
            w7d = q.get("used_percent")
    if w5h is None and len(quotas) >= 1:
        w5h = quotas[0].get("used_percent")
    if w7d is None and len(quotas) >= 2:
        w7d = quotas[1].get("used_percent")
    return w5h, w7d


def upsert_accounts(items: List[Dict[str, Any]]) -> List[str]:
    global WRITE_COUNTER
    ts = time.time()
    iso = now_iso()
    updated_ids: List[str] = []

    with DB_LOCK:
        conn = get_conn()
        try:
            for acc in items:
                quotas_json = json.dumps(acc["quotas"], ensure_ascii=False)
                meta_json = json.dumps(acc["meta"], ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO accounts (
                        account_id, label, agent, host, note, status,
                        quotas_json, meta_json, reported_at, last_seen_ts,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id) DO UPDATE SET
                        label=excluded.label,
                        agent=excluded.agent,
                        host=CASE WHEN excluded.host != '' THEN excluded.host ELSE accounts.host END,
                        note=CASE WHEN excluded.note != '' THEN excluded.note ELSE accounts.note END,
                        status=excluded.status,
                        quotas_json=excluded.quotas_json,
                        meta_json=excluded.meta_json,
                        reported_at=excluded.reported_at,
                        last_seen_ts=excluded.last_seen_ts,
                        updated_at=excluded.updated_at
                    """,
                    (
                        acc["account_id"],
                        acc["label"],
                        acc["agent"],
                        acc["host"],
                        acc["note"],
                        acc["status"],
                        quotas_json,
                        meta_json,
                        acc["reported_at"],
                        ts,
                        iso,
                        iso,
                    ),
                )

                w5h, w7d = extract_primary_windows(acc["quotas"])
                last_row = conn.execute(
                    """
                    SELECT ts, w5h_used, w7d_used
                    FROM quota_history
                    WHERE account_id = ?
                    ORDER BY ts DESC
                    LIMIT 1
                    """,
                    (acc["account_id"],),
                ).fetchone()

                should_insert_history = (
                    last_row is None
                    or (ts - float(last_row["ts"])) >= HISTORY_MIN_INTERVAL
                    or last_row["w5h_used"] != w5h
                    or last_row["w7d_used"] != w7d
                )
                if should_insert_history:
                    conn.execute(
                        """
                        INSERT INTO quota_history (account_id, ts, w5h_used, w7d_used, quotas_json)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (acc["account_id"], ts, w5h, w7d, quotas_json),
                    )
                updated_ids.append(acc["account_id"])

            WRITE_COUNTER += len(updated_ids)
            if WRITE_COUNTER >= 100:
                cutoff = ts - (HISTORY_RETENTION_DAYS * 86400)
                conn.execute("DELETE FROM quota_history WHERE ts < ?", (cutoff,))
                WRITE_COUNTER = 0

            conn.commit()
        finally:
            conn.close()

    return updated_ids


def get_status_snapshot() -> Dict[str, Any]:
    now_ts = time.time()
    since_ts = now_ts - 86400  # 24h sparkline

    with DB_LOCK:
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM accounts ORDER BY last_seen_ts DESC, account_id ASC"
            ).fetchall()
            hist_rows = conn.execute(
                """
                SELECT account_id, ts, w5h_used, w7d_used
                FROM quota_history
                WHERE ts >= ?
                ORDER BY ts ASC
                """,
                (since_ts,),
            ).fetchall()
        finally:
            conn.close()

    spark_map: Dict[str, List[Dict[str, Any]]] = {}
    for hr in hist_rows:
        aid = hr["account_id"]
        spark_map.setdefault(aid, []).append(
            {
                "ts": round(float(hr["ts"]), 1),
                "w5h": hr["w5h_used"],
                "w7d": hr["w7d_used"],
            }
        )

    accounts: List[Dict[str, Any]] = []
    online_count = 0
    warning_count = 0
    rem_5h_vals: List[float] = []
    rem_7d_vals: List[float] = []
    best_account: Optional[Dict[str, Any]] = None
    best_score = -1.0

    for r in rows:
        quotas = json.loads(r["quotas_json"] or "[]")
        meta = json.loads(r["meta_json"] or "{}")
        age = max(0.0, now_ts - float(r["last_seen_ts"]))
        online = age <= STALE_SECONDS

        w5h_used, w7d_used = extract_primary_windows(quotas)
        w5h_rem = round(100.0 - w5h_used, 2) if w5h_used is not None else None
        w7d_rem = round(100.0 - w7d_used, 2) if w7d_used is not None else None

        max_used = max([q.get("used_percent", 0.0) for q in quotas], default=0.0)
        is_warning = max_used >= 80.0 or r["status"] in ("limited", "error")

        if online:
            online_count += 1
        if is_warning:
            warning_count += 1
        if w5h_rem is not None:
            rem_5h_vals.append(w5h_rem)
        if w7d_rem is not None:
            rem_7d_vals.append(w7d_rem)

        # Downsample sparkline to at most 48 points
        raw_pts = spark_map.get(r["account_id"], [])
        if len(raw_pts) > 48:
            step = len(raw_pts) / 48.0
            pts = [raw_pts[int(i * step)] for i in range(48)]
            if pts[-1] != raw_pts[-1]:
                pts[-1] = raw_pts[-1]
        else:
            pts = raw_pts

        acc_obj = {
            "account_id": r["account_id"],
            "label": r["label"],
            "agent": r["agent"],
            "host": r["host"],
            "note": r["note"],
            "status": r["status"],
            "online": online,
            "warning": is_warning,
            "age_seconds": int(age),
            "reported_at": r["reported_at"],
            "updated_at": r["updated_at"],
            "quotas": quotas,
            "meta": meta,
            "w5h_remaining": w5h_rem,
            "w7d_remaining": w7d_rem,
            "sparkline": pts,
        }
        accounts.append(acc_obj)

        if online and r["status"] == "ok":
            score = (w5h_rem if w5h_rem is not None else 50.0) * 0.7 + (
                w7d_rem if w7d_rem is not None else 50.0
            ) * 0.3
            if score > best_score:
                best_score = score
                best_account = {
                    "account_id": r["account_id"],
                    "label": r["label"],
                    "w5h_remaining": w5h_rem,
                    "w7d_remaining": w7d_rem,
                }

    return {
        "server_time": now_iso(),
        "stale_seconds": STALE_SECONDS,
        "summary": {
            "total": len(accounts),
            "online": online_count,
            "stale": len(accounts) - online_count,
            "warning": warning_count,
            "avg_5h_remaining": round(sum(rem_5h_vals) / len(rem_5h_vals), 1) if rem_5h_vals else None,
            "avg_7d_remaining": round(sum(rem_7d_vals) / len(rem_7d_vals), 1) if rem_7d_vals else None,
            "best_account": best_account,
        },
        "accounts": accounts,
    }


def get_account_history(account_id: str, hours: float) -> List[Dict[str, Any]]:
    hours = max(1.0, min(hours, 24.0 * HISTORY_RETENTION_DAYS))
    since_ts = time.time() - hours * 3600.0
    with DB_LOCK:
        conn = get_conn()
        try:
            rows = conn.execute(
                """
                SELECT ts, w5h_used, w7d_used, quotas_json
                FROM quota_history
                WHERE account_id = ? AND ts >= ?
                ORDER BY ts ASC
                LIMIT 1000
                """,
                (account_id, since_ts),
            ).fetchall()
        finally:
            conn.close()
    return [
        {
            "ts": round(float(r["ts"]), 1),
            "w5h_used": r["w5h_used"],
            "w7d_used": r["w7d_used"],
            "quotas": json.loads(r["quotas_json"] or "[]"),
        }
        for r in rows
    ]


def delete_account(account_id: str) -> bool:
    with DB_LOCK:
        conn = get_conn()
        try:
            cur = conn.execute("DELETE FROM accounts WHERE account_id = ?", (account_id,))
            conn.execute("DELETE FROM quota_history WHERE account_id = ?", (account_id,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


SESSION_TTL_SECONDS = 400 * 86400  # 400 days (browser max), auto-refreshed on every visit


def make_session_token() -> str:
    exp = int(time.time()) + SESSION_TTL_SECONDS
    payload = f"admin:{exp}"
    sig = hmac.new(SESSION_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def verify_session_token(token: str) -> bool:
    if not token:
        return False
    parts = token.split(":")
    if len(parts) != 3:
        return False
    user, exp_str, sig = parts
    try:
        if int(exp_str) < int(time.time()):
            return False
    except ValueError:
        return False
    expected = hmac.new(
        SESSION_SECRET.encode("utf-8"), f"{user}:{exp_str}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(sig, expected)


class QuotaHandler(BaseHTTPRequestHandler):
    server_version = "QuotaHub/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Clean concise stdout logs for journald
        print(f"[{now_iso()}] {self.client_address[0]} {fmt % args}", flush=True)

    def _send_json(self, code: int, obj: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str) -> None:
        if not path.exists() or not path.is_file():
            self._send_json(404, {"error": "Not found"})
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> Tuple[Optional[Any], Optional[str]]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None, "Invalid Content-Length"
        if length <= 0 or length > 2 * 1024 * 1024:
            return None, "Body missing or too large"
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8")), None
        except Exception as exc:
            return None, f"Invalid JSON: {exc}"

    def _check_push_auth(self) -> bool:
        if not PUSH_TOKEN:
            return True
        auth = self.headers.get("Authorization", "")
        token = ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        elif self.headers.get("X-API-Key"):
            token = self.headers.get("X-API-Key", "").strip()
        return bool(token) and hmac.compare_digest(token, PUSH_TOKEN)

    def _is_dashboard_authed(self) -> bool:
        if not DASHBOARD_PASSWORD:
            return True
        if self._check_push_auth():
            return True
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return False
        c = cookies.SimpleCookie()
        try:
            c.load(raw_cookie)
        except Exception:
            return False
        morsel = c.get("qh_session")
        return bool(morsel and verify_session_token(morsel.value))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/health", "/healthz"):
            self._send_json(200, {"ok": True, "server_time": now_iso()})
            return

        if path == "/api/v1/auth/me":
            authed = self._is_dashboard_authed()
            extra = None
            if authed and DASHBOARD_PASSWORD:
                tok = make_session_token()
                extra = {
                    "Set-Cookie": f"qh_session={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_SECONDS}; Secure"
                }
            self._send_json(
                200,
                {
                    "auth_required": bool(DASHBOARD_PASSWORD),
                    "authenticated": authed,
                },
                extra_headers=extra,
            )
            return

        if path == "/api/v1/status":
            if not self._is_dashboard_authed():
                self._send_json(401, {"error": "Unauthorized"})
                return
            self._send_json(200, get_status_snapshot())
            return

        if path == "/api/v1/history":
            if not self._is_dashboard_authed():
                self._send_json(401, {"error": "Unauthorized"})
                return
            qs = parse_qs(parsed.query)
            aid = (qs.get("account_id") or [""])[0].strip()
            if not aid:
                self._send_json(400, {"error": "account_id is required"})
                return
            try:
                hours = float((qs.get("hours") or ["24"])[0])
            except ValueError:
                hours = 24.0
            self._send_json(200, {"account_id": aid, "points": get_account_history(aid, hours)})
            return

        if path in ("/", "/index.html"):
            self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/v1/login":
            data, err = self._read_json_body()
            if err or not isinstance(data, dict):
                self._send_json(400, {"error": err or "Invalid body"})
                return
            if not DASHBOARD_PASSWORD:
                self._send_json(200, {"ok": True})
                return
            pwd = str(data.get("password") or "")
            if not hmac.compare_digest(pwd, DASHBOARD_PASSWORD):
                self._send_json(401, {"error": "密码错误"})
                return
            tok = make_session_token()
            cookie_val = f"qh_session={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_SECONDS}; Secure"
            self._send_json(200, {"ok": True}, extra_headers={"Set-Cookie": cookie_val})
            return

        if path == "/api/v1/logout":
            cookie_val = "qh_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0; Secure"
            self._send_json(200, {"ok": True}, extra_headers={"Set-Cookie": cookie_val})
            return

        if path == "/api/v1/report":
            if not self._check_push_auth():
                self._send_json(401, {"error": "Invalid or missing Bearer token"})
                return
            data, err = self._read_json_body()
            if err:
                self._send_json(400, {"error": err})
                return

            raw_items: List[Any]
            if isinstance(data, list):
                raw_items = data
            elif isinstance(data, dict) and isinstance(data.get("accounts"), list):
                raw_items = data["accounts"]
            elif isinstance(data, dict):
                raw_items = [data]
            else:
                self._send_json(400, {"error": "Expected JSON object or array"})
                return

            if not raw_items or len(raw_items) > 100:
                self._send_json(400, {"error": "Must provide between 1 and 100 accounts"})
                return

            normalized: List[Dict[str, Any]] = []
            for idx, item in enumerate(raw_items):
                norm, nerr = normalize_account_payload(item)
                if nerr or not norm:
                    self._send_json(400, {"error": f"Item {idx}: {nerr}"})
                    return
                normalized.append(norm)

            updated = upsert_accounts(normalized)
            self._send_json(200, {"ok": True, "updated": updated, "server_time": now_iso()})
            return

        self._send_json(404, {"error": "Not found"})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/v1/accounts/"):
            if not self._is_dashboard_authed():
                self._send_json(401, {"error": "Unauthorized"})
                return
            aid = unquote(path[len("/api/v1/accounts/"):]).strip()
            if not aid:
                self._send_json(400, {"error": "Missing account_id"})
                return
            deleted = delete_account(aid)
            self._send_json(200, {"ok": True, "deleted": deleted})
            return
        self._send_json(404, {"error": "Not found"})


def main() -> None:
    init_db()
    server = ThreadingHTTPServer((BIND_HOST, PORT), QuotaHandler)
    print(f"[{now_iso()}] QuotaHub listening on http://{BIND_HOST}:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
