#!/usr/bin/env python3
"""
Local real-time quota collector for Agent Quota Hub.
- Codex: reads official rate_limits (5h primary + 7d secondary) from ~/.codex/sessions/**/*.jsonl
- Optional extra accounts: merges accounts from accounts.extra.json if present.

Prints JSON payload to stdout for use with:
  python3 pusher.py --source-cmd "python3 collector.py" --interval 30
"""

import glob
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
EXTRA_FILE = BASE_DIR / "accounts.extra.json"


def epoch_to_iso(ts: Optional[Any]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return None


def window_label(minutes: Optional[int], fallback: str) -> tuple:
    if not minutes:
        return fallback, f"{fallback} 额度"
    if minutes == 300:
        return "5h", "5小时额度"
    if minutes == 10080:
        return "7d", "7天额度"
    if minutes % 1440 == 0:
        days = minutes // 1440
        return f"{days}d", f"{days}天额度"
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours}h", f"{hours}小时额度"
    return f"{minutes}m", f"{minutes}分钟额度"


def collect_codex_account(
    account_id: str = "codex-mac-main",
    label: str = "5469 的 Codex",
) -> Optional[Dict[str, Any]]:
    pattern = os.path.expanduser("~/.codex/sessions/**/*.jsonl")
    files = sorted(glob.glob(pattern, recursive=True), key=os.path.getmtime, reverse=True)
    if not files:
        return None

    latest_rl = None
    latest_ts = ""
    for fp in files[:15]:
        try:
            with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in reversed(lines):
            if "rate_limits" not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            rl = payload.get("rate_limits") or obj.get("rate_limits")
            if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
                latest_rl = rl
                latest_ts = str(obj.get("timestamp") or "")
                break
        if latest_rl:
            break

    if not latest_rl:
        return None

    now_ts = time.time()
    quotas: List[Dict[str, Any]] = []

    for key, fallback_win in (("primary", "5h"), ("secondary", "7d")):
        bucket = latest_rl.get(key)
        if not isinstance(bucket, dict):
            continue
        win_code, win_name = window_label(bucket.get("window_minutes"), fallback_win)
        used_pct = float(bucket.get("used_percent") or 0.0)
        resets_at = bucket.get("resets_at")

        # If the recorded reset time is already in the past, the window has reset to 0%
        reset_iso = epoch_to_iso(resets_at)
        if resets_at is not None:
            try:
                if float(resets_at) <= now_ts:
                    used_pct = 0.0
                    reset_iso = None
            except (TypeError, ValueError):
                pass

        q_item: Dict[str, Any] = {
            "window": win_code,
            "label": win_name,
            "used_percent": round(used_pct, 2),
        }
        if reset_iso:
            q_item["reset_at"] = reset_iso
        quotas.append(q_item)

    plan = latest_rl.get("plan_type") or ""
    credits_obj = latest_rl.get("credits") if isinstance(latest_rl.get("credits"), dict) else {}
    balance = credits_obj.get("balance")
    note_parts = ["5469 的 Codex 账号（Mac 实时日志采集）"]
    if plan:
        note_parts.append(f"Plan: {plan}")
    if balance:
        try:
            note_parts.append(f"Credits: {float(balance):.2f}")
        except (TypeError, ValueError):
            pass

    status = "limited" if latest_rl.get("rate_limit_reached_type") else "ok"

    return {
        "account_id": account_id,
        "label": label,
        "agent": "codex",
        "note": " · ".join(note_parts),
        "status": status,
        "quotas": quotas,
        "meta": {
            "source": "codex_session_jsonl",
            "last_event_at": latest_ts,
        },
    }


def main() -> None:
    accounts: List[Dict[str, Any]] = []

    codex_acc = collect_codex_account()
    if codex_acc:
        accounts.append(codex_acc)

    if EXTRA_FILE.exists():
        try:
            extra = json.loads(EXTRA_FILE.read_text(encoding="utf-8"))
            if isinstance(extra, dict) and isinstance(extra.get("accounts"), list):
                accounts.extend(extra["accounts"])
            elif isinstance(extra, list):
                accounts.extend(extra)
        except Exception:
            pass

    print(json.dumps({"accounts": accounts}, ensure_ascii=False))


if __name__ == "__main__":
    main()
