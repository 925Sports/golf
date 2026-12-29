#!/usr/bin/env python3
"""Build the live cut-line tracker, in-play probabilities and Live Movers feed.

Writes two files in the repo root (both overwritten in place on every run so
git history stays small):

  live-cutline.json           current cut line, bubble, per-player probabilities,
                              movement, movers, and a compact snapshot history
  live-cutline-history.csv    compact snapshot history (one row per snapshot)

Inputs are the live in-play predictions (queried directly when
DATAGOLF_API_KEY is set, otherwise the dg_in_play.csv copy that
925Sports/pga-tour-data syncs), the field/tee-time table and the schedule.
If the live table cannot be loaded, the committed live-leaderboard.csv is used.

Usage:
  python scripts/build_cutline.py [--out-dir .] [--now 2026-06-12T20:00:00Z]
  python scripts/build_cutline.py --fixture-dir tests/fixtures/cutline_live --out-dir /tmp/x
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import random
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]

FEED_BASE = "https://feeds.datagolf.com"
RAW_PTD = "https://raw.githubusercontent.com/925Sports/pga-tour-data/main/data/"
USER_AGENT = "925Sports-golf-live-feeds/1.0"

OUT_JSON = "live-cutline.json"
OUT_HISTORY = "live-cutline-history.csv"
HISTORY_HEADER = ["snapshot", "event", "round", "player_id", "win", "top_5", "top_10", "top_20", "make_cut", "score"]

MAX_SNAPSHOTS = 240          # ~2.5 days at a 15-minute cadence
MIN_SNAPSHOT_GAP_MIN = 4     # ignore reruns that land within a few minutes
STALE_HOURS = 30             # feed older than this => no live event
ROUND_START_GRACE_MIN = 50   # a snapshot this soon after a round begins counts as round start

# Transparent fallback model parameters (used only when live probabilities are missing)
HOLE_SD = 0.95               # strokes of scoring variance per hole, relative to the field
SIMS = 4000
CUT_LINE_DRIFT_SD = 0.6      # uncertainty of the projected cut line per sqrt(avg holes left / 18)

MARKETS = ("win", "top_5", "top_10", "top_20", "make_cut")


# ---------------------------------------------------------------------------
# Event cut rules (event metadata)
# ---------------------------------------------------------------------------
# rule: "top_n" (top N and ties), "none" (no 36-hole cut)
# within: optional "within X shots of the lead also make the cut" clause
CUT_RULES: List[Dict[str, Any]] = [
    # Majors
    {"match": r"masters", "rule": "top_n", "n": 50, "label": "Top 50 and ties"},
    {"match": r"pga championship", "rule": "top_n", "n": 70, "label": "Top 70 and ties"},
    {"match": r"\bu\.?s\.? open", "rule": "top_n", "n": 60, "label": "Top 60 and ties"},
    {"match": r"open championship|british open", "rule": "top_n", "n": 70, "label": "Top 70 and ties"},
    # Player-hosted Signature events: top 50 and ties plus anyone within 10 of the lead
    {"match": r"genesis invitational", "rule": "top_n", "n": 50, "within": 10,
     "label": "Top 50 and ties, plus anyone within 10 of the lead"},
    {"match": r"arnold palmer invitational", "rule": "top_n", "n": 50, "within": 10,
     "label": "Top 50 and ties, plus anyone within 10 of the lead"},
    {"match": r"memorial tournament", "rule": "top_n", "n": 50, "within": 10,
     "label": "Top 50 and ties, plus anyone within 10 of the lead"},
    # Signature events without a cut
    {"match": r"pebble beach", "rule": "none", "label": "No cut"},
    {"match": r"players championship", "rule": "none", "label": "No cut"},
    {"match": r"rbc heritage", "rule": "none", "label": "No cut"},
    {"match": r"truist championship", "rule": "none", "label": "No cut"},
    {"match": r"cadillac championship", "rule": "none", "label": "No cut"},
    {"match": r"travelers championship", "rule": "none", "label": "No cut"},
    {"match": r"scottish open", "rule": "none", "label": "No cut"},
    {"match": r"\bsentry\b", "rule": "none", "label": "No cut"},
    # FedExCup Playoffs, team and exhibition events
    {"match": r"fedex st\.? jude|bmw championship|tour championship", "rule": "none", "label": "No cut"},
    {"match": r"zurich classic", "rule": "none", "label": "No cut (team event)"},
    {"match": r"presidents cup|ryder cup", "rule": "none", "label": "No cut (team event)"},
    {"match": r"hero world challenge", "rule": "none", "label": "No cut"},
    {"match": r"olympics|olympic", "rule": "none", "label": "No cut"},
]
DEFAULT_RULE = {"rule": "top_n", "n": 65, "label": "Top 65 and ties"}


def cut_rule_for(event_name: str, override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Return the cut rule for an event. Optional metadata override wins:
    {"cut_rule": "top_n"|"none", "cut_n": 65, "within": 10}."""
    if override and override.get("cut_rule"):
        rule = str(override["cut_rule"]).lower()
        if rule in ("none", "no_cut", "no cut"):
            return {"rule": "none", "label": "No cut"}
        n = int(override.get("cut_n") or 65)
        out = {"rule": "top_n", "n": n, "label": f"Top {n} and ties"}
        if override.get("within"):
            out["within"] = int(override["within"])
            out["label"] += f", plus anyone within {out['within']} of the lead"
        return out
    name = (event_name or "").lower()
    for r in CUT_RULES:
        if re.search(r["match"], name):
            return {k: v for k, v in r.items() if k != "match"}
    return dict(DEFAULT_RULE)


# ---------------------------------------------------------------------------
# IO helpers
# ---------------------------------------------------------------------------

def http_get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def parse_csv_text(text: str) -> List[Dict[str, str]]:
    if text.startswith("\ufeff"):
        text = text[1:]
    head = text[:512].lstrip().lower()
    if head.startswith("<!doctype") or head.startswith("<html"):
        raise ValueError("response is HTML, not CSV")
    return [dict(r) for r in csv.DictReader(io.StringIO(text))]


def _feed_url(path: str, key: str, **params: Any) -> str:
    q = {k: v for k, v in params.items() if v is not None}
    q["file_format"] = "json"
    q["key"] = key
    return f"{FEED_BASE}{path}?{urllib.parse.urlencode(q)}"


def _rows_from_payload(payload: Any) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)], {}
    if not isinstance(payload, dict):
        return [], {}
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    for k in ("data", "players", "preds", "schedule"):
        if isinstance(payload.get(k), list):
            return [x for x in payload[k] if isinstance(x, dict)], info
    return [], info


def _stringify(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    return str(v)


def fetch_live_tables(api_key: Optional[str], fixture_dir: Optional[Path] = None,
                      getter=http_get) -> Tuple[Dict[str, List[Dict[str, str]]], Dict[str, str]]:
    """Load in-play, field and schedule tables. Direct feed when keyed, mirror otherwise."""
    tables: Dict[str, List[Dict[str, str]]] = {}
    origin: Dict[str, str] = {}
    if fixture_dir is not None:
        for name in ("dg_in_play", "dg_field", "dg_schedule", "dg_pre_tournament"):
            p = Path(fixture_dir) / f"{name}.csv"
            tables[name] = parse_csv_text(p.read_text(encoding="utf-8-sig")) if p.exists() else []
            origin[name] = "fixture"
        return tables, origin

    direct = {
        "dg_in_play": ("/preds/in-play", {"tour": "pga", "dead_heat": "no", "odds_format": "percent"}),
        "dg_field": ("/field-updates", {"tour": "pga"}),
        "dg_schedule": ("/get-schedule", {"tour": "pga", "season": datetime.now(timezone.utc).year}),
    }
    for name, (path, params) in direct.items():
        rows: List[Dict[str, str]] = []
        if api_key:
            try:
                payload = json.loads(getter(_feed_url(path, api_key, **params)).decode("utf-8"))
                raw, info = _rows_from_payload(payload)
                for r in raw:
                    item = {k: _stringify(v) for k, v in r.items()}
                    if name == "dg_in_play":
                        item.setdefault("event_name", _stringify(info.get("event_name", "")))
                        item["current_round"] = _stringify(info.get("current_round", item.get("current_round", "")))
                        item["last_updated"] = _stringify(info.get("last_update", item.get("last_updated", "")))
                    if name == "dg_field":
                        item.setdefault("event_name", _stringify(info.get("event_name", "")))
                    rows.append(item)
                if rows:
                    origin[name] = "direct"
            except Exception as exc:  # fall back to the mirror
                print(f"  [warn] direct fetch for {name} failed ({type(exc).__name__}); using mirror")
                rows = []
        if not rows:
            try:
                rows = parse_csv_text(getter(f"{RAW_PTD}{name}.csv").decode("utf-8-sig"))
                origin[name] = "mirror"
            except Exception as exc:
                print(f"  [warn] could not load {name}: {type(exc).__name__}")
                rows = []
                origin[name] = "unavailable"
        tables[name] = rows
    return tables, origin


def leaderboard_fallback(path: Path) -> List[Dict[str, str]]:
    """Map the committed live-leaderboard.csv into the in-play shape."""
    if not path.exists():
        return []
    out = []
    for r in parse_csv_text(path.read_text(encoding="utf-8-sig")):
        if not r.get("Player Name"):
            continue
        out.append({
            "event_name": r.get("Event Name", ""),
            "current_round": r.get("Current Round", ""),
            "last_updated": r.get("Last Update", ""),
            "player_name": r.get("Player Name", ""),
            "dg_id": r.get("DG ID", ""),
            "country": r.get("Country", ""),
            "current_pos": r.get("Current Pos", ""),
            "current_score": r.get("Current Score", ""),
            "today": r.get("Today", ""),
            "thru": r.get("Thru", ""),
            "round": r.get("Round", ""),
            "end_hole": r.get("End Hole", ""),
            "make_cut": r.get("Make Cut", ""),
            "win": r.get("Win %", ""),
            "top_5": r.get("Top 5 %", ""),
            "top_20": r.get("Top 20 %", ""),
            "top_10": "",
        })
    return out


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def fnum(v: Any) -> Optional[float]:
    if v is None:
        return None
    t = str(v).strip().replace(",", "").replace("%", "")
    if t in ("", "-", "—", "N/A", "#N/A", "null", "None"):
        return None
    if t.upper() == "E":
        return 0.0
    try:
        x = float(t)
    except ValueError:
        return None
    if math.isnan(x):
        return None
    return x


def prob(v: Any) -> Optional[float]:
    x = fnum(v)
    if x is None:
        return None
    if x > 1.0:  # given as 0-100
        x = x / 100.0
    return min(1.0, max(0.0, x))


def display_name(name: str) -> str:
    name = (name or "").strip()
    if "," in name:
        last, first = [p.strip() for p in name.split(",", 1)]
        return f"{first} {last}".strip()
    return name


def parse_feed_time(text: str) -> Optional[datetime]:
    """Parse feed timestamps. They are US Eastern wall-clock times."""
    t = (text or "").strip().replace(" UTC", "")
    if not t:
        return None
    for fmt in ("%Y-%m-%d %I:%M %p", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%m/%d/%Y %I:%M %p"):
        try:
            naive = datetime.strptime(t, fmt)
            return naive.replace(tzinfo=_eastern(naive))
        except ValueError:
            continue
    try:
        d = datetime.fromisoformat(t.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _eastern(naive: datetime) -> timezone:
    """US Eastern offset with US DST rules (2nd Sunday March - 1st Sunday November)."""
    y = naive.year
    march = datetime(y, 3, 8)
    dst_start = march + timedelta(days=(6 - march.weekday()) % 7)
    nov = datetime(y, 11, 1)
    dst_end = nov + timedelta(days=(6 - nov.weekday()) % 7)
    if dst_start.replace(hour=2) <= naive < dst_end.replace(hour=2):
        return timezone(timedelta(hours=-4))
    return timezone(timedelta(hours=-5))


def iso(dt: Optional[datetime]) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z") if dt else ""


def to_par_label(x: Optional[float]) -> str:
    if x is None:
        return "—"
    n = int(round(x))
    return "E" if n == 0 else (f"+{n}" if n > 0 else str(n))


INACTIVE = {"WD", "DQ", "DNS", "MDF"}


def is_inactive(pos: str) -> bool:
    return (pos or "").strip().upper() in INACTIVE


# ---------------------------------------------------------------------------
# Player normalisation
# ---------------------------------------------------------------------------

def holes_done(p_round: Optional[int], thru: Optional[int], current_round: int) -> int:
    """Holes completed in the tournament so far."""
    r = p_round or current_round or 1
    t = thru if thru is not None else 0
    t = max(0, min(18, t))
    return max(0, (r - 1) * 18 + t)


def normalise_players(rows: List[Dict[str, str]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    meta: Dict[str, Any] = {}
    if rows:
        meta["event"] = (rows[0].get("event_name") or "").strip()
        meta["current_round"] = int(fnum(rows[0].get("current_round")) or 0)
        meta["last_updated"] = (rows[0].get("last_updated") or "").strip()
        meta["tour"] = (rows[0].get("tour") or "pga").strip()
    players = []
    for r in rows:
        name = (r.get("player_name") or "").strip()
        if not name:
            continue
        pos = (r.get("current_pos") or "").strip()
        thru_raw = (r.get("thru") or "").strip().upper()
        thru = int(fnum(thru_raw)) if fnum(thru_raw) is not None else None
        if thru_raw == "F":
            thru = 18
        p_round = int(fnum(r.get("round")) or 0) or None
        players.append({
            "id": (r.get("dg_id") or "").strip() or display_name(name),
            "name": display_name(name),
            "country": (r.get("country") or "").strip(),
            "pos": pos,
            "score": fnum(r.get("current_score")),
            "today": fnum(r.get("today")),
            "thru": thru,
            "round": p_round,
            "inactive": is_inactive(pos),
            "feed": {m: prob(r.get(m)) for m in MARKETS},
            "r1": fnum(r.get("R1")),
            "r2": fnum(r.get("R2")),
        })
    if not meta.get("current_round") and players:
        meta["current_round"] = max((p["round"] or 1) for p in players)
    return players, meta


# ---------------------------------------------------------------------------
# Cut line
# ---------------------------------------------------------------------------

def cut_line_from_scores(scores: Sequence[float], rule: Dict[str, Any]) -> Optional[float]:
    """Cut line = score of the Nth-best player; ties at that score are inside.
    With a 'within X of the lead' clause the line is the worse of the two."""
    if rule.get("rule") == "none" or not scores:
        return None
    srt = sorted(scores)
    n = int(rule.get("n") or 65)
    line = srt[min(n, len(srt)) - 1]
    if rule.get("within") is not None:
        line = max(line, srt[0] + int(rule["within"]))
    return line


def project_cut(players: List[Dict[str, Any]], rule: Dict[str, Any], current_round: int,
                r2_scores: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    active = [p for p in players if not p["inactive"] and p["score"] is not None]
    info: Dict[str, Any] = {"rule": rule.get("rule"), "rule_label": rule.get("label"), "n": rule.get("n"),
                            "within": rule.get("within")}
    if rule.get("rule") == "none":
        info.update({"has_cut": False, "status": "no_cut", "line": None})
        return info
    line = cut_line_from_scores([p["score"] for p in active], rule)
    if line is None:
        info.update({"has_cut": True, "status": "unknown", "line": None})
        return info
    # Cut is official once every active player has completed 36 holes (or round 3+ is under way)
    done36 = [holes_done(p["round"], p["thru"], current_round) >= 36 for p in active]
    official = current_round >= 3 or (bool(done36) and all(done36))
    inside = [p for p in active if p["score"] <= line]
    info.update({
        "has_cut": True,
        "status": "official" if official else "projected",
        "line": line,
        "line_label": to_par_label(line),
        "inside_count": len(inside),
        "outside_count": len(active) - len(inside),
        "leader_score": min(p["score"] for p in active),
    })
    if official:
        # Once the weekend starts, current scores include rounds 3-4, so the cut line
        # comes from 36-hole scores: the last saved snapshot from Round 2 when we have
        # one, otherwise the players the board marks CUT.
        cut_marked = [p for p in active if p["pos"].upper() == "CUT"]
        if current_round >= 3 and r2_scores:
            line36 = cut_line_from_scores(list(r2_scores.values()), rule)
            if line36 is not None:
                info["line"] = line36
                info["line_basis"] = "round2_snapshot"
        elif current_round >= 3 and cut_marked:
            info["line"] = None
            info["line_basis"] = "cut_flags"
        info["line_label"] = to_par_label(info["line"])
        if cut_marked:
            made = [p for p in active if p["pos"].upper() != "CUT"]
            info["inside_count"] = len(made)
            info["outside_count"] = len(cut_marked)
        elif info["line"] is not None and current_round >= 3 and r2_scores:
            made = [v for v in r2_scores.values() if v <= info["line"]]
            info["inside_count"] = len(made)
            info["outside_count"] = len(r2_scores) - len(made)
    return info


def scores_after_36(players: List[Dict[str, Any]], current_round: int) -> Dict[str, float]:
    """36-hole totals to par from the round 1 + round 2 stroke scores, when the feed has them.
    Course par is inferred from players who have completed exactly 36 holes (their current
    score is the 36-hole total to par)."""
    if current_round < 3:
        return {}
    pars: List[int] = []
    for p in players:
        if p["inactive"] or p.get("r1") is None or p.get("r2") is None or p["score"] is None:
            continue
        if holes_done(p["round"], p["thru"], current_round) == 36:
            par2 = (p["r1"] + p["r2"] - p["score"]) / 2.0
            if abs(par2 - round(par2)) < 1e-6 and 60 <= par2 <= 80:
                pars.append(int(round(par2)))
    if not pars:
        return {}
    par = max(set(pars), key=pars.count)
    return {p["id"]: p["r1"] + p["r2"] - 2 * par for p in players
            if not p["inactive"] and p.get("r1") is not None and p.get("r2") is not None}


def bubble_side(score: Optional[float], line: Optional[float], width: int = 2) -> Optional[str]:
    if score is None or line is None:
        return None
    if line - width <= score <= line:
        return "inside"
    if line < score <= line + width:
        return "outside"
    return None


# ---------------------------------------------------------------------------
# Fallback probability model (transparent Monte Carlo)
# ---------------------------------------------------------------------------

def _phi(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def simulate(players: List[Dict[str, Any]], rule: Dict[str, Any], current_round: int,
             cut_info: Dict[str, Any], sims: int = SIMS, seed: int = 925) -> Dict[str, Dict[str, float]]:
    """Simulate remaining holes. Each remaining hole scores par + noise (sd HOLE_SD).
    Finish markets use 72-hole totals; ties for the win are split equally; top-N
    counts ties at the boundary. Make-cut uses 36-hole totals vs the simulated
    cut line under the event rule."""
    rng = random.Random(seed)
    active = [p for p in players if not p["inactive"] and p["score"] is not None]
    out: Dict[str, Dict[str, float]] = {}
    if not active:
        return out
    n = len(active)
    left_total, left_cut, base = [], [], []
    for p in active:
        hd = holes_done(p["round"], p["thru"], current_round)
        left_total.append(max(0, 72 - hd))
        left_cut.append(max(0, 36 - hd))
        base.append(p["score"])
    has_cut = bool(cut_info.get("has_cut"))
    cut_done = cut_info.get("status") == "official"
    wins = [0.0] * n
    t5 = [0] * n
    t10 = [0] * n
    t20 = [0] * n
    mc = [0] * n
    for _ in range(sims):
        final = [base[i] + rng.gauss(0, HOLE_SD * math.sqrt(left_total[i])) if left_total[i] else base[i]
                 for i in range(n)]
        best = min(final)
        leaders = [i for i in range(n) if final[i] <= best + 1e-9]
        for i in leaders:
            wins[i] += 1.0 / len(leaders)
        srt = sorted(final)
        for k, arr in ((5, t5), (10, t10), (20, t20)):
            thr = srt[min(k, n) - 1]
            for i in range(n):
                if final[i] <= thr + 1e-9:
                    arr[i] += 1
        if has_cut:
            if cut_done:
                line = cut_info.get("line")
                for i in range(n):
                    if line is not None and base[i] <= line:
                        mc[i] += 1
            else:
                at36 = [base[i] + (rng.gauss(0, HOLE_SD * math.sqrt(left_cut[i])) if left_cut[i] else 0.0)
                        for i in range(n)]
                line = cut_line_from_scores(at36, rule)
                for i in range(n):
                    if line is not None and at36[i] <= line + 1e-9:
                        mc[i] += 1
    for i, p in enumerate(active):
        out[p["id"]] = {
            "win": wins[i] / sims,
            "top_5": t5[i] / sims,
            "top_10": t10[i] / sims,
            "top_20": t20[i] / sims,
            "make_cut": (mc[i] / sims) if has_cut else 1.0,
        }
    return out


def feed_probs_usable(players: List[Dict[str, Any]], market: str, current_round: int,
                      cut_info: Dict[str, Any]) -> bool:
    """Live probabilities are usable when present for most active players and not
    degenerate (all 0/1 while the outcome is still undecided)."""
    active = [p for p in players if not p["inactive"]]
    vals = [p["feed"].get(market) for p in active if p["feed"].get(market) is not None]
    if not active or len(vals) < 0.5 * len(active):
        return False
    frac_binary = sum(1 for v in vals if v <= 0.0005 or v >= 0.9995) / len(vals)
    if market == "make_cut":
        undecided = cut_info.get("has_cut") and cut_info.get("status") == "projected"
    else:
        finished = all(holes_done(p["round"], p["thru"], current_round) >= 72 for p in active)
        undecided = not finished
    if undecided and frac_binary > 0.95:
        return False
    return True


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

def read_history(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    snaps: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    try:
        rows = parse_csv_text(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    for r in rows:
        key = r.get("snapshot", "")
        if not key:
            continue
        if key not in snaps:
            snaps[key] = {"t": key, "event": r.get("event", ""), "round": int(fnum(r.get("round")) or 0), "players": {}}
            order.append(key)
        snaps[key]["players"][r.get("player_id", "")] = [fnum(r.get(m)) for m in MARKETS] + [fnum(r.get("score"))]
    return [snaps[k] for k in order]


def write_history(path: Path, snaps: List[Dict[str, Any]]) -> None:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(HISTORY_HEADER)
    for s in snaps:
        for pid, vals in s["players"].items():
            probs = list(vals[:5]) + [None] * max(0, 5 - len(vals))
            sc = vals[5] if len(vals) > 5 else None
            w.writerow([s["t"], s["event"], s["round"], pid] + ["" if v is None else f"{v:.1f}" for v in probs]
                       + ["" if sc is None else (str(int(sc)) if float(sc).is_integer() else f"{sc:.1f}")])
    path.write_text(buf.getvalue(), encoding="utf-8")


def pct1(x: Optional[float]) -> Optional[float]:
    return None if x is None else round(100.0 * x, 1)


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

def event_window(schedule: List[Dict[str, str]], event: str) -> Optional[Tuple[datetime, datetime]]:
    ev = (event or "").strip().lower()
    if not ev:
        return None
    best = None
    for r in schedule:
        nm = (r.get("event_name") or "").strip().lower()
        if not nm:
            continue
        if nm == ev or nm in ev or ev in nm:
            try:
                start = datetime.strptime(r.get("start_date", "")[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if best is None or start > best:
                best = start
    if best is None:
        return None
    return best - timedelta(days=1), best + timedelta(days=5, hours=12)


def live_state(meta: Dict[str, Any], players: List[Dict[str, Any]], schedule: List[Dict[str, str]],
               now: datetime) -> Tuple[bool, str]:
    if not players:
        return False, "no_data"
    updated = parse_feed_time(meta.get("last_updated", ""))
    window = event_window(schedule, meta.get("event", ""))
    if window and not (window[0] <= now <= window[1]):
        return False, "off_week"
    if updated and now - updated > timedelta(hours=STALE_HOURS):
        return False, "stale"
    if not updated and not window:
        return False, "unknown_time"
    active = [p for p in players if not p["inactive"]]
    if active and meta.get("current_round", 0) >= 4 and all(
            holes_done(p["round"], p["thru"], 4) >= 72 for p in active):
        # Tournament finished: keep showing final numbers for a few hours, then idle
        if updated and now - updated > timedelta(hours=8):
            return False, "finished"
        return True, "final"
    return True, "live"


def tee_lookup(field_rows: List[Dict[str, str]], rnd: int) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for r in field_rows:
        pid = (r.get("dg_id") or "").strip()
        raw = r.get("teetimes") or ""
        if not pid or not raw:
            continue
        try:
            tts = json.loads(raw)
        except Exception:
            continue
        for t in tts if isinstance(tts, list) else []:
            if int(fnum(t.get("round_num")) or 0) == rnd:
                out[pid] = {"teetime": t.get("teetime", ""), "wave": t.get("wave", ""),
                            "start_hole": t.get("start_hole", "")}
    return out


def round_start_time(field_rows: List[Dict[str, str]], rnd: int) -> Optional[datetime]:
    times = []
    for info in tee_lookup(field_rows, rnd).values():
        tt = info.get("teetime") or ""
        try:
            naive = datetime.strptime(tt[:16], "%Y-%m-%d %H:%M")
            times.append(naive.replace(tzinfo=_eastern(naive)))
        except ValueError:
            continue
    return min(times) if times else None


def build_payload(tables: Dict[str, List[Dict[str, str]]], history: List[Dict[str, Any]], now: datetime,
                  fallback_rows: Optional[List[Dict[str, str]]] = None,
                  rules_override: Optional[Dict[str, Dict[str, Any]]] = None) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    rows = tables.get("dg_in_play") or []
    source = "live_feed"
    if not rows and fallback_rows:
        rows = fallback_rows
        source = "leaderboard"
    players, meta = normalise_players(rows)
    schedule = tables.get("dg_schedule") or []
    field = tables.get("dg_field") or []
    is_live, reason = live_state(meta, players, schedule, now)
    generated = iso(now)

    if not is_live:
        payload = {
            "status": "idle",
            "reason": reason,
            "generated_at": generated,
            "message": "No live tournament right now. The projected cut line, bubble tracker and in-play odds return when the next event begins.",
            "last_event": meta.get("event", ""),
            "players": [],
            "movers": {"risers": [], "fallers": [], "metric": None},
        }
        # Keep history only if it belongs to the same (just finished) event and is recent; otherwise reset.
        keep = [h for h in history if h.get("event") == meta.get("event")] if reason == "finished" else []
        return payload, keep[-MAX_SNAPSHOTS:]

    event = meta.get("event", "")
    current_round = int(meta.get("current_round") or 1)
    override = (rules_override or {}).get(event)
    rule = cut_rule_for(event, override)
    hist_event = [h for h in history if h.get("event") == event]
    r2_scores: Dict[str, float] = {}
    exact36 = scores_after_36(players, current_round) if current_round >= 3 else {}
    if current_round >= 3 and len(exact36) >= 0.8 * max(1, len([p for p in players if not p["inactive"]])):
        # Exact 36-hole totals from the round scores beat any saved snapshot, which may
        # have been taken before everyone finished Round 2.
        r2_scores = exact36
    elif current_round >= 3:
        r2_snaps = [h for h in hist_event if h.get("round") == 2]
        if r2_snaps:
            for pid, vals in r2_snaps[-1]["players"].items():
                if len(vals) > 5 and vals[5] is not None:
                    r2_scores[pid] = vals[5]
    cut = project_cut(players, rule, current_round, r2_scores)
    if cut.get("line_basis") == "round2_snapshot" and r2_scores is exact36:
        cut["line_basis"] = "round_scores"
    line = cut.get("line")

    model = simulate(players, rule, current_round, cut, seed=925 + current_round)
    usable = {m: feed_probs_usable(players, m, current_round, cut) for m in MARKETS}
    prob_sources = {m: ("live" if usable[m] else "model") for m in MARKETS}

    # History for this event only
    hist = [h for h in history if h.get("event") == event]
    feed_time = parse_feed_time(meta.get("last_updated", "")) or now
    snap_t = iso(feed_time)

    out_players: List[Dict[str, Any]] = []
    for p in players:
        probs: Dict[str, Optional[float]] = {}
        psrc: Dict[str, str] = {}
        for m in MARKETS:
            if p["inactive"]:
                probs[m] = 0.0 if m != "make_cut" or cut.get("has_cut") else None
                psrc[m] = "settled"
                continue
            if m == "make_cut" and not cut.get("has_cut"):
                probs[m] = None
                psrc[m] = "no_cut"
                continue
            if usable[m] and p["feed"].get(m) is not None:
                probs[m] = p["feed"][m]
                psrc[m] = "live"
            else:
                probs[m] = model.get(p["id"], {}).get(m)
                psrc[m] = "model"
        if cut.get("has_cut") and cut.get("status") == "official" and not p["inactive"]:
            if any(q["pos"].upper() == "CUT" for q in players):
                made = p["pos"].upper() != "CUT"
            elif current_round >= 3 and p["id"] in r2_scores and line is not None:
                made = r2_scores[p["id"]] <= line
            else:
                made = line is None or (p["score"] is not None and p["score"] <= line)
            probs["make_cut"] = 1.0 if made else 0.0
            psrc["make_cut"] = "settled"
        hd = holes_done(p["round"], p["thru"], current_round)
        side = None
        ref_score = p["score"]
        if cut.get("has_cut") and not p["inactive"]:
            if cut.get("status") == "official" and current_round >= 3:
                ref_score = r2_scores.get(p["id"])
            side = bubble_side(ref_score, line)
        if p["inactive"]:
            cut_pos = "out"
        elif not cut.get("has_cut"):
            cut_pos = "no_cut"
        elif cut.get("status") == "official" and any(q["pos"].upper() == "CUT" for q in players):
            cut_pos = "outside" if p["pos"].upper() == "CUT" else "inside"
        elif cut.get("status") == "official" and current_round >= 3 and p["id"] in r2_scores and line is not None:
            cut_pos = "inside" if r2_scores[p["id"]] <= line else "outside"
        elif p["score"] is None or line is None:
            cut_pos = None
        elif p["score"] <= line:
            cut_pos = "inside"
        else:
            cut_pos = "outside"
        holes_left_round = None
        if p["thru"] is not None:
            holes_left_round = max(0, 18 - p["thru"])
        out_players.append({
            "id": p["id"],
            "name": p["name"],
            "country": p["country"],
            "pos": p["pos"],
            "score": p["score"],
            "score_label": to_par_label(p["score"]),
            "today": p["today"],
            "today_label": to_par_label(p["today"]) if p["today"] is not None else "",
            "thru": p["thru"],
            "round": p["round"] or current_round,
            "holes_left_round": holes_left_round,
            "holes_left_cut": (max(0, 36 - hd) if cut.get("has_cut") and cut.get("status") != "official" else 0),
            "holes_left_event": max(0, 72 - hd),
            "inactive": p["inactive"],
            "cut_pos": cut_pos,
            "bubble": side,
            "cut_score": ref_score if (cut.get("status") == "official" and current_round >= 3) else None,
            "cut_score_label": to_par_label(ref_score) if (cut.get("status") == "official" and current_round >= 3 and ref_score is not None) else None,
            "strokes_to_line": (None if (line is None or p["score"] is None or p["inactive"]) else p["score"] - line),
            "win": pct1(probs["win"]),
            "top_5": pct1(probs["top_5"]),
            "top_10": pct1(probs["top_10"]),
            "top_20": pct1(probs["top_20"]),
            "make_cut": pct1(probs["make_cut"]),
            "prob_source": psrc,
        })

    # Snapshot + movement
    snap_players = {p["id"]: [p[m] for m in MARKETS] + [p["score"]] for p in out_players}
    new_snap = {"t": snap_t, "event": event, "round": current_round, "players": snap_players}
    if hist and hist[-1]["t"] == snap_t:
        hist[-1] = new_snap  # same feed timestamp: refresh in place
        appended = False
    elif hist and _minutes_between(hist[-1]["t"], snap_t) is not None and 0 <= _minutes_between(hist[-1]["t"], snap_t) < MIN_SNAPSHOT_GAP_MIN:
        hist[-1] = new_snap
        appended = False
    else:
        hist.append(new_snap)
        appended = True
    hist = hist[-MAX_SNAPSHOTS:]

    prev = hist[-2] if len(hist) >= 2 else None
    # Round-start baseline: last snapshot from an earlier round, else first snapshot of this round
    earlier = [h for h in hist[:-1] if h.get("round", 0) < current_round]
    same_round = [h for h in hist[:-1] if h.get("round", 0) == current_round]
    if earlier:
        base = earlier[-1]
        base_label = f"last Round {earlier[-1].get('round')} update"
    elif same_round:
        base = same_round[0]
        base_label = f"Round {current_round} start"
    else:
        base = None
        base_label = None

    for p in out_players:
        mv_prev, mv_round = {}, {}
        for i, m in enumerate(MARKETS):
            cur = p[m]
            pv = prev["players"].get(p["id"], [None] * 5)[i] if prev else None
            bv = base["players"].get(p["id"], [None] * 5)[i] if base else None
            mv_prev[m] = None if (cur is None or pv is None) else round(cur - pv, 1)
            mv_round[m] = None if (cur is None or bv is None) else round(cur - bv, 1)
        p["move_prev"] = mv_prev
        p["move_round"] = mv_round

    # Movers metric: make-cut before the cut, win afterwards
    before_cut = bool(cut.get("has_cut")) and cut.get("status") == "projected"
    metric = "make_cut" if before_cut else "win"
    movers = _movers(out_players, metric, "move_round" if base else "move_prev")
    if not movers["risers"] and not movers["fallers"] and metric == "win":
        alt = _movers(out_players, "top_10", "move_round" if base else "move_prev")
        if alt["risers"] or alt["fallers"]:
            movers = alt

    # Bubble lists
    weekend = cut.get("status") == "official" and current_round >= 3

    def on_side(p, side):
        # Once the cut is official, the bubble lists follow the official result, so a
        # stale 36-hole estimate can never put a player on the wrong side.
        return p["bubble"] == side and (not weekend or p["cut_pos"] == side)

    def bkey(p):
        ref = p["cut_score"] if weekend and p["cut_score"] is not None else p["score"]
        return (ref if ref is not None else 99, p["name"])

    bubble_in = sorted([p for p in out_players if on_side(p, "inside")], key=bkey)
    bubble_out = sorted([p for p in out_players if on_side(p, "outside")], key=bkey)

    def slim(p):
        d = {k: p[k] for k in ("id", "name", "pos", "score_label", "thru", "holes_left_cut", "make_cut", "cut_pos")}
        if weekend:
            d["cut_score_label"] = p["cut_score_label"]
        return d

    def pos_key(p):
        m = re.match(r"T?(\d+)", p["pos"] or "")
        return (1 if p["inactive"] else 0, int(m.group(1)) if m else 999, p["score"] if p["score"] is not None else 99)

    out_players.sort(key=pos_key)
    payload = {
        "status": "final" if reason == "final" else "live",
        "generated_at": generated,
        "event": event,
        "round": current_round,
        "feed_updated": meta.get("last_updated", ""),
        "feed_updated_utc": iso(feed_time),
        "source": source,
        "prob_sources": prob_sources,
        "cut": cut,
        "bubble": {
            "width": 2,
            "inside": [slim(p) for p in bubble_in],
            "outside": [slim(p) for p in bubble_out],
        },
        "movement": {
            "previous_snapshot": prev["t"] if prev else None,
            "round_baseline": base["t"] if base else None,
            "round_baseline_label": base_label,
            "snapshots": len(hist),
        },
        "movers": movers,
        "players": out_players,
        "snapshot_appended": appended,
    }
    return payload, hist


def _minutes_between(a: str, b: str) -> Optional[float]:
    try:
        da = datetime.fromisoformat(a.replace("Z", "+00:00"))
        db = datetime.fromisoformat(b.replace("Z", "+00:00"))
        return (db - da).total_seconds() / 60.0
    except Exception:
        return None


MOVER_THRESHOLDS = {"win": 1.0, "top_5": 2.0, "top_10": 3.0, "top_20": 4.0, "make_cut": 5.0}


def _movers(players: List[Dict[str, Any]], metric: str, key: str, limit: int = 5) -> Dict[str, Any]:
    thr = MOVER_THRESHOLDS.get(metric, 2.0)
    rows = []
    for p in players:
        if p["inactive"]:
            continue
        d = (p.get(key) or {}).get(metric)
        if d is None:
            continue
        rows.append({"id": p["id"], "name": p["name"], "pos": p["pos"], "score_label": p["score_label"],
                     "metric": metric, "value": p[metric], "change": d})
    risers = sorted([r for r in rows if r["change"] >= thr], key=lambda r: -r["change"])[:limit]
    fallers = sorted([r for r in rows if r["change"] <= -thr], key=lambda r: r["change"])[:limit]
    return {"metric": metric, "basis": key, "threshold": thr, "risers": risers, "fallers": fallers}


def load_rules_override(path: Path) -> Dict[str, Dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def run(out_dir: Path, now: Optional[datetime] = None, fixture_dir: Optional[Path] = None,
        api_key: Optional[str] = None, tables: Optional[Dict[str, List[Dict[str, str]]]] = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    if tables is None:
        tables, origin = fetch_live_tables(api_key, fixture_dir)
    fallback = leaderboard_fallback(out_dir / "live-leaderboard.csv")
    if not fallback:
        fallback = leaderboard_fallback(ROOT / "live-leaderboard.csv")
    history = read_history(out_dir / OUT_HISTORY)
    overrides = load_rules_override(ROOT / "cut-rules.json")
    payload, hist = build_payload(tables, history, now, fallback, overrides)
    payload.pop("snapshot_appended", None)
    # Keep the previous generated_at when nothing else changed, so unchanged
    # refreshes produce identical files and no commit.
    prev_path = out_dir / OUT_JSON
    if prev_path.exists():
        try:
            prev = json.loads(prev_path.read_text(encoding="utf-8"))
            prev_cmp = {k: v for k, v in prev.items() if k != "generated_at"}
            new_cmp = {k: v for k, v in payload.items() if k != "generated_at"}
            if prev_cmp == new_cmp and prev.get("generated_at"):
                payload["generated_at"] = prev["generated_at"]
        except Exception:
            pass
    (out_dir / OUT_JSON).write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n", encoding="utf-8")
    write_history(out_dir / OUT_HISTORY, hist)
    return payload


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", default=str(ROOT))
    ap.add_argument("--fixture-dir", default=None)
    ap.add_argument("--now", default=None, help="Override current time (ISO) for testing")
    args = ap.parse_args(argv)
    now = None
    if args.now:
        now = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
    payload = run(Path(args.out_dir), now, Path(args.fixture_dir) if args.fixture_dir else None,
                  os.environ.get("DATAGOLF_API_KEY") or None)
    print(json.dumps({k: payload.get(k) for k in ("status", "reason", "event", "round")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
