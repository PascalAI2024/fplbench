"""Public card, Space, workflow, and integrity contracts (no network)."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from fplbench import train
from fplbench.export_hf import validate_split
from scripts import build_board, publish_hf_card, publish_space, track_team


def _bootstrap() -> dict:
    positions = [1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 1, 2, 3, 4]
    return {
        "events": [
            {
                "id": 1,
                "is_current": True,
                "is_next": False,
                "finished": True,
                "data_checked": False,
            },
            {
                "id": 2,
                "is_current": False,
                "is_next": True,
                "finished": False,
                "data_checked": False,
                "deadline_time": "2026-08-29T10:00:00Z",
            },
        ],
        "elements": [
            {"id": index, "web_name": f"P{index}", "element_type": pos, "team": 1}
            for index, pos in enumerate(positions, start=1)
        ],
        "teams": [{"id": 1, "short_name": "TST", "name": "Test"}],
    }


def _picks() -> dict:
    return {
        "picks": [
            {
                "element": index,
                "position": index,
                "is_captain": index == 10,
                "is_vice_captain": index == 11,
                "multiplier": 2 if index == 10 else (1 if index <= 11 else 0),
            }
            for index in range(1, 16)
        ],
        "entry_history": {"points": 53, "total_points": 53, "overall_rank": 123456},
    }


def _progress(names: list[str]) -> dict:
    return {
        "gameweek": 6,
        "forecast": {"rows": 667, "sha256": "37a81e7b5756" + "0" * 53},
        "saved_team_observation": {
            "status": "saved_and_read_back",
            "starting_xi": names[:11],
            "bench": names[11:15],
            "captain": names[9],
            "vice_captain": names[10],
            "free_transfers_used": 2,
            "points_cost": 0,
            "chip_used": None,
        },
        "model_projection": {"gain_vs_hold": 4.592},
    }


def test_board_is_responsive_accessible_and_explicitly_provisional(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    bootstrap = _bootstrap()
    monkeypatch.setattr(build_board, "fetch_bootstrap", lambda: bootstrap)
    monkeypatch.setattr(
        build_board,
        "load_latest_progress",
        lambda: _progress([f"P{index}" for index in range(1, 16)]),
    )
    monkeypatch.setattr(build_board, "fetch_picks", lambda _entry, _ctx: (1, _picks()))
    monkeypatch.setattr(
        build_board,
        "fetch_live_points",
        lambda _gw: {index: {"points": index % 5, "minutes": 90} for index in range(1, 16)},
    )
    monkeypatch.setattr(
        build_board,
        "parse_team_rows",
        lambda _text: [
            {
                "gw": 1,
                "live": True,
                "status": "review",
                "points": 53,
                "average": 36,
                "vs_avg": 17,
                "captain": "P10",
                "overall_rank": 123456,
                "total_points": 53,
            }
        ],
    )
    page = build_board.build_page(tmp_path / "missing-results.md")
    assert page.count("<h1") == 1
    assert '<main id="board">' in page
    assert "@media (max-width: 600px)" in page
    assert "width: 1280px" not in page
    assert "GW6 unscored forecast" in page
    assert "actual points remain pending official verification" in page
    assert "GW6 forecast progress" in page
    assert "+4.592 points vs hold" in page
    assert "Unscored; not actual points." in page
    assert 'role="img"' in page
    assert '<caption class="sr-only">' in page
    assert 'scope="col"' in page
    assert ':focus-visible' in page
    assert 'aria-live="polite"' not in page
    assert build_board.PORTFOLIO_URL in page
    assert 'href="#method"' in page
    assert "How the scores are kept honest" in page
    assert "DEFCON_CLEAN_HOLDOUT = False" in page
    assert "156 passed and 32 failed" in page
    external = page.count('target="_blank" rel="noopener noreferrer"')
    assert external == 9  # 3 actions + 3 footer + 3 method-doc links
    assert page.count("<a ") == external + 7  # skip link, 5 section jumps, 1 club
    assert 'href="teams/test/index.html"' in page
    for destination in (
        build_board.DATASET_URL,
        build_board.GITHUB_URL,
        build_board.RESULTS_URL,
        build_board.PORTFOLIO_URL,
    ):
        assert f'href="{destination}"' in page
    assert "/entry/" not in page
    assert "entry_id" not in page.casefold()
    build_board.validate_page(page)
    with pytest.raises(ValueError, match="escape the Space iframe"):
        build_board.validate_page(
            page.replace(' target="_blank" rel="noopener noreferrer"', "", 1)
        )


def test_public_progress_is_sanitized_and_bound_to_the_frozen_forecast(tmp_path: Path):
    root = Path(__file__).resolve().parents[1]
    path = root / "outputs" / "progress" / "gw6_2026-27.json"
    progress = build_board.load_progress_record(path)
    assert progress["forecast"]["rows"] == 667
    assert progress["saved_team_observation"]["status"] == "saved_and_read_back"
    assert progress["model_projection"]["gain_vs_hold"] == 4.592
    assert progress["actual_outcome"]["points"] is None

    public_text = path.read_text(encoding="utf-8").casefold()
    for forbidden in ("entry_id", "source_thread_id", "/users/", "receipt", "token"):
        assert forbidden not in public_text

    tampered = json.loads(path.read_text(encoding="utf-8"))
    tampered["forecast"]["sha256"] = "0" * 64
    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        build_board.load_progress_record(tampered_path)


def test_site_builds_exact_index_plus_twenty_club_pages_with_no_broken_links(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    bootstrap = _bootstrap()
    bootstrap["teams"] = [
        {"id": team_id, "short_name": f"T{team_id:02d}", "name": f"Team {team_id:02d}"}
        for team_id in range(1, 21)
    ]
    bootstrap["elements"] = [
        {
            "id": team_id,
            "web_name": f"Player {team_id:02d}",
            "element_type": 3,
            "team": team_id,
            "now_cost": 50 + team_id,
            "total_points": team_id,
            "selected_by_percent": "1.0",
            "status": "a",
        }
        for team_id in range(1, 21)
    ]
    monkeypatch.setattr(build_board, "fetch_bootstrap", lambda: bootstrap)
    monkeypatch.setattr(
        build_board,
        "load_latest_progress",
        lambda: _progress([f"Player {team_id:02d}" for team_id in range(1, 16)]),
    )
    monkeypatch.setattr(build_board, "fetch_fixtures", lambda: [])
    monkeypatch.setattr(build_board, "fetch_picks", lambda _entry, _ctx: (1, _picks()))
    monkeypatch.setattr(
        build_board,
        "fetch_live_points",
        lambda _gw: {team_id: {"points": team_id, "minutes": 90} for team_id in range(1, 21)},
    )
    monkeypatch.setattr(
        build_board,
        "parse_team_rows",
        lambda _text: [
            {
                "gw": 1,
                "live": True,
                "status": "review",
                "points": 53,
                "average": 36,
                "vs_avg": 17,
                "captain": "Player 10",
                "overall_rank": 123456,
                "total_points": 53,
            }
        ],
    )

    site = build_board.build_site(tmp_path / "missing-results.md")
    teams = build_board.official_teams(bootstrap)
    assert len(site) == 21
    assert len([path for path in site if path.name == "index.html"]) == 21
    assert Path("index.html") in site
    assert Path("teams/team-01/index.html") in site
    assert Path("teams/team-20/index.html") in site
    build_board.validate_site(site, teams)

    for team in teams:
        page = site[Path("teams") / team["slug"] / "index.html"]
        assert f'data-team-id="{team["id"]}"' in page
        assert 'data-field="player-count"' in page
        assert "Preview, not a model score." in page
        assert "provisional GW1 values" in page
        assert "@media (max-width: 720px)" in page
        assert page.count('aria-label="All club preview pages"') == 1

    broken = dict(site)
    broken[Path("index.html")] = broken[Path("index.html")].replace(
        'teams/team-01/index.html', 'teams/missing/index.html', 1
    )
    with pytest.raises(ValueError, match="broken local links"):
        build_board.validate_site(broken, teams)


def test_verified_club_page_labels_final_gameweek_values() -> None:
    bootstrap = _bootstrap()
    bootstrap["events"][0]["data_checked"] = True
    teams = build_board.official_teams(bootstrap)
    page = build_board.build_team_page(
        teams[0],
        teams,
        bootstrap,
        [],
        1,
        {1: {"points": 3, "minutes": 90}},
        build_board.dt.datetime(2026, 9, 1, tzinfo=build_board.dt.timezone.utc),
    )
    assert "GW1 verified" in page
    assert "verified GW1 points" in page
    assert "GW1 points and minutes are final" in page
    assert "provisional GW1 values" not in page


def test_space_upload_inventory_includes_every_generated_club_page(tmp_path: Path):
    (tmp_path / "index.html").write_text("index", encoding="utf-8")
    for team_id in range(1, 21):
        page = tmp_path / "teams" / f"team-{team_id:02d}" / "index.html"
        page.parent.mkdir(parents=True)
        page.write_text(str(team_id), encoding="utf-8")
    uploads = publish_space.generated_site_uploads(tmp_path)
    assert len(uploads) == 21
    assert uploads[0][1] == "index.html"
    assert uploads[-1][1] == "teams/team-20/index.html"


def test_dataset_card_live_block_fails_closed():
    template = "before\n<!-- LIVE_SCOREBOARD:START -->\nold\n<!-- LIVE_SCOREBOARD:END -->\nafter\n"
    card = publish_hf_card.replace_live_block(template, "new")
    assert "old" not in card
    assert "new" in card
    with pytest.raises(ValueError, match="one live block"):
        publish_hf_card.replace_live_block("no markers", "new")


def test_dataset_card_preserves_review_status():
    table = publish_hf_card.team_summary_table_md(
        [
            {
                "gw": 1,
                "live": True,
                "status": "review",
                "points": 53,
                "average": 36,
                "vs_avg": 17,
                "overall_rank": 123,
            }
        ]
    )
    assert "1 (review)" in table


def test_space_metadata_and_workflow_safety_contracts():
    assert "app_file: index.html" in build_board.SPACE_README
    assert "fullWidth: true" in build_board.SPACE_README
    assert "license: other" in build_board.SPACE_README
    assert "unscored model\nprojections" in build_board.SPACE_README
    metadata = build_board.SPACE_README.split("---", 2)[1]
    short_description = next(
        line.split(":", 1)[1].strip().strip('"')
        for line in metadata.splitlines()
        if line.startswith("short_description:")
    )
    assert len(short_description) <= 60
    root = Path(__file__).resolve().parents[1]
    live = (root / ".github" / "workflows" / "fplbench.yml").read_text(encoding="utf-8")
    assert "secrets.FPLBENCH_ENTRY_ID" in live
    assert "preserving the existing sanitized team table" in live
    publish = (root / ".github" / "workflows" / "publish-public-surfaces.yml").read_text(
        encoding="utf-8"
    )
    assert "github.ref == 'refs/heads/main'" in live
    assert "!cancelled()" not in live
    assert "group: fplbench-live-${{ github.ref }}" in live
    snapshot_step = live.index("Download live metadata snapshot")
    history_step = live.index("Acquire official current-season histories")
    predict_step = live.index("Predict from bound live inputs")
    assert snapshot_step < history_step < predict_step
    assert "download_live_history" in live
    assert "permissions:\n  contents: read" in publish
    assert "group: fplbench-hf-publication" in publish
    quality = (root / ".github" / "workflows" / "quality.yml").read_text(
        encoding="utf-8"
    )
    assert "coinor-cbc" in quality
    assert "coinor-cbc" in publish
    for prohibited in ("predict_live.py", "score_gw.py", "track_team.py"):
        assert prohibited not in publish


def test_export_rejects_duplicate_fixture_keys_and_divergent_same_gw_lags():
    base = {
        "season": "2025-26",
        "GW": 1,
        "player_code": "p1",
        "fixture": 10,
        "minutes_l1": 90.0,
    }
    duplicate = pd.DataFrame([base, base])
    with pytest.raises(ValueError, match="duplicate fixture keys"):
        validate_split(duplicate, "validation")

    divergent = pd.DataFrame(
        [base, {**base, "fixture": 11, "minutes_l1": 10.0}]
    )
    with pytest.raises(ValueError, match="divergent form lags"):
        validate_split(divergent, "validation")


def test_team_rows_keep_review_state_provisional(monkeypatch: pytest.MonkeyPatch):
    bootstrap = {
        "events": [
            {
                "id": 1,
                "finished": True,
                "data_checked": False,
                "is_current": False,
                "average_entry_score": 36,
            }
        ],
        "elements": [{"id": 1, "web_name": "Captain"}],
    }
    history = {
        "current": [
            {"event": 1, "points": 53, "overall_rank": 123, "total_points": 53}
        ]
    }
    monkeypatch.setattr(
        track_team,
        "_get_json",
        lambda url: bootstrap if url.endswith("bootstrap-static/") else history,
    )
    monkeypatch.setattr(track_team, "_captain", lambda *_args: "Captain")
    rows = track_team.build_team_rows(123)
    assert rows[0]["status"] == "review"
    assert rows[0]["live"] is True
    assert "1 (review)" in track_team.team_table_md(rows)


def test_validation_predictions_keep_unique_fixture_provenance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    rows = pd.DataFrame(
        [
            {
                "season": "2025-26",
                "GW": 20,
                "fixture": 100,
                "kickoff_time": "2026-01-10T12:00:00Z",
                "player_code": 1,
            },
            {
                "season": "2025-26",
                "GW": 20,
                "fixture": 101,
                "kickoff_time": "2026-01-13T19:45:00Z",
                "player_code": 1,
            },
        ]
    )
    monkeypatch.setattr(train, "PREDS", tmp_path)
    train._write_val_preds(rows)
    written = pd.read_csv(tmp_path / "val_2025-26.csv")
    assert list(written["fixture"]) == [100, 101]
    assert "kickoff_time" in written.columns

    duplicate = pd.concat([rows.iloc[[0]], rows.iloc[[0]]], ignore_index=True)
    with pytest.raises(ValueError, match="duplicate fixture keys"):
        train._write_val_preds(duplicate)


def _gw_picks(captain: int, transfers: int = 0, chip: str | None = None, subs=None) -> dict:
    return {
        "picks": [
            {"element": e, "position": e, "is_captain": e == captain, "multiplier": 1}
            for e in range(1, 16)
        ],
        "entry_history": {"event_transfers": transfers},
        "active_chip": chip,
        "automatic_subs": subs or [],
    }


def test_carried_over_detects_untouched_team_from_official_picks():
    base = _gw_picks(captain=10)
    assert track_team.carried_over(base, _gw_picks(captain=10)) is True
    assert track_team.carried_over(base, _gw_picks(captain=10, transfers=1)) is False
    assert track_team.carried_over(base, _gw_picks(captain=9)) is False
    assert track_team.carried_over(base, _gw_picks(captain=10, chip="bboost")) is False
    # GW-1 had an automatic sub (bench 12 came in for 3): the saved XI is unchanged.
    subbed = _gw_picks(captain=10)
    for pick in subbed["picks"]:
        if pick["element"] in (3, 12):
            pick["position"] = 12 if pick["element"] == 3 else 3
    subbed["automatic_subs"] = [{"element_in": 12, "element_out": 3}]
    assert track_team.carried_over(subbed, _gw_picks(captain=10)) is True
    assert track_team.carried_over(None, base) is None
    assert track_team.carried_over(base, {"picks": []}) is None


def _season_bootstrap(current: int) -> dict:
    bootstrap = _bootstrap()
    bootstrap["events"] = [
        {
            "id": gw,
            "is_current": gw == current,
            "is_next": gw == current + 1,
            "finished": gw <= current,
            "data_checked": gw < current,
            "deadline_time": f"2026-12-{gw - current:02d}T18:30:00Z" if gw > current else None,
            "average_entry_score": 50,
        }
        for gw in range(1, current + 3)
    ]
    return bootstrap


def test_board_drops_stale_forecast_and_shows_every_official_gameweek(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    bootstrap = _season_bootstrap(current=12)
    names = [f"P{index}" for index in range(1, 16)]
    monkeypatch.setattr(build_board, "load_latest_progress", lambda: _progress(names))
    monkeypatch.setenv("FPLBENCH_ENTRY_ID", "4242")
    asked: list[int] = []

    def fake_picks(_entry, ctx):
        asked.append(ctx["current_gw"])
        picks = _picks()
        picks["entry_history"] = {"points": 61, "total_points": 700, "overall_rank": 901234}
        return 12, picks

    monkeypatch.setattr(build_board, "fetch_picks", fake_picks)
    monkeypatch.setattr(build_board, "fetch_live_points", lambda _gw: {})
    rows = [
        {
            "gw": gw,
            "live": gw == 12,
            "status": "review" if gw == 12 else "final",
            "points": 40 + gw,
            "average": 50,
            "vs_avg": gw - 10,
            "captain": "P10",
            "overall_rank": 1_000_000 + gw,
            "total_points": 100 * gw,
            "carried_over": gw in (11, 12),
        }
        for gw in range(1, 13)
    ]
    monkeypatch.setattr(build_board, "build_team_rows", lambda _entry: rows)
    page = build_board.build_page(tmp_path / "missing-results.md", bootstrap=bootstrap)

    assert asked == [12]
    assert "GW12 under review" in page
    assert "GW6" not in page
    assert "GW13 deadline" in page
    assert "The GW12 team was not set: no transfers, chip, XI or captain change from GW11." in page
    assert "No GW13 team has been saved and read back yet." in page
    assert "901,234" in page
    for gw in range(1, 13):
        assert f'<th scope="row">{gw if gw < 12 else "12 (review)"}</th>' in page
    assert page.count('<span class="not-set">not set</span>') == 2
    assert "4242" not in page
    build_board.validate_page(page)


def test_board_refuses_stale_forecast_without_official_team(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    names = [f"P{index}" for index in range(1, 16)]
    monkeypatch.setattr(build_board, "load_latest_progress", lambda: _progress(names))
    monkeypatch.delenv("FPLBENCH_ENTRY_ID", raising=False)
    with pytest.raises(SystemExit, match="GW6 but GW12 has started"):
        build_board.build_page(
            tmp_path / "missing-results.md", bootstrap=_season_bootstrap(current=12)
        )


def _write_forecast(folder: Path, gw: int) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"gw{gw}_2026-27.csv"
    path.write_text(f"id,web_name,event\n1,A,{gw}\n2,B,{gw}\n", encoding="utf-8", newline="")
    return path


def test_frozen_forecast_before_deadline_is_reported_without_scoring(tmp_path: Path):
    import datetime as dt

    _write_forecast(tmp_path, 13)
    commit = dt.datetime(2026, 12, 1, 17, 5, 33, tzinfo=dt.timezone.utc)
    found = build_board.find_frozen_forecast(
        13, "2026-12-01T18:30:00Z", predictions_dir=tmp_path, commit_time=lambda _p: commit
    )
    assert found is not None and found["pre_deadline"] is True and found["rows"] == 2
    card = build_board.progress_card_html(None, found)
    assert "GW13 forecast status" in card
    assert "before the 2026-12-01 18:30 UTC (1:30 PM ET) deadline" in card
    assert "unscored; not actual points" in card
    assert "No saved team has been read back for GW13 yet" in card
    assert "verified" not in card.lower()
    assert "No frozen forecast file" not in card
    with_team = build_board.progress_card_html(
        None, found, team_read_back=True, gw_state="live"
    )
    assert "The GW13 team on the pitch was read back from the official public FPL picks" in with_team
    assert "No saved team has been read back for GW13 yet" not in with_team
    assert "FPL has not finished GW13" in with_team
    assert "unscored; not actual points" in with_team


def test_frozen_forecast_after_deadline_or_unknown_is_never_called_pre_deadline(tmp_path: Path):
    import datetime as dt

    _write_forecast(tmp_path, 13)
    late = dt.datetime(2026, 12, 1, 19, 0, tzinfo=dt.timezone.utc)
    after = build_board.find_frozen_forecast(
        13, "2026-12-01T18:30:00Z", predictions_dir=tmp_path, commit_time=lambda _p: late
    )
    assert after is not None and after["pre_deadline"] is False
    assert "not counted as a pre-deadline forecast" in build_board.progress_card_html(None, after)
    unknown = build_board.find_frozen_forecast(
        13, "2026-12-01T18:30:00Z", predictions_dir=tmp_path, commit_time=lambda _p: None
    )
    assert unknown is not None and unknown["pre_deadline"] is None
    assert "could not be checked" in build_board.progress_card_html(None, unknown)


def test_missing_or_mismatched_forecast_file_keeps_the_no_forecast_text(tmp_path: Path):
    assert build_board.find_frozen_forecast(13, None, predictions_dir=tmp_path) is None
    _write_forecast(tmp_path, 12).rename(tmp_path / "gw13_2026-27.csv")  # event column says 12
    assert build_board.find_frozen_forecast(13, None, predictions_dir=tmp_path) is None
    assert "No frozen forecast file" in build_board.progress_card_html(None, None)


def test_board_uses_frozen_forecast_card_and_static_deadline_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    import datetime as dt

    _write_forecast(tmp_path, 13)
    monkeypatch.setattr(build_board, "DEFAULT_PREDICTIONS_DIR", tmp_path)
    monkeypatch.setattr(
        build_board,
        "_git_last_commit_time",
        lambda _p: dt.datetime(2026, 12, 1, 17, 5, 33, tzinfo=dt.timezone.utc),
    )
    monkeypatch.setattr(build_board, "load_latest_progress", lambda: None)
    monkeypatch.setenv("FPLBENCH_ENTRY_ID", "4242")
    monkeypatch.setattr(build_board, "fetch_picks", lambda _e, _c: (12, _picks()))
    monkeypatch.setattr(build_board, "fetch_live_points", lambda _gw: {})
    rows = [
        {
            "gw": gw,
            "live": False,
            "status": "final",
            "points": 40 + gw,
            "average": 50,
            "vs_avg": gw - 10,
            "captain": "P10",
            "overall_rank": 1_000_000 + gw,
            "total_points": 100 * gw,
            "carried_over": False,
        }
        for gw in range(1, 13)
    ]
    monkeypatch.setattr(build_board, "build_team_rows", lambda _e: rows)
    page = build_board.build_page(
        tmp_path / "missing-results.md", bootstrap=_season_bootstrap(current=12)
    )
    assert "GW13 forecast status" in page
    assert "before the 2026-12-01 18:30 UTC (1:30 PM ET) deadline" in page
    assert "No pre-deadline forecast for the next gameweek" not in page
    assert '<strong id="countdown">2026-12-01 18:30 UTC (1:30 PM ET)</strong>' in page
    assert "No GW13 team has been saved and read back yet." in page
    assert "4242" not in page
    build_board.validate_page(page)

