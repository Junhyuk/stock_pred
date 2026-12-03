#!/usr/bin/env bash
# Run on the domestic collector. Only the validated aggregate receipt leaves this machine.
set -euo pipefail
umask 077
export GIT_TERMINAL_PROMPT=0
collector=$(cd "$(dirname "$0")/.." && pwd)
remote=$(git -C "$collector" remote get-url origin)
branch=refs/heads/data/cfd-observations
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
git init -q --bare "$work/git"
repo=(git --git-dir="$work/git")
"${repo[@]}" fetch --quiet --no-tags --depth=1 "$remote" refs/heads/master
mkdir "$work/seed"
for file in cfd_market_history.json cfd_frees_is_history.json cfd_status.json; do
    "${repo[@]}" show "FETCH_HEAD:docs/data/$file" > "$work/seed/$file"
done
remote_ref=$("${repo[@]}" ls-remote --heads "$remote" "$branch")
parent=()
if [[ -n "$remote_ref" ]]; then
    "${repo[@]}" fetch --quiet --no-tags --depth=1 "$remote" "$branch"
    previous=$("${repo[@]}" rev-parse FETCH_HEAD)
    parent=(-p "$previous")
fi
"${CFD_PYTHON:-python3}" "$collector/scripts/refresh_cfd_dashboard.py" --output-dir "$work/seed" \
    --publish-approved-aggregates --export-receipt "$work/cfd-receipt.json"
if [[ -n "$remote_ref" ]]; then
    "${repo[@]}" show "$previous:cfd-receipt.json" > "$work/previous.json"
    jq -e --slurp '
        def last_dates: [.latest.observation_date, .markets.KOSPI[-1].date,
                         .markets.KOSDAQ[-1].date, .series.with_margin[-1].date,
                         .series.without_margin[-1].date];
        (.[0] | last_dates) as $old | (.[1] | last_dates) as $new |
        all(range(0; $old | length); $new[.] >= $old[.])
    ' "$work/previous.json" "$work/cfd-receipt.json" > /dev/null
fi
blob=$("${repo[@]}" hash-object -w "$work/cfd-receipt.json")
if [[ -n "$remote_ref" ]] && [[ "$blob" = "$("${repo[@]}" rev-parse "$previous:cfd-receipt.json")" ]]; then
    exit 0
fi
tree=$(printf '100644 blob %s\tcfd-receipt.json\n' "$blob" | "${repo[@]}" mktree)
commit=$("${repo[@]}" -c user.name='CFD collector' -c user.email='cfd-collector@users.noreply.github.com' \
    commit-tree "$tree" "${parent[@]}" -m 'Update verified official CFD aggregates')
"${repo[@]}" push --quiet "$remote" "$commit:$branch"
echo "Published CFD aggregate receipt $commit"
