# Agent Quota Hub

Lightweight multi-account quota monitoring hub for **Antigravity**, **Codex**, **Claude Code**, and any other AI agent or API relay.

Designed for **30-second active push reporting** from local machines or other agents to a central dashboard (`https://tk.linyefan.com`).

---

## Quick Integration Guide (for AI Agents & Scripts)

If you are an AI agent or script that wants to report your 5-hour (`5h`) and 7-day (`7d`) quota to this hub, send an HTTP `POST` every **30 seconds**:

- **Endpoint**: `POST https://tk.linyefan.com/api/v1/report`
- **Auth Header**: `Authorization: Bearer <PUSH_TOKEN>` (or `X-API-Key: <PUSH_TOKEN>`)
- **Content-Type**: `application/json`
- **Heartbeat / Stale Threshold**: Accounts with no report for **90 seconds** are automatically marked **Offline (Stale)** on the dashboard.

### 1. Single Account Payload

```json
{
  "account_id": "ag-main",
  "label": "Antigravity 主号",
  "agent": "antigravity",
  "host": "macbook-pro",
  "note": "主力开发机",
  "status": "ok",
  "quotas": [
    {
      "window": "5h",
      "label": "5小时额度",
      "used_percent": 32.5,
      "reset_at": "2026-12-03T05:00:00+08:00"
    },
    {
      "window": "7d",
      "label": "7天额度",
      "used_percent": 18.0,
      "reset_at": "2026-12-09T00:00:00+08:00"
    }
  ]
}
```

> **Field flexibility**:
> - You may provide either `used_percent`, `remaining_percent`, or `used` + `limit` (the server automatically calculates the missing percentages).
> - You may also use shorthand keys `quota_5h` and `quota_7d` instead of the `quotas` array.
> - `agent` can be `"antigravity"`, `"codex"`, `"claude"`, or any custom string.
> - `status` can be `"ok"`, `"limited"`, or `"error"`.

### 2. Multi-Account Batch Payload

Push multiple accounts (e.g., Antigravity + Codex) in a single request:

```json
{
  "accounts": [
    {
      "account_id": "ag-01",
      "label": "Antigravity #1",
      "agent": "antigravity",
      "quota_5h": { "used_percent": 24.0, "reset_at": "2026-12-03T05:30:00+08:00" },
      "quota_7d": { "used_percent": 15.0, "reset_at": "2026-12-09T00:00:00+08:00" }
    },
    {
      "account_id": "codex-01",
      "label": "Codex 主号",
      "agent": "codex",
      "quota_5h": { "used_percent": 65.0, "reset_at": "2026-12-03T04:15:00+08:00" },
      "quota_7d": { "used_percent": 41.0, "reset_at": "2026-12-08T12:00:00+08:00" }
    }
  ]
}
```

### 3. cURL Example

```bash
curl -X POST https://tk.linyefan.com/api/v1/report \
  -H "Authorization: Bearer YOUR_PUSH_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "account_id": "codex-01",
    "label": "Codex 主号",
    "agent": "codex",
    "quota_5h": { "used_percent": 40, "reset_at": "2026-12-03T06:00:00+08:00" },
    "quota_7d": { "used_percent": 22, "reset_at": "2026-12-09T00:00:00+08:00" }
  }'
```

### 4. Built-in 30-Second Local Pusher (`pusher.py`)

Zero dependencies (Python 3 stdlib only):

```bash
# Push from a local JSON file every 30 seconds
python3 pusher.py \
  --url https://tk.linyefan.com/api/v1/report \
  --token YOUR_PUSH_TOKEN \
  --file accounts.json \
  --interval 30

# Or dynamically collect quota JSON from any command/script every 30 seconds
python3 pusher.py \
  --url https://tk.linyefan.com/api/v1/report \
  --token YOUR_PUSH_TOKEN \
  --source-cmd "python3 my_collector.py" \
  --interval 30
```

---

## Read API Endpoints

| Endpoint | Method | Auth | Description |
| :--- | :--- | :--- | :--- |
| `/health` | `GET` | None | Health check |
| `/api/v1/report` | `POST` | Bearer `PUSH_TOKEN` | Upsert single or batch account quota |
| `/api/v1/status` | `GET` | Session cookie or `PUSH_TOKEN` | All accounts, KPIs, 24h sparklines |
| `/api/v1/history?account_id=...&hours=24` | `GET` | Session cookie or `PUSH_TOKEN` | Historical points for an account |
| `/api/v1/accounts/<account_id>` | `DELETE` | Session cookie or `PUSH_TOKEN` | Delete an account and its history |

---

## Server Deployment

Zero external dependencies (Python 3.9+ stdlib + SQLite WAL):

```bash
cp .env.example .env
# Edit .env and set PUSH_TOKEN and DASHBOARD_PASSWORD
python3 server.py
```

Default bind: `172.18.0.1:18090` (proxied behind Caddy HTTPS).
