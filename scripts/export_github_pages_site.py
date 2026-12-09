#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from roboquant.config import get_database_path, load_config
from roboquant.dashboard.dashboard_service import (
    get_latest_dashboard_snapshot,
    get_latest_news,
    get_market_move_explanations,
    get_today_market_snapshot,
    get_tomorrow_market_snapshot,
    get_top20_upside_recommendations,
    get_top50_universe,
)
from roboquant.dashboard.local_llm_news_service import get_local_llm_news_status
from roboquant.dashboard.long_short_service import get_latest_long_short
from roboquant.dashboard.marketnewsfeed_llm_service import get_marketnewsfeed_llm_status
from roboquant.dashboard.price_forecast_service import get_top20_price_forecast
from roboquant.db import connect_database, get_table_columns, table_exists
from roboquant.index_forecast.automation_state import public_payload_paths
from roboquant.market_anchor_shadow import get_market_anchor_shadow
from roboquant.market_us_linkage import get_market_us_linkage_shadow

DEFAULT_OUTPUT = ROOT / "reports" / "github_pages_site"
DISCLAIMER = "연구·정보제공용 대시보드입니다. 투자 판단과 책임은 사용자 본인에게 있으며 수익을 보장하지 않습니다."
INDEX_FORECAST_PAGE_FILES = (
    "radar/index.html",
    "radar/app.js",
    "radar/clock.js",
    "radar/chart.js",
    "radar/chart.css",
    "radar/radar.css",
    "radar/forecast.js",
    "radar/forecast.css",
    "radar/forecast-data.js",
    "radar/flow.js",
    "radar/markets.js",
    "radar/markets-data.js",
    "radar/markets.css",
    "index-forecast.html",
    "reliable-index-forecast.html",
    "assets/index-forecast.js",
    "assets/forecast-market-tabs.js",
    "assets/benchmark-forecasts.js",
    "assets/benchmarks/kospi200-1y.png",
    "assets/benchmarks/kosdaq150-1y.png",
    "assets/economic-calendar.js",
    "assets/margin-credit.css",
    "assets/margin-credit.js",
    "assets/market-indicators.js",
    "assets/unofficial-numerics.js",
    "assets/cross-assets.js",
    "assets/market-data-explorer.js",
    "assets/market-data-explorer.css",
    "assets/forecast-ranges.js",
    "assets/bc-forecast-view.js",
    "assets/model-b.js",
    "assets/model-c.js",
    "assets/kospi-flow.js",
    "assets/kospi-flow.css",
    "assets/overseas-market-charts.css",
    "assets/overseas-market-charts.js",
    "assets/cfd-balance.js",
    "assets/cfd-balance.css",
    "data/overseas-institutional-holdings.json",
    "data/index_forecast.json",
    # Copy the local GPU results during static export; the runner allowlist is separate.
    "data/model_b_forecast.json",
    "data/model_b_accuracy.json",
    "data/model_c_forecast.json",
    "data/bc-preview.json",
)


def _preserve_index_forecast_pages(output: Path) -> dict[str, bytes]:
    preserved: dict[str, bytes] = {}
    sources = [output]
    repo_docs = ROOT / "docs"
    if repo_docs.resolve() != output.resolve():
        sources.append(repo_docs)
    for base in sources:
        files = [*(base / rel for rel in INDEX_FORECAST_PAGE_FILES), *public_payload_paths(base / "data")]
        for path in files:
            rel = path.relative_to(base).as_posix()
            if rel not in preserved and path.is_file():
                preserved[rel] = path.read_bytes()
    return preserved


def _restore_index_forecast_pages(output: Path, preserved: dict[str, bytes]) -> None:
    for rel, data in preserved.items():
        dest = output / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export a static GitHub Pages dashboard.")
    parser.add_argument("--config", default="configs/top50_normal.yaml")
    parser.add_argument("--today-config", default="configs/today_update.yaml")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--run-status", default="manual")
    parser.add_argument("--run-result-file", default=None)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    run_result = _read_json_file(args.run_result_file) if args.run_result_file else {}
    result = export_site(
        config_path=args.config,
        today_config_path=args.today_config,
        output_dir=args.output,
        run_status=args.run_status,
        run_result=run_result,
    )
    print(json.dumps(result, ensure_ascii=False, default=str))


def export_site(
    *,
    config_path: str | Path = "configs/top50_normal.yaml",
    today_config_path: str | Path = "configs/today_update.yaml",
    output_dir: str | Path = DEFAULT_OUTPUT,
    run_status: str = "manual",
    run_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = load_config(config_path)
    today_config = load_config(today_config_path)
    output = Path(output_dir)
    data_dir = output / "data"
    assets_dir = output / "assets"
    landing = (ROOT / "docs" / "index.html").read_bytes()
    preserved = _preserve_index_forecast_pages(output)
    if output.exists():
        shutil.rmtree(output)
    data_dir.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)

    database = get_database_path(config)
    conn = connect_database(database, read_only=database.exists(), initialize_schema=not database.exists())
    try:
        payloads = _build_payloads(conn, today_config)
    finally:
        conn.close()

    manifest = {
        "generated_at": _utcnow().isoformat(timespec="seconds") + "Z",
        "status": run_status,
        "disclaimer": DISCLAIMER,
        "source": {
            "config": str(config_path),
            "universe_rule": config.get("universe", {}).get("rule", "prediction_top_market_cap"),
            "publish_surface": "github_pages_static_summary",
        },
        "run_result": _sanitize(run_result or {}),
        "data_files": sorted(f"{name}.json" for name in payloads),
    }
    payloads["manifest"] = manifest

    for name, payload in payloads.items():
        _write_json(data_dir / f"{name}.json", _sanitize(payload))
    asset_version = _asset_version(str(manifest["generated_at"]))
    (output / "index.html").write_bytes(landing)
    (output / "dashboard.html").write_text(_dashboard_html(asset_version), encoding="utf-8")
    (assets_dir / "site.css").write_text(_site_css(), encoding="utf-8")
    (assets_dir / "site.js").write_text(_site_js(), encoding="utf-8")
    (output / ".nojekyll").write_text("", encoding="utf-8")
    _restore_index_forecast_pages(output, preserved)
    return {
        "status": "exported",
        "output": str(output),
        "files": len(list(output.rglob("*"))),
        "data_files": len(payloads),
    }


def _build_payloads(conn, today_config: dict[str, Any]) -> dict[str, Any]:
    payloads = {
        "dashboard": _safe_payload(lambda: get_latest_dashboard_snapshot(conn)),
        "today": _safe_payload(lambda: get_today_market_snapshot(conn, today_config)),
        "tomorrow": _safe_payload(lambda: get_tomorrow_market_snapshot(conn, today_config)),
        "top20_upside_3M": _safe_payload(lambda: get_top20_upside_recommendations(conn, horizon="3M", limit=20)),
        "top20_price_forecast": _safe_payload(
            lambda: get_top20_price_forecast(conn, horizons="3M,6M,9M,1Y", limit=20, base_horizon="3M")
        ),
        "top50_3M": _safe_payload(lambda: get_top50_universe(conn, horizon="3M", universe_rule="prediction_top_market_cap")),
        "long_short_2M": _safe_payload(lambda: get_latest_long_short(conn, horizon="2M")),
        "market_move_explanations": _safe_payload(
            lambda: get_market_move_explanations(conn, date="latest", scope="top50", limit=100, config=today_config)
        ),
        "news_latest": {"items": _safe_payload(lambda: _latest_news_items(conn, limit=50), fallback=[])},
    }
    payloads["x_market_news_status"] = _safe_payload(lambda: _x_market_news_status(conn))
    payloads["news_signal_latest"] = _safe_payload(lambda: _latest_news_signals(conn))
    payloads["official_news_status"] = _safe_payload(lambda: _official_news_status(conn))
    payloads["news_url_crawl"] = _safe_payload(lambda: _news_url_crawl_payload(conn))
    payloads["x_news_top20_impact"] = _safe_payload(lambda: _x_news_top20_impact(conn))
    payloads["x_market_outlook_impact"] = _safe_payload(lambda: _x_market_outlook_impact(conn))
    payloads["premarket_shadow"] = _safe_payload(lambda: _premarket_shadow_payload(conn))
    payloads["market_anchor_shadow"] = _safe_payload(lambda: get_market_anchor_shadow(conn))
    payloads["market_us_linkage_shadow"] = _safe_payload(lambda: get_market_us_linkage_shadow(conn))
    # Public Pages receives aggregate health and gate state only, never headline text or LLM summaries.
    payloads["marketnewsfeed_llm_status"] = _safe_payload(
        lambda: get_marketnewsfeed_llm_status(conn, aggregate_only=True)
    )
    # Static Pages receives aggregate health and gate state only. It never
    # includes local summaries, headline text, source URLs, or reasoning.
    payloads["local_llm_news_status"] = _safe_payload(
        lambda: get_local_llm_news_status(conn, aggregate_only=True)
    )
    payloads["validation"] = _validate_payloads(payloads)
    return payloads


def _premarket_shadow_payload(conn) -> dict[str, Any]:
    stages = []
    for stage, label in (
        ("preliminary_after_close", "장마감 예비"),
        ("final_premarket", "미국장 마감 최종"),
    ):
        feature_state = None
        if table_exists(conn, "premarket_features_daily"):
            feature_state = conn.execute(
                """
                SELECT
                  prediction_date,
                  MAX(asof_date) AS asof_date,
                  BOOL_AND(COALESCE(is_final_close, FALSE)) AS is_final_close,
                  MAX(prediction_cutoff) AS prediction_cutoff
                FROM premarket_features_daily
                WHERE forecast_stage = ?
                GROUP BY prediction_date
                ORDER BY prediction_date DESC
                LIMIT 1
                """,
                [stage],
            ).fetchone()
        items: list[dict[str, Any]] = []
        if table_exists(conn, "premarket_shadow_forecasts"):
            frame = conn.execute(
                """
                SELECT
                  prediction_date,
                  asof_date,
                  market,
                  prediction_cutoff,
                  available_at,
                  is_final_close,
                  ridge_expected_return,
                  ridge_gap_return,
                  ridge_intraday_return,
                  component_expected_return,
                  up_probability,
                  classifier_direction,
                  ridge_direction,
                  direction_agreement,
                  global_risk_score,
                  regime,
                  recommended_cash_ratio,
                  risk_gate_status,
                  model_version,
                  feature_version,
                  created_at
                FROM premarket_shadow_forecasts
                WHERE forecast_stage = ?
                QUALIFY ROW_NUMBER() OVER (
                  PARTITION BY market
                  ORDER BY prediction_date DESC, created_at DESC
                ) = 1
                ORDER BY CASE market WHEN 'KOSPI' THEN 1 WHEN 'KOSDAQ' THEN 2 ELSE 3 END, market
                """,
                [stage],
            ).fetchdf()
            items = frame.to_dict(orient="records")
        prediction_date = feature_state[0] if feature_state else None
        asof_date = feature_state[1] if feature_state else None
        is_final_close = bool(feature_state[2]) if feature_state and feature_state[2] is not None else False
        prediction_cutoff = feature_state[3] if feature_state else None
        if items:
            prediction_date = items[0].get("prediction_date") or prediction_date
            asof_date = items[0].get("asof_date") or asof_date
            prediction_cutoff = items[0].get("prediction_cutoff") or prediction_cutoff
        stages.append(
            {
                "stage": stage,
                "label": label,
                "status": "ready" if items else "not_ready",
                "prediction_date": prediction_date,
                "asof_date": asof_date,
                "prediction_cutoff": prediction_cutoff,
                "is_final_close": is_final_close,
                "items": items,
            }
        )
    return {
        "status": "ready" if any(stage["items"] for stage in stages) else "not_ready",
        "production_weight": 0.0,
        "stages": stages,
        "message": "검증 중인 shadow 예측이며 production 추천에는 반영되지 않습니다.",
    }


def _latest_news_items(conn, *, limit: int = 50) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for item in get_latest_news(conn, limit=limit):
        normalized = dict(item)
        normalized.setdefault("kind", "stock_news")
        normalized.setdefault("source_name", normalized.get("source_name") or "news_articles")
        items.append(normalized)
    items.extend(_latest_market_news_items(conn, limit=limit))
    return _dedupe_sort_news(items, limit=limit)


def _latest_market_news_items(conn, *, limit: int = 50) -> list[dict[str, Any]]:
    if not table_exists(conn, "market_news_feed"):
        return []
    frame = conn.execute(
        """
        SELECT
          article_id,
          source,
          category,
          title,
          summary,
          link,
          pub_date,
          tickers_json,
          themes_json,
          sentiment_score,
          collected_at
        FROM market_news_feed
        ORDER BY pub_date DESC NULLS LAST, collected_at DESC NULLS LAST
        LIMIT ?
        """,
        [int(limit)],
    ).fetchdf()
    items: list[dict[str, Any]] = []
    for item in frame.to_dict(orient="records"):
        item["kind"] = "market_news"
        item["source_name"] = item.get("source") or "market_news_feed"
        item["description"] = item.get("summary") or ""
        items.append(item)
    return items


def _dedupe_sort_news(items: list[dict[str, Any]], *, limit: int) -> list[dict[str, Any]]:
    seen: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for item in items:
        key = str(item.get("article_id") or item.get("link") or f"{item.get('title')}|{item.get('pub_date')}")
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    deduped.sort(key=_news_sort_key, reverse=True)
    return deduped[: int(limit)]


def _news_sort_key(item: dict[str, Any]) -> str:
    value = item.get("pub_date") or item.get("query_date") or item.get("collected_at") or ""
    return str(value)


def _latest_news_signals(conn) -> dict[str, Any]:
    if not table_exists(conn, "news_signal_daily"):
        return {
            "status": "not_collected",
            "asof_date": None,
            "summary": {"count": 0, "negative_max": 0.0, "source_diversity_max": 0.0},
            "items": [],
            "messages": ["뉴스 신호 테이블이 없습니다."],
        }
    row = conn.execute("SELECT MAX(signal_date) FROM news_signal_daily").fetchone()
    asof = row[0] if row else None
    if asof is None:
        return {
            "status": "not_collected",
            "asof_date": None,
            "summary": {"count": 0, "negative_max": 0.0, "source_diversity_max": 0.0},
            "items": [],
            "messages": ["뉴스 신호가 아직 생성되지 않았습니다."],
        }
    columns = set(get_table_columns(conn, "news_signal_daily"))
    order_column = "news_negative_attention_score" if "news_negative_attention_score" in columns else "news_attention_score"
    frame = conn.execute(
        f"""
        SELECT *
        FROM news_signal_daily
        WHERE signal_date = ?
        ORDER BY
          CASE WHEN scope = 'market' THEN 0 ELSE 1 END,
          {order_column} DESC NULLS LAST,
          symbol
        LIMIT 100
        """,
        [asof],
    ).fetchdf()
    defaults = {
        "news_negative_attention_score": 0.0,
        "news_bias_adjusted_sentiment_score": 0.5,
        "news_source_diversity_score": 0.0,
    }
    for column, default in defaults.items():
        if column not in frame.columns:
            frame[column] = default
    items = frame.to_dict(orient="records")
    negative_values = [
        float(item.get("news_negative_attention_score") or 0.0)
        for item in items
        if item.get("news_negative_attention_score") is not None
    ]
    diversity_values = [
        float(item.get("news_source_diversity_score") or 0.0)
        for item in items
        if item.get("news_source_diversity_score") is not None
    ]
    return {
        "status": "ready" if items else "not_collected",
        "asof_date": asof,
        "summary": {
            "count": len(items),
            "negative_max": max(negative_values) if negative_values else 0.0,
            "source_diversity_max": max(diversity_values) if diversity_values else 0.0,
        },
        "items": items,
        "messages": [] if items else ["뉴스 신호가 비어 있습니다."],
    }


def _x_market_news_status(conn) -> dict[str, Any]:
    count = 0
    latest_pub_date = None
    if table_exists(conn, "market_news_feed"):
        row = conn.execute(
            """
            SELECT COUNT(*), MAX(pub_date)
            FROM market_news_feed
            WHERE source = 'x_marketnews_feed'
            """
        ).fetchone()
        count = int(row[0] or 0)
        latest_pub_date = row[1]
    latest_failure = None
    if table_exists(conn, "collection_failures"):
        frame = conn.execute(
            """
            SELECT collected_at, error_message
            FROM collection_failures
            WHERE step = 'collect_x_market_news'
               OR source = 'x_marketnews_feed'
            ORDER BY collected_at DESC
            LIMIT 1
            """
        ).fetchdf()
        if not frame.empty:
            latest_failure = frame.iloc[0].to_dict()
    status = "ready" if count > 0 else "missing_key" if _is_missing_x_token_failure(latest_failure) else "not_collected"
    messages = []
    if status == "missing_key":
        messages.append("X 뉴스 미수집: X_BEARER_TOKEN 설정 필요")
    elif status == "not_collected":
        messages.append("X 뉴스 미수집: collect_x_market_news.py 실행 필요")
    return {
        "status": status,
        "source": "x_marketnews_feed",
        "count": count,
        "latest_pub_date": latest_pub_date,
        "latest_failure_at": None if latest_failure is None else latest_failure.get("collected_at"),
        "messages": messages,
    }


def _is_missing_x_token_failure(latest_failure: dict[str, Any] | None) -> bool:
    if not latest_failure:
        return False
    return "X_BEARER_TOKEN" in str(latest_failure.get("error_message") or "")


def _x_news_top20_impact(conn) -> dict[str, Any]:
    if not table_exists(conn, "x_news_prediction_impact_daily"):
        return _empty_x_impact_payload("x_news_prediction_impact_daily 테이블이 없습니다.")
    row = conn.execute("SELECT MAX(asof_date) FROM x_news_prediction_impact_daily").fetchone()
    asof = row[0] if row else None
    if asof is None:
        return _empty_x_impact_payload("X 뉴스 영향도 미생성: X 뉴스 수집 또는 build_x_news_impact_analysis.py 실행 필요")
    frame = conn.execute(
        """
        SELECT *
        FROM x_news_prediction_impact_daily
        WHERE asof_date = ?
        ORDER BY ABS(pred_prob_delta) DESC NULLS LAST, ABS(rank_delta) DESC NULLS LAST, rank_with_x
        LIMIT 100
        """,
        [asof],
    ).fetchdf()
    items = frame.to_dict(orient="records")
    return {
        "status": "ready" if items else "not_collected",
        "asof_date": asof,
        "summary": {
            "count": len(items),
            "top20_changed": sum(1 for item in items if bool(item.get("top20_with_x")) != bool(item.get("top20_without_x"))),
            "max_probability_delta": max((abs(float(item.get("pred_prob_delta") or 0.0)) for item in items), default=0.0),
        },
        "items": items,
        "messages": [] if items else ["X 뉴스 영향도 미생성: X 뉴스 수집 또는 build_x_news_impact_analysis.py 실행 필요"],
    }


def _x_market_outlook_impact(conn) -> dict[str, Any]:
    if not table_exists(conn, "x_market_outlook_impact_daily"):
        return _empty_x_impact_payload("x_market_outlook_impact_daily 테이블이 없습니다.")
    row = conn.execute("SELECT MAX(asof_date) FROM x_market_outlook_impact_daily").fetchone()
    asof = row[0] if row else None
    if asof is None:
        return _empty_x_impact_payload("X 시장전망 영향도 미생성: X 뉴스 수집 또는 build_x_news_impact_analysis.py 실행 필요")
    frame = conn.execute(
        """
        SELECT *
        FROM x_market_outlook_impact_daily
        WHERE asof_date = ?
        ORDER BY
          CASE WHEN horizon = 'TODAY' THEN 0 WHEN horizon = 'WEEK' THEN 1 ELSE 2 END,
          CASE WHEN market = 'KOSPI' THEN 0 WHEN market = 'KOSDAQ' THEN 1 ELSE 2 END
        LIMIT 20
        """,
        [asof],
    ).fetchdf()
    items = frame.to_dict(orient="records")
    return {
        "status": "ready" if items else "not_collected",
        "asof_date": asof,
        "summary": {
            "count": len(items),
            "max_expected_return_delta": max((abs(float(item.get("expected_return_delta") or 0.0)) for item in items), default=0.0),
        },
        "items": items,
        "messages": [] if items else ["X 시장전망 영향도 미생성: X 뉴스 수집 또는 build_x_news_impact_analysis.py 실행 필요"],
    }


def _empty_x_impact_payload(message: str) -> dict[str, Any]:
    return {
        "status": "not_collected",
        "asof_date": None,
        "summary": {"count": 0},
        "items": [],
        "messages": [message],
    }


def _official_news_status(conn) -> dict[str, Any]:
    counts = {
        "news_articles": _table_count(conn, "news_articles"),
        "market_news_feed": _table_count(conn, "market_news_feed"),
        "marketnewsfeed_site": _market_news_source_count(conn, "marketnewsfeed_site"),
        "marketnewsfeed_headlines": _table_count(conn, "marketnewsfeed_headlines"),
        "telegram_marketfeed": _telegram_channel_count(conn, "marketfeed"),
        "x_market_news_feed": _market_news_source_count(conn, "x_marketnews_feed"),
        "bigkinds_issue_daily": _table_count(conn, "bigkinds_issue_daily"),
        "global_news_events": _table_count(conn, "global_news_events"),
        "dart_disclosures": _table_count(conn, "dart_disclosures"),
        "official_market_prices": _table_count(conn, "official_market_prices"),
        "news_url_crawl_cache": _table_count(conn, "news_url_crawl_cache"),
    }
    failures = _recent_official_failures(conn)
    missing = [
        item
        for item in failures
        if "required" in str(item.get("error_message", "")).lower()
        or "requires" in str(item.get("error_message", "")).lower()
        or "not configured" in str(item.get("error_message", "")).lower()
    ]
    status = "ready" if any(counts.values()) and not missing else "partial_ready" if any(counts.values()) else "not_collected"
    messages = [f"{item.get('source')}: {item.get('error_message')}" for item in missing[:5]]
    return {
        "status": status,
        "counts": counts,
      "marketnewsfeed_headlines": _latest_marketnewsfeed_headlines(conn),
        "missing_credentials": len(missing),
        "messages": messages,
        "failures": failures[:20],
    }


def _news_url_crawl_payload(conn, *, limit: int = 50) -> dict[str, Any]:
    if not table_exists(conn, "news_url_crawl_cache"):
        return {"status": "not_collected", "items": [], "summary": {"count": 0}, "messages": ["news_url_crawl_cache 테이블이 없습니다."]}
    frame = conn.execute(
        """
        SELECT
          source_table,
          source_article_id,
          source_url,
          canonical_url,
          domain,
          crawl_status,
          http_status,
          content_type,
          title,
          meta_description,
          published_at,
          excerpt,
          robots_allowed,
          error_message,
          fetched_at
        FROM news_url_crawl_cache
        ORDER BY fetched_at DESC NULLS LAST
        LIMIT ?
        """,
        [int(limit)],
    ).fetchdf()
    items = frame.to_dict(orient="records")
    return {
        "status": "ready" if items else "not_collected",
        "summary": {"count": _table_count(conn, "news_url_crawl_cache"), "shown": len(items)},
        "items": items,
        "messages": [] if items else ["기존 뉴스 URL 크롤링 결과가 없습니다."],
    }


def _table_count(conn, table: str) -> int:
    if not table_exists(conn, table):
        return 0
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _market_news_source_count(conn, source: str) -> int:
    if not table_exists(conn, "market_news_feed"):
        return 0
    return int(conn.execute("SELECT COUNT(*) FROM market_news_feed WHERE source = ?", [source]).fetchone()[0])


def _latest_marketnewsfeed_headlines(conn, *, limit: int = 8) -> list[dict[str, Any]]:
    if not table_exists(conn, "marketnewsfeed_headlines"):
        return []
    frame = conn.execute(
        """
        SELECT
          published_at,
          site_category,
          importance,
          title,
          source_name,
          source_url,
          tickers_json
        FROM marketnewsfeed_headlines
        ORDER BY published_at DESC, collected_at DESC
        LIMIT ?
        """,
        [int(max(1, limit))],
    ).fetchdf()
    return frame.to_dict(orient="records")


def _telegram_channel_count(conn, channel: str) -> int:
    if not table_exists(conn, "telegram_posts"):
        return 0
    return int(conn.execute("SELECT COUNT(*) FROM telegram_posts WHERE channel = ?", [channel]).fetchone()[0])


def _recent_official_failures(conn) -> list[dict[str, Any]]:
    if not table_exists(conn, "collection_failures"):
        return []
    frame = conn.execute(
        """
        SELECT collected_at, step, source, target_date, error_message
        FROM collection_failures
        WHERE step IN (
          'collect_naver_news',
          'collect_official_news',
          'collect_bigkinds_issues',
          'collect_gdelt_news',
          'collect_dart_disclosures',
          'collect_official_market_prices',
          'crawl_existing_news_urls',
          'collect_marketnewsfeed_site'
        )
        ORDER BY collected_at DESC
        LIMIT 20
        """
    ).fetchdf()
    return frame.to_dict(orient="records")


def _validate_payloads(payloads: dict[str, Any]) -> dict[str, Any]:
    x_status = payloads.get("x_market_news_status") or {}
    official_status = payloads.get("official_news_status") or {}
    official_counts = official_status.get("counts") or {}
    llm_status = payloads.get("marketnewsfeed_llm_status") or {}
    llm_counts = llm_status.get("counts") or {}
    local_llm_status = payloads.get("local_llm_news_status") or {}
    local_llm_counts = local_llm_status.get("counts") or {}
    crawl_summary = (payloads.get("news_url_crawl") or {}).get("summary") or {}
    counts = {
        "top20": len((payloads.get("top20_upside_3M") or {}).get("items") or []),
        "top50": len((payloads.get("top50_3M") or {}).get("items") or []),
        "long_short": len((payloads.get("long_short_2M") or {}).get("long_leg") or [])
        + len((payloads.get("long_short_2M") or {}).get("short_leg") or []),
        "news": len((payloads.get("news_latest") or {}).get("items") or []),
        "news_articles": int(official_counts.get("news_articles") or 0),
        "market_news_feed": int(official_counts.get("market_news_feed") or 0),
        "marketnewsfeed_site": int(official_counts.get("marketnewsfeed_site") or 0),
        "marketnewsfeed_headlines": int(official_counts.get("marketnewsfeed_headlines") or 0),
        "telegram_marketfeed": int(official_counts.get("telegram_marketfeed") or 0),
        "x_market_news_feed": int(official_counts.get("x_market_news_feed") or 0),
        "bigkinds_issues": int(official_counts.get("bigkinds_issue_daily") or 0),
        "gdelt_news": int(official_counts.get("global_news_events") or 0),
        "dart_disclosures": int(official_counts.get("dart_disclosures") or 0),
        "official_price_rows": int(official_counts.get("official_market_prices") or 0),
        "news_url_crawl": int(crawl_summary.get("count") or official_counts.get("news_url_crawl_cache") or 0),
        "missing_news_credentials": int(official_status.get("missing_credentials") or 0),
        "x_marketnews_feed": int(x_status.get("count") or 0),
        "news_signals": len((payloads.get("news_signal_latest") or {}).get("items") or []),
        "x_news_top20_impact": len((payloads.get("x_news_top20_impact") or {}).get("items") or []),
        "x_market_outlook_impact": len((payloads.get("x_market_outlook_impact") or {}).get("items") or []),
        "premarket_shadow_forecasts": sum(
          len(stage.get("items") or []) for stage in (payloads.get("premarket_shadow") or {}).get("stages") or []
        ),
        "market_anchor_shadow_forecasts": len((payloads.get("market_anchor_shadow") or {}).get("items") or []),
        "market_us_linkage_shadow_forecasts": int(
            (payloads.get("market_us_linkage_shadow") or {}).get("backtest_count") or 0
        ) + len((payloads.get("market_us_linkage_shadow") or {}).get("items") or []),
        "market_us_linkage_feedback": int(((payloads.get("market_us_linkage_shadow") or {}).get("feedback") or {}).get("count") or 0),
        "marketnewsfeed_llm_assessments": int(llm_counts.get("assessments") or 0),
        "marketnewsfeed_llm_signal_days": int(llm_counts.get("signal_days") or 0),
        "local_llm_news_documents": int(local_llm_counts.get("documents") or 0),
        "local_llm_news_assessments": int(local_llm_counts.get("assessments") or 0),
        "local_llm_news_signal_days": int(local_llm_counts.get("signal_days") or 0),
        "market_moves": len((payloads.get("market_move_explanations") or {}).get("market") or [])
        + len((payloads.get("market_move_explanations") or {}).get("top50") or []),
        "tomorrow_markets": len(((payloads.get("tomorrow") or {}).get("market_outlook") or {}).get("items") or []),
    }
    errors = []
    warnings = []
    for name in ("dashboard", "today", "tomorrow", "top20_upside_3M", "top50_3M", "news_latest", "news_signal_latest"):
        payload = payloads.get(name)
        if payload is None:
            errors.append(f"{name}.json 생성 실패")
        elif isinstance(payload, dict) and payload.get("status") == "error":
            errors.append(f"{name}.json 오류: {payload.get('message')}")
    if sum(counts.values()) == 0:
        errors.append("모든 주요 섹션이 비어 있어 publish를 막았습니다.")
    if counts["news"] == 0:
        warnings.append("뉴스 미수집: NAVER_CLIENT_ID/SECRET 또는 공식 RSS 설정 필요")
    if counts["missing_news_credentials"]:
        warnings.append("공식 뉴스/공시 일부 미수집: API 키 또는 endpoint 설정 필요")
    if counts["news_url_crawl"] == 0:
        warnings.append("기존 뉴스 URL 크롤링 결과가 없습니다.")
    if counts["news_signals"] == 0:
        warnings.append("뉴스 신호 미생성: build_news_signal_features.py 실행 필요")
    if counts["top20"] == 0:
        warnings.append("Top20 추천 데이터가 비어 있습니다.")
    if counts["long_short"] == 0:
        warnings.append("롱·숏 추천 데이터가 비어 있습니다.")
    warnings.extend(str(message) for message in x_status.get("messages") or [] if x_status.get("status") == "missing_key")
    status = "failed" if errors else "ready" if not warnings else "partial_ready"
    return {
        "status": status,
        "can_publish": not errors,
        "counts": counts,
        "errors": errors,
        "warnings": warnings,
        "messages": errors + warnings,
    }


def _safe_payload(func, fallback: Any | None = None) -> Any:
    try:
        return func()
    except Exception as exc:
        if fallback is not None:
            return fallback
        return {"status": "error", "message": str(exc)}


def _asset_version(generated_at: str) -> str:
    return "".join(ch for ch in generated_at if ch.isdigit() or ch in "TZ")


def _dashboard_html(version: str) -> str:
    return f"""<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>AI Robo Stock Daily</title>
  <link rel="stylesheet" href="assets/site.css?v={version}" />
</head>
<body>
  <main>
    <header class="topbar">
      <div>
        <p class="eyebrow">AI Robo Stock</p>
        <h1>Top50 Daily Dashboard</h1>
      </div>
      <div id="runStatus" class="status">loading</div>
    </header>
    <nav class="quick-nav" aria-label="대시보드 섹션 이동">
      <a href="reliable-index-forecast.html">메인 예측</a>
      <a href="index-forecast.html">지수 1D/2D 리포트</a>
      <a href="#top20-section">Top20</a>
      <a href="#top50-section">Top50</a>
      <a href="#long-short-section">롱·숏</a>
      <a href="#tomorrow-section">내일 예측</a>
      <a href="#premarket-shadow-section">Premarket Shadow</a>
      <a href="#anchor-shadow-section">Anchor Range Shadow</a>
      <a href="#us-linkage-section">Nasdaq/SOX Linkage</a>
      <a href="#llm-shadow-section">Local LLM Shadow</a>
      <a href="#local-llm-news-section">통합 LLM Shadow</a>
      <a href="#x-impact-section">X 뉴스 영향도</a>
      <a href="#official-data-section">공식 데이터</a>
      <a href="#moves-section">시장 설명</a>
      <a href="#news-section">뉴스</a>
      <a href="#quality-section">데이터 품질</a>
    </nav>
    <section id="summary" class="metric-grid"></section>
    <section class="layout">
      <article id="top20-section" class="panel wide">
        <h2>Top20 Upside</h2>
        <div id="top20" class="table"></div>
      </article>
      <article id="top50-section" class="panel wide">
        <h2>Top50 Universe</h2>
        <div id="top50" class="table"></div>
      </article>
      <article id="long-short-section" class="panel wide">
        <h2>Top50 Long/Short</h2>
        <div id="longShort" class="stack"></div>
      </article>
      <article id="tomorrow-section" class="panel wide">
        <h2>KOSPI/KOSDAQ Tomorrow Range</h2>
        <div id="tomorrow" class="stack"></div>
      </article>
      <article id="premarket-shadow-section" class="panel wide">
        <h2>Premarket Shadow Forecast</h2>
        <div id="premarketShadow" class="stack"></div>
      </article>
      <article id="anchor-shadow-section" class="panel wide">
        <h2>KOSPI/KOSDAQ Anchor Basket Range Shadow</h2>
        <div id="marketAnchorShadow" class="stack"></div>
      </article>
      <article id="us-linkage-section" class="panel wide">
        <h2>Nasdaq/SOX KOSPI/KOSDAQ Linkage Shadow</h2>
        <div id="marketUsLinkageShadow" class="stack"></div>
      </article>
      <article id="llm-shadow-section" class="panel wide">
        <h2>MarketNewsFeed Local LLM Shadow</h2>
        <div id="marketNewsFeedLlmShadow" class="stack"></div>
      </article>
      <article id="local-llm-news-section" class="panel wide">
        <h2>Integrated Local LLM News Shadow</h2>
        <div id="localLlmNewsShadow" class="stack"></div>
      </article>
      <article id="x-impact-section" class="panel wide">
        <h2>X News Impact</h2>
        <div id="xImpact" class="stack"></div>
      </article>
      <article id="official-data-section" class="panel wide">
        <h2>Official Data & URL Crawl</h2>
        <div id="officialData" class="stack"></div>
      </article>
      <article id="quality-section" class="panel">
        <h2>Market Quality</h2>
        <div id="quality" class="stack"></div>
      </article>
      <article class="panel">
        <h2>News Signals</h2>
        <div id="newsSignals" class="stack"></div>
      </article>
      <article id="moves-section" class="panel wide">
        <h2>Market Move Explanations</h2>
        <div id="moves" class="table"></div>
      </article>
      <article id="news-section" class="panel wide">
        <h2>Latest News</h2>
        <div id="news" class="news-list"></div>
      </article>
    </section>
    <p id="disclaimer" class="disclaimer"></p>
  </main>
  <script src="assets/site.js?v={version}"></script>
</body>
</html>
"""


def _site_css() -> str:
    return """:root {
  --bg: #f4f6f8;
  --panel: #ffffff;
  --ink: #1e252b;
  --muted: #66717d;
  --line: #d9dee5;
  --teal: #0f766e;
  --amber: #b7791f;
  --red: #b42318;
  --green-bg: #e8f5f2;
  --amber-bg: #fff6df;
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: Inter, Pretendard, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  letter-spacing: 0;
}
main { width: min(1180px, calc(100vw - 28px)); margin: 0 auto; padding: 24px 0 40px; }
h1, h2, p { margin: 0; }
h1 { font-size: 28px; line-height: 1.2; }
h2 { font-size: 16px; margin-bottom: 12px; }
.topbar {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  align-items: end;
  margin-bottom: 16px;
}
.quick-nav {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 0 0 14px;
}
.quick-nav a {
  display: inline-flex;
  align-items: center;
  min-height: 34px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--panel);
  padding: 7px 10px;
  color: var(--ink);
  font-size: 13px;
  font-weight: 800;
  text-decoration: none;
}
.quick-nav a:hover { border-color: var(--teal); color: var(--teal); }
.eyebrow { color: var(--teal); font-weight: 800; margin-bottom: 4px; }
.status {
  border: 1px solid var(--line);
  background: var(--panel);
  padding: 8px 10px;
  border-radius: 8px;
  color: var(--muted);
  font-weight: 700;
  text-align: right;
}
.metric-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 14px;
}
.metric, .panel {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 14px;
  min-width: 0;
  scroll-margin-top: 12px;
}
.metric span, .muted { color: var(--muted); }
.metric strong { display: block; margin-top: 6px; font-size: 22px; color: var(--teal); overflow-wrap: anywhere; }
.layout {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}
.wide { grid-column: 1 / -1; }
.stack { display: grid; gap: 8px; }
.inline-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}
.inline-metric {
  padding: 8px 0;
  border-bottom: 1px solid var(--line);
}
.inline-metric span { color: var(--muted); font-size: 12px; }
.inline-metric strong { display: block; margin-top: 4px; font-size: 18px; color: var(--teal); }
.subgrid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}
.subsection h3 {
  margin: 6px 0 8px;
  font-size: 14px;
}
.market-card {
  border-top: 1px solid var(--line);
  padding-top: 10px;
}
.market-card h3 {
  margin: 0 0 6px;
  font-size: 14px;
}
.row { display: flex; justify-content: space-between; gap: 12px; padding: 8px 0; border-bottom: 1px solid var(--line); }
.row b { text-align: right; }
.badge { display: inline-block; border-radius: 999px; padding: 3px 8px; font-size: 12px; font-weight: 800; background: var(--green-bg); color: var(--teal); }
.badge.warn { background: var(--amber-bg); color: var(--amber); }
.badge.risk { background: #fff0ed; color: var(--red); }
.table { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { text-align: left; padding: 9px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { color: var(--muted); font-weight: 800; }
a { color: var(--teal); }
.news-list { display: grid; gap: 10px; }
.news-item { border-bottom: 1px solid var(--line); padding-bottom: 10px; }
.news-item a { font-weight: 800; text-decoration: none; }
.disclaimer { color: var(--muted); margin-top: 18px; font-size: 13px; }
.empty { color: var(--muted); padding: 8px 0; }
@media (max-width: 820px) {
  main { width: min(100vw - 20px, 680px); padding-top: 14px; }
  .topbar { align-items: stretch; flex-direction: column; }
  .metric-grid, .layout, .inline-metrics, .subgrid { grid-template-columns: 1fr; }
  .wide { grid-column: auto; }
}
"""


def _site_js() -> str:
    return """const DATA = "data/";

async function load(name) {
  const response = await fetch(`${DATA}${name}.json`, { cache: "no-store" });
  if (!response.ok) throw new Error(`${name} ${response.status}`);
  return response.json();
}

function pct(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  return `${(Number(value) * 100).toFixed(1)}%`;
}
function num(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  return Number(value).toFixed(3);
}
function money(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  return Math.round(Number(value)).toLocaleString();
}
function shortDate(value) { return value ? String(value).slice(0, 10) : "-"; }
function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}
function metric(label, value, sub = "") {
  return `<article class="metric"><span>${esc(label)}</span><strong>${esc(value)}</strong><p class="muted">${esc(sub)}</p></article>`;
}
function table(items, columns) {
  if (!items || items.length === 0) return '<div class="empty">데이터 미수집: 최신 파이프라인 실행 또는 API 키 설정이 필요합니다.</div>';
  const head = columns.map((column) => `<th>${esc(column.label)}</th>`).join("");
  const body = items.map((item) => `<tr>${columns.map((column) => {
    const raw = item[column.key];
    const value = column.format ? column.format(raw, item) : esc(raw ?? "-");
    return `<td>${value}</td>`;
  }).join("")}</tr>`).join("");
  return `<div class="table"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}
function statusBadge(status) {
  const value = String(status || "-");
  const cls = value === "ready" || value === "exported" ? "badge" : value.includes("error") || value === "blocked_stale_input" ? "badge risk" : "badge warn";
  return `<span class="${cls}">${esc(value)}</span>`;
}

async function boot() {
  const [manifest, dashboard, today, tomorrow, premarketShadow, marketAnchorShadow, marketUsLinkageShadow, marketNewsFeedLlmShadow, localLlmNewsShadow, top20, top50, longShort, moves, news, newsSignals, officialStatus, newsUrlCrawl, xTop20Impact, xMarketImpact, validation] = await Promise.all([
    load("manifest"),
    load("dashboard"),
    load("today"),
    load("tomorrow"),
    load("premarket_shadow"),
    load("market_anchor_shadow"),
    load("market_us_linkage_shadow"),
    load("marketnewsfeed_llm_status"),
    load("local_llm_news_status"),
    load("top20_upside_3M"),
    load("top50_3M"),
    load("long_short_2M"),
    load("market_move_explanations"),
    load("news_latest"),
    load("news_signal_latest"),
    load("official_news_status"),
    load("news_url_crawl"),
    load("x_news_top20_impact"),
    load("x_market_outlook_impact"),
    load("validation"),
  ]);
  document.getElementById("runStatus").innerHTML = `${statusBadge(validation.status || manifest.status)}<br><span>${shortDate(manifest.generated_at)}</span>`;
  document.getElementById("disclaimer").textContent = manifest.disclaimer || dashboard.disclaimer || "";
  const todayQuality = today.data_quality || {};
  const tomorrowItems = representativesByMarket(tomorrow.market_outlook?.items || []);
  const longShortCount = (longShort.long_leg || []).length + (longShort.short_leg || []).length;
  document.getElementById("summary").innerHTML = [
    metric("Snapshot", shortDate(dashboard.snapshot_date || today.snapshot_date), today.status || "-"),
    metric("Top50", validation.counts?.top50 ?? top50.items?.length ?? 0, shortDate(top50.snapshot_date)),
    metric("Long/Short", longShortCount, `${longShort.horizon || "2M"} · ${shortDate(longShort.asof_date)}`),
    metric("Tomorrow", tomorrowItems.length, tomorrow.next_trading_day || "-"),
  ].join("");
  document.getElementById("top20").innerHTML = table(top20.items || [], [
    { key: "rank", label: "#" },
    { key: "name", label: "Name", format: (value, row) => `${esc(value || row.symbol)}<br><span class="muted">${esc(row.symbol)}</span>` },
    { key: "market", label: "Market" },
    { key: "up_probability", label: "Up Prob", format: pct },
    { key: "upside_return", label: "Upside", format: pct },
    { key: "risk_score", label: "Risk", format: pct },
  ]);
  document.getElementById("top50").innerHTML = renderTop50(top50);
  document.getElementById("longShort").innerHTML = renderLongShort(longShort);
  document.getElementById("tomorrow").innerHTML = renderTomorrow(tomorrow);
  document.getElementById("premarketShadow").innerHTML = renderPremarketShadow(premarketShadow);
  document.getElementById("marketAnchorShadow").innerHTML = renderMarketAnchorShadow(marketAnchorShadow);
  document.getElementById("marketUsLinkageShadow").innerHTML = renderMarketUsLinkageShadow(marketUsLinkageShadow);
  document.getElementById("marketNewsFeedLlmShadow").innerHTML = renderMarketNewsFeedLlmShadow(marketNewsFeedLlmShadow);
  document.getElementById("localLlmNewsShadow").innerHTML = renderLocalLlmNewsShadow(localLlmNewsShadow);
  document.getElementById("xImpact").innerHTML = renderXImpact(xTop20Impact, xMarketImpact);
  document.getElementById("officialData").innerHTML = renderOfficialData(officialStatus, newsUrlCrawl);
  document.getElementById("quality").innerHTML = renderQuality(todayQuality, validation);
  document.getElementById("newsSignals").innerHTML = renderNewsSignals(newsSignals);
  document.getElementById("moves").innerHTML = table([...(moves.market || []), ...(moves.top50 || [])].slice(0, 20), [
    { key: "name", label: "Name", format: (value, row) => esc(value || row.market || row.symbol || "-") },
    { key: "move_pct", label: "Move", format: pct },
    { key: "primary_reason", label: "Reason" },
    { key: "confidence", label: "Confidence", format: pct },
  ]);
  document.getElementById("news").innerHTML = renderNews(news.items || []);
}

function renderTop50(data) {
  return table(data.items || [], [
    { key: "prediction_rank", label: "#" },
    { key: "name", label: "Name", format: (value, row) => `${esc(value || row.symbol)}<br><span class="muted">${esc(row.symbol)}</span>` },
    { key: "market", label: "Market" },
    { key: "market_cap", label: "Market Cap", format: money },
    { key: "close", label: "Close", format: money },
    { key: "volume", label: "Volume", format: money },
    { key: "pred_prob_top20", label: "Up Prob", format: pct },
    { key: "pred_return", label: "Return", format: pct },
    { key: "recommendation_rank", label: "Top20 Rank" },
  ]);
}

function renderLongShort(data) {
  const markets = data.markets || {};
  const kospi = markets.KOSPI || { long_leg: [], short_leg: [] };
  const kosdaq = markets.KOSDAQ || { long_leg: [], short_leg: [] };
  const totalLong = (data.long_leg || []).length;
  const totalShort = (data.short_leg || []).length;
  const kospiCount = (kospi.long_leg || []).length + (kospi.short_leg || []).length;
  const kosdaqCount = (kosdaq.long_leg || []).length + (kosdaq.short_leg || []).length;
  return [
    `<div class="inline-metrics">
      ${inlineMetric("기준일", shortDate(data.asof_date), data.horizon || "2M")}
      ${inlineMetric("LONG", totalLong, "모의 long leg")}
      ${inlineMetric("SHORT", totalShort, "모의 short leg")}
      ${inlineMetric("시장분할", kospiCount + "/" + kosdaqCount, "KOSPI/KOSDAQ")}
    </div>`,
    `<div class="subgrid">
      ${legSection("KOSPI LONG", kospi.long_leg || [], "long_score", "pred_prob_top20", "상승확률")}
      ${legSection("KOSPI SHORT", kospi.short_leg || [], "short_score", "pred_prob_bottom20", "하락확률")}
      ${legSection("KOSDAQ LONG", kosdaq.long_leg || [], "long_score", "pred_prob_top20", "상승확률")}
      ${legSection("KOSDAQ SHORT", kosdaq.short_leg || [], "short_score", "pred_prob_bottom20", "하락확률")}
    </div>`,
    `<p class="muted">${esc(data.disclaimer || "롱·숏 추천은 정보제공용 모의 시뮬레이션입니다.")}</p>`,
  ].join("");
}

function inlineMetric(label, value, sub = "") {
  return `<div class="inline-metric"><span>${esc(label)}</span><strong>${esc(value)}</strong><p class="muted">${esc(sub)}</p></div>`;
}

function legSection(title, items, scoreKey, probabilityKey, probabilityLabel) {
  return `<section class="subsection">
    <h3>${esc(title)}</h3>
    ${table(items || [], [
      { key: "rank", label: "#" },
      { key: "name", label: "Name", format: (value, row) => `${esc(value || row.symbol)}<br><span class="muted">${esc(row.symbol)}</span>` },
      { key: scoreKey, label: "Score", format: num },
      { key: "pred_return", label: "Return", format: pct },
      { key: probabilityKey, label: probabilityLabel, format: pct },
      { key: "confidence", label: "Confidence", format: pct },
    ])}
  </section>`;
}

function renderTomorrow(data) {
  const outlook = data.market_outlook || {};
  const range = data.long_short_range || {};
  const outlookItems = representativesByMarket(outlook.items || []);
  const rangeByMarket = Object.fromEntries(representativesByMarket(range.items || []).map((item) => [item.market, item]));
  const duplicateNotice = (outlook.items || []).length > outlookItems.length
    ? '<p class="muted">동일 시장 복수 전망 중 confidence가 높은 대표값을 표시합니다.</p>'
    : "";
  const cards = outlookItems.map((item) => {
    const exposure = rangeByMarket[item.market] || {};
    return `<section class="market-card">
      <h3>${esc(item.market)}</h3>
      <div class="row"><span>예상 수익률</span><b>${pct(item.expected_return)}</b></div>
      <div class="row"><span>예상 범위</span><b>${pct(item.range_low)} ~ ${pct(item.range_high)}</b></div>
      <div class="row"><span>상승 / 하락</span><b>${pct(item.up_probability)} / ${pct(item.down_probability)}</b></div>
      <div class="row"><span>쇼크 확률</span><b>${pct(item.shock_probability)}</b></div>
      <div class="row"><span>Confidence</span><b>${pct(item.confidence)}</b></div>
      <div class="row"><span>LONG 범위</span><b>${pct(exposure.long_low)} ~ ${pct(exposure.long_high)}</b></div>
      <div class="row"><span>SHORT 범위</span><b>${pct(exposure.short_low)} ~ ${pct(exposure.short_high)}</b></div>
    </section>`;
  }).join("");
  return [
    `<div class="row"><span>Status</span><b>${statusBadge(data.status)}</b></div>`,
    `<div class="row"><span>Target</span><b>${esc(data.next_trading_day || outlook.target_date || "-")}</b></div>`,
    duplicateNotice,
    cards || '<div class="empty">내일 예측 미수집: market_outlook_forecasts 생성이 필요합니다.</div>',
  ].join("");
}

function representativesByMarket(items) {
  const selected = {};
  for (const item of items || []) {
    const market = String(item.market || "-");
    const current = selected[market];
    if (!current || Number(item.confidence || 0) > Number(current.confidence || 0)) {
      selected[market] = item;
    }
  }
  const ordered = [];
  for (const market of ["KOSPI", "KOSDAQ"]) {
    if (selected[market]) ordered.push(selected[market]);
  }
  for (const market of Object.keys(selected).sort()) {
    if (!["KOSPI", "KOSDAQ"].includes(market)) ordered.push(selected[market]);
  }
  return ordered;
}

function renderPremarketShadow(data) {
  const stages = data.stages || [];
  const sections = stages.map((stage) => {
    const items = representativesByMarket(stage.items || []);
    const cards = items.map((item) => `<section class="market-card">
      <h3>${esc(item.market)}</h3>
      <div class="row"><span>Ridge 총수익</span><b>${pct(item.ridge_expected_return)}</b></div>
      <div class="row"><span>Overnight gap</span><b>${pct(item.ridge_gap_return)}</b></div>
      <div class="row"><span>장중 수익률</span><b>${pct(item.ridge_intraday_return)}</b></div>
      <div class="row"><span>Gap + 장중</span><b>${pct(item.component_expected_return)}</b></div>
      <div class="row"><span>상승 확률 / 분류</span><b>${pct(item.up_probability)} / ${esc(item.classifier_direction)}</b></div>
      <div class="row"><span>Ridge 방향 / 일치</span><b>${esc(item.ridge_direction)} / ${item.direction_agreement ? "일치" : "불일치"}</b></div>
      <div class="row"><span>Risk gate / 현금</span><b>${esc(item.risk_gate_status || "-")} / ${pct(item.recommended_cash_ratio)}</b></div>
    </section>`).join("");
    const waiting = stage.stage === "final_premarket" && !stage.is_final_close
      ? "미국장 최종 종가가 확인되면 08:00 KST 최종 shadow 예측을 생성합니다."
      : "해당 stage 예측이 아직 생성되지 않았습니다.";
    return `<section class="subsection">
      <h3>${esc(stage.label || stage.stage)}</h3>
      <div class="row"><span>Status</span><b>${statusBadge(stage.status)}</b></div>
      <div class="row"><span>Target / cutoff</span><b>${shortDate(stage.prediction_date)} / ${esc(stage.prediction_cutoff || "-")}</b></div>
      <div class="subgrid">${cards}</div>
      ${cards ? "" : `<div class="empty">${esc(waiting)}</div>`}
    </section>`;
  }).join("");
  return [
    `<div class="inline-metrics">
      ${inlineMetric("운영 반영 비중", pct(data.production_weight), "shadow only")}
      ${inlineMetric("상태", data.status || "not_ready", "별도 검증 경로")}
    </div>`,
    sections,
    `<p class="muted">${esc(data.message || "검증 중인 shadow 예측입니다.")}</p>`,
  ].join("");
}

function renderMarketAnchorShadow(data) {
  const items = representativesByMarket(data.items || []);
  const constituents = data.constituents || {};
  const backtests = Object.fromEntries((data.backtests || []).map((item) => [item.market, item]));
  const cards = items.map((item) => {
    const members = constituents[item.market] || [];
    const gate = backtests[item.market] || {};
    const memberText = members.map((member) => `${member.name || member.symbol} (${pct(member.weight)})`).join(", ");
    return `<section class="market-card">
      <h3>${esc(item.market)}</h3>
      <div class="row"><span>q10 / q50 / q90</span><b>${pct(item.q10_return)} / ${pct(item.q50_return)} / ${pct(item.q90_return)}</b></div>
      <div class="row"><span>Conformal 80% 범위</span><b>${pct(item.calibrated_range_low)} ~ ${pct(item.calibrated_range_high)}</b></div>
      <div class="row"><span>Residual control</span><b>${pct(item.control_range_low)} ~ ${pct(item.control_range_high)}</b></div>
      <div class="row"><span>보정 표본 / 상태</span><b>${esc(item.calibration_count ?? 0)} / ${statusBadge(item.status)}</b></div>
      <div class="row"><span>Backtest gate</span><b>${statusBadge(gate.gate_status || "not_ready")}</b></div>
      <p class="muted">Anchors: ${esc(memberText || "동일 기준일 구성 미수집")}</p>
    </section>`;
  }).join("");
  const waiting = data.message || "앵커 구성과 756거래일 이상의 point-in-time 이력이 쌓이면 shadow 범위를 생성합니다.";
  return [
    `<div class="inline-metrics">
      ${inlineMetric("운영 반영 비중", pct(data.production_weight), "shadow only")}
      ${inlineMetric("상태", data.status || "not_ready", "production 전망과 분리")}
      ${inlineMetric("시장 수", items.length, "KOSPI/KOSDAQ")}
    </div>`,
    `<div class="subgrid">${cards}</div>`,
    cards ? "" : `<div class="empty">${esc(waiting)}</div>`,
    `<p class="muted">${esc(data.message || "앵커 기반 범위는 연구·정보제공용 shadow 결과입니다.")}</p>`,
  ].join("");
}

function renderMarketUsLinkageShadow(data) {
  const items = representativesByMarket(data.items || []);
  const runs = Object.fromEntries((data.runs || []).map((item) => [item.market, item]));
  const feedback = data.feedback || {};
  const cards = items.map((item) => {
    const run = runs[item.market] || {};
    const metrics = run.metrics || {};
    return `<section class="market-card">
      <h3>${esc(item.market)}</h3>
      <div class="row"><span>Baseline / Global</span><b>${pct(item.baseline_expected_return)} / ${pct(item.global_expected_return)}</b></div>
      <div class="row"><span>Global delta / weight</span><b>${pct(item.global_delta)} / ${pct(item.dynamic_overlay_weight)}</b></div>
      <div class="row"><span>Shadow 후보</span><b>${pct(item.candidate_expected_return)}</b></div>
      <div class="row"><span>Candidate 80% 범위</span><b>${pct(item.candidate_range_low)} ~ ${pct(item.candidate_range_high)}</b></div>
      <div class="row"><span>Gate / OOS</span><b>${statusBadge(run.gate_status || "not_ready")} / ${esc(metrics.oos_count ?? run.oos_count ?? 0)}</b></div>
    </section>`;
  }).join("");
  const correlations = data.correlations || [];
  return [
    `<div class="inline-metrics">
      ${inlineMetric("운영 반영 비중", pct(data.production_weight), "shadow only")}
      ${inlineMetric("Feedback", feedback.count ?? 0, `live ${feedback.live_count ?? 0}`)}
      ${inlineMetric("평균 weight", pct(feedback.mean_dynamic_overlay_weight), "최대 20%")}
    </div>`,
    `<div class="subgrid">${cards}</div>`,
    cards ? "" : `<div class="empty">${esc(data.message || "확정 국내 입력과 OOS 검증 이력을 기다리고 있습니다.")}</div>`,
    `<section class="subsection"><h3>다음 KRX 세션 상관성</h3>${table(correlations, [
      { key: "market", label: "Market" },
      { key: "signal", label: "Signal" },
      { key: "sample_count", label: "N" },
      { key: "pearson", label: "Pearson", format: num },
      { key: "recent_60d_pearson", label: "Recent 60D", format: num },
    ])}</section>`,
    `<p class="muted">${esc(data.disclaimer || data.message || "Nasdaq/SOX 후보는 production 시장 전망을 변경하지 않는 별도 검증 경로입니다.")}</p>`,
  ].join("");
}

function renderMarketNewsFeedLlmShadow(data) {
  const run = data.latest_run || {};
  const counts = data.counts || {};
  const gates = data.shadow || [];
  const ranges = data.market_range_shadow || [];
  return [
    `<div class="inline-metrics">
      ${inlineMetric("상태", data.status || "not_ready", run.model_name || "local only")}
      ${inlineMetric("평가 headline", counts.assessments || 0, `수집 ${counts.headlines || 0}건`)}
      ${inlineMetric("신호 일수", counts.signal_days || 0, "gate 최소 60일")}
      ${inlineMetric("운영 반영", String(data.production_weight ?? 0), "shadow only")}
    </div>`,
    `<section class="subgrid">
      <div class="subsection"><h3>2M/3M A/B Gate</h3>${table(gates, [
        { key: "horizon", label: "Horizon" },
        { key: "gate_status", label: "Gate", format: statusBadge },
        { key: "signal_days", label: "Signal Days" },
        { key: "mature_prediction_dates", label: "Mature Dates" },
        { key: "fail_reason", label: "Reason" },
      ])}</div>
      <div class="subsection"><h3>KOSPI/KOSDAQ Range</h3>${table(ranges, [
        { key: "market", label: "Market" },
        { key: "coverage_status", label: "Status", format: statusBadge },
        { key: "range_low", label: "Low", format: pct },
        { key: "range_high", label: "High", format: pct },
      ])}</div>
    </section>`,
    `<p class="muted">${esc(data.disclaimer || "Local LLM shadow status only. Headline text and summaries are intentionally not exported to GitHub Pages.")}</p>`,
  ].join("");
}

function renderLocalLlmNewsShadow(data) {
  const run = data.latest_run || {};
  const counts = data.counts || {};
  const shadow = data.shadow || {};
  const sources = data.sources || [];
  const items = shadow.items || [];
  const runs = shadow.runs || [];
  return [
    `<div class="inline-metrics">
      ${inlineMetric("상태", data.status || "not_ready", run.model_name || "local only")}
      ${inlineMetric("문서 / 평가", `${counts.documents || 0} / ${counts.assessments || 0}`, "캐시 재사용")}
      ${inlineMetric("신호 일수", counts.signal_days || 0, "gate 최소 60일")}
      ${inlineMetric("Token", `${run.input_tokens || 0} / ${run.output_tokens || 0}`, "입력 / 출력")}
    </div>`,
    `<section class="subgrid">
      <div class="subsection"><h3>출처 집계</h3>${table(sources, [
        { key: "source", label: "Source" },
        { key: "document_count", label: "Documents" },
        { key: "assessment_count", label: "Assessed" },
      ])}</div>
      <div class="subsection"><h3>KOSPI/KOSDAQ Gate</h3>${table(runs, [
        { key: "market", label: "Market" },
        { key: "signal_days", label: "Signal Days" },
        { key: "mature_prediction_dates", label: "Mature Dates" },
        { key: "gate_status", label: "Gate", format: statusBadge },
        { key: "fail_reason", label: "Reason" },
      ])}</div>
    </section>`,
    `<section class="subsection"><h3>최신 범위 후보</h3>${table(items, [
      { key: "market", label: "Market" },
      { key: "gate_status", label: "Gate", format: statusBadge },
      { key: "calibration_count", label: "Calibration" },
      { key: "feature_coverage", label: "LLM Coverage", format: pct },
      { key: "production_weight", label: "Production", format: pct },
    ])}</section>`,
    `<p class="muted">${esc(data.disclaimer || "집계 상태만 공개합니다. 원문, 요약, URL, 로컬 경로와 reasoning은 내보내지 않습니다.")}</p>`,
  ].join("");
}

function renderQuality(quality, validation) {
  const components = quality.components || {};
  const rows = Object.entries(components).map(([key, value]) => `<div class="row"><span>${esc(key)}</span><b>${statusBadge(value)}</b></div>`);
  const counts = validation.counts || {};
  const countRows = Object.entries(counts).map(([key, value]) => `<div class="row"><span>${esc(key)}</span><b>${esc(value)}</b></div>`);
  const messages = [...(validation.messages || []), ...(quality.messages || [])].slice(0, 6).map((message) => `<p class="muted">${esc(message)}</p>`);
  return [...rows, ...countRows, ...messages].join("") || '<div class="empty">품질 메시지 없음: 생성된 데이터가 정상 범위입니다.</div>';
}

function renderXImpact(top20, market) {
  const topItems = top20.items || [];
  const marketItems = market.items || [];
  const messages = [...(top20.messages || []), ...(market.messages || [])];
  if (!topItems.length && !marketItems.length) {
    const message = messages[0] || "X 뉴스 영향도 미생성: X_BEARER_TOKEN 설정 또는 build_x_news_impact_analysis.py 실행 필요";
    return `<div class="empty">${esc(message)}</div>`;
  }
  return [
    `<div class="inline-metrics">
      ${inlineMetric("Top20 영향 종목", topItems.length, shortDate(top20.asof_date))}
      ${inlineMetric("Top20 변경", top20.summary?.top20_changed ?? 0, "편입/제외 변화")}
      ${inlineMetric("최대 확률 변화", pct(top20.summary?.max_probability_delta || 0), "pred_prob_top20")}
      ${inlineMetric("시장전망 변화", marketItems.length, shortDate(market.asof_date))}
    </div>`,
    `<section class="subsection"><h3>Top20 영향도</h3>${table(topItems.slice(0, 20), [
      { key: "name", label: "Name", format: (value, row) => `${esc(value || row.symbol)}<br><span class="muted">${esc(row.symbol)}</span>` },
      { key: "market", label: "Market" },
      { key: "rank_delta", label: "Rank Δ" },
      { key: "pred_prob_delta", label: "Prob Δ", format: pct },
      { key: "pred_return_delta", label: "Return Δ", format: pct },
      { key: "impact_level", label: "Impact", format: impactBadge },
    ])}</section>`,
    `<section class="subsection"><h3>KOSPI/KOSDAQ 범위 영향도</h3>${table(marketItems, [
      { key: "market", label: "Market" },
      { key: "horizon", label: "Horizon" },
      { key: "expected_return_delta", label: "Return Δ", format: pct },
      { key: "range_low_delta", label: "Low Δ", format: pct },
      { key: "range_high_delta", label: "High Δ", format: pct },
      { key: "up_probability_delta", label: "Up Prob Δ", format: pct },
      { key: "shock_probability_delta", label: "Shock Δ", format: pct },
      { key: "impact_level", label: "Impact", format: impactBadge },
    ])}</section>`,
  ].join("");
}

function impactBadge(value) {
  const level = String(value || "low");
  const cls = level === "high" ? "badge risk" : level === "medium" ? "badge warn" : "badge";
  return `<span class="${cls}">${esc(level)}</span>`;
}

function renderOfficialData(status, crawl) {
  const counts = status.counts || {};
  const marketNewsFeedHeadlines = status.marketnewsfeed_headlines || [];
  const crawlItems = crawl.items || [];
  const messages = [...(status.messages || []), ...(crawl.messages || [])].slice(0, 4);
  return [
    `<div class="inline-metrics">
      ${inlineMetric("Naver/Stock News", counts.news_articles ?? 0, "news_articles")}
      ${inlineMetric("MarketNewsFeed", `${counts.marketnewsfeed_site ?? 0}/${counts.marketnewsfeed_headlines ?? 0}/${counts.telegram_marketfeed ?? 0}/${counts.x_market_news_feed ?? 0}`, "site/headlines/tg/x")}
      ${inlineMetric("BIGKinds/GDELT", `${counts.bigkinds_issue_daily ?? 0}/${counts.global_news_events ?? 0}`, "issues/global")}
      ${inlineMetric("DART/Official Price", `${counts.dart_disclosures ?? 0}/${counts.official_market_prices ?? 0}`, "공시/공식시세")}
      ${inlineMetric("URL Crawl", counts.news_url_crawl_cache ?? crawl.summary?.count ?? 0, status.status || crawl.status || "-")}
    </div>`,
    messages.length ? messages.map((message) => `<p class="muted">${esc(message)}</p>`).join("") : "",
    table(marketNewsFeedHeadlines, [
      { key: "published_at", label: "UTC", format: (value) => esc(value ? String(value).replace("T", " ").slice(0, 19) : "-") },
      { key: "site_category", label: "Category" },
      { key: "importance", label: "Importance", format: (value) => esc(value == null ? "-" : `${value}/5`) },
      { key: "title", label: "MarketNewsFeed Shadow", format: (value, row) => `<a href="${esc(row.source_url || "#")}" target="_blank" rel="noopener noreferrer">${esc(value || "-")}</a>` },
      { key: "source_name", label: "Source" },
    ]),
    table(crawlItems.slice(0, 8), [
      { key: "domain", label: "Domain" },
      { key: "crawl_status", label: "Status" },
      { key: "title", label: "Title", format: (value, row) => `<a href="${esc(row.canonical_url || row.source_url || "#")}" target="_blank" rel="noopener noreferrer">${esc(value || row.source_url || "-")}</a>` },
      { key: "excerpt", label: "Excerpt", format: (value) => esc(value || "-") },
    ]),
  ].join("");
}

function renderNewsSignals(data) {
  const items = data.items || [];
  if (!items.length) return '<div class="empty">뉴스 신호 미수집: build_news_signal_features.py 실행 또는 공식 뉴스 설정이 필요합니다.</div>';
  return items.slice(0, 8).map((item) => `
    <div class="row">
      <span>${esc(item.scope === "market" ? "시장 전체" : item.symbol)}</span>
      <b>부정 ${pct(item.news_negative_attention_score)} · 편향보정 ${pct(item.news_bias_adjusted_sentiment_score)}</b>
    </div>
  `).join("");
}

function renderNews(items) {
  if (!items.length) return '<div class="empty">뉴스 미수집: NAVER_CLIENT_ID/SECRET 또는 공식 RSS 설정 필요</div>';
  return items.slice(0, 12).map((item) => {
    const href = item.link || item.originallink || "#";
    return `<article class="news-item">
      <a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(item.title || "-")}</a>
      <p class="muted">${esc(item.name || item.source_name || item.source || "-")} · ${shortDate(item.pub_date || item.query_date)}</p>
      <p>${esc(item.description || item.summary || "")}</p>
    </article>`;
  }).join("");
}

boot().catch((error) => {
  document.body.innerHTML = `<main><div class="panel"><h1>Dashboard load failed</h1><p>${esc(error.message)}</p></div></main>`;
});
"""


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str, allow_nan=False), encoding="utf-8")


def _read_json_file(path: str | Path | None) -> dict[str, Any]:
    if not path:
        return {}
    value = Path(path)
    if not value.exists():
        return {}
    return json.loads(value.read_text(encoding="utf-8"))


def _sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            key_text = str(key)
            if _is_secret_key(key_text):
                output[key_text] = "[redacted]"
            else:
                output[key_text] = _sanitize(item)
        return output
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, float):
        if value != value:
            return None
    return value


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(token in lowered for token in ("secret", "token", "password", "api_key", "client_secret", "service_key"))


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


if __name__ == "__main__":
    main()
