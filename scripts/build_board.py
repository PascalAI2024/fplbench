"""Build the living fplbench board (HF Space x0me/fplbench-board).

Regenerates the Space's static index.html from live data, preserving the
dark-pitch visual identity of the original hand-made GW1 board:

- header: current/next GW + a deadline countdown (deadline ISO embedded,
  small inline JS ticks it down),
- pitch view of the latest sanitized saved-team observation (with an optional
  privately configured entry fallback for older records),
- team performance table (same data as scripts/track_team.py),
- model scoreboard (per-GW MAE rows parsed from RESULTS.md),
- one responsive provisional data preview for every official FPL club,
- footer links (GitHub repo, HF dataset, and portfolio).

Everything is rendered server-side in Python; the only JS on the page is the
countdown ticker. Output: outputs/board/index.html,
outputs/board/teams/<slug>/index.html, and outputs/board/README.md (upload with
scripts/publish_space.py).

Usage:
  python scripts/build_board.py
  python scripts/build_board.py --out outputs/board --results RESULTS.md
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import html
import json
import posixpath
import re
import subprocess
import sys
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from track_team import (  # noqa: E402
    API,
    TEAM_NAME,
    _get_json,
    build_team_rows,
    configured_entry_id,
    parse_team_rows,
)

from fplbench.paths import LIVE_SEASON  # noqa: E402
from fplbench.score import split_results_md  # noqa: E402

GITHUB_URL = "https://github.com/PascalAI2024/fplbench"
DATASET_URL = "https://huggingface.co/datasets/x0me/fplbench"
PORTFOLIO_URL = "https://github.com/PascalAI2024/portfolio"
RESULTS_URL = f"{GITHUB_URL}/blob/main/RESULTS.md"
DEFAULT_OUT = ROOT / "outputs" / "board"
DEFAULT_RESULTS = ROOT / "RESULTS.md"
DEFAULT_PROGRESS_DIR = ROOT / "outputs" / "progress"
DEFAULT_PREDICTIONS_DIR = ROOT / "outputs" / "predictions"

POS_BY_TYPE = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}
# Vertical placement per XI row, % of pitch height (GK at the bottom).
ROW_Y = {"GK": 84, "DEF": 64, "MID": 39, "FWD": 16}

SPACE_README = """\
---
title: "fplbench — live benchmark"
emoji: "⚽"
colorFrom: green
colorTo: yellow
sdk: static
app_file: index.html
license: other
fullWidth: true
header: mini
pinned: false
short_description: "Leakage-safe FPL forecasts, frozen then scored in public."
datasets:
  - x0me/fplbench
tags:
  - fantasy-premier-league
  - football
  - machine-learning
  - forecasting
  - tabular
  - time-series
thumbnail: https://raw.githubusercontent.com/PascalAI2024/fplbench/main/docs/img/social.png
---

The public operating surface for **fplbench**: a leakage-safe Fantasy Premier
League model whose forecast is committed before the deadline, entered as a
real team, and scored after each officially verified gameweek.

- [Explore the dataset](https://huggingface.co/datasets/x0me/fplbench)
- [Inspect the code and frozen forecasts](https://github.com/PascalAI2024/fplbench)
- [Read the public score record](https://github.com/PascalAI2024/fplbench/blob/main/RESULTS.md)
- Browse the current official club previews from the board's club navigation.

The board is regenerated from public FPL data by
[`scripts/build_board.py`](https://github.com/PascalAI2024/fplbench/blob/main/scripts/build_board.py).
Live and post-match-review values remain visibly provisional. Model scores are
published only when FPL marks the gameweek both `finished` and `data_checked`.
The progress card keeps saved-state observations separate from unscored model
projections; raw operational receipts and authentication data are not published.
"""


# ---------------------------------------------------------------- live data


def fetch_bootstrap() -> dict:
    return _get_json(f"{API}/bootstrap-static/")


def fetch_fixtures() -> list[dict[str, Any]]:
    """Current official fixture list; fail soft for preview-only team pages."""
    try:
        payload = _get_json(f"{API}/fixtures/")
    except requests.RequestException:
        return []
    return payload if isinstance(payload, list) else []


def gw_context(bootstrap: dict) -> dict[str, Any]:
    """Current/next GW ids and the next deadline (ISO) from bootstrap events."""
    events = bootstrap.get("events") or []
    current = next((e for e in events if e.get("is_current")), None)
    nxt = next((e for e in events if e.get("is_next")), None)
    finished = [int(e["id"]) for e in events if e.get("finished")]
    return {
        "current_gw": int(current["id"]) if current else None,
        "next_gw": int(nxt["id"]) if nxt else None,
        "next_deadline": (nxt or {}).get("deadline_time"),
        "finished_gws": sorted(finished, reverse=True),
    }


def fetch_picks(entry_id: int, ctx: dict[str, Any]) -> tuple[int, dict] | None:
    """Picks for the latest available GW.

    The next GW's picks 404 before its deadline, so try next → current →
    finished GWs descending, and report which GW actually answered.
    """
    candidates: list[int] = []
    for gw in [ctx.get("next_gw"), ctx.get("current_gw"), *ctx.get("finished_gws", [])]:
        if gw is not None and gw not in candidates:
            candidates.append(int(gw))
    for gw in candidates:
        try:
            picks = _get_json(f"{API}/entry/{entry_id}/event/{gw}/picks/")
        except requests.RequestException:
            continue
        if picks.get("picks"):
            return gw, picks
    return None


def fetch_live_points(gw: int) -> dict[int, dict[str, Any]]:
    """element id -> {points, minutes} for one GW; empty when unavailable."""
    try:
        live = _get_json(f"{API}/event/{gw}/live/")
    except requests.RequestException:
        return {}
    out: dict[int, dict[str, Any]] = {}
    for el in live.get("elements") or []:
        stats = el.get("stats") or {}
        out[int(el["id"])] = {
            "points": stats.get("total_points"),
            "minutes": stats.get("minutes"),
        }
    return out


def build_squad(bootstrap: dict, picks: dict, live: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    """One record per pick (position 1-15), enriched from bootstrap + live."""
    elements = {int(e["id"]): e for e in bootstrap.get("elements") or []}
    teams = {int(t["id"]): t for t in bootstrap.get("teams") or []}
    squad: list[dict[str, Any]] = []
    for pick in sorted(picks.get("picks") or [], key=lambda p: int(p["position"])):
        el = elements.get(int(pick["element"])) or {}
        team = teams.get(int(el.get("team") or 0)) or {}
        stats = live.get(int(pick["element"])) or {}
        squad.append(
            {
                "slot": int(pick["position"]),
                "name": el.get("web_name", f"#{pick['element']}"),
                "pos": POS_BY_TYPE.get(int(el.get("element_type") or 0), "MID"),
                "club": team.get("short_name") or team.get("name") or "",
                "captain": bool(pick.get("is_captain")),
                "vice": bool(pick.get("is_vice_captain")),
                "multiplier": int(pick.get("multiplier") or 0),
                "points": stats.get("points"),
                "minutes": stats.get("minutes"),
            }
        )
    return squad


def build_squad_from_observation(
    bootstrap: dict, observation: dict[str, Any]
) -> list[dict[str, Any]]:
    """Render a saved/read-back squad without publishing its account identifier."""
    names = [*observation.get("starting_xi", []), *observation.get("bench", [])]
    if len(names) != 15 or len(set(names)) != 15:
        raise ValueError("saved team observation must contain 15 unique players")
    elements_by_name: dict[str, list[dict[str, Any]]] = {}
    for element in bootstrap.get("elements") or []:
        elements_by_name.setdefault(str(element.get("web_name") or "").casefold(), []).append(
            element
        )
    teams = {int(team["id"]): team for team in bootstrap.get("teams") or []}
    captain = str(observation.get("captain") or "")
    vice = str(observation.get("vice_captain") or "")
    squad: list[dict[str, Any]] = []
    for slot, name in enumerate(names, start=1):
        matches = elements_by_name.get(str(name).casefold(), [])
        if len(matches) != 1:
            raise ValueError(f"saved player name is not unique in bootstrap: {name}")
        element = matches[0]
        team = teams.get(int(element.get("team") or 0), {})
        is_captain = name == captain
        squad.append(
            {
                "slot": slot,
                "name": name,
                "pos": POS_BY_TYPE.get(int(element.get("element_type") or 0), "MID"),
                "club": team.get("short_name") or team.get("name") or "",
                "captain": is_captain,
                "vice": name == vice,
                "multiplier": 2 if is_captain else (1 if slot <= 11 else 0),
                "points": None,
                "minutes": None,
            }
        )
    return squad


def team_slug(team: dict[str, Any]) -> str:
    """Stable, URL-safe season slug derived from the official team name."""
    raw = str(team.get("name") or team.get("short_name") or team.get("id") or "team")
    ascii_name = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")
    return slug or f"team-{int(team.get('id') or 0)}"


def official_teams(bootstrap: dict) -> list[dict[str, Any]]:
    """Official clubs in deterministic display order with unique stable slugs."""
    teams = sorted(
        (dict(team) for team in bootstrap.get("teams") or []),
        key=lambda team: (str(team.get("name") or "").casefold(), int(team.get("id") or 0)),
    )
    seen: dict[str, int] = {}
    for team in teams:
        base = team_slug(team)
        seen[base] = seen.get(base, 0) + 1
        team["slug"] = base if seen[base] == 1 else f"{base}-{int(team.get('id') or seen[base])}"
    return teams


def club_nav_html(teams: list[dict[str, Any]], *, from_team_page: bool = False) -> str:
    """Links to every generated club preview from the board or a club page."""
    links = []
    for team in teams:
        slug = str(team["slug"])
        href = f"../{slug}/index.html" if from_team_page else f"teams/{slug}/index.html"
        links.append(
            f'<a class="club-link" href="{href}">'
            f'{html.escape(str(team.get("short_name") or team.get("name") or slug))}</a>'
        )
    return "".join(links)


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        values = {key: value or "" for key, value in attrs}
        self.links.append(values)


def page_links(page: str) -> list[dict[str, str]]:
    parser = _LinkParser()
    parser.feed(page)
    return parser.links


def _public_progress_values(value: Any) -> None:
    """Reject private operational material from the tracked public record."""
    forbidden_keys = {
        "account",
        "account_id",
        "browser_session",
        "cookie",
        "entry_id",
        "password",
        "receipt",
        "source_thread_id",
        "token",
    }
    if isinstance(value, dict):
        bad = forbidden_keys.intersection(str(key).casefold() for key in value)
        if bad:
            raise ValueError(f"public progress contains private keys: {sorted(bad)}")
        for item in value.values():
            _public_progress_values(item)
    elif isinstance(value, list):
        for item in value:
            _public_progress_values(item)
    elif isinstance(value, str):
        lowered = value.casefold()
        private_markers = ("/users/", "c:\\users\\", "bearer ", "ghp_", "github_pat_", "hf_")
        if any(marker in lowered for marker in private_markers):
            raise ValueError("public progress contains a private path or credential marker")


def load_progress_record(path: Path, *, project_root: Path = ROOT) -> dict[str, Any]:
    """Load one sanitized progress record and bind it to its frozen forecast."""
    progress = json.loads(path.read_text(encoding="utf-8"))
    _public_progress_values(progress)
    if progress.get("schema_version") != 1:
        raise ValueError(f"unsupported progress schema in {path}")

    gameweek = int(progress.get("gameweek") or 0)
    if gameweek < 1:
        raise ValueError(f"invalid gameweek in {path}")
    deadline = dt.datetime.fromisoformat(str(progress["deadline_utc"]))
    if deadline.tzinfo is None:
        raise ValueError(f"deadline must include a timezone in {path}")

    forecast = progress.get("forecast") or {}
    relative = Path(str(forecast.get("path") or ""))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"forecast path must stay inside the repository in {path}")
    root = project_root.resolve()
    forecast_path = (root / relative).resolve()
    if not forecast_path.is_relative_to(root) or not forecast_path.is_file():
        raise ValueError(f"forecast is missing or outside the repository in {path}")
    digest = hashlib.sha256(forecast_path.read_bytes()).hexdigest()
    if digest != forecast.get("sha256"):
        raise ValueError(f"forecast SHA-256 mismatch in {path}")
    with forecast_path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    if len(rows) != int(forecast.get("rows") or -1):
        raise ValueError(f"forecast row-count mismatch in {path}")
    if {int(row.get("event") or 0) for row in rows} != {gameweek}:
        raise ValueError(f"forecast event mismatch in {path}")
    if forecast.get("status") != "frozen_pre_deadline_unscored":
        raise ValueError(f"forecast must remain explicitly unscored in {path}")

    observation = progress.get("saved_team_observation") or {}
    if observation.get("status") != "saved_and_read_back":
        raise ValueError(f"saved team observation is not verified in {path}")
    projection = progress.get("model_projection") or {}
    if projection.get("status") != "unscored_projection_not_actual_points":
        raise ValueError(f"model projection label is unsafe in {path}")
    actual = progress.get("actual_outcome") or {}
    if actual.get("points") is not None or actual.get("status") != "pending_official_verification":
        raise ValueError(f"unverified actual outcome must remain empty in {path}")
    return progress


def load_latest_progress(root: Path = DEFAULT_PROGRESS_DIR) -> dict[str, Any] | None:
    records = [load_progress_record(path) for path in sorted(root.glob("gw*_*.json"))]
    return max(records, key=lambda item: int(item["gameweek"])) if records else None


# ------------------------------------------------- frozen forecast evidence


def _parse_utc(value: Any) -> dt.datetime | None:
    """Parse an ISO timestamp (``Z`` or offset) into an aware datetime, else None."""
    if not value:
        return None
    try:
        when = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def _git_last_commit_time(path: Path, *, repo: Path = ROOT) -> dt.datetime | None:
    """Committer time of the newest commit touching ``path`` (None if unknown)."""
    try:
        done = subprocess.run(
            ["git", "log", "-1", "--format=%cI", "--", str(path)],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return _parse_utc(done.stdout.strip())


def find_frozen_forecast(
    gameweek: int,
    deadline_iso: str | None,
    *,
    predictions_dir: Path | None = None,
    commit_time: Any = None,
) -> dict[str, Any] | None:
    """Evidence that a model forecast for ``gameweek`` was frozen before its deadline.

    Reads ``outputs/predictions/gw{N}_<season>.csv``. ``pre_deadline`` is True only
    when the file's newest commit is earlier than the official deadline, False
    when it is later, and None when either time cannot be established (e.g. the
    file is untracked). This never scores anything and never implies a saved team.
    """
    folder = predictions_dir if predictions_dir is not None else DEFAULT_PREDICTIONS_DIR
    path = folder / f"gw{int(gameweek)}_{LIVE_SEASON}.csv"
    if not path.is_file():
        return None
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        events = {int(float(row.get("event") or 0)) for row in rows}
    except (OSError, ValueError, csv.Error):
        return None
    if not rows or events != {int(gameweek)}:
        return None
    committed = (commit_time or _git_last_commit_time)(path)
    deadline = _parse_utc(deadline_iso)
    pre_deadline: bool | None = None
    if committed is not None and deadline is not None:
        pre_deadline = committed < deadline
    return {
        "gameweek": int(gameweek),
        "rows": len(rows),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "committed_at": committed,
        "deadline": deadline,
        "pre_deadline": pre_deadline,
    }


def _utc_label(when: dt.datetime | None) -> str:
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if when else "—"


# ---------------------------------------------------------------- rendering


def _chip(p: dict[str, Any], x: float, y: float) -> str:
    minutes = p.get("minutes")
    gate = max(0.0, min(1.0, (minutes or 0) / 90.0))
    circ = 2 * 3.141592653589793 * 10
    dash = f"{gate * circ:.2f} {circ:.2f}"
    badge = ""
    if p["captain"]:
        label = "TC" if p.get("multiplier") == 3 else "C"
        badge = f'<span class="arm">{label}</span>'
    elif p["vice"]:
        badge = '<span class="arm vice">V</span>'
    pts = "—" if p.get("points") is None else str(p["points"])
    cls = "chip" + (" cap" if p["captain"] or p["vice"] else "")
    roles = []
    if p["captain"]:
        roles.append("triple captain" if p.get("multiplier") == 3 else "captain")
    elif p["vice"]:
        roles.append("vice captain")
    role_text = f", {', '.join(roles)}" if roles else ""
    minute_text = "minutes unavailable" if minutes is None else f"{minutes} minutes"
    aria = html.escape(
        f"{p['name']}, {pts} points, {p['club']}, {minute_text}{role_text}",
        quote=True,
    )
    return (
        f'<div class="{cls}" role="img" aria-label="{aria}" '
        f'style="left:{x:.1f}%;top:{y:.1f}%">'
        '<svg class="ring" viewBox="0 0 26 26" aria-hidden="true">'
        '<circle class="bg" cx="13" cy="13" r="10"></circle>'
        f'<circle class="fg" cx="13" cy="13" r="10" stroke-dasharray="{dash}"></circle>'
        "</svg>"
        f"{badge}"
        f'<span class="nm">{html.escape(str(p["name"]))}</span>'
        f'<span class="pts">{pts}</span>'
        f'<span class="club">{html.escape(str(p["club"]))}</span>'
        "</div>"
    )


def render_chips(squad: list[dict[str, Any]]) -> tuple[str, str, str]:
    """(xi chips html, bench chips html, formation string like 4-4-2)."""
    xi = [p for p in squad if p["slot"] <= 11]
    bench = [p for p in squad if p["slot"] > 11]
    rows: dict[str, list[dict[str, Any]]] = {"GK": [], "DEF": [], "MID": [], "FWD": []}
    for p in xi:
        rows[p["pos"] if p["pos"] in rows else "MID"].append(p)
    pitch_parts: list[str] = []
    for pos, arr in rows.items():
        n = len(arr)
        for i, p in enumerate(arr):
            x = 50.0 if n <= 1 else 13 + (74.0 * i) / (n - 1)
            pitch_parts.append(_chip(p, x, ROW_Y[pos]))
    bench_parts: list[str] = []
    n = max(len(bench), 1)
    for i, p in enumerate(bench):
        x = 18.0 if n <= 1 else 12 + (76.0 * i) / (n - 1)
        bench_parts.append(_chip(p, x, 52.0))
    formation = "-".join(str(len(rows[k])) for k in ("DEF", "MID", "FWD"))
    return "".join(pitch_parts), "".join(bench_parts), formation


def _team_set_cell(carried: bool | None) -> str:
    if carried is None:
        return "—"
    return '<span class="not-set">not set</span>' if carried else "set"


def team_table_html(team_rows: list[dict[str, Any]]) -> str:
    if not team_rows:
        return '<p class="note">No public team record is available yet.</p>'
    body = []
    for r in sorted(team_rows, key=lambda x: x["gw"]):
        status = r.get("status") or ("live" if r["live"] else "final")
        gw = f"{r['gw']} ({status})" if status != "final" else str(r["gw"])
        vs = r["vs_avg"]
        vs_cell = "—" if vs is None else (f"+{vs}" if vs > 0 else str(vs))
        rank = r["overall_rank"]
        body.append(
            "<tr>"
            f'<th scope="row">{html.escape(gw)}</th>'
            f"<td>{'—' if r['points'] is None else r['points']}</td>"
            f"<td>{'—' if r['average'] is None else r['average']}</td>"
            f"<td>{vs_cell}</td>"
            f"<td>{'—' if rank is None else format(rank, ',')}</td>"
            f"<td>{_team_set_cell(r.get('carried_over'))}</td>"
            "</tr>"
        )
    return (
        '<div class="table-scroll" role="region" '
        'aria-label="Team performance table" tabindex="0">'
        '<table><caption class="sr-only">Official team points and rank by gameweek; '
        'rows marked live or review are provisional; "not set" means no transfers, '
        'chip, XI or captain change from the previous gameweek.</caption><thead><tr>'
        '<th scope="col">GW</th><th scope="col">pts</th><th scope="col">avg</th>'
        '<th scope="col">vs avg</th><th scope="col">rank</th>'
        '<th scope="col">team</th></tr></thead><tbody>'
        + "".join(body)
        + "</tbody></table></div>"
    )


def _fmt(v: Any) -> str:
    import math

    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "—"
    return f"{v:.4f}"


def mae_table_html(mae_rows: dict[int, dict]) -> str:
    if not mae_rows:
        return '<p class="note">No officially verified gameweek has been scored yet.</p>'
    body = []
    for gw in sorted(mae_rows):
        m = mae_rows[gw]
        body.append(
            "<tr>"
            f'<th scope="row">{gw}</th><td>{m["n_common"]}</td>'
            f"<td>{_fmt(m['mae_model'])}</td><td>{_fmt(m['mae_ep_next'])}</td>"
            f"<td>{m['n_played']}</td>"
            f"<td>{_fmt(m['mae_model_played'])}</td>"
            f"<td>{_fmt(m['mae_ep_next_played'])}</td>"
            "</tr>"
        )
    return (
        '<div class="table-scroll" role="region" '
        'aria-label="Model accuracy table" tabindex="0">'
        '<table><caption class="sr-only">Mean absolute error by officially verified '
        'gameweek; lower is better.</caption><thead><tr>'
        '<th scope="col">GW</th><th scope="col">n_common</th>'
        '<th scope="col">mae_model</th><th scope="col">mae_ep_next</th>'
        '<th scope="col">n_played</th><th scope="col">mae_model_played</th>'
        '<th scope="col">mae_ep_next_played</th></tr></thead><tbody>'
        + "".join(body)
        + "</tbody></table></div>"
    )


def _when_label(when: dt.datetime | None) -> str:
    """UTC label plus the Eastern clock time, e.g. ``2026-12-01 18:30 UTC (1:30 PM ET)``."""
    label = _utc_label(when)
    et = _et_label(when)
    return f"{label} ({et})" if et else label


def frozen_forecast_card_html(
    frozen: dict[str, Any],
    *,
    team_read_back: bool = False,
    gw_state: str | None = None,
) -> str:
    """Status card for a frozen model forecast.

    ``team_read_back`` is True only when the team shown on the pitch for this
    gameweek was actually read back from the official FPL picks in this build.
    ``gw_state`` is ``"live"``, ``"review"`` or ``"verified"`` for the shown
    gameweek (None when unknown) and drives the verification sentence.
    """
    gw = int(frozen["gameweek"])
    committed = _when_label(frozen["committed_at"])
    deadline = _when_label(frozen["deadline"])
    pre = frozen["pre_deadline"]
    if pre is True:
        timing = f"committed {committed}, before the {deadline} deadline"
    elif pre is False:
        timing = (
            f"committed {committed}, after the {deadline} deadline, "
            "so it is not counted as a pre-deadline forecast"
        )
    else:
        timing = "its commit time could not be checked against the deadline here"
    if team_read_back:
        team = (
            f"The GW{gw} team on the pitch was read back from the official public FPL "
            "picks. No model projection is calculated for it here."
        )
    else:
        team = (
            f"No saved team has been read back for GW{gw} yet, so no team projection "
            "is shown."
        )
    verification = {
        "live": f" FPL has not finished GW{gw}, so nothing for it is verified.",
        "review": f" FPL has finished GW{gw} but has not data-checked it, so nothing for it is verified yet.",
        "verified": "",
    }.get(gw_state or "", "")
    return (
        '<section class="progress-card" aria-labelledby="progress-heading">'
        f'<h3 id="progress-heading">GW{gw} forecast status</h3>'
        f'<p><strong>Frozen forecast:</strong> {int(frozen["rows"])} players · '
        f'SHA {html.escape(str(frozen["sha256"])[:12])}… · {html.escape(timing)}.</p>'
        f"<p><strong>Status:</strong> unscored; not actual points.{html.escape(verification)} "
        f"{html.escape(team)}</p>"
        "</section>"
    )


def progress_card_html(
    progress: dict[str, Any] | None,
    frozen_forecast: dict[str, Any] | None = None,
    *,
    team_read_back: bool = False,
    gw_state: str | None = None,
) -> str:
    if progress is None:
        if frozen_forecast is not None:
            return frozen_forecast_card_html(
                frozen_forecast, team_read_back=team_read_back, gw_state=gw_state
            )
        return (
            '<p class="progress-card">No frozen forecast file for the next gameweek '
            "has been found yet, and no saved team has been read back.</p>"
        )
    gw = int(progress["gameweek"])
    forecast = progress["forecast"]
    observed = progress["saved_team_observation"]
    projection = progress["model_projection"]
    chip = "no chip" if observed.get("chip_used") is None else "chip used"
    return (
        '<section class="progress-card" aria-labelledby="progress-heading">'
        f'<h3 id="progress-heading">GW{gw} forecast progress</h3>'
        f'<p><strong>Frozen forecast:</strong> {int(forecast["rows"])} players · '
        f'SHA {html.escape(str(forecast["sha256"])[:12])}…</p>'
        f'<p><strong>Observed:</strong> saved and read back · '
        f'{int(observed["free_transfers_used"])} free transfers · '
        f'{int(observed["points_cost"])}-point cost · {chip}.</p>'
        f'<p><strong>Projected:</strong> +{float(projection["gain_vs_hold"]):.3f} '
        'points vs hold. <b>Unscored; not actual points.</b></p>'
        "</section>"
    )


BOARD_CSS = """
  :root {
    --bg: #030705;
    --panel: #07140d;
    --card: rgba(8, 22, 14, 0.78);
    --line: rgba(180, 220, 180, 0.14);
    --text: #e8f6ec;
    --muted: #9db3a3;
    --faint: #8aa090;
    --mint: #7dffc3;
    --mint-soft: #b8ffcf;
    --lime: #dff36a;
    --gold: #f0c14b;
    --amber: #ffb454;
  }
  html { color-scheme: dark; background: var(--bg); scroll-behavior: smooth; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text); }
  body {
    font-family: "Segoe UI", "Helvetica Neue", ui-sans-serif, system-ui, sans-serif;
    font-size: 15px;
    line-height: 1.5;
    min-height: 100vh;
    display: flex;
    justify-content: center;
    overflow-x: hidden;
  }
  #board {
    --chip-w: 136px;
    --chip-h: 78px;
    width: min(100%, 1280px);
    box-sizing: border-box;
    position: relative;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    background:
      radial-gradient(1200px 500px at 40% -10%, rgba(80,160,90,0.18), transparent 55%),
      radial-gradient(700px 400px at 100% 100%, rgba(180,70,90,0.10), transparent 50%),
      var(--panel);
    color: var(--text);
  }
  #board * { box-sizing: border-box; }
  a { color: var(--mint-soft); }
  .sr-only {
    position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
    overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
  }
  .skip {
    position: absolute; left: 12px; top: -48px; z-index: 10; padding: 8px 12px;
    background: var(--lime); color: #0b1a10; border-radius: 6px; font-weight: 650;
  }
  .skip:focus { top: 10px; }

  /* ---- header ---- */
  .topbar {
    flex: 0 0 auto;
    display: grid;
    grid-template-columns: minmax(150px, auto) repeat(6, minmax(0, 1fr));
    align-items: center;
    gap: 14px 20px;
    padding: 16px 24px;
    border-bottom: 1px solid var(--line);
    background: linear-gradient(180deg, rgba(0,0,0,0.38), transparent);
  }
  .brand { letter-spacing: 0.22em; font-size: 12px; text-transform: uppercase; color: #9dceaa; }
  .brand b { display: block; color: #f3fff4; letter-spacing: 0.28em; font-size: 15px; }
  .live-pill {
    display: inline-flex; margin-top: 6px; padding: 3px 9px;
    border: 1px solid rgba(125,255,195,0.4); border-radius: 999px;
    color: var(--mint); font-size: 11px; letter-spacing: 0.08em;
  }
  .stat { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
  .stat em {
    font-style: normal; font-size: 11px; letter-spacing: 0.14em;
    text-transform: uppercase; color: var(--faint);
  }
  .stat strong {
    font-size: 19px; font-variant-numeric: tabular-nums; color: #f4ffe8;
    overflow-wrap: anywhere; line-height: 1.2;
  }
  .stat.gold strong { color: var(--gold); }
  .stat.lime strong { color: var(--lime); font-size: 15px; }

  /* ---- section nav ---- */
  .jump {
    display: flex; flex-wrap: wrap; gap: 6px 8px; padding: 10px 24px;
    border-bottom: 1px solid var(--line); background: rgba(0,0,0,0.18);
  }
  .jump a {
    padding: 5px 12px; border-radius: 999px; border: 1px solid transparent;
    color: var(--muted); font-size: 13px; text-decoration: none;
  }
  .jump a:hover, .jump a:focus-visible {
    color: var(--lime); border-color: rgba(223,243,106,0.5); outline: none;
  }
  .jump a:focus-visible { outline: 2px solid var(--lime); outline-offset: 2px; }

  /* ---- sections ---- */
  .section { padding: 28px 24px; border-bottom: 1px solid var(--line); scroll-margin-top: 8px; }
  .section > h2, .section-head h2 {
    margin: 0 0 4px; font-size: 22px; letter-spacing: -0.02em; color: #f3fff4; line-height: 1.2;
  }
  .section-head { margin-bottom: 16px; }
  .lede { margin: 4px 0 0; max-width: 78ch; color: var(--muted); font-size: 14px; line-height: 1.55; }
  .eyebrow {
    color: var(--mint); font-size: 11px; letter-spacing: 0.18em; text-transform: uppercase;
  }

  /* ---- pitch ---- */
  .stage { display: grid; grid-template-columns: minmax(0, 1fr) 370px; gap: 22px; align-items: start; }
  .field-col { display: flex; flex-direction: column; min-width: 0; gap: 10px; }
  .pitch {
    position: relative; aspect-ratio: 1050 / 680; border-radius: 18px; overflow: hidden;
    box-shadow: inset 0 0 0 1px rgba(255,255,255,0.08), 0 20px 50px rgba(0,0,0,0.45);
  }
  .pitch svg.grass { position: absolute; inset: 0; width: 100%; height: 100%; display: block; }
  #chips { position: absolute; inset: 0; }
  .story {
    position: absolute; left: 14px; top: 10px; z-index: 3; font-size: 12px;
    letter-spacing: 0.06em; text-transform: uppercase; color: rgba(232,246,236,0.85);
    text-shadow: 0 1px 8px rgba(0,0,0,0.8); pointer-events: none;
  }
  .chip {
    position: absolute; width: var(--chip-w); height: var(--chip-h);
    margin: calc(var(--chip-h) / -2) 0 0 calc(var(--chip-w) / -2);
    border: 1px solid rgba(210,255,210,0.18); background: rgba(6, 16, 11, 0.86);
    color: inherit; border-radius: 12px; padding: 7px 8px 6px 34px; text-align: left;
    font: inherit; box-shadow: 0 8px 18px rgba(0,0,0,0.35);
  }
  .chip.cap { border-color: rgba(240,193,75,0.6); }
  .chip .nm { display: block; font-size: 12px; font-weight: 650; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .chip .pts { display: block; margin-top: 2px; font-size: 21px; line-height: 1.15; font-variant-numeric: tabular-nums; letter-spacing: -0.03em; color: var(--mint-soft); }
  .chip .club { display: block; font-size: 11px; color: #9fb8a6; letter-spacing: 0.04em; }
  .ring { position: absolute; left: 6px; top: 14px; width: 26px; height: 26px; }
  .ring circle { fill: none; stroke-width: 3; }
  .ring .bg { stroke: rgba(255,255,255,0.14); }
  .ring .fg { stroke: var(--mint); transform: rotate(-90deg); transform-origin: 13px 13px; }
  .arm {
    position: absolute; right: 6px; top: 6px; min-width: 17px; height: 17px; border-radius: 9px;
    background: var(--gold); color: #211600; font-size: 11px; font-weight: 800;
    line-height: 17px; text-align: center; padding: 0 2px;
  }
  .arm.vice { background: rgba(240,193,75,0.4); color: #f8edc8; }
  .dugout {
    position: relative; height: 118px; border-radius: 14px;
    background:
      repeating-linear-gradient(90deg, rgba(255,255,255,0.03) 0 18px, transparent 18px 36px),
      linear-gradient(180deg, #14110d, #0c0b09);
    border: 1px solid rgba(240,193,75,0.22);
  }
  .dugout-title {
    position: absolute; left: 12px; top: 8px; margin: 0; font-size: 11px; font-weight: 600;
    letter-spacing: 0.2em; text-transform: uppercase; color: #d2bd88;
  }
  #bench-chips { position: absolute; inset: 24px 8px 8px 8px; }

  /* ---- side panel ---- */
  #panel { min-width: 0; display: flex; flex-direction: column; gap: 12px; }
  #panel h3.tagline {
    margin: 4px 0 0; color: #f3fff4; font-size: 26px; line-height: 1.12; letter-spacing: -0.03em;
  }
  .panel-intro { margin: 0; color: var(--muted); font-size: 14px; line-height: 1.55; }
  .progress-card {
    margin: 0; padding: 14px 16px; border: 1px solid rgba(223,243,106,0.28);
    border-radius: 12px; background: rgba(223,243,106,0.05); color: #b9ccbd;
    font-size: 13.5px; line-height: 1.5;
  }
  .progress-card h3 {
    margin: 0 0 8px; color: var(--lime); font-size: 12px; letter-spacing: 0.14em; text-transform: uppercase;
  }
  .progress-card p { margin: 6px 0; }
  .progress-card strong { color: var(--text); }
  .progress-card b { color: var(--gold); }
  .progress-card code, .card code, .lede code, .note code {
    font-family: ui-monospace, "Cascadia Mono", Consolas, monospace; font-size: 0.92em;
    padding: 1px 5px; border-radius: 4px; background: rgba(255,255,255,0.07); color: #e6f4ea;
  }
  .actions { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin: 0; }
  .action {
    display: flex; min-height: 42px; align-items: center; justify-content: center;
    padding: 8px 8px; border: 1px solid rgba(125,255,195,0.28); border-radius: 10px;
    background: rgba(125,255,195,0.07); color: var(--mint-soft); font-size: 13px;
    font-weight: 650; text-align: center; text-decoration: none;
  }
  .action:hover, .action:focus-visible {
    border-color: rgba(223,243,106,0.75); color: var(--lime); outline: 2px solid var(--lime); outline-offset: 2px;
  }
  .legend { display: grid; gap: 6px; margin: 4px 0 0; padding: 0; list-style: none; color: var(--faint); font-size: 13px; }
  .legend li::before {
    content: ""; display: inline-block; width: 8px; height: 8px; margin-right: 8px;
    border: 1px solid var(--mint); border-radius: 50%;
  }

  /* ---- tables ---- */
  .table-scroll {
    width: 100%; overflow-x: auto; overscroll-behavior-inline: contain; scrollbar-color: #466552 transparent;
    border: 1px solid var(--line); border-radius: 12px; background: rgba(0,0,0,0.18);
  }
  .table-scroll:focus-visible { outline: 2px solid var(--mint); outline-offset: 3px; }
  table { width: 100%; border-collapse: collapse; font-size: 14px; font-variant-numeric: tabular-nums; }
  th, td { padding: 9px 14px; text-align: right; border-top: 1px solid rgba(180,220,180,0.09); white-space: nowrap; }
  th:first-child, td:first-child { text-align: left; }
  thead th {
    border-top: 0; font-size: 11px; letter-spacing: 0.08em; text-transform: uppercase;
    color: var(--faint); background: rgba(255,255,255,0.03); font-weight: 600;
  }
  tbody th { font-weight: 600; color: #f1fbf3; }
  tbody tr:nth-child(even) { background: rgba(255,255,255,0.025); }
  tbody tr:hover { background: rgba(125,255,195,0.06); }
  .not-set { color: var(--amber); font-weight: 600; }
  #performance .table-scroll, #scoreboard .table-scroll { max-width: 980px; }
  .note { font-size: 13px; line-height: 1.5; color: var(--faint); margin: 12px 0 0; max-width: 86ch; }

  /* ---- method cards ---- */
  .cards { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; margin-top: 18px; align-items: start; }
  .card {
    padding: 18px 20px; border: 1px solid var(--line); border-radius: 14px; background: var(--card);
    font-size: 14px; line-height: 1.55; color: #c3d4c7;
  }
  .card.wide { grid-column: 1 / -1; }
  .card.wide .split { display: grid; grid-template-columns: minmax(0, 1fr) minmax(280px, 400px); gap: 8px 28px; align-items: start; }
  .card.wide > p { max-width: 96ch; }
  .card h3 { margin: 0 0 8px; font-size: 17px; color: #f3fff4; letter-spacing: -0.01em; }
  .card p { margin: 8px 0; }
  .card .tag {
    display: inline-block; margin-bottom: 8px; padding: 2px 9px; border-radius: 999px;
    font-size: 11px; letter-spacing: 0.1em; text-transform: uppercase; font-weight: 650;
    border: 1px solid rgba(125,255,195,0.4); color: var(--mint);
  }
  .card .tag.warn { border-color: rgba(255,180,84,0.55); color: var(--amber); }
  .card .tag.info { border-color: rgba(157,206,170,0.5); color: #9dceaa; }
  .card table { font-size: 13px; margin-top: 4px; }
  .card th, .card td { padding: 7px 10px; }
  .card .table-scroll { margin: 10px 0; }
  .card a { color: var(--lime); }
  .open-items { margin: 18px 0 0; padding: 14px 18px; border-left: 3px solid var(--gold); background: rgba(240,193,75,0.07); border-radius: 0 10px 10px 0; color: #ddd3b6; font-size: 14px; }
  .open-items strong { color: #f5e6b0; }
  .open-items ul { margin: 6px 0 0; padding-left: 20px; }

  /* ---- chart ---- */
  figure.chart { margin: 0 0 18px; max-width: 980px; padding: 16px 18px 10px; border: 1px solid var(--line); border-radius: 14px; background: var(--card); }
  figure.chart figcaption { color: var(--muted); font-size: 13px; margin-top: 8px; }
  figure.chart svg { display: block; width: 100%; height: auto; }
  .chart-legend { display: flex; flex-wrap: wrap; gap: 6px 18px; margin: 0 0 8px; padding: 0; list-style: none; font-size: 13px; color: #c3d4c7; }
  .chart-legend li::before { content: ""; display: inline-block; width: 18px; height: 3px; margin-right: 8px; vertical-align: middle; border-radius: 2px; background: var(--c); }

  /* ---- clubs ---- */
  .club-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(92px, 1fr)); gap: 8px; margin-top: 14px; }
  .club-link {
    display: flex; min-height: 40px; align-items: center; justify-content: center; padding: 8px;
    border: 1px solid rgba(125,255,195,0.2); border-radius: 10px; color: var(--mint-soft);
    background: rgba(125,255,195,0.05); font-size: 13px; letter-spacing: 0.05em; text-decoration: none;
  }
  .club-link:hover, .club-link:focus-visible { color: var(--lime); border-color: rgba(223,243,106,0.75); outline: 2px solid var(--lime); outline-offset: 2px; }

  footer { display: flex; flex-wrap: wrap; gap: 10px 26px; padding: 18px 24px 22px; font-size: 14px; }
  footer a { color: #9dceaa; text-decoration: none; }
  footer a:hover, footer a:focus-visible { color: var(--lime); text-decoration: underline; }
  footer a:focus-visible { outline: 2px solid var(--lime); outline-offset: 3px; }
  footer .generated { margin-left: auto; color: var(--faint); }

  @media (max-width: 1100px) {
    .topbar { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .brand { grid-column: 1 / -1; }
    .cards { grid-template-columns: minmax(0, 1fr); }
    .card.wide .split { grid-template-columns: minmax(0, 1fr); }
  }
  @media (max-width: 900px) {
    .stage { grid-template-columns: minmax(0, 1fr); }
    #panel h3.tagline { font-size: 24px; }
  }
  @media (max-width: 600px) {
    #board { --chip-w: clamp(48px, 15.5vw, 58px); --chip-h: 56px; min-height: 100vh; }
    .topbar { padding: 14px 16px 16px; gap: 12px 10px; }
    .stat strong { font-size: 16px; }
    .stat em { font-size: 10px; letter-spacing: 0.08em; }
    .jump { padding: 8px 12px; }
    .section { padding: 22px 16px; }
    .section > h2, .section-head h2 { font-size: 20px; }
    .pitch { aspect-ratio: 0.78; border-radius: 13px; }
    .story { top: 8px; left: 10px; max-width: calc(100% - 20px); font-size: 10px; letter-spacing: 0.03em; }
    .chip { padding: 6px 3px 4px 21px; border-radius: 8px; }
    .chip .nm { font-size: 10px; }
    .chip .pts { margin-top: 2px; font-size: 16px; }
    .chip .club { display: none; }
    .ring { left: 3px; top: 18px; width: 18px; height: 18px; }
    .arm { right: 2px; top: 2px; transform: scale(0.82); transform-origin: top right; }
    .dugout { height: 102px; }
    #bench-chips { inset: 24px 2px 4px; }
    .club-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
    th, td { padding: 8px 10px; }
    footer { gap: 10px 16px; padding: 16px; }
    footer a { flex: 1 1 145px; }
    footer .generated { flex: 1 0 100%; margin-left: 0; }
  }
  @media (max-width: 360px) {
    .topbar { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .actions { grid-template-columns: 1fr; }
  }
  @media (prefers-reduced-motion: reduce) { html { scroll-behavior: auto; } }
"""


SELECTION_DOC_URL = f"{GITHUB_URL}/blob/main/docs/SELECTION_PROTOCOL.md"
DEFCON_DOC_URL = f"{GITHUB_URL}/blob/main/docs/DEFCON_PROVENANCE.md"
README_REPRODUCE_URL = f"{GITHUB_URL}/blob/main/README.md#reproduce"

# Static evidence notes. These restate docs/SELECTION_PROTOCOL.md,
# docs/DEFCON_PROVENANCE.md and the README "Reproduce" note as of 2026-12-01.
# They contain no live data and must be edited by hand, with the docs, when the
# underlying evidence changes.
METHOD_HTML = """\
  <section class="section" id="method" aria-labelledby="method-heading">
    <div class="section-head">
      <h2 id="method-heading">How the scores are kept honest</h2>
      <p class="lede">Which evidence is clean, which is not, and what is still open. Notes as of 2026-12-01; no published score, table or rank on this page was changed by them.</p>
    </div>
    <div class="cards">
      <article class="card wide" aria-labelledby="lock-heading">
        <span class="tag">locked 2026-12-01</span>
        <h3 id="lock-heading">Scoring-method lock</h3>
        <div class="split">
          <div>
            <p>The choice between the decomposed and the raw points model is now made using only seasons <strong>2021-22 to 2024-25</strong>, tested forward on 2022-23, 2023-24 and 2024-25. The rule was fixed first: choose decomposed only if its pooled error is lower and it wins at least 2 of the 3 years.</p>
            <p>Decomposed won all three. Mean absolute error (MAE), lower is better:</p>
          </div>
          <div>
            <div class="table-scroll" role="region" aria-label="Scoring-method lock results" tabindex="0">
              <table>
                <caption class="sr-only">MAE of the decomposed and raw points models in each walk-forward year, and pooled</caption>
                <thead><tr><th scope="col">Test year</th><th scope="col">Decomposed</th><th scope="col">Raw</th></tr></thead>
                <tbody>
                  <tr><th scope="row">2022-23</th><td>0.9437</td><td>1.0569</td></tr>
                  <tr><th scope="row">2023-24</th><td>0.8560</td><td>0.9768</td></tr>
                  <tr><th scope="row">2024-25</th><td>0.9530</td><td>1.0679</td></tr>
                  <tr><th scope="row">Pooled</th><td><strong>0.9157</strong></td><td>1.0321</td></tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
        <p>2025-26 was then scored once with the locked choice, from the saved predictions and with no retraining. It still scores <strong>0.8764</strong> (raw: 0.9734). That is <strong>not an untouched holdout</strong>: the 2025-26 result was already known when the rule was written. The untouched holdout is live 2026-27, scored after FPL data-checks each gameweek.</p>
        <p>The lock script, lock file and one-time score receipt live on a local draft and are not in the public repository yet. The protocol is written up in <a href="{selection_doc_url}" target="_blank" rel="noopener noreferrer">docs/SELECTION_PROTOCOL.md</a>.</p>
      </article>
      <article class="card" aria-labelledby="defcon-heading">
        <span class="tag warn">not a clean holdout</span>
        <h3 id="defcon-heading">DefCon head</h3>
        <p>DefCon is FPL's Defensive Contribution scoring, which started in 2025-26. The model's DefCon part trains on 2025-26 up to gameweek 28, so only gameweeks after 28 of that season are a time-split holdout, and the live model file is refit on every labelled 2025-26 gameweek. The code records this as <code>DEFCON_CLEAN_HOLDOUT = False</code>.</p>
        <p>It cannot be retrained on earlier seasons only: DefCon labels do not exist before 2025-26 (zero positive examples in 2021-22 to 2024-25), so there would be nothing to learn from. The current DefCon model files were kept unchanged.</p>
        <p>Live 2026-27 gameweeks are the first untouched DefCon data. Details: <a href="{defcon_doc_url}" target="_blank" rel="noopener noreferrer">docs/DEFCON_PROVENANCE.md</a>.</p>
      </article>
      <article class="card" aria-labelledby="tests-heading">
        <span class="tag info">local run, 2026-12-01</span>
        <h3 id="tests-heading">Test suite</h3>
        <p>The full test suite, run locally on a draft copy of the code, reported <strong>156 passed and 32 failed</strong>. All 32 failures were <code>RuntimeError: CBC executable not found</code>: the team optimizer needs the CBC solver, and it was not installed on that machine. The failing tests are the solver tests; none touch the board text or the documentation.</p>
        <p>This is a local result. It is not a result from this Space or from a GitHub Actions run. Install notes: <a href="{reproduce_url}" target="_blank" rel="noopener noreferrer">README, Reproduce</a>.</p>
      </article>
    </div>
    <div class="open-items">
      <strong>Still open.</strong> Two other steps still use 2025-26 and were not changed:
      <ul>
        <li>the p10/p90 range adjustment (its current shift is 0.0);</li>
        <li>the choice of the DefCon calibrator.</li>
      </ul>
    </div>
  </section>
"""


def _et_label(when: dt.datetime | None) -> str:
    """Eastern-time clock label such as ``1:30 PM ET`` (empty if unavailable)."""
    if when is None:
        return ""
    try:
        from zoneinfo import ZoneInfo

        local = when.astimezone(ZoneInfo("America/New_York"))
    except Exception:  # missing tz database: fall back to UTC-only text
        return ""
    return f"{local.hour % 12 or 12}:{local:%M} {'AM' if local.hour < 12 else 'PM'} ET"


def mae_chart_html(mae_rows: dict[int, dict]) -> str:
    """Line chart of the two MAE columns, drawn from the same rows as the table."""
    import math

    def val(row: dict, key: str) -> float | None:
        v = row.get(key)
        return float(v) if isinstance(v, (int, float)) and not math.isnan(v) else None

    gws = sorted(mae_rows)
    series = [
        ("mae_model", "model (e_points_final)", "#7dffc3"),
        ("mae_ep_next", "FPL ep_next", "#f0c14b"),
    ]
    points = {
        key: [(gw, val(mae_rows[gw], key)) for gw in gws if val(mae_rows[gw], key) is not None]
        for key, _, _ in series
    }
    values = [v for pts in points.values() for _, v in pts]
    if len(gws) < 2 or not values:
        return ""
    lo = math.floor(min(values) * 10) / 10 - 0.1
    hi = math.ceil(max(values) * 10) / 10 + 0.1
    left, right, top, bottom, width, height = 54, 18, 14, 40, 1000, 300
    span_x = max(gws[-1] - gws[0], 1)

    def sx(gw: float) -> float:
        return left + (width - left - right) * (gw - gws[0]) / span_x

    def sy(v: float) -> float:
        return top + (height - top - bottom) * (hi - v) / (hi - lo)

    grid = []
    tick = math.ceil(lo * 5) / 5
    while tick <= hi + 1e-9:
        y = sy(tick)
        grid.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" '
            'stroke="rgba(180,220,180,0.14)" stroke-width="1"/>'
            f'<text x="{left - 8}" y="{y + 4:.1f}" text-anchor="end" fill="#9db3a3" '
            f'font-size="12">{tick:.1f}</text>'
        )
        tick = round(tick + 0.2, 10)
    for gw in gws:
        grid.append(
            f'<text x="{sx(gw):.1f}" y="{height - 18}" text-anchor="middle" fill="#9db3a3" '
            f'font-size="12">{gw}</text>'
        )
    grid.append(
        f'<text x="{(left + width - right) / 2:.1f}" y="{height - 2}" text-anchor="middle" '
        'fill="#9db3a3" font-size="12">gameweek</text>'
    )
    lines = []
    for key, _, colour in series:
        pts = points[key]
        if not pts:
            continue
        path = " ".join(f"{sx(gw):.1f},{sy(v):.1f}" for gw, v in pts)
        dots = "".join(f'<circle cx="{sx(gw):.1f}" cy="{sy(v):.1f}" r="3.2" fill="{colour}"/>' for gw, v in pts)
        lines.append(
            f'<polyline points="{path}" fill="none" stroke="{colour}" stroke-width="2.5" '
            f'stroke-linejoin="round" stroke-linecap="round"/>{dots}'
        )
    label = (
        f"Line chart of mean absolute error by verified gameweek, GW{gws[0]} to GW{gws[-1]}, "
        "for the model and for FPL's ep_next. The same values are in the table below."
    )
    legend = "".join(
        f'<li style="--c:{colour}">{html.escape(name)}</li>' for _, name, colour in series
    )
    return (
        '<figure class="chart">'
        f'<ul class="chart-legend" aria-label="Chart legend">{legend}</ul>'
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(label, quote=True)}">'
        + "".join(grid)
        + "".join(lines)
        + "</svg>"
        "<figcaption>MAE of all common players per verified gameweek (the n_common columns); "
        "lower is better. Values are exactly those in the table.</figcaption>"
        "</figure>"
    )


BOARD_JS = """
(function () {
  var deadline = __DEADLINE__;
  var el = document.getElementById("countdown");
  if (!deadline) { el.textContent = "—"; return; }
  var t = new Date(deadline).getTime();
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function tick() {
    var ms = t - Date.now();
    if (ms <= 0) { el.textContent = "deadline passed"; return; }
    var s = Math.floor(ms / 1000);
    var d = Math.floor(s / 86400);
    var h = Math.floor((s % 86400) / 3600);
    var m = Math.floor((s % 3600) / 60);
    el.textContent = (d > 0 ? d + "d " : "") + pad(h) + "h " + pad(m) + "m " + pad(s % 60) + "s";
    setTimeout(tick, 1000);
  }
  tick();
})();
"""

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="fplbench freezes Fantasy Premier League forecasts before the deadline, runs the team, and scores the model in public.">
<meta name="theme-color" content="#07140d">
<title>fplbench board</title>
<style>{board_css}</style>
</head>
<body>
<main id="board">
  <a class="skip" href="#now">Skip to the team</a>
  <h1 class="sr-only">fplbench live Fantasy Premier League benchmark</h1>
  <header class="topbar">
    <div class="brand">fplbench<b>board</b><span class="live-pill">GW{shown_gw} {score_status}</span></div>
    <div class="stat"><em>Showing</em><strong>GW{shown_gw}</strong></div>
    <div class="stat lime"><em>{deadline_label}</em><strong id="countdown">{deadline_text}</strong></div>
    <div class="stat gold"><em>Captain</em><strong>{captain}</strong></div>
    <div class="stat"><em>GW pts</em><strong>{gw_pts}</strong></div>
    <div class="stat"><em>Total pts</em><strong>{total_pts}</strong></div>
    <div class="stat"><em>Overall rank</em><strong>{rank}</strong></div>
  </header>
  <nav class="jump" aria-label="Page sections">
    <a href="#now">This gameweek</a>
    <a href="#performance">Team performance</a>
    <a href="#method">How scores are kept honest</a>
    <a href="#scoreboard">Model scoreboard</a>
    <a href="#clubs">Club previews</a>
  </nav>
  <section class="section" id="now" aria-labelledby="now-heading">
    <div class="section-head">
      <h2 id="now-heading">GW{shown_gw}: the team and its frozen forecast</h2>
    </div>
    <div class="stage">
      <div class="field-col">
        <h3 id="pitch-heading" class="sr-only">Current official team formation</h3>
        <div class="pitch" aria-labelledby="pitch-heading">
          <svg class="grass" viewBox="0 0 1050 680" preserveAspectRatio="none" aria-hidden="true">
            <defs>
              <linearGradient id="night" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0" stop-color="#1a4a28"/>
                <stop offset="1" stop-color="#0c2416"/>
              </linearGradient>
            </defs>
            <rect width="1050" height="680" fill="url(#night)"/>
            <g>
              <rect y="0" width="1050" height="68" fill="#143820"/>
              <rect y="136" width="1050" height="68" fill="#143820"/>
              <rect y="272" width="1050" height="68" fill="#143820"/>
              <rect y="408" width="1050" height="68" fill="#143820"/>
              <rect y="544" width="1050" height="68" fill="#143820"/>
            </g>
            <g fill="none" stroke="rgba(236,246,232,0.55)" stroke-width="3">
              <rect x="60" y="40" width="930" height="600" rx="4"/>
              <line x1="60" y1="340" x2="990" y2="340"/>
              <circle cx="525" cy="340" r="92"/>
              <circle cx="525" cy="340" r="4" fill="rgba(236,246,232,0.8)" stroke="none"/>
              <rect x="270" y="40" width="510" height="165"/>
              <rect x="365" y="40" width="320" height="72"/>
              <rect x="270" y="475" width="510" height="165"/>
              <rect x="365" y="568" width="320" height="72"/>
              <path d="M 434 205 A 92 92 0 0 0 616 205"/>
              <path d="M 434 475 A 92 92 0 0 1 616 475"/>
              <rect x="478" y="28" width="94" height="12"/>
              <rect x="478" y="640" width="94" height="12"/>
            </g>
          </svg>
          <div class="story">{formation} · {team_name} · GW{shown_gw} picks</div>
          <div id="chips">{xi_chips}</div>
        </div>
        <div class="dugout">
          <h3 class="dugout-title">Bench</h3>
          <div id="bench-chips">{bench_chips}</div>
        </div>
      </div>
      <aside id="panel" aria-labelledby="panel-heading">
        <div class="eyebrow">open model · public record</div>
        <h3 id="panel-heading" class="tagline">Frozen before deadline. Scored after verification.</h3>
        <p class="panel-intro">The same forecast ranks the public squad and becomes the weekly benchmark artifact. {state_note}</p>
        {progress_card}
        <nav class="actions" aria-label="Project links">
          <a class="action" href="{dataset_url}" target="_blank" rel="noopener noreferrer">Explore data</a>
          <a class="action" href="{github_url}" target="_blank" rel="noopener noreferrer">Inspect code</a>
          <a class="action" href="{results_url}" target="_blank" rel="noopener noreferrer">Read results</a>
        </nav>
        <ul class="legend" aria-label="Pitch legend">
          <li>Rings show minutes recorded this gameweek.</li>
          <li>C, TC, and V mark captain roles.</li>
          <li>Live and review values remain provisional.</li>
        </ul>
      </aside>
    </div>
  </section>
  <section class="section" id="performance" aria-labelledby="performance-heading">
    <div class="section-head">
      <h2 id="performance-heading">Team performance</h2>
      <p class="lede">Official points and overall rank for the public team, one row per gameweek. "Not set" means no transfers, chip, XI or captain change from the previous gameweek.</p>
    </div>
    {team_table}
  </section>
{method_html}
  <section class="section" id="scoreboard" aria-labelledby="model-heading">
    <div class="section-head">
      <h2 id="model-heading">Model scoreboard</h2>
      <p class="lede">e_points_final MAE vs FPL ep_next, 2026/27. These are live, forward-only scores and the untouched holdout.</p>
    </div>
    {mae_chart}
    {mae_table}
    <p class="note">A model row is published only after FPL marks the gameweek both finished and data-checked. Lower MAE is better.</p>
  </section>
  <section class="section" id="clubs" aria-labelledby="clubs-heading">
    <div class="section-head">
      <h2 id="clubs-heading">Club previews</h2>
      <p class="lede">Current official FPL data, one responsive preview per club. Live and review values remain provisional and are not model scores.</p>
    </div>
    <nav class="club-grid" aria-label="Club preview pages">{club_nav}</nav>
  </section>
  <footer>
    <a href="{github_url}" target="_blank" rel="noopener noreferrer">GitHub: PascalAI2024/fplbench</a>
    <a href="{dataset_url}" target="_blank" rel="noopener noreferrer">HF dataset: x0me/fplbench</a>
    <a href="{portfolio_url}" target="_blank" rel="noopener noreferrer">More work: PascalAI2024/portfolio</a>
    <time class="generated" datetime="{generated_iso}">refreshed {generated}</time>
  </footer>
</main>
<script>{board_js}</script>
</body>
</html>
"""


TEAM_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="Current Fantasy Premier League club data preview for {team_name}.">
<meta name="theme-color" content="#07140d">
<title>{team_name} · fplbench club preview</title>
<style>
  html {{ color-scheme: dark; background: #030705; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; min-height: 100vh; background: #030705; color: #e8f6ec; font-family: "Segoe UI", "Helvetica Neue", ui-sans-serif, system-ui, sans-serif; font-size: 15px; line-height: 1.5; }}
  .shell {{ width: min(100%, 1100px); margin: 0 auto; min-height: 100vh; padding: 28px 24px; background: radial-gradient(800px 360px at 10% 0, rgba(80,160,90,.2), transparent 60%), #07140d; }}
  .back, .club-link {{ color: #b8ffcf; text-decoration: none; }}
  .back:hover, .back:focus-visible, .club-link:hover, .club-link:focus-visible {{ color: #dff36a; outline: 2px solid #dff36a; outline-offset: 3px; }}
  header {{ display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 18px; align-items: end; padding: 24px 0; border-bottom: 1px solid rgba(180,220,180,.15); }}
  .eyebrow, .label {{ color: #86a38c; font-size: 10px; letter-spacing: .18em; text-transform: uppercase; }}
  h1 {{ margin: 7px 0 0; font-size: clamp(32px, 7vw, 64px); line-height: .95; letter-spacing: -.045em; }}
  .status {{ align-self: start; padding: 7px 10px; border: 1px solid rgba(240,193,75,.45); border-radius: 999px; color: #f0c14b; font-size: 10px; letter-spacing: .12em; text-transform: uppercase; }}
  .notice {{ margin: 18px 0; padding: 14px 16px; border-left: 3px solid #f0c14b; background: rgba(240,193,75,.08); color: #d8cfb4; line-height: 1.5; }}
  .metrics {{ display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin: 18px 0; }}
  .metric {{ min-height: 90px; padding: 14px; border: 1px solid rgba(180,220,180,.12); border-radius: 12px; background: rgba(6,16,11,.78); }}
  .metric strong {{ display: block; margin-top: 7px; color: #f4ffe8; font-size: 20px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }}
  h2 {{ margin: 28px 0 10px; font-size: 13px; letter-spacing: .16em; text-transform: uppercase; color: #9dceaa; }}
  .table-scroll {{ overflow-x: auto; border: 1px solid rgba(180,220,180,.12); border-radius: 12px; }}
  .table-scroll:focus-visible {{ outline: 2px solid #dff36a; outline-offset: 3px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 14px; font-variant-numeric: tabular-nums; }}
  th, td {{ padding: 10px 12px; text-align: right; border-top: 1px solid rgba(180,220,180,.1); white-space: nowrap; }}
  thead th {{ border-top: 0; color: #7f9a86; font-size: 11px; letter-spacing: .08em; text-transform: uppercase; background: rgba(255,255,255,.03); }}
  tbody tr:nth-child(even) {{ background: rgba(255,255,255,.025); }}
  th:first-child, td:first-child {{ text-align: left; }}
  .player {{ color: #f4ffe8; font-weight: 650; }}
  .club-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(84px, 1fr)); gap: 7px; margin: 12px 0 24px; }}
  .club-link {{ display: flex; min-height: 34px; align-items: center; justify-content: center; padding: 7px; border: 1px solid rgba(125,255,195,.18); border-radius: 8px; background: rgba(125,255,195,.04); font-size: 10px; }}
  footer {{ display: flex; flex-wrap: wrap; gap: 16px; padding-top: 18px; border-top: 1px solid rgba(180,220,180,.12); color: #7f9486; font-size: 11px; }}
  footer time {{ margin-left: auto; }}
  @media (max-width: 720px) {{
    .shell {{ padding: 18px 14px; }}
    header {{ grid-template-columns: 1fr; align-items: start; }}
    .status {{ justify-self: start; }}
    .metrics {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    .club-grid {{ grid-template-columns: repeat(4, minmax(0, 1fr)); }}
    footer time {{ flex-basis: 100%; margin-left: 0; }}
  }}
  @media (max-width: 380px) {{ .metrics {{ grid-template-columns: 1fr; }} .club-grid {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }} }}
</style>
</head>
<body>
<main class="shell" data-team-id="{team_id}" data-team-slug="{team_slug}">
  <a class="back" href="../../index.html">← Main benchmark board</a>
  <header>
    <div><div class="eyebrow">fplbench · official club data preview</div><h1>{team_name}</h1></div>
    <div class="status">GW{preview_gw} {preview_status}</div>
  </header>
  <p class="notice"><strong>Preview, not a model score.</strong> {preview_notice}</p>
  <section class="metrics" aria-label="Club preview summary">
    <div class="metric" data-field="short-name"><span class="label">Club code</span><strong>{short_name}</strong></div>
    <div class="metric" data-field="player-count"><span class="label">Listed players</span><strong>{player_count}</strong></div>
    <div class="metric" data-field="average-cost"><span class="label">Average price</span><strong>{average_cost}</strong></div>
    <div class="metric" data-field="next-fixture"><span class="label">Next fixture</span><strong>{next_fixture}</strong></div>
  </section>
  <section aria-labelledby="roster-heading">
    <h2 id="roster-heading">Current FPL roster · {roster_value_status}</h2>
    <div class="table-scroll" role="region" aria-label="{team_name} player table" tabindex="0">
      <table><thead><tr><th scope="col">Player</th><th scope="col">Pos</th><th scope="col">Price</th><th scope="col">Season pts</th><th scope="col">GW pts</th><th scope="col">Minutes</th><th scope="col">Selected</th><th scope="col">Status</th></tr></thead><tbody>{roster_rows}</tbody></table>
    </div>
  </section>
  <section aria-labelledby="club-nav-heading"><h2 id="club-nav-heading">All club previews</h2><nav class="club-grid" aria-label="All club preview pages">{club_nav}</nav></section>
  <footer><a class="back" href="{github_url}" target="_blank" rel="noopener noreferrer">Source code</a><a class="back" href="{dataset_url}" target="_blank" rel="noopener noreferrer">Dataset</a><time datetime="{generated_iso}">refreshed {generated}</time></footer>
</main>
</body>
</html>
"""


def _event_status(bootstrap: dict, gw: int) -> str:
    event = next(
        (item for item in bootstrap.get("events") or [] if int(item.get("id") or -1) == gw),
        {},
    )
    return "verified" if event.get("finished") and event.get("data_checked") else "provisional preview"


def _next_fixture_text(
    team: dict[str, Any], teams: list[dict[str, Any]], fixtures: list[dict[str, Any]]
) -> str:
    team_id = int(team.get("id") or 0)
    names = {int(item.get("id") or 0): str(item.get("short_name") or item.get("name") or "—") for item in teams}
    candidates = [
        fixture
        for fixture in fixtures
        if not fixture.get("finished")
        and team_id in (int(fixture.get("team_h") or 0), int(fixture.get("team_a") or 0))
    ]
    if not candidates:
        return "—"
    fixture = min(
        candidates,
        key=lambda item: (
            str(item.get("kickoff_time") or "9999"),
            int(item.get("id") or 0),
        ),
    )
    home = int(fixture.get("team_h") or 0) == team_id
    opponent = int(fixture.get("team_a") if home else fixture.get("team_h") or 0)
    return f"{'vs' if home else '@'} {names.get(opponent, '—')}"


def _roster_rows(
    team_id: int, bootstrap: dict, live: dict[int, dict[str, Any]]
) -> tuple[str, int, str]:
    players = [
        dict(player)
        for player in bootstrap.get("elements") or []
        if int(player.get("team") or 0) == team_id
    ]
    players.sort(
        key=lambda player: (
            int(player.get("element_type") or 9),
            -int(player.get("total_points") or 0),
            str(player.get("web_name") or "").casefold(),
        )
    )
    rows = []
    for player in players:
        player_id = int(player.get("id") or 0)
        stats = live.get(player_id) or {}
        availability = str(player.get("status") or "a").upper()
        rows.append(
            "<tr>"
            f'<th class="player" scope="row">{html.escape(str(player.get("web_name") or f"#{player_id}"))}</th>'
            f'<td>{POS_BY_TYPE.get(int(player.get("element_type") or 0), "—")}</td>'
            f'<td>£{float(player.get("now_cost") or 0) / 10:.1f}m</td>'
            f'<td>{int(player.get("total_points") or 0)}</td>'
            f'<td>{"—" if stats.get("points") is None else stats.get("points")}</td>'
            f'<td>{"—" if stats.get("minutes") is None else stats.get("minutes")}</td>'
            f'<td>{html.escape(str(player.get("selected_by_percent") or "—"))}%</td>'
            f'<td>{html.escape(availability)}</td>'
            "</tr>"
        )
    costs = [float(player.get("now_cost") or 0) / 10 for player in players]
    average_cost = "—" if not costs else f"£{sum(costs) / len(costs):.1f}m"
    return "".join(rows), len(players), average_cost


def build_team_page(
    team: dict[str, Any],
    teams: list[dict[str, Any]],
    bootstrap: dict,
    fixtures: list[dict[str, Any]],
    preview_gw: int,
    live: dict[int, dict[str, Any]],
    generated_at: dt.datetime,
) -> str:
    team_id = int(team.get("id") or 0)
    roster_rows, player_count, average_cost = _roster_rows(team_id, bootstrap, live)
    event_status = _event_status(bootstrap, preview_gw)
    if event_status == "verified":
        preview_notice = (
            f"GW{preview_gw} points and minutes are final; roster, price, availability, "
            "and fixture metadata reflect the latest public FPL snapshot."
        )
        roster_value_status = f"verified GW{preview_gw} points"
    else:
        preview_notice = (
            "Current and review-period values can change until FPL marks the "
            "gameweek both finished and data-checked."
        )
        roster_value_status = f"provisional GW{preview_gw} values"
    page = TEAM_PAGE.format(
        team_id=team_id,
        team_slug=html.escape(str(team["slug"]), quote=True),
        team_name=html.escape(str(team.get("name") or team["slug"])),
        short_name=html.escape(str(team.get("short_name") or "—")),
        preview_gw=preview_gw,
        preview_status=html.escape(event_status),
        preview_notice=html.escape(preview_notice),
        roster_value_status=html.escape(roster_value_status),
        player_count=player_count,
        average_cost=average_cost,
        next_fixture=html.escape(_next_fixture_text(team, teams, fixtures)),
        roster_rows=roster_rows,
        club_nav=club_nav_html(teams, from_team_page=True),
        github_url=GITHUB_URL,
        dataset_url=DATASET_URL,
        generated=generated_at.strftime("%Y-%m-%d %H:%M UTC"),
        generated_iso=generated_at.isoformat(),
    )
    validate_team_page(page, team)
    return page


def validate_page(page: str) -> None:
    """Fail closed when a generated board loses its public-surface contract."""
    required = (
        '<main id="board">',
        '<h1 class="sr-only">',
        'id="countdown"',
        'class="table-scroll"',
        '@media (max-width: 600px)',
        ':focus-visible',
        PORTFOLIO_URL,
        'aria-label="Club preview pages"',
    )
    missing = [token for token in required if token not in page]
    if "forecast progress</h3>" in page and "Unscored; not actual points." not in page:
        missing.append("Unscored; not actual points.")
    if missing:
        raise ValueError(f"generated board is missing required tokens: {missing}")
    if page.count("<h1") != 1:
        raise ValueError("generated board must contain exactly one h1")
    for link in page_links(page):
        href = link.get("href", "")
        if href.startswith(("https://", "http://")) and (
            link.get("target") != "_blank"
            or link.get("rel") != "noopener noreferrer"
        ):
            raise ValueError("every external board link must escape the Space iframe safely")
    if "width: 1280px" in page:
        raise ValueError("generated board contains the retired fixed desktop width")


def validate_team_page(page: str, team: dict[str, Any]) -> None:
    required = (
        '<main class="shell"',
        f'data-team-id="{int(team.get("id") or 0)}"',
        f'data-team-slug="{team["slug"]}"',
        "Preview, not a model score.",
        'data-field="short-name"',
        'data-field="player-count"',
        'data-field="average-cost"',
        'data-field="next-fixture"',
        'id="roster-heading"',
        'aria-label="All club preview pages"',
        '@media (max-width: 720px)',
    )
    missing = [token for token in required if token not in page]
    if missing:
        raise ValueError(f"generated club page is missing required tokens: {missing}")
    if page.count("<h1") != 1:
        raise ValueError("generated club page must contain exactly one h1")
    for link in page_links(page):
        href = link.get("href", "")
        if href.startswith(("https://", "http://")) and (
            link.get("target") != "_blank"
            or link.get("rel") != "noopener noreferrer"
        ):
            raise ValueError("every external club-page link must escape the Space iframe safely")


def _resolved_local_link(source: Path, href: str) -> str | None:
    if not href or href.startswith(("https://", "http://", "mailto:", "#")):
        return None
    clean = href.split("#", 1)[0].split("?", 1)[0]
    if not clean:
        return None
    resolved = posixpath.normpath(posixpath.join(source.parent.as_posix(), clean))
    if resolved.endswith("/"):
        resolved += "index.html"
    return resolved


def validate_site(site: dict[Path, str], teams: list[dict[str, Any]]) -> None:
    """Validate exact page inventory and every generated local navigation link."""
    expected = {Path("index.html"), *(Path("teams") / str(team["slug"]) / "index.html" for team in teams)}
    if set(site) != expected:
        missing = sorted(str(path) for path in expected - set(site))
        extra = sorted(str(path) for path in set(site) - expected)
        raise ValueError(f"generated site page inventory mismatch: missing={missing}, extra={extra}")
    if len(site) != len(teams) + 1:
        raise ValueError("generated site must contain one index plus exactly one page per club")
    available = {path.as_posix() for path in site}
    broken: list[str] = []
    for source, page in site.items():
        for link in page_links(page):
            resolved = _resolved_local_link(source, link.get("href", ""))
            if resolved is not None and resolved not in available:
                broken.append(f"{source.as_posix()} -> {resolved}")
    if broken:
        raise ValueError(f"generated site has broken local links: {broken}")
    index = site[Path("index.html")]
    for team in teams:
        expected_href = f'teams/{team["slug"]}/index.html'
        if f'href="{expected_href}"' not in index:
            raise ValueError(f"board index is missing club link: {expected_href}")
        validate_team_page(site[Path(expected_href)], team)


def build_page(results_path: Path, *, bootstrap: dict | None = None) -> str:
    bootstrap = bootstrap or fetch_bootstrap()
    progress = load_latest_progress()
    teams = official_teams(bootstrap)
    ctx = gw_context(bootstrap)
    results_text = results_path.read_text(encoding="utf-8") if results_path.exists() else ""
    entry_id = configured_entry_id()
    started_gw = int(ctx.get("current_gw") or 0)
    if progress is not None and int(progress["gameweek"]) <= started_gw:
        # A pre-deadline forecast only describes the team until its gameweek
        # starts. Older records must never stand in for the current team.
        if entry_id is None:
            raise SystemExit(
                f"latest sanitized progress is GW{progress['gameweek']} but GW{started_gw} "
                "has started; set FPLBENCH_ENTRY_ID so the board shows the official team"
            )
        progress = None
    if progress is not None:
        shown_gw = int(progress["gameweek"])
        observation = progress["saved_team_observation"]
        squad = build_squad_from_observation(bootstrap, observation)
        picks: dict[str, Any] = {"entry_history": {}}
        team_rows = parse_team_rows(results_text)
    else:
        if entry_id is None:
            raise SystemExit(
                "no sanitized saved-team observation; set FPLBENCH_ENTRY_ID for the private fallback"
            )
        got = fetch_picks(entry_id, ctx)
        if got is None:
            raise SystemExit("no picks available for any gameweek yet")
        shown_gw, picks = got
        live = fetch_live_points(shown_gw)
        squad = build_squad(bootstrap, picks, live)
        team_rows = build_team_rows(entry_id)
    xi_chips, bench_chips, formation = render_chips(squad)

    latest = max(team_rows, key=lambda r: r["gw"]) if team_rows else None
    captain = next((p["name"] for p in squad if p["captain"]), "—")
    entry_hist = picks.get("entry_history") or {}
    gw_pts = entry_hist.get("points")
    total_pts = entry_hist.get("total_points")
    rank = entry_hist.get("overall_rank") or (latest or {}).get("overall_rank")

    _, mae_rows, _ = split_results_md(results_text)

    deadline = ctx.get("next_deadline")
    if deadline and ctx.get("next_gw") is not None:
        deadline_label = f"GW{ctx['next_gw']} deadline"
        deadline_js = f'"{deadline}"'
        # Static text for no-JS readers and snapshots; the countdown script replaces it.
        deadline_text = _when_label(_parse_utc(deadline))
    else:
        deadline_label = "Next deadline"
        deadline_js = "null"
        deadline_text = "—"

    frozen_forecast = None
    if progress is None:
        deadlines = {
            int(event["id"]): event.get("deadline_time")
            for event in bootstrap.get("events") or []
            if event.get("id") is not None
        }
        for candidate in (ctx.get("next_gw"), ctx.get("current_gw")):
            if candidate is None:
                continue
            frozen_forecast = find_frozen_forecast(int(candidate), deadlines.get(int(candidate)))
            if frozen_forecast is not None:
                break

    shown_event = next(
        (
            event
            for event in bootstrap.get("events") or []
            if int(event.get("id", -1)) == shown_gw
        ),
        {},
    )
    if progress is not None:
        score_status = "unscored forecast"
        state_note = (
            f"GW{shown_gw} saved state is observed; actual points remain pending "
            "official verification."
        )
    elif shown_event.get("finished") and shown_event.get("data_checked"):
        score_status = "verified"
        state_note = f"GW{shown_gw} is officially data-checked."
    elif shown_event.get("finished"):
        score_status = "under review"
        state_note = (
            f"GW{shown_gw} is finished but still under official review; "
            "points and rank remain provisional."
        )
    else:
        score_status = "provisional"
        state_note = f"GW{shown_gw} is live; points and rank remain provisional."

    if progress is None:
        shown_row = next((r for r in team_rows if r["gw"] == shown_gw), None)
        if shown_row is not None and shown_row.get("carried_over"):
            state_note += (
                f" The GW{shown_gw} team was not set: no transfers, chip, XI or captain "
                f"change from GW{shown_gw - 1}."
            )
        next_gw = ctx.get("next_gw")
        if next_gw is not None and int(next_gw) > shown_gw:
            state_note += f" No GW{next_gw} team has been saved and read back yet."

    generated_at = dt.datetime.now(dt.timezone.utc)
    page = PAGE.format(
        shown_gw=shown_gw,
        score_status=html.escape(score_status),
        state_note=html.escape(state_note),
        progress_card=progress_card_html(
            progress,
            frozen_forecast,
            team_read_back=bool(
                progress is None
                and frozen_forecast is not None
                and int(frozen_forecast["gameweek"]) == shown_gw
            ),
            gw_state=(
                "verified"
                if shown_event.get("finished") and shown_event.get("data_checked")
                else "review"
                if shown_event.get("finished")
                else "live"
            ),
        ),
        deadline_label=html.escape(deadline_label),
        deadline_text=html.escape(deadline_text),
        board_css=BOARD_CSS,
        board_js=BOARD_JS.replace("__DEADLINE__", deadline_js),
        method_html=METHOD_HTML.format(
            selection_doc_url=SELECTION_DOC_URL,
            defcon_doc_url=DEFCON_DOC_URL,
            reproduce_url=README_REPRODUCE_URL,
        ),
        mae_chart=mae_chart_html(mae_rows),
        captain=html.escape(str(captain)),
        gw_pts="—" if gw_pts is None else gw_pts,
        total_pts="—" if total_pts is None else total_pts,
        rank="—" if rank is None else format(rank, ","),
        formation=formation,
        team_name=html.escape(TEAM_NAME),
        xi_chips=xi_chips,
        bench_chips=bench_chips,
        team_table=team_table_html(team_rows),
        mae_table=mae_table_html(mae_rows),
        github_url=GITHUB_URL,
        dataset_url=DATASET_URL,
        portfolio_url=PORTFOLIO_URL,
        results_url=RESULTS_URL,
        club_nav=club_nav_html(teams),
        generated=generated_at.strftime("%Y-%m-%d %H:%M UTC"),
        generated_iso=generated_at.isoformat(),
    )
    validate_page(page)
    return page


def build_site(results_path: Path) -> dict[Path, str]:
    """Build the board index and exactly one preview page per official club."""
    bootstrap = fetch_bootstrap()
    teams = official_teams(bootstrap)
    if not teams:
        raise SystemExit("official bootstrap contains no teams")
    ctx = gw_context(bootstrap)
    events = bootstrap.get("events") or []
    preview_gw = ctx.get("current_gw") or ctx.get("next_gw")
    if preview_gw is None:
        ids = [int(event.get("id") or 0) for event in events if event.get("id")]
        preview_gw = max(ids) if ids else 0
    live = fetch_live_points(int(preview_gw)) if preview_gw else {}
    fixtures = fetch_fixtures()
    generated_at = dt.datetime.now(dt.timezone.utc)
    site: dict[Path, str] = {Path("index.html"): build_page(results_path, bootstrap=bootstrap)}
    for team in teams:
        relative = Path("teams") / str(team["slug"]) / "index.html"
        site[relative] = build_team_page(
            team,
            teams,
            bootstrap,
            fixtures,
            int(preview_gw),
            live,
            generated_at,
        )
    validate_site(site, teams)
    return site


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Build the fplbench board Space files")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output directory")
    p.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    args = p.parse_args(argv)

    site = build_site(args.results)
    args.out.mkdir(parents=True, exist_ok=True)
    readme = args.out / "README.md"
    for relative, page in site.items():
        destination = args.out / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(page, encoding="utf-8")
    readme.write_text(SPACE_README, encoding="utf-8")
    print(f"wrote {len(site)} HTML pages to {args.out}")
    print(f"wrote {readme}")


if __name__ == "__main__":
    main()
