"""Tests for scripts/build_live_feeds.py (offline, fixture-driven)."""
import csv
import importlib.util
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("build_live_feeds", ROOT / "scripts" / "build_live_feeds.py")
blf = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(blf)

FILES = list(blf.OUTPUTS)


def read_rows(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.reader(f))


def header_row(path):
    rows = read_rows(path)
    for r in rows:
        if r and r[0].strip().lower() in ("player",) and path.name in ("hole-by-hole-detail.csv", "tournament-scorecard.csv"):
            return r
    return rows[0]


@pytest.fixture
def work(tmp_path):
    for fn in FILES + [p.name for p in ROOT.glob("cut-sweats-*.csv")]:
        shutil.copy(ROOT / fn, tmp_path / fn)
    return tmp_path


def fixture_sources():
    in_play = [
        {"event_name": "Test Open", "current_round": "2", "last_updated": "2026-06-01 3:10 PM", "dg_id": "1",
         "player_name": "Scheffler, Scottie", "country": "USA", "current_pos": "1", "current_score": "-8",
         "today": "-4", "thru": "12", "round": "2", "end_hole": "18", "make_cut": "0.98", "win": "0.31",
         "top_5": "0.62", "top_10": "0.75", "top_20": "0.9", "R1": "66", "R2": "64"},
        {"event_name": "Test Open", "current_round": "2", "last_updated": "2026-06-01 3:10 PM", "dg_id": "2",
         "player_name": "McIlroy, Rory", "country": "NIR", "current_pos": "T2", "current_score": "-6",
         "today": "-2", "thru": "0", "round": "2", "end_hole": "18", "make_cut": "0.95", "win": "0.12",
         "top_5": "0.4", "top_10": "0.6", "top_20": "0.8", "R1": "68", "R2": ""},
        {"event_name": "Test Open", "current_round": "2", "last_updated": "2026-06-01 3:10 PM", "dg_id": "3",
         "player_name": "Doe, John", "country": "USA", "current_pos": "WD", "current_score": "0",
         "today": "0", "thru": "0", "round": "1", "end_hole": "18", "make_cut": "0", "win": "0",
         "top_5": "0", "top_10": "0", "top_20": "0", "R1": "75", "R2": ""},
    ]
    field = [
        {"tour": "pga", "event_name": "Test Open", "course_name": "Test Club", "dg_id": "1", "player_name": "Scheffler, Scottie",
         "player_num": "46046", "current_round": "2",
         "teetimes": '[{"course_code":"TC","course_name":"Test Club","round_num":1,"start_hole":1,"teetime":"2026-06-01 08:10","wave":"early"},{"course_code":"TC","course_name":"Test Club","round_num":2,"start_hole":1,"teetime":"2026-06-01 08:10","wave":"early"}]'},
        {"tour": "pga", "event_name": "Test Open", "course_name": "Test Club", "dg_id": "2", "player_name": "McIlroy, Rory",
         "player_num": "28237", "current_round": "2",
         "teetimes": '[{"course_code":"TC","course_name":"Test Club","round_num":1,"start_hole":1,"teetime":"2026-06-01 13:10","wave":"late"},{"course_code":"TC","course_name":"Test Club","round_num":2,"start_hole":1,"teetime":"2026-06-01 13:10","wave":"late"}]'},
    ]
    live_stats = [
        {"event_name": "Test Open", "dg_id": "1", "player_name": "Scheffler, Scottie", "sg_total": "3.1", "sg_ott": "0.8",
         "sg_app": "1.5", "sg_arg": "0.3", "sg_putt": "0.5", "sg_t2g": "2.6", "accuracy": "0.7", "distance": "310", "gir": "0.75"},
        {"event_name": "Test Open", "dg_id": "2", "player_name": "McIlroy, Rory", "sg_total": "1.2", "sg_ott": "0.6",
         "sg_app": "0.4", "sg_arg": "0.1", "sg_putt": "0.1", "sg_t2g": "1.1", "accuracy": "0.6", "distance": "315", "gir": "0.66"},
    ]
    outrights = []
    for market, a, b in (("win", "+250", "+600"), ("top_5", "-150", "+110"), ("top_10", "-300", "-120")):
        outrights.append({"event_name": "Test Open", "market": market, "dg_id": "1", "player_name": "Scheffler, Scottie",
                          "draftkings": a, "fanduel": a, "bet365": b, "dg_baseline_history_fit": "+300"})
        outrights.append({"event_name": "Test Open", "market": market, "dg_id": "2", "player_name": "McIlroy, Rory",
                          "draftkings": b, "fanduel": b, "betmgm": a})
    matchups = [
        {"event_name": "Test Open", "market": "round_matchups", "p1_player_name": "Scheffler, Scottie", "p1_dg_id": "1",
         "p2_player_name": "McIlroy, Rory", "p2_dg_id": "2", "draftkings_p1": "-130", "draftkings_p2": "+110",
         "fanduel_p1": "-125", "fanduel_p2": "+105", "datagolf_p1": "-150", "datagolf_p2": "+125", "ties": "void"},
    ]
    pre = [
        {"event_name": "Test Open", "dg_id": "1", "player_name": "Scheffler, Scottie", "win": "0.28", "top_5": "0.6", "top_10": "0.72", "top_20": "0.85", "make_cut": "0.97"},
        {"event_name": "Test Open", "dg_id": "2", "player_name": "McIlroy, Rory", "win": "0.11", "top_5": "0.38", "top_10": "0.55", "top_20": "0.75", "make_cut": "0.95"},
    ]
    dfs = [
        {"event_name": "Test Open", "dg_id": "1", "player_name": "Scheffler, Scottie", "salary": "12000", "proj_ownership": "25.5"},
        {"event_name": "Other Event", "dg_id": "2", "player_name": "McIlroy, Rory", "salary": "11000", "proj_ownership": "20"},
    ]
    skill = [
        {"dg_id": "1", "player_name": "Scheffler, Scottie", "sg_total": "2.9", "sg_ott": "0.7", "sg_app": "1.2", "sg_arg": "0.3", "sg_putt": "0.7", "driving_acc": "0.05"},
    ]
    fantasy = [
        {"player_name": "A B", "Player Name": "A B", "Slate-Tournament": "Classic: PGA", "Salary": "9000", "Fantasy Points": "50"},
        {"player_name": "A B", "Player Name": "A B", "Slate-Tournament": "Classic: PGA", "Salary": "9000", "Fantasy Points": "50"},
    ]
    return {
        "dg_in_play": in_play, "dg_field": field, "dg_live_stats": live_stats, "dg_outrights": outrights,
        "dg_matchups": matchups, "dg_pre_tournament": pre, "dg_dfs_projections": dfs, "dg_skill_ratings": skill,
        "fantasy_points": fantasy, "player_info": [], "dk_salaries": [],
    }


def fixture_espn():
    def hole(period, strokes, par):
        d = strokes - par
        return {"period": period, "value": strokes, "scoreType": {"displayValue": "E" if d == 0 else (f"+{d}" if d > 0 else str(d))}}

    pars = [4, 3, 5, 4, 4, 3, 4, 5, 4, 4, 4, 3, 5, 4, 4, 3, 4, 5]
    strokes_a = [4, 2, 5, 5, 3, 3, 4, 4, 4, 4, 5, 3, 4, 4, 8, 3, 4, 5]
    strokes_b = [5, 3, 4, 4, 4, 3, 4, 5, 4]
    courses = [{
        "id": "99", "name": "Test Club",
        "holes": [{"number": i + 1, "shotsToPar": p, "totalYards": 300 + i} for i, p in enumerate(pars)],
    }]
    event = {
        "id": "555", "name": "Test Open",
        "competitions": [{"competitors": [
            {"id": "10", "athlete": {"displayName": "Scottie Scheffler"}, "score": "-3",
             "linescores": [{"period": 1, "value": sum(strokes_a), "displayValue": "-3",
                             "linescores": [hole(i + 1, s_, pars[i]) for i, s_ in enumerate(strokes_a)]}]},
            {"id": "11", "athlete": {"displayName": "Rory McIlroy"}, "score": "-1",
             "linescores": [{"period": 1, "value": 0, "displayValue": "-1",
                             "linescores": [hole(i + 1, s_, pars[i]) for i, s_ in enumerate(strokes_b)]}]},
        ]}],
    }
    return {"event": event, "courses": courses}


# ---------------------------------------------------------------- schema parity

def test_committed_headers_are_known():
    assert header_row(ROOT / "live-leaderboard.csv")[:5] == ["Event Name", "Last Update", "Current Round", "Dead Heat Rules", "Player Name"]
    assert header_row(ROOT / "tournament-stats.csv")[:2] == ["PLAYER", "SALARY"]
    assert "PLAYER 2 PINTS TO WIN (925)" in header_row(ROOT / "matchup-bets.csv")
    assert " BET365" in header_row(ROOT / "cheat-sheet-sportsbooks.csv")


def test_schema_parity_after_build(work):
    before = {fn: header_row(work / fn) for fn in FILES}
    status = blf.run(work, sources=fixture_sources(), espn=fixture_espn())
    for fn in FILES:
        assert status[fn].startswith("updated"), (fn, status[fn])
        assert header_row(work / fn) == before[fn], fn
    # preamble rows of the ESPN-derived files are kept
    assert read_rows(work / "hole-by-hole-detail.csv")[0][0] == "HOLE-BY-HOLE DETAIL"
    assert read_rows(work / "tournament-scorecard.csv")[0][0] == "TOURNAMENT SCORECARD SUMMARY"
    # every output row has exactly the header width
    for fn in FILES:
        rows = read_rows(work / fn)
        width = len(before[fn])
        assert all(len(r) == width for r in rows), fn


def test_cut_sweats_untouched(work):
    before = {p.name: p.read_bytes() for p in work.glob("cut-sweats-*.csv")}
    blf.run(work, sources=fixture_sources(), espn=fixture_espn())
    after = {p.name: p.read_bytes() for p in work.glob("cut-sweats-*.csv")}
    assert before == after
    assert "docs.google.com" in (ROOT / ".github/workflows/update-cut-sweats.yml").read_text()


def test_workflows_no_longer_use_google_sheets():
    for wf in ("update-golf-data.yml", "update-matchup-bets.yml", "update-tournament-stats.yml", "update-pga-csv.yml"):
        text = (ROOT / ".github/workflows" / wf).read_text()
        assert "docs.google.com" not in text, wf
        assert "scripts/build_live_feeds.py" in text, wf
        assert "secrets.DATAGOLF_API_KEY" in text, wf


# ---------------------------------------------------------------- preservation

def test_offseason_empty_sources_preserve_existing(work):
    before = {fn: (work / fn).read_bytes() for fn in FILES}
    empty = {k: [] for k in fixture_sources()}
    status = blf.run(work, sources=empty, espn=None)  # explicit None = ESPN unavailable
    for fn in FILES:
        assert (work / fn).read_bytes() == before[fn], fn
        assert status[fn].startswith("preserved"), (fn, status[fn])


def test_espn_without_hole_scores_preserves_hole_files(work):
    before = {fn: (work / fn).read_bytes() for fn in ("hole-by-hole-detail.csv", "tournament-scorecard.csv", "holes.csv")}
    espn = fixture_espn()
    for c in espn["event"]["competitions"][0]["competitors"]:
        c["linescores"] = []
    blf.run(work, sources=fixture_sources(), espn=espn)
    for fn, b in before.items():
        assert (work / fn).read_bytes() == b, fn


def test_only_flag_limits_outputs(work):
    before = {fn: (work / fn).read_bytes() for fn in FILES if fn != "matchup-bets.csv"}
    blf.run(work, only=["matchup-bets.csv"], sources=fixture_sources(), espn=fixture_espn())
    for fn, b in before.items():
        assert (work / fn).read_bytes() == b, fn
    assert (work / "matchup-bets.csv").read_bytes() != (ROOT / "matchup-bets.csv").read_bytes()


def test_mirror_fallback_when_no_key_and_html_rejected():
    calls = []

    def fetch_text(url):
        calls.append(url)
        if url.endswith("dg_in_play.csv"):
            return "event_name,player_name\nTest Open,\"Scheffler, Scottie\"\n"
        if url.endswith("dg_field.csv"):
            return "<!DOCTYPE html><html>error</html>"
        return "a,b\n1,2\n"

    data, origin = blf.load_sources(None, fetch_text=fetch_text)
    assert data["dg_in_play"][0]["player_name"] == "Scheffler, Scottie"
    assert origin["dg_in_play"] == "pga-tour-data-mirror"
    assert data["dg_field"] == []  # HTML error page rejected, treated as unavailable
    assert all("raw.githubusercontent.com/925Sports/pga-tour-data" in c for c in calls)


def test_direct_api_preferred_when_key_present_and_falls_back_on_error():
    def api_getter(url):
        assert "key=SECRET" in url
        if "/preds/in-play" in url:
            return {"info": {"event_name": "API Open", "current_round": 1, "last_update": "x"},
                    "data": [{"player_name": "Scheffler, Scottie", "dg_id": 1, "win": 0.2}]}
        raise RuntimeError("boom")

    def fetch_text(url):
        return "event_name,player_name\nMirror Open,Mirror Player\n"

    data, origin = blf.load_sources("SECRET", fetch_text=fetch_text, api_getter=api_getter)
    assert origin["dg_in_play"] == "datagolf-api"
    assert data["dg_in_play"][0]["event_name"] == "API Open"
    assert data["dg_in_play"][0]["dg_id"] == "1"
    assert origin["dg_matchups"] == "pga-tour-data-mirror"
    assert data["dg_matchups"][0]["player_name"] == "Mirror Player"


# ---------------------------------------------------------------- live parsing

def test_live_leaderboard_parsing(work):
    blf.run(work, only=["live-leaderboard.csv"], sources=fixture_sources(), espn=None)
    rows = list(csv.DictReader(open(work / "live-leaderboard.csv", encoding="utf-8-sig")))
    assert len(rows) == 3
    a = rows[0]
    assert a["Player Name"] == "Scheffler, Scottie"
    assert a["Player Num"] == "46046"
    assert a["Current Score"] == "-8" and a["Thru"] == "12" and a["Win %"] == "0.31"
    assert a["Event Name"] == "Test Open" and a["Current Round"] == "2" and a["Dead Heat Rules"] == "no"
    wd = rows[2]
    assert wd["Current Pos"] == "WD" and wd["Thru"] == ""


def test_tournament_stats_parsing(work):
    blf.run(work, only=["tournament-stats.csv"], sources=fixture_sources(), espn=None)
    rows = list(csv.DictReader(open(work / "tournament-stats.csv", encoding="utf-8-sig")))
    by = {r["PLAYER"]: r for r in rows}
    s_ = by["Scottie Scheffler"]
    assert s_["SALARY"] == "12000" and s_["% Owned"] == "25.5"
    assert s_["Score"] == "-8" and s_["THRU"] == "12"
    assert s_["LIVE SG TOTAL"] == "3.1" and s_["LIVE SG PUTT"] == "0.5"
    assert s_["MODEL RANK"] == "1" and s_["RD1Rank"] == "1"
    assert s_["TEE TIME (LOCAL)"] == "8:10 AM" and s_["AM OR PM"] == "AM"
    assert s_["TOURNAMENT"] == "Test Open"
    # DFS projections for a different event are not borrowed
    assert by["Rory McIlroy"]["SALARY"] == ""
    assert rows[0]["PLAYER"] == "Scottie Scheffler"


def test_matchups_parsing(work):
    blf.run(work, only=["matchup-bets.csv"], sources=fixture_sources(), espn=None)
    rows = list(csv.DictReader(open(work / "matchup-bets.csv", encoding="utf-8-sig")))
    assert len(rows) == 2
    dk = next(r for r in rows if r["SPORTSBOOK"] == "DRAFTKINGS")
    assert dk["PLAYER 1"] == "Scottie Scheffler" and dk["PLAYER 2"] == "Rory McIlroy"
    assert dk["BET TYPE"] == "ROUND"
    assert dk["PLAYER 1 ODDS"] == "-130"
    p1 = float(dk["PLAYER 1 WIN %"])
    assert 0 < p1 < 1 and abs(p1 + float(dk["PLAYER 2 WIN %"]) - 1) < 1e-4
    assert dk["PROJECTED EDGE"].endswith("%")


def test_cheat_sheet_parsing(work):
    blf.run(work, only=["cheat-sheet-sportsbooks.csv"], sources=fixture_sources(), espn=None)
    rows = list(csv.DictReader(open(work / "cheat-sheet-sportsbooks.csv", encoding="utf-8-sig")))
    types = {r["BET TYPE"] for r in rows}
    assert types == {"OUTRIGHT", "TOP 5", "TOP 10"}
    out = next(r for r in rows if r["BET TYPE"] == "OUTRIGHT" and r["PLAYER"] == "Scottie Scheffler")
    assert out["DRAFTKINGS"] == "2.5"  # +250 -> 2.5/1 fractional, as the sheet stored outrights
    assert out["MODEL"] == "1"
    assert out["EARLY/LATE"] == "EARLY"
    t5 = next(r for r in rows if r["BET TYPE"] == "TOP 5" and r["PLAYER"] == "Scottie Scheffler")
    assert t5["DRAFTKINGS"] == "-150"  # American for non-outright markets


def test_slates_deduplicated(work):
    blf.run(work, only=["pga-slates-data.csv"], sources=fixture_sources(), espn=None)
    rows = list(csv.DictReader(open(work / "pga-slates-data.csv", encoding="utf-8-sig")))
    assert len(rows) == 1 and rows[0]["Player Name"] == "A B"


def test_espn_hole_files(work):
    blf.run(work, only=["hole-by-hole-detail.csv", "tournament-scorecard.csv", "holes.csv"],
            sources=fixture_sources(), espn=fixture_espn())
    det = read_rows(work / "hole-by-hole-detail.csv")
    hi = next(i for i, r in enumerate(det) if r and r[0] == "Player")
    rows = [dict(zip(det[hi], r)) for r in det[hi + 1:]]
    assert len(rows) == 18 + 9
    assert "Event: Test Open (555)" in det[1][0]
    scheff = [r for r in rows if r["Player"] == "Scottie Scheffler"]
    assert scheff[1]["Score Type"] == "Birdie" and scheff[1]["To Par"] == "-1"
    assert scheff[14]["Score Type"] == "Other"  # 8 on a par 4
    assert all(r["Round Score"] == "74" for r in scheff)

    sc = read_rows(work / "tournament-scorecard.csv")
    hi = next(i for i, r in enumerate(sc) if r and r[0] == "Player")
    cards = {r[0]: dict(zip(sc[hi], r)) for r in sc[hi + 1:]}
    assert cards["Scottie Scheffler"]["Thru"] == "F"
    assert cards["Scottie Scheffler"]["Doubles+"] == "1"
    assert cards["Rory McIlroy"]["Thru"] == "9"
    assert cards["Rory McIlroy"]["Back 9"] == ""

    holes = list(csv.DictReader(open(work / "holes.csv", encoding="utf-8-sig")))
    assert len(holes) == 18 * 3
    h1 = next(h for h in holes if h["Hole"] == "1" and h["Wave"] == "Total")
    assert h1["Course Code"] == "TC" and h1["Par"] == "4" and h1["Yardage"] == "300"
    assert h1["Players Thru"] == "2"
    morning = next(h for h in holes if h["Hole"] == "1" and h["Wave"] == "Morning")
    afternoon = next(h for h in holes if h["Hole"] == "1" and h["Wave"] == "Afternoon")
    assert morning["Players Thru"] == "1" and afternoon["Players Thru"] == "1"


def test_name_helpers():
    assert blf.first_last("Scheffler, Scottie") == "Scottie Scheffler"
    assert blf.norm_name("Capan III, Frankie") == blf.norm_name("Frankie Capan")
    assert blf.same_event("PGA Tour Q-School presented by Korn Ferry", "PGA TOUR Q-School presented by Korn Ferry")
    assert blf.american_to_fractional("+130") == "1.3"
    assert blf.american_to_fractional("-200") == "0.5"
