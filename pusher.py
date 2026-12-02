#!/usr/bin/env python3
"""
30-second active quota pusher for Agent Quota Hub (https://tk.linyefan.com).
Zero external dependencies (Python 3 stdlib only).

Usage:
  1) Copy or edit accounts.json with your Antigravity / Codex accounts (or point --source-cmd to a collector script that prints JSON).
  2) Run:
     python3 pusher.py --url https://tk.linyefan.com/api/v1/report --token YOUR_PUSH_TOKEN --file accounts.json --interval 30
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone


def load_payload(file_path: str, source_cmd: str) -> dict:
    if source_cmd:
        out = subprocess.check_output(source_cmd, shell=True, timeout=20, text=True)
        data = json.loads(out)
    else:
        with open(file_path, "r", encoding="utf-8") as f:
            data = json.load(f)

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    hostname = socket.gethostname()

    def enrich(item: dict) -> dict:
        item.setdefault("host", hostname)
        item["reported_at"] = now_iso
        return item

    if isinstance(data, list):
        return {"accounts": [enrich(x) for x in data]}
    if isinstance(data, dict) and isinstance(data.get("accounts"), list):
        data["accounts"] = [enrich(x) for x in data["accounts"]]
        return data
    if isinstance(data, dict):
        return enrich(data)
    raise ValueError("Payload must be JSON object or array")


def push_once(url: str, token: str, payload: dict) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "QuotaHubPusher/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    p = argparse.ArgumentParser(description="Push agent quotas every N seconds")
    p.add_argument("--url", default=os.environ.get("QUOTA_URL", "https://tk.linyefan.com/api/v1/report"))
    p.add_argument("--token", default=os.environ.get("QUOTA_TOKEN", ""), required=False)
    p.add_argument("--file", default="accounts.json", help="JSON file containing account quota data")
    p.add_argument("--source-cmd", default="", help="Optional shell command that outputs quota JSON to stdout")
    p.add_argument("--interval", type=int, default=30, help="Push interval in seconds (default: 30)")
    p.add_argument("--once", action="store_true", help="Push once and exit")
    args = p.parse_args()

    if not args.token:
        print("Error: --token or QUOTA_TOKEN env var is required", file=sys.stderr)
        sys.exit(1)

    while True:
        ts = datetime.now().strftime("%H:%M:%S")
        try:
            payload = load_payload(args.file, args.source_cmd)
            res = push_once(args.url, args.token, payload)
            print(f"[{ts}] OK -> updated {res.get('updated')}", flush=True)
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            print(f"[{ts}] HTTP {e.code}: {err_body}", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"[{ts}] Error: {e}", file=sys.stderr, flush=True)

        if args.once:
            break
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    main()
