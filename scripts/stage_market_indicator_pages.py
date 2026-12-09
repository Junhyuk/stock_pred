#!/usr/bin/env python3
"""Stage tracked Pages files with a freshly built or verified last-good native chart database."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.export_market_indicator_sqlite import (
    DATABASE,
    MANIFEST,
    MAX_SIZE,
    compact,
    export,
    read_only,
    verify_pair,
)

from scripts.export_stock_radar_forecasts import stage_forecasts
from scripts.export_stock_radar_credit import stage_credit


def download(base_url, filename, destination, limit, request_id=None):
    url = f"{base_url.rstrip('/')}/{filename}"
    request = (Request(f"{url}?release_check={request_id}", headers={"Cache-Control": "no-cache"})
               if request_id else url)
    with urlopen(request, timeout=15) as response:
        data = response.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError(f"invalid response length for {filename}")
    (destination / filename).write_bytes(data)


def fetch_previous_pair(base_url, destination, *, allow_missing):
    """Verify two CDN resources from the same publication before using either."""
    remote = base_url.startswith(("http://", "https://"))
    attempts = 3 if remote else 1
    only_missing_manifests = True
    for attempt in range(attempts):
        request_id = uuid4().hex if remote else None
        try:
            download(base_url, MANIFEST, destination, 4096, request_id)
            only_missing_manifests = False
            download(base_url, DATABASE, destination, MAX_SIZE, request_id)
            return verify_pair(destination)
        except (OSError, ValueError) as error:
            if not isinstance(error, HTTPError) or error.code != 404:
                only_missing_manifests = False
            if attempt + 1 == attempts:
                if allow_missing and only_missing_manifests:
                    return None  # First release, with no manifest on any attempt.
                raise
            logging.warning("Previous Pages pair unavailable or inconsistent, retrying both files (%d/%d)",
                            attempt + 1, attempts)
            time.sleep(attempt + 1)


def source_dates(directory):
    with read_only(directory / DATABASE) as db:
        meta = dict(db.execute("SELECT key,value FROM meta"))
    generated = datetime.fromisoformat(meta.get("catalog_generated_at", meta["generated_at"]))
    return meta["as_of_date"], generated


def prepare_publication(data_dir, stage, previous, base_url, *, require_current=False):
    try:
        candidate = export(data_dir, stage)
    except Exception:
        if require_current:
            raise
        logging.exception("Chart generation failed, checking the previously deployed public pair")
        fetch_previous_pair(base_url, previous, allow_missing=False)
        return previous

    # A code-only rebuild (or a different SQLite runtime) can change bytes without
    # changing the source catalog's timestamp. The native client requires a new
    # timestamp for a different digest, and rejects replay of an older release.
    manifest = fetch_previous_pair(base_url, previous, allow_missing=True)
    if manifest is None:
        return stage
    as_of, source_time = source_dates(stage)
    previous_as_of, previous_source = source_dates(previous)
    if as_of < previous_as_of or source_time < previous_source:
        if require_current:
            raise ValueError("staged catalog predates deployed market data")
        return previous
    last_time = datetime.fromisoformat(manifest["generated_at"])
    if manifest == candidate or last_time < source_time:
        return stage
    if last_time > source_time:
        replay = export(data_dir, stage, generated_at=manifest["generated_at"])
        if replay == manifest:
            return previous
    publication_time = max(
        datetime.now(UTC),
        source_time + timedelta(microseconds=1),
        last_time + timedelta(microseconds=1),
    )
    export(data_dir, stage, generated_at=publication_time.isoformat())
    return stage


def stage_database(data_dir, target, previous_base_url, *, require_current=False):
    with tempfile.TemporaryDirectory() as scratch:
        stage, previous = Path(scratch) / "candidate", Path(scratch) / "previous"
        previous.mkdir()
        pair = prepare_publication(data_dir, stage, previous, previous_base_url, require_current=require_current)
        target.mkdir(parents=True, exist_ok=True)
        for name in (DATABASE, MANIFEST):
            shutil.copyfile(pair / name, target / name)
        if require_current:
            stage_radar_markets(target)


def stage_radar_markets(data_dir):
    """Publish individually loadable histories from the same verified public SQLite."""
    manifest = verify_pair(data_dir)
    target = data_dir / "radar-markets"
    with tempfile.TemporaryDirectory(dir=data_dir) as scratch, read_only(data_dir / DATABASE) as db:
        staged = Path(scratch) / target.name
        (staged / "series").mkdir(parents=True)
        release = {"schema_version": 1, "database_sha256": manifest["sha256"]}
        meta = dict(db.execute("SELECT key, value FROM meta"))

        def details(table):
            return [json.loads(row[0]) for row in db.execute(f"SELECT payload_json FROM {table} ORDER BY ordinal")]

        def write(path, payload):
            (staged / path).write_text(compact({**release, **payload}) + "\n", encoding="utf-8")

        series = []
        for sid, metadata, first, last in db.execute(
            "SELECT id, metadata_json, first_date, last_date FROM series ORDER BY rowid"
        ):
            if re.fullmatch(r"[a-z0-9_]+", sid) is None:
                raise ValueError(f"invalid market series identifier: {sid}")
            row = json.loads(metadata)
            observations = list(db.execute(
                "SELECT date, value FROM observations WHERE series_id = ? ORDER BY date", (sid,)
            ))
            history = {key: row.pop(key) for key in ("release_dates", "release_urls", "source_receipts") if key in row}
            write(f"series/{sid}.json", {**history, "id": sid, "points": observations})
            series.append({
                **row,
                "first_date": first,
                "last_date": last,
                "point_count": sum(value is not None for _, value in observations),
                "latest_value": next((value for _, value in reversed(observations) if value is not None), None),
            })
        write("index.json", {
            "as_of_date": meta["as_of_date"],
            "generated_at": manifest["generated_at"],
            "series": series,
            "model_links": details("model_links"),
        })
        write("calendar.json", {"events": details("events"), "releases": details("releases")})
        staged.rename(target)


def stage_pages(target, previous_base_url, *, credit_key=""):
    # A fresh staging directory prevents a retry from picking up private/untracked files.
    target.mkdir(parents=True, exist_ok=True)
    if any(target.iterdir()):
        raise ValueError("Pages staging directory must be empty")
    names = subprocess.check_output(["git", "ls-files", "-z", "docs"], cwd=ROOT)
    for name in names.decode().split("\0"):
        if not name:
            continue
        source = ROOT / name
        if source.is_symlink() or source.suffix in {".sqlite", ".db", ".duckdb"}:
            raise ValueError(f"unexpected file in tracked Pages content: {name}")
        staged = target / source.relative_to(ROOT / "docs")
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, staged)
    now = datetime.now(UTC)
    stage_forecasts(target / "data", ROOT / "configs/stock_radar_forecast_approvals.json", now)
    # All callers, including an earlier reusable workflow checking out a newer
    # data revision, must retain the official credit file in the site artifact.
    stage_credit(target / "data", previous_base_url, credit_key, now.astimezone(ZoneInfo("Asia/Seoul")).date())
    stage_database(target / "data", target / "data", previous_base_url, require_current=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--previous-base-url", required=True, help="Previously deployed data/ URL")
    args = parser.parse_args()
    stage_pages(args.output_dir, args.previous_base_url, credit_key=os.environ.pop("DATA_GO_KR_SERVICE_KEY", "").strip())
