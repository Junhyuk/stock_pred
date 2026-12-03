#!/usr/bin/env python3
"""Select the credit check due at the actual KST clock after obtaining the publication lock."""
from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
RETIRED_SUNDAY_CRON = "30 22 * * 6"
SLOTS = {"45 22 * * *": "07:45", "30 9 * * 1-5": "18:30"}


def decide(slot: str, now: datetime, chart: dict) -> tuple[bool, str]:
    if slot == "07:30":
        return False, "primary_in_morning_workflow"
    if slot == "manual":
        return True, "manual"
    local = now.astimezone(KST)
    if local.time() < time.fromisoformat(slot):
        return False, "before_scheduled_slot"
    if slot == "07:45":
        names = (("official_last_primary_check", "official_last_check") if "official_last_check" in chart
                 else ("last_primary_check", "last_check"))
        for name in names:
            receipt = chart.get(name) or {}
            if receipt.get("slot") not in ("07:30", "07:45") or receipt.get("status") != "success":
                continue
            if receipt.get("coverage") != "full":
                continue
            try:
                stamp = datetime.fromisoformat(receipt.get("checked_at"))
            except (TypeError, ValueError):
                continue
            if (stamp.utcoffset() is not None and stamp <= now
                    and stamp.astimezone(KST).date() == local.date()):
                return False, "morning_credit_already_confirmed"
    return True, "due"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", choices=("", RETIRED_SUNDAY_CRON, *SLOTS), default="")
    parser.add_argument("--chart", type=Path, default=Path("docs/data/margin_credit_chart.json"))
    args = parser.parse_args()
    slot = "07:30" if args.schedule == RETIRED_SUNDAY_CRON else SLOTS.get(args.schedule, "manual")
    run, reason = decide(slot, datetime.now(UTC), json.loads(args.chart.read_bytes()))
    print(f"Credit {slot}: {reason}")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as stream:
            stream.write(f"run={str(run).lower()}\nslot={slot}\n")


if __name__ == "__main__":
    main()
