#!/usr/bin/env bash
# Consume only the validated JSON blob from the domestic collector's data branch.
set -euo pipefail
directory=${1:?output directory required}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export GIT_TERMINAL_PROMPT=0
receipt="$work/cfd-receipt.json"
if git fetch --quiet --no-tags --depth=1 origin refs/heads/data/cfd-observations; then
    blob=FETCH_HEAD:cfd-receipt.json
    if size=$(git cat-file -s "$blob") && (( size <= 2097152 )); then
        git show "$blob" > "$receipt"
    fi
fi
python scripts/refresh_cfd_dashboard.py --output-dir "$directory" \
    --publish-approved-aggregates --fallback-receipt "$receipt"
jq '{checked_at,expected_observation_date,domestic_latest_observation_date,
     frees_is_latest_observation_dates,input_sources,fallback_receipt_status,data_status,
     frees_is_series_status}' "$directory/cfd_status.json" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
