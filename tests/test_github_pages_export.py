from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from roboquant.db import connect_database
from roboquant.reports import github_pages_export as legacy_exporter

ROOT = Path(__file__).resolve().parents[1]

EXPORT_SPEC = importlib.util.spec_from_file_location(
    "export_github_pages_site",
    ROOT / "scripts" / "export_github_pages_site.py",
)
assert EXPORT_SPEC is not None
exporter = importlib.util.module_from_spec(EXPORT_SPEC)
assert EXPORT_SPEC.loader is not None
sys.modules[EXPORT_SPEC.name] = exporter
EXPORT_SPEC.loader.exec_module(exporter)

PUBLISH_SPEC = importlib.util.spec_from_file_location(
    "run_daily_pages_publish",
    ROOT / "scripts" / "run_daily_pages_publish.py",
)
assert PUBLISH_SPEC is not None
publisher = importlib.util.module_from_spec(PUBLISH_SPEC)
assert PUBLISH_SPEC.loader is not None
sys.modules[PUBLISH_SPEC.name] = publisher
PUBLISH_SPEC.loader.exec_module(publisher)

DOCS_PUBLISH_SPEC = importlib.util.spec_from_file_location(
    "publish_github_pages",
    ROOT / "scripts" / "publish_github_pages.py",
)
assert DOCS_PUBLISH_SPEC is not None
docs_publisher = importlib.util.module_from_spec(DOCS_PUBLISH_SPEC)
assert DOCS_PUBLISH_SPEC.loader is not None
sys.modules[DOCS_PUBLISH_SPEC.name] = docs_publisher
DOCS_PUBLISH_SPEC.loader.exec_module(docs_publisher)


def test_manual_bc_publication_survives_export_and_stays_out_of_runner_publish(tmp_path):
    docs = ROOT / "docs"
    files = (
        "assets/bc-forecast-view.js",
        "data/bc-preview.json",
        "assets/model-b.js",
        "assets/model-c.js",
        "data/model_b_forecast.json",
        "data/model_b_accuracy.json",
        "data/model_c_forecast.json",
    )
    # The checked-in pair changes each morning. Exercise the local-run contract
    # with explicitly local forecasts, regardless of the latest scheduled run.
    site = tmp_path / "site"
    (site / "data").mkdir(parents=True)
    (site / "data/bc-preview.json").write_text('{"schema_version":"bc_preview_v1"}', encoding="utf-8")
    for name in ("data/model_b_forecast.json", "data/model_c_forecast.json"):
        payload = json.loads((docs / name).read_bytes())
        payload["trigger"] = "local_cpu"
        (site / name).write_text(json.dumps(payload), encoding="utf-8")

    preserved = exporter._preserve_index_forecast_pages(site)
    for name in files:
        source = site / name if (site / name).is_file() else docs / name
        assert preserved[name] == source.read_bytes()

    runner_paths = set(exporter.public_payload_paths(site / "data"))
    assert runner_paths.isdisjoint(site / name for name in files)


def test_export_github_pages_site_writes_static_json_and_relative_assets(tmp_path) -> None:
    db_path = tmp_path / "site.duckdb"
    conn = connect_database(db_path)
    conn.close()
    config_path = _write_config(tmp_path / "top50.yaml", db_path)
    today_config_path = _write_config(tmp_path / "today.yaml", db_path)
    output = tmp_path / "site"

    result = exporter.export_site(
        config_path=config_path,
        today_config_path=today_config_path,
        output_dir=output,
        run_status="partial_ready",
        run_result={"status": "partial_ready", "NAVER_CLIENT_SECRET": "super-secret"},
    )

    assert result["status"] == "exported"
    public_radar = ROOT / "docs/radar"
    for asset in public_radar.iterdir():
        if asset.suffix in {".html", ".css", ".js"}:
            assert (output / "radar" / asset.name).read_bytes() == asset.read_bytes()
    landing = (output / "index.html").read_text(encoding="utf-8")
    assert 'href="reliable-index-forecast.html"' in landing
    assert 'Top50 Daily Dashboard' not in landing
    for relative in ("reliable-index-forecast.html", "assets/forecast-market-tabs.js",
                     "assets/market-data-explorer.js", "assets/market-data-explorer.css",
                     "data/market-chart-history.json", "data/market-chart-model-inputs.json", "data/market-indicator-catalog.json",
                     "assets/benchmarks/kospi200-1y.png", "assets/benchmarks/kosdaq150-1y.png",
                     "assets/forecast-ranges.js", "assets/margin-credit.js", "assets/margin-credit.css",
                     "assets/economic-calendar.js", "data/margin_credit_chart.json", "data/economic_calendar.json",
                     "data/market_closes.json", "data/market_closes_publication.json", "data/automation_status.json"):
        assert (output / relative).read_bytes() == (ROOT / "docs" / relative).read_bytes()
    assert (output / "assets" / "site.css").exists()
    assert (output / "assets" / "site.js").exists()
    assert (output / "data" / "manifest.json").exists()
    assert (output / "data" / "dashboard.json").exists()
    assert (output / "data" / "today.json").exists()
    assert (output / "data" / "tomorrow.json").exists()
    assert (output / "data" / "news_signal_latest.json").exists()
    assert (output / "data" / "official_news_status.json").exists()
    assert (output / "data" / "news_url_crawl.json").exists()
    assert (output / "data" / "x_market_news_status.json").exists()
    assert (output / "data" / "x_news_top20_impact.json").exists()
    assert (output / "data" / "x_market_outlook_impact.json").exists()
    assert (output / "data" / "premarket_shadow.json").exists()
    assert (output / "data" / "market_anchor_shadow.json").exists()
    assert (output / "data" / "market_us_linkage_shadow.json").exists()
    assert (output / "data" / "marketnewsfeed_llm_status.json").exists()
    assert (output / "data" / "local_llm_news_status.json").exists()
    assert (output / "data" / "validation.json").exists()

    manifest = json.loads((output / "data" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "partial_ready"
    assert manifest["run_result"]["NAVER_CLIENT_SECRET"] == "[redacted]"
    js = (output / "assets" / "site.js").read_text(encoding="utf-8")
    html = (output / "dashboard.html").read_text(encoding="utf-8")
    assert 'const DATA = "data/"' in js
    assert "/api/" not in js
    assert "/api/" not in html
    assert 'href="#top20-section"' in html
    assert 'href="#top50-section"' in html
    assert 'href="#long-short-section"' in html
    assert 'href="#tomorrow-section"' in html
    assert 'href="#premarket-shadow-section"' in html
    assert 'href="#anchor-shadow-section"' in html
    assert 'href="#us-linkage-section"' in html
    assert 'href="#llm-shadow-section"' in html
    assert 'href="#local-llm-news-section"' in html
    assert 'href="#x-impact-section"' in html
    assert 'href="#official-data-section"' in html
    assert 'load("top50_3M")' in js
    assert 'load("long_short_2M")' in js
    assert 'load("official_news_status")' in js
    assert 'load("news_url_crawl")' in js
    assert 'load("x_news_top20_impact")' in js
    assert 'load("x_market_outlook_impact")' in js
    assert 'load("premarket_shadow")' in js
    assert 'load("market_anchor_shadow")' in js
    assert 'load("market_us_linkage_shadow")' in js
    assert 'load("marketnewsfeed_llm_status")' in js
    assert 'load("local_llm_news_status")' in js
    assert "function renderLongShort" in js
    assert "function renderXImpact" in js
    assert "function renderOfficialData" in js
    assert "function renderPremarketShadow" in js
    assert "function renderMarketAnchorShadow" in js
    assert "function renderMarketUsLinkageShadow" in js
    assert "function renderMarketNewsFeedLlmShadow" in js
    assert "function renderLocalLlmNewsShadow" in js
    assert "function representativesByMarket" in js
    assert "KOSPI LONG" in js
    assert "No data" not in js
    assert "No news collected" not in js
    assert "뉴스 미수집" in js
    validation = json.loads((output / "data" / "validation.json").read_text(encoding="utf-8"))
    assert validation["status"] in {"failed", "partial_ready", "ready"}
    assert "news_signals" in validation["counts"]
    assert "long_short" in validation["counts"]
    assert "x_marketnews_feed" in validation["counts"]
    assert "x_market_news_feed" in validation["counts"]
    assert "marketnewsfeed_site" in validation["counts"]
    assert "marketnewsfeed_headlines" in validation["counts"]
    assert "telegram_marketfeed" in validation["counts"]
    assert "news_url_crawl" in validation["counts"]
    assert "bigkinds_issues" in validation["counts"]
    assert "gdelt_news" in validation["counts"]
    assert "dart_disclosures" in validation["counts"]
    assert "official_price_rows" in validation["counts"]
    assert "x_news_top20_impact" in validation["counts"]
    assert "x_market_outlook_impact" in validation["counts"]
    assert "premarket_shadow_forecasts" in validation["counts"]
    assert "market_anchor_shadow_forecasts" in validation["counts"]
    assert "market_us_linkage_shadow_forecasts" in validation["counts"]
    assert "market_us_linkage_feedback" in validation["counts"]
    assert "marketnewsfeed_llm_assessments" in validation["counts"]
    assert "marketnewsfeed_llm_signal_days" in validation["counts"]
    assert "local_llm_news_documents" in validation["counts"]
    assert "local_llm_news_assessments" in validation["counts"]
    assert "local_llm_news_signal_days" in validation["counts"]
    llm_shadow = json.loads((output / "data" / "marketnewsfeed_llm_status.json").read_text(encoding="utf-8"))
    assert "items" not in llm_shadow
    assert llm_shadow["production_weight"] == 0.0
    local_llm = json.loads((output / "data" / "local_llm_news_status.json").read_text(encoding="utf-8"))
    assert "items" not in local_llm
    assert "brief" not in local_llm
    assert "attributions" not in local_llm
    assert local_llm["production_weight"] == 0.0
    shadow = json.loads((output / "data" / "premarket_shadow.json").read_text(encoding="utf-8"))
    assert shadow["status"] == "not_ready"
    assert shadow["production_weight"] == 0.0
    assert [stage["stage"] for stage in shadow["stages"]] == ["preliminary_after_close", "final_premarket"]
    anchor_shadow = json.loads((output / "data" / "market_anchor_shadow.json").read_text(encoding="utf-8"))
    assert anchor_shadow["status"] == "not_ready"
    assert anchor_shadow["production_weight"] == 0.0
    linkage_shadow = json.loads((output / "data" / "market_us_linkage_shadow.json").read_text(encoding="utf-8"))
    assert linkage_shadow["status"] == "not_ready"
    assert linkage_shadow["production_weight"] == 0.0
    x_impact = json.loads((output / "data" / "x_news_top20_impact.json").read_text(encoding="utf-8"))
    assert x_impact["status"] == "not_collected"
    assert "X 뉴스 영향도 미생성" in x_impact["messages"][0]
    combined = b"\n".join(path.read_bytes() for path in output.rglob("*") if path.is_file())
    assert b"super-secret" not in combined
    assert "연구·정보제공용".encode("utf-8") in combined


def test_premarket_shadow_readiness_uses_latest_prediction_date(tmp_path) -> None:
        conn = connect_database(tmp_path / "shadow.duckdb")
        conn.execute(
                """
                INSERT INTO premarket_features_daily (
                    prediction_date, asof_date, market, forecast_stage, prediction_cutoff,
                    is_final_close, feature_version, created_at
                ) VALUES
                    ('2026-07-10', '2026-07-09', 'KOSPI', 'final_premarket', '2026-07-10 08:00:00',
                     TRUE, 'premarket_signed_global_v1', CURRENT_TIMESTAMP),
                    ('2026-07-13', '2026-07-10', 'KOSPI', 'final_premarket', '2026-07-13 08:00:00',
                     FALSE, 'premarket_signed_global_v1', CURRENT_TIMESTAMP)
                """
        )

        payload = exporter._premarket_shadow_payload(conn)
        conn.close()

        final_stage = next(stage for stage in payload["stages"] if stage["stage"] == "final_premarket")
        assert str(final_stage["prediction_date"]) == "2026-07-13"
        assert final_stage["is_final_close"] is False
        assert final_stage["status"] == "not_ready"


def test_export_news_latest_uses_market_news_feed_when_stock_news_empty(tmp_path) -> None:
    db_path = tmp_path / "site.duckdb"
    conn = connect_database(db_path)
    conn.execute(
        """
        INSERT INTO market_news_feed (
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
          raw_json,
          collected_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            "fed-1",
            "fed_press",
            "macro",
            "Federal Reserve stress test update",
            "Large banks remain resilient under stress.",
            "https://www.federalreserve.gov/example",
            "2026-06-25 15:00:00",
            "[]",
            '["RATE"]',
            0.5,
            "{}",
            "2026-06-28 06:00:00",
        ],
    )
    conn.close()
    config_path = _write_config(tmp_path / "top50.yaml", db_path)
    today_config_path = _write_config(tmp_path / "today.yaml", db_path)
    output = tmp_path / "site"

    exporter.export_site(
        config_path=config_path,
        today_config_path=today_config_path,
        output_dir=output,
        run_status="ready",
    )

    news = json.loads((output / "data" / "news_latest.json").read_text(encoding="utf-8"))
    validation = json.loads((output / "data" / "validation.json").read_text(encoding="utf-8"))

    assert len(news["items"]) == 1
    assert news["items"][0]["source_name"] == "fed_press"
    assert news["items"][0]["description"] == "Large banks remain resilient under stress."
    assert validation["counts"]["news"] == 1
    assert "뉴스 미수집" not in "\n".join(validation["messages"])


def test_export_validation_reports_missing_x_bearer_token(tmp_path) -> None:
    db_path = tmp_path / "site.duckdb"
    conn = connect_database(db_path)
    conn.execute(
        """
        INSERT INTO collection_failures (
          collected_at,
          step,
          source,
          symbol,
          target_date,
          error_message,
          retry_count
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            "2026-06-28 06:00:00",
            "collect_x_market_news",
            "x_marketnews_feed",
            None,
            "2026-06-28",
            "X_BEARER_TOKEN is required for X API v2 collection.",
            0,
        ],
    )
    conn.close()
    config_path = _write_config(tmp_path / "top50.yaml", db_path)
    today_config_path = _write_config(tmp_path / "today.yaml", db_path)
    output = tmp_path / "site"

    exporter.export_site(
        config_path=config_path,
        today_config_path=today_config_path,
        output_dir=output,
        run_status="partial_ready",
    )

    status = json.loads((output / "data" / "x_market_news_status.json").read_text(encoding="utf-8"))
    validation = json.loads((output / "data" / "validation.json").read_text(encoding="utf-8"))

    assert status["status"] == "missing_key"
    assert validation["counts"]["x_marketnews_feed"] == 0
    assert "X 뉴스 미수집: X_BEARER_TOKEN 설정 필요" in validation["messages"]


def test_publish_site_dry_run_does_not_create_or_push_worktree(tmp_path) -> None:
    site = tmp_path / "site"
    (site / "data").mkdir(parents=True)
    (site / "index.html").write_text("ok", encoding="utf-8")
    (site / "data" / "manifest.json").write_text("{}", encoding="utf-8")
    (site / "data" / "validation.json").write_text('{"status":"failed","can_publish":false}', encoding="utf-8")
    worktree = tmp_path / "gh-pages"

    result = publisher.publish_site(site_dir=site, worktree=worktree, dry_run=True, push=False)

    assert result["status"] == "dry_run"
    assert result["pushed"] is False
    assert result["file_count"] == 3
    assert not worktree.exists()


def test_legacy_export_preserves_public_landing_and_links_to_today_snapshot(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "site.duckdb"
    connect_database(db_path).close()
    config = _write_config(tmp_path / "top50.yaml", db_path)
    docs = tmp_path / "docs"
    docs.mkdir()
    landing = docs / "index.html"
    landing.write_text('forecast landing', encoding="utf-8")
    monkeypatch.setattr(legacy_exporter, "collect_snapshots", lambda *_args, **_kwargs: {
        "today": {}, "up_down_2m": {}, "up_down_6m": {},
    })

    result = legacy_exporter.export_docs_bundle(root=tmp_path, output_dir=docs, config_path=config,
                                                today_config_path=config)

    assert landing.read_text(encoding="utf-8") == 'forecast landing'
    assert "today-snapshot.html" in result["files"]
    assert 'href="./today-snapshot.html"' in (docs / "up-down.html").read_text(encoding="utf-8")


def test_publish_site_blocks_failed_validation_without_allow_empty(tmp_path) -> None:
    site = tmp_path / "site"
    (site / "data").mkdir(parents=True)
    (site / "index.html").write_text("ok", encoding="utf-8")
    (site / "data" / "validation.json").write_text('{"status":"failed","can_publish":false}', encoding="utf-8")

    with pytest.raises(ValueError, match="validation failed"):
        publisher.publish_site(site_dir=site, worktree=tmp_path / "gh-pages", dry_run=False, push=False)


def test_publish_github_pages_full_dry_run_order() -> None:
    args = docs_publisher.parse_args(
        [
            "--refresh-mode",
            "full",
            "--dry-run",
            "--config",
            "configs/top50_normal.yaml",
            "--universe-config",
            "configs/universe_top50.yaml",
            "--provider",
            "fdr_poc",
            "--target-date",
            "latest",
        ]
    )

    steps = docs_publisher.build_steps(args, run_status=args.refresh_mode)
    names = [step.name for step in steps]
    commands = [" ".join(step.command) for step in steps]

    assert names == ["stop_web", "full_local_retrain", "export_docs"]
    assert "scripts/run_latest_market_impact_retrain.py" in commands[1]
    assert "--universe-config configs/universe_top50.yaml" in commands[1]
    assert "--provider fdr_poc" in commands[1]
    assert "scripts/export_github_pages_site.py" in commands[2]
    assert "--output docs" in commands[2]


def test_publish_github_pages_export_only_skips_refresh() -> None:
    args = docs_publisher.parse_args(["--refresh-mode", "export-only", "--skip-push"])

    steps = docs_publisher.build_steps(args, run_status=args.refresh_mode)

    assert [step.name for step in steps] == ["stop_web", "export_docs"]
    assert all("run_latest_market_impact_retrain.py" not in " ".join(step.command) for step in steps)


def test_publish_github_pages_skip_refresh_aliases_export_only() -> None:
    args = docs_publisher.parse_args(["--skip-refresh", "--no-stop-web"])
    if args.skip_refresh:
        args.refresh_mode = "export-only"

    steps = docs_publisher.build_steps(args, run_status=args.refresh_mode)

    assert [step.name for step in steps] == ["export_docs"]


def _write_config(path: Path, db_path: Path) -> Path:
    path.write_text(
        f"""
paths:
  database: {db_path}
  report_dir: {path.parent / "reports"}

universe:
  rule: prediction_top_market_cap

horizons:
  2M: 42
  3M: 63
  6M: 126

market_outlook:
  use_pykrx_calendar: false

market_credit_balance:
  enabled: true
""",
        encoding="utf-8",
    )
    return path
