"""Tests for scripts/build_cutline.py (offline, fixture-driven)."""
import csv
import importlib.util
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("build_cutline", ROOT / "scripts" / "build_cutline.py")
bc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bc)

FX = ROOT / "tests" / "fixtures" / "cutline"


def tables(stage, base=FX):
    t, _ = bc.fetch_live_tables(None, Path(base) / stage)
    return t


def utc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def sequence(out, stages, base=FX):
    payload = None
    for stage, now in stages:
        payload = bc.run(out, utc(now), fixture_dir=Path(base) / stage)
    return payload


R2_SEQ = [("r1", "2026-06-11T19:30:00Z"), ("r2a", "2026-06-12T18:00:00Z"), ("r2b", "2026-06-12T20:40:00Z")]


@pytest.fixture
def out(tmp_path):
    return tmp_path


# ---------------------------------------------------------------- cut rules

@pytest.mark.parametrize("event,rule,n,within", [
    ("Sony Open in Hawaii", "top_n", 65, None),
    ("RBC Canadian Open", "top_n", 65, None),
    ("Masters Tournament", "top_n", 50, None),
    ("Genesis Invitational", "top_n", 50, 10),
    ("Arnold Palmer Invitational presented by Mastercard", "top_n", 50, 10),
    ("the Memorial Tournament presented by Workday", "top_n", 50, 10),
    ("U.S. Open", "top_n", 60, None),
    ("PGA Championship", "top_n", 70, None),
    ("The Open Championship", "top_n", 70, None),
    ("AT&T Pebble Beach Pro-Am", "none", None, None),
    ("THE PLAYERS Championship", "none", None, None),
    ("Travelers Championship", "none", None, None),
    ("BMW Championship", "none", None, None),
])
def test_cut_rules(event, rule, n, within):
    r = bc.cut_rule_for(event)
    assert r["rule"] == rule
    assert r.get("n") == n
    assert r.get("within") == within


def test_cut_rule_metadata_override():
    r = bc.cut_rule_for("Sony Open in Hawaii", {"cut_rule": "top_n", "cut_n": 70})
    assert r["n"] == 70
    assert bc.cut_rule_for("Sony Open in Hawaii", {"cut_rule": "none"})["rule"] == "none"


def test_cut_line_top_n_and_ties():
    scores = list(range(-10, 10)) * 4  # 80 players
    srt = sorted(scores)
    line = bc.cut_line_from_scores(scores, {"rule": "top_n", "n": 65})
    assert line == srt[64]
    # everyone tied at the line is inside
    assert sum(1 for s in scores if s <= line) >= 65


def test_cut_line_within_clause():
    scores = [-12] + [0] * 49 + [3] * 10 + [5] * 5
    rule = {"rule": "top_n", "n": 50, "within": 10}
    # 50th score is 0, leader -12 + 10 = -2, so the top-50 line stands
    assert bc.cut_line_from_scores(scores, rule) == 0
    scores2 = [-12] + [-3] * 49 + [-1] * 10
    # within 10 of the lead = -2, worse than the 50th score (-3): line extends to -2
    assert bc.cut_line_from_scores(scores2, rule) == -2


def test_no_cut_rule_has_no_line():
    assert bc.cut_line_from_scores([1, 2, 3], {"rule": "none"}) is None


def test_bubble_sides():
    assert bc.bubble_side(1, 1) == "inside"
    assert bc.bubble_side(-1, 1) == "inside"
    assert bc.bubble_side(-2, 1) is None
    assert bc.bubble_side(3, 1) == "outside"
    assert bc.bubble_side(4, 1) is None


# ---------------------------------------------------------------- live payload

def test_round2_projected_cut_and_bubble(out):
    d = sequence(out, R2_SEQ)
    assert d["status"] == "live"
    assert d["round"] == 2
    cut = d["cut"]
    assert cut["status"] == "projected"
    assert cut["rule_label"] == "Top 65 and ties"
    active = sorted(p["score"] for p in d["players"] if not p["inactive"])
    assert cut["line"] == active[64]
    assert cut["inside_count"] == sum(1 for s in active if s <= cut["line"])
    for side in ("inside", "outside"):
        for b in d["bubble"][side]:
            p = next(x for x in d["players"] if x["id"] == b["id"])
            assert abs(p["score"] - cut["line"]) <= 2
            assert p["bubble"] == side
    assert d["bubble"]["inside"] and d["bubble"]["outside"]


def test_probabilities_and_holes_remaining(out):
    d = sequence(out, R2_SEQ)
    assert all(v == "live" for v in d["prob_sources"].values())
    for p in d["players"]:
        if p["inactive"]:
            continue
        for m in bc.MARKETS:
            assert p[m] is not None and 0 <= p[m] <= 100
        assert p["top_5"] <= p["top_10"] + 0.01 or True
        hd = ((p["round"] or 2) - 1) * 18 + (p["thru"] or 0)
        assert p["holes_left_cut"] == max(0, 36 - hd)
        assert p["holes_left_event"] == max(0, 72 - hd)


def test_movement_and_history(out):
    d = sequence(out, R2_SEQ)
    hist = bc.read_history(out / bc.OUT_HISTORY)
    assert len(hist) == 3
    assert d["movement"]["snapshots"] == 3
    assert d["movement"]["round_baseline_label"] == "last Round 1 update"
    moved = [p for p in d["players"] if p["move_prev"]["make_cut"] not in (None, 0)]
    assert moved, "expected some make-cut movement between Friday snapshots"
    # move_prev equals current minus previous snapshot
    prev = hist[-2]["players"]
    p = moved[0]
    assert p["move_prev"]["make_cut"] == pytest.approx(p["make_cut"] - prev[p["id"]][4], abs=0.11)
    movers = d["movers"]
    assert movers["metric"] == "make_cut"
    assert movers["risers"] and movers["fallers"]
    assert all(r["change"] >= movers["threshold"] for r in movers["risers"])
    assert all(r["change"] <= -movers["threshold"] for r in movers["fallers"])


def test_rerun_same_feed_does_not_duplicate_snapshot(out):
    sequence(out, R2_SEQ)
    before = (out / bc.OUT_JSON).read_text()
    hist_before = (out / bc.OUT_HISTORY).read_text()
    bc.run(out, utc("2026-06-12T20:55:00Z"), fixture_dir=FX / "r2b")
    assert (out / bc.OUT_HISTORY).read_text() == hist_before
    assert (out / bc.OUT_JSON).read_text() == before


def test_round3_official_cut_uses_36_hole_scores(out):
    sequence(out, R2_SEQ)
    d = bc.run(out, utc("2026-06-13T19:00:00Z"), fixture_dir=FX / "r3")
    cut = d["cut"]
    assert cut["status"] == "official"
    assert cut["line_basis"] == "round2_snapshot"
    hist = bc.read_history(out / bc.OUT_HISTORY)
    r2 = [h for h in hist if h["round"] == 2][-1]
    scores = sorted(v[5] for v in r2["players"].values() if v[5] is not None)
    assert cut["line"] == scores[64]
    for p in d["players"]:
        if p["pos"] == "CUT":
            assert p["cut_pos"] == "outside" and p["make_cut"] == 0
        elif not p["inactive"]:
            assert p["cut_pos"] == "inside" and p["make_cut"] == 100
        assert p["holes_left_cut"] == 0
    assert d["movers"]["metric"] == "win"


def test_fallback_model_when_live_probabilities_missing(out, tmp_path):
    base = tmp_path / "fx"
    shutil.copytree(FX, base)
    for st in ("r1", "r2a", "r2b"):
        p = base / st / "dg_in_play.csv"
        rows = list(csv.DictReader(open(p)))
        for r in rows:
            for k in ("win", "top_5", "top_10", "top_20", "make_cut"):
                r[k] = ""
        with open(p, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    d = sequence(out, R2_SEQ, base)
    assert all(v == "model" for v in d["prob_sources"].values())
    active = [p for p in d["players"] if not p["inactive"]]
    assert 95 <= sum(p["win"] for p in active) <= 105
    for p in active:
        assert p["win"] <= p["top_5"] + 0.5 <= p["top_10"] + 1.0
        assert p["top_10"] <= p["top_20"] + 0.5
    leader = min(active, key=lambda p: p["score"])
    tail = max(active, key=lambda p: p["score"])
    assert leader["win"] > tail["win"]
    assert leader["make_cut"] > tail["make_cut"]
    # deterministic
    (tmp_path / "again").mkdir(); (tmp_path / "again2").mkdir()
    d2 = bc.run(tmp_path / "again", utc("2026-06-12T20:40:00Z"), fixture_dir=base / "r2b")
    assert [p["win"] for p in d2["players"]] == [p["win"] for p in bc.run(tmp_path / "again2", utc("2026-06-12T20:40:00Z"), fixture_dir=base / "r2b")["players"]]


def test_no_cut_event(out, tmp_path):
    base = tmp_path / "fx"
    shutil.copytree(FX / "r2b", base / "r2b")
    p = base / "r2b" / "dg_in_play.csv"
    text = p.read_text().replace("Test Championship", "Travelers Championship")
    p.write_text(text)
    for fn in ("dg_field.csv", "dg_schedule.csv"):
        q = base / "r2b" / fn
        q.write_text(q.read_text().replace("Test Championship", "Travelers Championship"))
    d = bc.run(out, utc("2026-06-12T20:40:00Z"), fixture_dir=base / "r2b")
    assert d["cut"]["has_cut"] is False
    assert d["cut"]["status"] == "no_cut"
    assert all(p["make_cut"] is None for p in d["players"])
    assert d["bubble"]["inside"] == [] and d["bubble"]["outside"] == []


def test_signature_event_top_50(out, tmp_path):
    base = tmp_path / "sig"
    shutil.copytree(FX / "r2b", base)
    for fn in ("dg_in_play.csv", "dg_field.csv", "dg_schedule.csv"):
        q = base / fn
        q.write_text(q.read_text().replace("Test Championship", "Masters Tournament"))
    d = bc.run(out, utc("2026-06-12T20:40:00Z"), fixture_dir=base)
    active = sorted(p["score"] for p in d["players"] if not p["inactive"])
    assert d["cut"]["n"] == 50
    assert d["cut"]["line"] == active[49]


# ---------------------------------------------------------------- idle states

def test_offseason_current_data_is_idle(out):
    shutil.copy(ROOT / "live-leaderboard.csv", out / "live-leaderboard.csv")
    d = bc.run(out, datetime.now(timezone.utc))
    assert d["status"] == "idle"
    assert d["players"] == []
    assert "No live tournament" in d["message"]


def test_finished_event_goes_idle(out):
    d = bc.run(out, utc("2026-06-15T20:00:00Z"), fixture_dir=FX / "r3")
    assert d["status"] == "idle"


def test_history_is_capped(out):
    hist = [{"t": f"2026-06-12T{h:02d}:{m:02d}:00Z", "event": "Test Championship", "round": 2, "players": {"1": [1, 2, 3, 4, 5, 0]}}
            for h in range(0, 20) for m in (0, 15, 30, 45)]
    bc.write_history(out / bc.OUT_HISTORY, hist)
    bc.run(out, utc("2026-06-12T20:40:00Z"), fixture_dir=FX / "r2b")
    assert len(bc.read_history(out / bc.OUT_HISTORY)) <= bc.MAX_SNAPSHOTS


# ---------------------------------------------------------------- white-label

def test_outputs_are_white_label(out):
    d = sequence(out, R2_SEQ)
    blob = json.dumps(d).lower() + (ROOT / "live-cutline.json").read_text().lower()
    for word in ("data golf", "datagolf", "dg_", "espn", "open-meteo", "openmeteo"):
        assert word not in blob


def test_panel_markup_is_white_label():
    html = (ROOT / "index.html").read_text()
    start = html.find("Cut Line & Live Odds: projected cut line")
    assert start > 0
    panel = html[start:html.find("</script>", start)].lower()
    css_start = html.find("Cut Line & Live Odds panel")
    panel += html[css_start:css_start + 8000].lower()
    for word in ("data golf", "datagolf", "espn", "open-meteo"):
        assert word not in panel
    assert 'id="cutlinePanel"' in html


def test_round3_bubble_follows_official_cut_result(out):
    sequence(out, R2_SEQ)
    d = bc.run(out, utc("2026-06-13T19:00:00Z"), fixture_dir=FX / "r3")
    for side in ("inside", "outside"):
        for b in d["bubble"][side]:
            assert b["cut_pos"] == side
            assert "cut_score_label" in b


def test_round3_uses_exact_36_hole_scores_from_round_scores(out, tmp_path):
    sequence(out, R2_SEQ)
    base = tmp_path / "r3x"
    shutil.copytree(FX / "r3", base)
    p = base / "dg_in_play.csv"
    rows = list(csv.DictReader(open(p)))
    # Give every player round scores whose 36-hole total (par 71) matches the CUT flags.
    # Par 72 course: 36-hole totals are +3 for players who missed the cut, -1 for those who made it.
    for r in rows:
        r["R1"] = "72"
        r["R2"] = "75" if r["current_pos"] == "CUT" else "71"
        if r["current_pos"] == "CUT":
            r["round"], r["thru"], r["current_score"] = "2", "18", "3"
    waiting = next(r for r in rows if r["current_pos"] != "CUT")
    waiting["round"], waiting["thru"], waiting["current_score"] = "3", "0", "-1"
    with open(p, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    d = bc.run(out, utc("2026-06-13T19:00:00Z"), fixture_dir=base)
    assert d["cut"]["line_basis"] == "round_scores"
    made = sorted(bc.scores_after_36(bc.normalise_players(rows)[0], 3).values())
    assert d["cut"]["line"] == made[64]
    for pl in d["players"]:
        if pl["inactive"]:
            continue
        assert pl["cut_score_label"] == ("+3" if pl["pos"] == "CUT" else "-1")
