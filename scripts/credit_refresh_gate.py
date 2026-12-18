#!/usr/bin/env python3
"""Select the credit check due at the actual KST clock after obtaining the publication lock."""
from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
RETIRED_SUNDAY_CRON = "30 22 * * 6"
SLOTS = {"45 22 * * *": "07:45", "30 9 * * 1-5": "18:30"}
EVENING_CATCHUP_END = time(6)


def scheduled_at(slot: str, now: datetime) -> datetime:
    """Allow a queued evening check to cross midnight, well before morning publication."""
    local = now.astimezone(KST)
    day = local.date()
    if slot == "18:30" and local.time() < EVENING_CATCHUP_END:
        day -= timedelta(days=1)
    return datetime.combine(day, time.fromisoformat(slot), tzinfo=KST)


def decide(slot: str, now: datetime, chart: dict) -> tuple[bool, str]:
    if slot == "07:30":
        return False, "primary_in_morning_workflow"
    if slot == "manual":
        return True, "manual"
    start = scheduled_at(slot, now)
    if now < start:
        return False, "before_scheduled_slot"
    prefix = "official_" if "official_last_check" in chart else ""
    slots = ("07:30", "07:45") if slot == "07:45" else ("18:30",)
    for name in ("last_primary_check", "last_check"):
        receipt = chart.get(prefix + name) or {}
        if (receipt.get("slot") not in slots or receipt.get("status") != "success"
                or receipt.get("coverage") != "full"):
            continue
        try:
            stamp = datetime.fromisoformat(receipt.get("checked_at"))
        except (TypeError, ValueError):
            continue
        if stamp.utcoffset() is None or stamp > now:
            continue
        if slot == "18:30" and stamp >= start:
            return False, "evening_credit_already_confirmed"
        if slot == "07:45" and stamp.astimezone(KST).date() == start.date():
            return False, "morning_credit_already_confirmed"
    return True, "due"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", choices=("", RETIRED_SUNDAY_CRON, *SLOTS), default="")
    parser.add_argument("--chart", type=Path, default=Path("docs/data/margin_credit_chart.json"))
    args = parser.parse_args()
    slot = "07:30" if args.schedule == RETIRED_SUNDAY_CRON else SLOTS.get(args.schedule, "manual")
    now = datetime.now(UTC)
    run, reason = decide(slot, now, json.loads(args.chart.read_bytes()))
    print(f"Credit {slot}: {reason}")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as stream:
            stream.write(f"run={str(run).lower()}\nslot={slot}\n")
            if run and slot == "18:30":
                stream.write(f"session_date={scheduled_at(slot, now).date().isoformat()}\n")


if __name__ == "__main__":
    main()
