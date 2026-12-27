#!/usr/bin/env python3
"""Build the golf repo's live CSVs from Data Golf + public ESPN feeds.

Replaces the Google Sheet downloads for:
  live-leaderboard.csv, tournament-stats.csv, matchup-bets.csv,
  cheat-sheet-sportsbooks.csv, pga-slates-data.csv,
  hole-by-hole-detail.csv, tournament-scorecard.csv, holes.csv

Sources
  * Data Golf, fetched directly when DATAGOLF_API_KEY is set (fresh, good for a
    15-minute live cadence). If the key is missing, or a direct call fails, the
    same tables are read from the copies 925Sports/pga-tour-data already syncs to
    https://raw.githubusercontent.com/925Sports/pga-tour-data/main/data/dg_*.csv
    so no extra secret is required.
  * ESPN public golf endpoints (site scoreboard + core course data) for
    hole-by-hole scores, scorecards and hole yardages/pars.

Safety
  * Output headers are copied from the committed CSV, so the schema the golf
    page and the pga-tour-data Live tab read never changes.
  * A file is only replaced when the new version has data rows. Empty API
    responses, off-season gaps, HTTP errors and HTML error pages all leave the
    committed CSV untouched.
  * cut-sweats-*.csv are never touched (DraftKings contest exports stay manual).

Usage: python scripts/build_live_feeds.py [--only live-leaderboard.csv,...] [--out-dir .]
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]

DG_BASE = "https://feeds.datagolf.com"
RAW_PTD = "https://raw.githubusercontent.com/925Sports/pga-tour-data/main/data/"
ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/golf/pga/scoreboard"
ESPN_CORE_EVENT = "https://sports.core.api.espn.com/v2/sports/golf/leagues/pga/events/{event_id}"

DG_FILES = (
    "dg_in_play",
    "dg_field",
    "dg_live_stats",
    "dg_matchups",
    "dg_outrights",
    "dg_pre_tournament",
    "dg_dfs_projections",
    "dg_skill_ratings",
)
PTD_EXTRA_FILES = ("fantasy_points", "player_info", "dk_salaries")

OUTPUTS = (
    "live-leaderboard.csv",
    "tournament-stats.csv",
    "matchup-bets.csv",
    "cheat-sheet-sportsbooks.csv",
    "pga-slates-data.csv",
    "hole-by-hole-detail.csv",
    "tournament-scorecard.csv",
    "holes.csv",
)

USER_AGENT = "925Sports-golf-live-feeds/1.0"


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def http_get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def get_json(url: str, timeout: int = 60) -> Any:
    return json.loads(http_get(url, timeout=timeout).decode("utf-8"))


def parse_csv_text(text: str) -> List[Dict[str, str]]:
    if text.startswith("\ufeff"):
        text = text[1:]
    head = text[:512].lstrip().lower()
    if head.startswith("<!doctype") or head.startswith("<html"):
        raise ValueError("response is HTML, not CSV")
    return [dict(r) for r in csv.DictReader(io.StringIO(text))]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def s(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def fnum(v: Any) -> Optional[float]:
    if v is None:
        return None
    t = str(v).strip().replace(",", "").replace("%", "").replace("$", "")
    if t in ("", "-", "—", "#N/A", "N/A"):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def fmt_num(v: Optional[float], places: int = 2) -> str:
    if v is None:
        return ""
    if abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    return f"{v:.{places}f}".rstrip("0").rstrip(".")


def norm_name(name: Any) -> str:
    """Canonical 'first last' key, accents/suffixes removed. Mirrors index.html normalizeName."""
    if not name:
        return ""
    t = unicodedata.normalize("NFD", str(name).lower())
    t = "".join(ch for ch in t if unicodedata.category(ch) != "Mn")
    t = re.sub(r"[^a-z0-9\s,]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if "," in t:
        parts = [p.strip() for p in t.split(",") if p.strip()]
        if len(parts) >= 2:
            t = f"{' '.join(parts[1:])} {parts[0]}"
    t = re.sub(r"\b(jr|sr|ii|iii|iv|2nd|3rd|junior|senior)\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def first_last(name: Any) -> str:
    """'Scheffler, Scottie' -> 'Scottie Scheffler'."""
    t = s(name)
    if "," in t:
        last, _, first = t.partition(",")
        return f"{first.strip()} {last.strip()}".strip()
    return t


def norm_event(name: Any) -> str:
    t = unicodedata.normalize("NFD", str(name or "").lower())
    t = "".join(ch for ch in t if unicodedata.category(ch) != "Mn")
    t = re.sub(r"[^a-z0-9]+", " ", t)
    stop = {"the", "presented", "by", "pres", "in", "of", "tournament", "championship"}
    return " ".join(w for w in t.split() if w not in stop)


def same_event(a: Any, b: Any) -> bool:
    na, nb = norm_event(a), norm_event(b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    wa, wb = set(na.split()), set(nb.split())
    return len(wa & wb) >= max(1, min(len(wa), len(wb)) - 1) and len(wa & wb) >= 2


def american_to_prob(v: Any) -> Optional[float]:
    a = fnum(v)
    if a is None or a == 0 or -100 < a < 100:
        return None
    return 100.0 / (a + 100.0) if a > 0 else (-a) / (-a + 100.0)


def american_to_decimal(v: Any) -> Optional[float]:
    a = fnum(v)
    if a is None or a == 0 or -100 < a < 100:
        return None
    return 1.0 + (a / 100.0 if a > 0 else 100.0 / -a)


def prob_to_american(p: Optional[float]) -> Optional[float]:
    if p is None or p <= 0 or p >= 1:
        return None
    return -100.0 * p / (1.0 - p) if p >= 0.5 else 100.0 * (1.0 - p) / p


def fmt_american(a: Optional[float]) -> str:
    if a is None:
        return ""
    n = int(round(a))
    return f"+{n}" if n > 0 else str(n)


def american_to_fractional(v: Any) -> str:
    """American odds -> 'to 1' fractional, the format the cheat sheet stores for OUTRIGHT."""
    a = fnum(v)
    if a is None or a == 0 or -100 < a < 100:
        return ""
    frac = a / 100.0 if a > 0 else 100.0 / -a
    return fmt_num(round(frac, 2), 2)


def fmt_pct(v: Optional[float], places: int = 2) -> str:
    return "" if v is None else f"{v * 100:.{places}f}%"


def to_par_str(diff: Optional[float]) -> str:
    if diff is None:
        return ""
    d = int(round(diff))
    if d == 0:
        return "E"
    return f"+{d}" if d > 0 else str(d)


def score_type(strokes: int, par: int) -> str:
    d = strokes - par
    if d <= -2:
        return "Eagle"
    if d == -1:
        return "Birdie"
    if d == 0:
        return "Par"
    if d == 1:
        return "Bogey"
    if d == 2:
        return "Double Bogey"
    if d == 3:
        return "Triple Bogey"
    return "Other"


def rank_desc(values: Dict[str, Optional[float]], higher_better: bool = True) -> Dict[str, int]:
    items = [(k, v) for k, v in values.items() if v is not None]
    items.sort(key=lambda kv: kv[1], reverse=higher_better)
    ranks: Dict[str, int] = {}
    prev = None
    rank = 0
    for i, (k, v) in enumerate(items, start=1):
        if prev is None or v != prev:
            rank = i
            prev = v
        ranks[k] = rank
    return ranks


def now_local_str() -> str:
    return datetime.now().strftime("%m/%d/%Y, %I:%M:%S %p").replace(" 0", " ")


# ---------------------------------------------------------------------------
# CSV writing with preservation
# ---------------------------------------------------------------------------

def read_header(path: Path) -> List[List[str]]:
    """Return the preamble rows of an existing CSV up to and including its header row."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    return rows


def write_csv_rows(path: Path, rows: Sequence[Sequence[Any]]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\r\n")
        for r in rows:
            w.writerow(["" if v is None else v for v in r])
    os.replace(tmp, path)


def dicts_to_rows(header: Sequence[str], dicts: Iterable[Dict[str, Any]]) -> List[List[Any]]:
    return [[d.get(h, "") for h in header] for d in dicts]


# ---------------------------------------------------------------------------
# Data Golf loading
# ---------------------------------------------------------------------------

def _dg_url(path: str, key: str, **params: Any) -> str:
    q = {k: v for k, v in params.items() if v is not None}
    q["file_format"] = "json"
    q["key"] = key
    return f"{DG_BASE}{path}?{urllib.parse.urlencode(q)}"


def _stringify_row(row: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, v in row.items():
        if isinstance(v, (dict, list)):
            out[k] = json.dumps(v)
        elif v is None:
            out[k] = ""
        else:
            out[k] = str(v)
    return out


def _list_from(payload: Any, keys: Sequence[str]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)], {}
    if not isinstance(payload, dict):
        return [], {}
    meta = {k: v for k, v in payload.items() if not isinstance(v, (list, dict))}
    for k in keys:
        if isinstance(payload.get(k), list):
            return [x for x in payload[k] if isinstance(x, dict)], meta
    return [], meta


class DataGolfAPI:
    """Direct Data Golf access that returns rows shaped like pga-tour-data's dg_*.csv."""

    def __init__(self, key: str, tour: str = "pga", getter: Callable[[str], Any] = get_json):
        self.key = key
        self.tour = tour
        self.get = getter

    def dg_in_play(self) -> List[Dict[str, str]]:
        p = self.get(_dg_url("/preds/in-play", self.key, tour=self.tour, dead_heat="no", odds_format="percent"))
        rows, meta = _list_from(p, ("data", "players", "preds"))
        info = p.get("info", {}) if isinstance(p, dict) else {}
        info = info if isinstance(info, dict) else {}
        out = []
        for r in rows:
            item = {
                "tour": self.tour,
                "event_name": info.get("event_name", meta.get("event_name", "")),
                "current_round": info.get("current_round", ""),
                "last_updated": info.get("last_update", meta.get("last_updated", "")),
            }
            item.update(r)
            out.append(_stringify_row(item))
        return out

    def dg_field(self) -> List[Dict[str, str]]:
        out = []
        for t in (self.tour, "upcoming_pga") if self.tour == "pga" else (self.tour,):
            try:
                p = self.get(_dg_url("/field-updates", self.key, tour=t))
            except Exception:
                if t == "upcoming_pga":
                    continue
                raise
            rows, meta = _list_from(p, ("field", "players"))
            for r in rows:
                item = {
                    "tour": t,
                    "event_name": meta.get("event_name", ""),
                    "course_name": meta.get("course", meta.get("course_name", "")),
                    "date_start": meta.get("date_start", ""),
                    "current_round": meta.get("current_round", ""),
                    "last_updated": meta.get("last_updated", ""),
                }
                item.update(r)
                out.append(_stringify_row(item))
        return out

    def dg_live_stats(self) -> List[Dict[str, str]]:
        p = self.get(_dg_url(
            "/preds/live-tournament-stats", self.key,
            stats="sg_putt,sg_arg,sg_app,sg_ott,sg_t2g,sg_bs,sg_total,distance,accuracy,gir,prox_fw,prox_rgh,scrambling",
            round="event_avg", display="value"))
        rows, meta = _list_from(p, ("live_stats", "players", "data"))
        out = []
        for r in rows:
            item = {k: meta.get(k, "") for k in ("event_name", "course_name", "last_updated", "stat_round")}
            item.update(r)
            out.append(_stringify_row(item))
        return out

    def dg_matchups(self) -> List[Dict[str, str]]:
        out = []
        for market in ("tournament_matchups", "round_matchups", "3_balls"):
            try:
                p = self.get(_dg_url("/betting-tools/matchups", self.key, tour=self.tour, market=market, odds_format="american"))
            except Exception as exc:  # market not offered this week
                print(f"  [warn] Data Golf matchups {market}: {exc}")
                continue
            rows, meta = _list_from(p, ("match_list", "matchups"))
            for r in rows:
                item: Dict[str, Any] = {
                    "tour": self.tour,
                    "event_name": meta.get("event_name", ""),
                    "market": meta.get("market", market),
                    "last_updated": meta.get("last_updated", ""),
                }
                for k, v in r.items():
                    if k == "odds" and isinstance(v, dict):
                        for book, bo in v.items():
                            if isinstance(bo, dict):
                                for slot, val in bo.items():
                                    item[f"{book}_{slot}"] = val
                            else:
                                item[f"odds_{book}"] = bo
                    else:
                        item[k] = v
                out.append(_stringify_row(item))
        return out

    def dg_outrights(self) -> List[Dict[str, str]]:
        out = []
        for market in ("win", "top_5", "top_10", "top_20", "make_cut", "frl"):
            try:
                p = self.get(_dg_url("/betting-tools/outrights", self.key, tour=self.tour, market=market, odds_format="american"))
            except Exception as exc:
                print(f"  [warn] Data Golf outrights {market}: {exc}")
                continue
            rows, meta = _list_from(p, ("odds", "players"))
            for r in rows:
                item: Dict[str, Any] = {
                    "tour": self.tour,
                    "event_name": meta.get("event_name", ""),
                    "market": meta.get("market", market),
                    "last_updated": meta.get("last_updated", ""),
                }
                for k, v in r.items():
                    if k == "datagolf" and isinstance(v, dict):
                        item["dg_baseline"] = v.get("baseline", "")
                        item["dg_baseline_history_fit"] = v.get("baseline_history_fit", "")
                    else:
                        item[k] = v
                out.append(_stringify_row(item))
        return out

    def dg_pre_tournament(self) -> List[Dict[str, str]]:
        p = self.get(_dg_url("/preds/pre-tournament", self.key, tour=self.tour, dead_heat="yes", odds_format="percent"))
        if not isinstance(p, dict):
            return []
        bhf = p.get("baseline_history_fit") if isinstance(p.get("baseline_history_fit"), list) else []
        base = p.get("baseline") if isinstance(p.get("baseline"), list) else []
        base_by = {str(r.get("dg_id") or r.get("player_name") or ""): r for r in base if isinstance(r, dict)}
        out = []
        for r in (bhf or base):
            if not isinstance(r, dict):
                continue
            item: Dict[str, Any] = {
                "tour": self.tour,
                "event_name": p.get("event_name", ""),
                "last_updated": p.get("last_updated", ""),
            }
            item.update(r)
            b = base_by.get(str(r.get("dg_id") or r.get("player_name") or ""))
            if bhf and b:
                for m in ("win", "top_5", "top_10", "top_20", "make_cut"):
                    if m in b:
                        item[f"baseline_{m}"] = b[m]
            out.append(_stringify_row(item))
        return out

    def dg_dfs_projections(self) -> List[Dict[str, str]]:
        p = self.get(_dg_url("/preds/fantasy-projection-defaults", self.key, tour=self.tour, site="draftkings", slate="main"))
        rows, meta = _list_from(p, ("projections", "players"))
        out = []
        for r in rows:
            item = {
                "tour": self.tour,
                "event_name": meta.get("event_name", ""),
                "site": meta.get("site", "draftkings"),
                "slate": meta.get("slate", "main"),
                "last_updated": meta.get("last_updated", ""),
            }
            item.update(r)
            out.append(_stringify_row(item))
        return out

    def dg_skill_ratings(self) -> List[Dict[str, str]]:
        p = self.get(_dg_url("/preds/skill-ratings", self.key, display="value"))
        rows, _ = _list_from(p, ("players", "rankings"))
        return [_stringify_row(r) for r in rows]


def load_sources(
    api_key: Optional[str],
    raw_base: str = RAW_PTD,
    fetch_text: Optional[Callable[[str], str]] = None,
    api_getter: Optional[Callable[[str], Any]] = None,
) -> Tuple[Dict[str, List[Dict[str, str]]], Dict[str, str]]:
    """Load DG tables (direct API when keyed, else/fallback the pga-tour-data mirror) + pga-tour-data extras."""
    fetch_text = fetch_text or (lambda u: http_get(u).decode("utf-8-sig"))
    data: Dict[str, List[Dict[str, str]]] = {}
    origin: Dict[str, str] = {}

    def mirror(name: str) -> List[Dict[str, str]]:
        return parse_csv_text(fetch_text(f"{raw_base}{name}.csv"))

    api = DataGolfAPI(api_key, getter=api_getter or get_json) if api_key else None
    for name in DG_FILES:
        rows: List[Dict[str, str]] = []
        if api is not None:
            try:
                rows = getattr(api, name)()
                if rows:
                    origin[name] = "datagolf-api"
            except Exception as exc:
                print(f"  [warn] direct Data Golf fetch for {name} failed ({exc}); using pga-tour-data mirror")
                rows = []
        if not rows:
            try:
                rows = mirror(name)
                origin[name] = "pga-tour-data-mirror"
            except Exception as exc:
                print(f"  [warn] could not load {name}: {exc}")
                rows = []
                origin[name] = "unavailable"
        data[name] = rows
    for name in PTD_EXTRA_FILES:
        try:
            data[name] = mirror(name)
            origin[name] = "pga-tour-data-mirror"
        except Exception as exc:
            print(f"  [warn] could not load {name}: {exc}")
            data[name] = []
            origin[name] = "unavailable"
    return data, origin


# ---------------------------------------------------------------------------
# ESPN loading
# ---------------------------------------------------------------------------

def load_espn(event_hint: str = "", getter: Callable[[str], Any] = get_json) -> Optional[Dict[str, Any]]:
    """Return {'event': ..., 'courses': [...]} for the ESPN event matching event_hint (or the current one)."""
    try:
        sb = getter(ESPN_SCOREBOARD)
    except Exception as exc:
        print(f"  [warn] ESPN scoreboard unavailable: {exc}")
        return None
    events = sb.get("events") or []
    chosen = None
    if event_hint:
        for e in events:
            if same_event(e.get("name"), event_hint):
                chosen = e
                break
        if chosen is None:
            # Look through the season calendar for the matching event.
            cal = ((sb.get("leagues") or [{}])[0].get("calendar") or [])
            for c in cal:
                if same_event(c.get("label"), event_hint) and c.get("id"):
                    try:
                        sb2 = getter(f"{ESPN_SCOREBOARD}?event={c['id']}")
                        for e in sb2.get("events") or []:
                            if str(e.get("id")) == str(c["id"]):
                                chosen = e
                                break
                    except Exception as exc:
                        print(f"  [warn] ESPN event {c.get('id')} unavailable: {exc}")
                if chosen:
                    break
    if chosen is None and events and not event_hint:
        chosen = events[0]
    if chosen is None:
        return None
    courses: List[Dict[str, Any]] = []
    try:
        core = getter(ESPN_CORE_EVENT.format(event_id=chosen.get("id")))
        courses = core.get("courses") or []
    except Exception as exc:
        print(f"  [warn] ESPN course data unavailable: {exc}")
    return {"event": chosen, "courses": courses}


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

def current_event_name(data: Dict[str, List[Dict[str, str]]]) -> str:
    for name in ("dg_in_play", "dg_field", "dg_live_stats"):
        for r in data.get(name) or []:
            if r.get("event_name"):
                return r["event_name"]
    return ""


def field_index(data: Dict[str, List[Dict[str, str]]], event: str) -> Dict[str, Dict[str, str]]:
    idx: Dict[str, Dict[str, str]] = {}
    rows = data.get("dg_field") or []
    primary = [r for r in rows if r.get("tour", "pga") == "pga"] or rows
    for r in primary:
        if event and r.get("event_name") and not same_event(r.get("event_name"), event):
            continue
        if r.get("dg_id"):
            idx[str(r["dg_id"])] = r
        idx.setdefault("name:" + norm_name(r.get("player_name")), r)
    return idx


def tee_info(field_row: Optional[Dict[str, str]], rnd: Any) -> Optional[Dict[str, Any]]:
    if not field_row:
        return None
    try:
        tts = json.loads(field_row.get("teetimes") or "[]")
    except Exception:
        return None
    try:
        rn = int(float(rnd))
    except Exception:
        return None
    for t in tts if isinstance(tts, list) else []:
        if isinstance(t, dict) and str(t.get("round_num")) == str(rn):
            return t
    return None


def fmt_teetime(tt: str) -> str:
    m = re.search(r"(\d{1,2}):(\d{2})", tt or "")
    if not m:
        return s(tt)
    h, mi = int(m.group(1)), m.group(2)
    ap = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12}:{mi} {ap}"


def build_live_leaderboard(data, header: List[str]) -> List[Dict[str, Any]]:
    rows = data.get("dg_in_play") or []
    if not rows:
        return []
    event = rows[0].get("event_name", "")
    fidx = field_index(data, event)
    out = []
    for r in rows:
        if not r.get("player_name"):
            continue
        f = fidx.get(str(r.get("dg_id"))) or fidx.get("name:" + norm_name(r.get("player_name")))
        pos = s(r.get("current_pos"))
        thru = s(r.get("thru"))
        if thru == "0" and pos.upper() in ("WD", "DQ", "CUT", "MDF"):
            thru = ""
        def pct(v):
            x = fnum(v)
            return "" if x is None else fmt_num(x, 4)
        out.append({
            "Event Name": s(r.get("event_name")),
            "Last Update": s(r.get("last_updated")),
            "Current Round": s(r.get("current_round")),
            "Dead Heat Rules": "no",
            "Player Name": s(r.get("player_name")),
            "DG ID": s(r.get("dg_id")),
            "Player Num": s((f or {}).get("player_num")),
            "Country": s(r.get("country")),
            "Current Pos": pos,
            "Current Score": s(r.get("current_score")),
            "Today": s(r.get("today")),
            "Thru": thru,
            "Round": s(r.get("round")),
            "End Hole": s(r.get("end_hole")),
            "Make Cut": pct(r.get("make_cut")),
            "Win %": pct(r.get("win")),
            "Top 5 %": pct(r.get("top_5")),
            "Top 20 %": pct(r.get("top_20")),
        })
    return out


BOOK_COLS = {
    "betmgm": "BETMGM", "draftkings": "DRAFTKINGS", "fanduel": "FANDUEL", "bet365": " BET365",
    "pointsbet": "POINTSBET", "betfair": "BETFAIR", "betonline": "BETONLINE", "williamhill": "WILLIAMHILL",
    "betway": "BETWAY", "bovada": "BOVADA", "circa": "CIRCA", "pinnacle": "PINNACLE", "skybet": "SKYBET",
    "unibet": "UNIBET", "caesars": "CAESARS",
}
MARKET_LABEL = {
    "win": "OUTRIGHT", "top_5": "TOP 5", "top_10": "TOP 10", "top_20": "TOP 20",
    "make_cut": "MADE CUT", "mc": "MADE CUT", "frl": "FRL",
}
MODEL_FIELD = {"win": "win", "top_5": "top_5", "top_10": "top_10", "top_20": "top_20", "make_cut": "make_cut", "mc": "make_cut"}


def headshot_index(data) -> Dict[str, str]:
    idx = {}
    for r in data.get("player_info") or []:
        n = norm_name(r.get("Player's Name"))
        link = s(r.get("Headshot Link"))
        if n and link:
            idx[n] = link
    return idx


def build_cheat_sheet(data, header: List[str]) -> List[Dict[str, Any]]:
    odds = data.get("dg_outrights") or []
    if not odds:
        return []
    event = odds[0].get("event_name", "")
    fidx = field_index(data, event)
    hs = headshot_index(data)
    pre = {}
    for r in data.get("dg_pre_tournament") or []:
        if event and r.get("event_name") and not same_event(r.get("event_name"), event):
            continue
        pre[str(r.get("dg_id"))] = r
        pre.setdefault("name:" + norm_name(r.get("player_name")), r)
    course = ""
    for r in data.get("dg_field") or []:
        if r.get("course_name") and (not event or same_event(r.get("event_name"), event)):
            course = r["course_name"]
            break

    grouped: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    for r in odds:
        label = MARKET_LABEL.get(s(r.get("market")).lower())
        if label and r.get("player_name"):
            grouped[label].append(r)

    out: List[Dict[str, Any]] = []
    order = ["OUTRIGHT", "TOP 5", "TOP 10", "TOP 20", "MADE CUT", "FRL"]
    for label in order:
        mrows = grouped.get(label) or []
        if not mrows:
            continue
        market_key = next(k for k, v in MARKET_LABEL.items() if v == label)
        built = []
        for r in mrows:
            dg_id = str(r.get("dg_id") or "")
            name = first_last(r.get("player_name"))
            row: Dict[str, Any] = {"PLAYER": name, "BET TYPE": label, "Course": course}
            probs = []
            best = None  # (decimal, book, raw)
            for src, col in BOOK_COLS.items():
                if col not in header:
                    continue
                raw = s(r.get(src))
                dec = american_to_decimal(raw)
                if dec is None:
                    row[col] = "0" if col in header else ""
                    continue
                row[col] = american_to_fractional(raw) if label == "OUTRIGHT" else fmt_american(fnum(raw))
                probs.append(1.0 / dec)
                if best is None or dec > best[0]:
                    best = (dec, col, raw)
            p = pre.get(dg_id) or pre.get("name:" + norm_name(r.get("player_name"))) or {}
            model = fnum(p.get(MODEL_FIELD.get(market_key, ""), None)) if market_key in MODEL_FIELD else None
            if model is None:
                base = r.get("dg_baseline_history_fit") or r.get("dg_baseline")
                model = american_to_prob(base)
            avg_imp = sum(probs) / len(probs) if probs else None
            if probs:
                avg_dec = len(probs) / sum(probs)
                if label == "OUTRIGHT":
                    row["AVERAGE"] = fmt_num(round(avg_dec - 1, 2), 2)
                else:
                    row["AVERAGE"] = fmt_american(prob_to_american(1.0 / avg_dec))
                row["% ODDS AVERAGE"] = fmt_num(avg_imp, 4)
            if best:
                row["Best Odds Number"] = american_to_fractional(best[2]) if label == "OUTRIGHT" else fmt_american(fnum(best[2]))
                row["Best Odds Sportsbook"] = best[1]
                shown = row["Best Odds Number"]
                row["Best Odds"] = f"{best[1]} ({shown}/1)" if label == "OUTRIGHT" else f"{best[1].strip()} ({shown})"
            if model is not None:
                row["925 Odds"] = fmt_num(model, 4)
                if best:
                    row["Edge"] = fmt_num(model - (1.0 / best[0]), 4)
                    row["925 - VEGAS"] = fmt_num((model - (1.0 / best[0])) * 100, 2)
            f = fidx.get(dg_id) or fidx.get("name:" + norm_name(r.get("player_name")))
            ti = tee_info(f, (f or {}).get("current_round") or 1)
            if ti:
                row["EARLY/LATE"] = {"early": "EARLY", "late": "LATE"}.get(s(ti.get("wave")).lower(), "")
                row["TEE TIME"] = fmt_teetime(s(ti.get("teetime")))
            row["Headshot"] = hs.get(norm_name(name), "")
            row["_model"] = model
            built.append(row)
        ranks = rank_desc({str(i): b.get("_model") for i, b in enumerate(built)})
        for i, b in enumerate(built):
            if str(i) in ranks:
                b["MODEL"] = ranks[str(i)]
                b["RANK"] = ranks[str(i)]
            b.pop("_model", None)
        built.sort(key=lambda b: (int(b["MODEL"]) if str(b.get("MODEL", "")).isdigit() else 9999, b["PLAYER"]))
        out.extend(built)
    return out


MATCHUP_BOOKS = [
    "draftkings", "fanduel", "betmgm", "caesars", "bet365", "pointsbet", "betonline", "bovada",
    "pinnacle", "unibet", "betcris", "williamhill", "betway", "betfair", "skybet",
]
MATCHUP_LABEL = {"round_matchups": "ROUND", "tournament_matchups": "TOURNAMENT", "3_balls": "3 BALL"}


def build_matchups(data, header: List[str]) -> List[Dict[str, Any]]:
    rows = data.get("dg_matchups") or []
    out: List[Dict[str, Any]] = []
    for r in rows:
        market = s(r.get("market")).lower()
        label = MATCHUP_LABEL.get(market, market.upper())
        if market == "3_balls":
            players = [(s(r.get(f"p{i}_player_name")), str(r.get(f"p{i}_dg_id") or "")) for i in (1, 2, 3)]
            players = [p for p in players if p[0]]
            if len(players) < 3:
                continue
            books = [b for b in MATCHUP_BOOKS if any(s(r.get(f"{b}_p{i}")) for i in (1, 2, 3))]
            for i in range(3):
                a = players[i]
                b = players[(i + 1) % 3]
                for book in books:
                    oa, ob = s(r.get(f"{book}_p{i + 1}")), s(r.get(f"{book}_p{(i + 1) % 3 + 1}"))
                    if not oa and not ob:
                        continue
                    out.append(_matchup_row(a[0], b[0], book, oa, ob,
                                            s(r.get(f"datagolf_p{i + 1}")), s(r.get(f"datagolf_p{(i + 1) % 3 + 1}")), label))
            continue
        p1, p2 = s(r.get("p1_player_name")), s(r.get("p2_player_name"))
        if not p1 or not p2:
            continue
        for book in MATCHUP_BOOKS:
            o1, o2 = s(r.get(f"{book}_p1")), s(r.get(f"{book}_p2"))
            if not o1 and not o2:
                continue
            out.append(_matchup_row(p1, p2, book, o1, o2, s(r.get("datagolf_p1")), s(r.get("datagolf_p2")), label))
    return out


def _matchup_row(p1, p2, book, o1, o2, dg1, dg2, label) -> Dict[str, Any]:
    n1, n2 = first_last(p1), first_last(p2)
    b = book.upper()
    i1, i2 = american_to_prob(o1), american_to_prob(o2)
    v1 = v2 = None
    if i1 is not None and i2 is not None and (i1 + i2) > 0:
        v1, v2 = i1 / (i1 + i2), i2 / (i1 + i2)
    elif i1 is not None:
        v1 = i1
    elif i2 is not None:
        v2 = i2
    m1, m2 = american_to_prob(dg1), american_to_prob(dg2)
    if m1 is not None and m2 is not None and (m1 + m2) > 0:
        m1, m2 = m1 / (m1 + m2), m2 / (m1 + m2)
    e1 = (m1 - v1) if (m1 is not None and v1 is not None) else None
    e2 = (m2 - v2) if (m2 is not None and v2 is not None) else None
    pick1 = (e1 or 0) >= (e2 or 0)
    proj = max([e for e in (e1, e2) if e is not None], default=None)
    d1, d2 = american_to_decimal(o1), american_to_decimal(o2)
    tag = "WINNER" if pick1 else "LOSER"
    return {
        "ID": f"{n1} - {tag} - {n2}",
        "PLAYER 1": n1,
        "PLAYER 2": n2,
        "BET": f"{n1} - VS - {n2}",
        "SPORTSBOOK": b,
        "PLAYER 1 ODDS": fmt_num(fnum(o1), 2) if fnum(o1) is not None else "",
        "PLAYER 2 ODDS": fmt_num(fnum(o2), 2) if fnum(o2) is not None else "",
        "PLAYER 1 DECIMAL": fmt_num(d1, 4),
        "PLAYER 2 DECIMAL": fmt_num(d2, 4),
        "PLAYER 1 VEGAS ODDS": fmt_num(v1, 6),
        "PLAYER 2 VEGAS ODDS": fmt_num(v2, 6),
        "PLAYER 1 AVERAGE ODDS": fmt_num(v1, 6),
        "PLAYER 2 AVERAGE": fmt_num(v2, 6),
        "PLAYER 1 WIN %": fmt_num(m1, 6),
        "PLAYER 2 WIN %": fmt_num(m2, 6),
        "PROJECTED EDGE": fmt_pct(proj),
        "PLAYER 1 EDGE": fmt_pct(e1),
        "PLAYER 2 EDGE": fmt_pct(e2),
        "SPORTSBOOK TAG": tag,
        "EDGE CALC": fmt_pct(proj),
        "AVERAGE SPORTSBOOK TAG": "LOSER" if pick1 else "WINNER",
        "EDGE": fmt_pct(abs(proj)) if proj is not None else "",
        "NINETOFIVE TAG": tag,
        "CORRELATED BETS": "1" if (e1 or 0) > 0 and (e2 or 0) > 0 else "0",
        "SPORTSBOOK EDGE": fmt_pct(e1 if pick1 else e2),
        "BET TYPE": label,
        "NINETOFIVE BET TAG": tag,
        "NINETOFIVE BET": f"{n1 if pick1 else n2} - {tag} - {n2 if pick1 else n1}",
    }


def build_tournament_stats(data, header: List[str]) -> List[Dict[str, Any]]:
    live = data.get("dg_in_play") or []
    if not live:
        return []
    event = live[0].get("event_name", "")
    fidx = field_index(data, event)
    hs = headshot_index(data)

    def by_id(rows, require_event=True):
        idx = {}
        for r in rows:
            if require_event and event and r.get("event_name") and not same_event(r.get("event_name"), event):
                continue
            if r.get("dg_id"):
                idx[str(r["dg_id"])] = r
            idx.setdefault("name:" + norm_name(r.get("player_name")), r)
        return idx

    stats = by_id(data.get("dg_live_stats") or [])
    pre = by_id(data.get("dg_pre_tournament") or [])
    dfs = by_id(data.get("dg_dfs_projections") or [])
    skill = by_id(data.get("dg_skill_ratings") or [], require_event=False)
    win_odds: Dict[str, Dict[str, str]] = {}
    top10_odds: Dict[str, Dict[str, str]] = {}
    for r in data.get("dg_outrights") or []:
        if event and r.get("event_name") and not same_event(r.get("event_name"), event):
            continue
        tgt = win_odds if s(r.get("market")).lower() == "win" else top10_odds if s(r.get("market")).lower() == "top_10" else None
        if tgt is None:
            continue
        tgt[str(r.get("dg_id"))] = r
        tgt.setdefault("name:" + norm_name(r.get("player_name")), r)

    def look(idx, r):
        return idx.get(str(r.get("dg_id"))) or idx.get("name:" + norm_name(r.get("player_name"))) or {}

    cur_round = s(live[0].get("current_round")) or "1"
    course = ""
    for r in data.get("dg_field") or []:
        if r.get("course_name") and (not event or same_event(r.get("event_name"), event)):
            course = r["course_name"]
            break

    built: List[Dict[str, Any]] = []
    for r in live:
        if not r.get("player_name"):
            continue
        key = str(r.get("dg_id") or norm_name(r.get("player_name")))
        name = first_last(r.get("player_name"))
        f = fidx.get(str(r.get("dg_id"))) or fidx.get("name:" + norm_name(r.get("player_name"))) or {}
        st, pr, df, sk = look(stats, r), look(pre, r), look(dfs, r), look(skill, r)
        wo, to = look(win_odds, r), look(top10_odds, r)
        try:
            rnd_for_tee = int(float(r.get("round") or cur_round))
        except ValueError:
            rnd_for_tee = 1
        ti = tee_info(f, rnd_for_tee) or tee_info(f, cur_round)
        tee = fmt_teetime(s(ti.get("teetime"))) if ti else ""
        wave = s(ti.get("wave")).lower() if ti else ""

        book_probs = []
        best_dec = None
        best_amer = None
        for bk in BOOK_COLS:
            a = wo.get(bk)
            d = american_to_decimal(a)
            if d is not None:
                book_probs.append(1 / d)
                if best_dec is None or d > best_dec:
                    best_dec, best_amer = d, fnum(a)
        vegas_imp = (sum(book_probs) / len(book_probs)) if book_probs else None
        t10_probs = [1 / d for d in (american_to_decimal(to.get(bk)) for bk in BOOK_COLS) if d is not None]
        vegas_t10 = (sum(t10_probs) / len(t10_probs)) if t10_probs else None
        model_win = fnum(r.get("win"))
        pre_win = fnum(pr.get("win"))
        model_t10 = fnum(r.get("top_10"))
        salary = fnum(df.get("salary"))
        own = fnum(df.get("proj_ownership"))
        thru = s(r.get("thru"))
        pos = s(r.get("current_pos"))
        if thru == "0" and pos.upper() in ("WD", "DQ", "CUT", "MDF"):
            thru = ""

        row: Dict[str, Any] = {
            "PLAYER": name,
            "SALARY": fmt_num(salary, 0),
            "Score": s(r.get("current_score")),
            "THRU": thru,
            "Holes": thru,
            "% Owned": fmt_num(own, 2),
            "CURRENT PLACE": pos,
            "ODDS": fmt_num(best_dec - 1, 2) if best_dec else "",
            "VEGAS % ODDS": fmt_pct(1 / best_dec) if best_dec else "",
            "925 ODDS %": fmt_pct(model_win),
            "Tee Time": tee,
            "TEE TIME (LOCAL)": tee,
            "AM OR PM": {"early": "AM", "late": "PM"}.get(wave, ""),
            "PRE-TOURNAMENT ODDS": fmt_num((1 / pre_win) - 1, 2) if pre_win else "",
            "WIN %": fmt_num(model_win, 4),
            "VEGAS WIN %": fmt_num(vegas_imp * 100, 4) if vegas_imp is not None else "",
            "925 WIN %": fmt_num(model_win * 100, 4) if model_win is not None else "",
            "WIN DIFFERENCE": fmt_num((model_win - vegas_imp) * 100, 4) if (model_win is not None and vegas_imp is not None) else "",
            "TOP 10 %": fmt_num(model_t10, 4),
            "VEGAS TOP 10 %": fmt_num(vegas_t10 * 100, 2) if vegas_t10 is not None else "",
            "925 TOP 10 %": fmt_num(model_t10 * 100, 4) if model_t10 is not None else "",
            "TOP 10 DIFFERENCE": fmt_num((model_t10 - vegas_t10) * 100, 4) if (model_t10 is not None and vegas_t10 is not None) else "",
            "Win %": fmt_num(model_win, 4),
            "Top 5 %": fmt_num(fnum(r.get("top_5")), 4),
            "Top 20 %": fmt_num(fnum(r.get("top_20")), 4),
            "Make Cut %": fmt_num(fnum(r.get("make_cut")), 4),
            "LIVE ACCURACY": fmt_num(fnum(st.get("accuracy")), 3),
            "LIVEDISTANCE": fmt_num(fnum(st.get("distance")), 1),
            "LIVE GIR": fmt_num(fnum(st.get("gir")), 3),
            "LIVE SG TOTAL": fmt_num(fnum(st.get("sg_total")), 3),
            "LIVE SG OT": fmt_num(fnum(st.get("sg_ott")), 3),
            "LIVE SGT2G": fmt_num(fnum(st.get("sg_t2g")), 3),
            "LIVE SG AP": fmt_num(fnum(st.get("sg_app")), 3),
            "LIVE SG ARG": fmt_num(fnum(st.get("sg_arg")), 3),
            "LIVE SG PUTT": fmt_num(fnum(st.get("sg_putt")), 3),
            "LIVE FAIRWAYS HIT": fmt_num(fnum(st.get("accuracy")), 3),
            "LIVE GIRS HIT": fmt_num(fnum(st.get("gir")), 3),
            "Strokes Gained Total #": fmt_num(fnum(sk.get("sg_total")), 3),
            "Strokes Gained Off the Tee #": fmt_num(fnum(sk.get("sg_ott")), 3),
            "Strokes Gained Putting #": fmt_num(fnum(sk.get("sg_putt")), 3),
            "Strokes Gained Around the Green #": fmt_num(fnum(sk.get("sg_arg")), 3),
            "Strokes Gained Approach #": fmt_num(fnum(sk.get("sg_app")), 3),
            "Greens in Regulation": "",
            "Fairway Hit %": fmt_num(fnum(sk.get("driving_acc")), 3),
            "ROUND": cur_round,
            "TOURNAMENT": event,
            "COURSE": course or s(st.get("course_name")),
            "SCORE TO PAR": s(r.get("current_score")),
            "HEADSHOT": hs.get(norm_name(name), ""),
            "_key": key,
            "_model_win": model_win,
            "_pre_win": pre_win,
            "_salary": salary,
            "_own": own,
            "_sg_live": fnum(st.get("sg_total")),
        }
        ott, app, arg = fnum(sk.get("sg_ott")), fnum(sk.get("sg_app")), fnum(sk.get("sg_arg"))
        if None not in (ott, app, arg):
            row["Strokes Gained Tee to Green #"] = fmt_num(ott + app + arg, 3)
        for i in (1, 2, 3, 4):
            row[f"_r{i}"] = fnum(r.get(f"R{i}"))
        built.append(row)

    keys = [b["_key"] for b in built]
    def ranks_for(field, higher=True):
        return rank_desc({b["_key"]: b.get(field) for b in built}, higher)

    model_rank = ranks_for("_model_win")
    pre_rank = ranks_for("_pre_win")
    sal_rank = ranks_for("_salary")
    own_rank = ranks_for("_own")
    sg_live_rank = ranks_for("_sg_live")
    live_rank_cols = {
        "LIVE SG TOTAL RK": "LIVE SG TOTAL", "LIVE SG OT RK": "LIVE SG OT", "LIVE SGT2G RK": "LIVE SGT2G",
        "LIVE SG AP RK": "LIVE SG AP", "LIVE SG ARG RK": "LIVE SG ARG", "LIVE SG PUTT RK": "LIVE SG PUTT",
        "LIVE ACCURACY RK": "LIVE ACCURACY", "LIVE DISTANCE RK": "LIVEDISTANCE", "LIVE GIR RK": "LIVE GIR",
        "LIVE FAIRWAYS HIT RK": "LIVE FAIRWAYS HIT",
    }
    live_ranks = {dst: rank_desc({b["_key"]: fnum(b.get(src)) for b in built}) for dst, src in live_rank_cols.items()}
    season_rank_cols = {
        "SG TTL RK": "Strokes Gained Total #", "SG OT RK": "Strokes Gained Off the Tee #",
        "SG T2G RK": "Strokes Gained Tee to Green #", "SG PUTT RK": "Strokes Gained Putting #",
        "SG ARG RK": "Strokes Gained Around the Green #", "SG AP RK": "Strokes Gained Approach #",
    }
    season_ranks = {dst: rank_desc({b["_key"]: fnum(b.get(src)) for b in built}) for dst, src in season_rank_cols.items()}
    round_ranks = {}
    for i in (1, 2, 3, 4):
        round_ranks[i] = rank_desc({b["_key"]: b.get(f"_r{i}") for b in built}, higher_better=False)

    n = len(built)
    for b in built:
        k = b["_key"]
        g = lambda d: str(d[k]) if k in d else ""
        b["MODEL RANK"] = g(model_rank)
        b["Win Rank"] = g(model_rank)
        b["STAT RANK"] = g(sg_live_rank) or g(season_ranks["SG TTL RK"])
        b["SALARY RANK"] = g(sal_rank)
        b["OWNERSHIP RANK"] = g(own_rank)
        b["RD1Rank"] = g(round_ranks[1])
        b["R1 RANK"] = g(round_ranks[1])
        b["RD 2 Ranking"] = g(round_ranks[2])
        b["RD 3 Ranking"] = g(round_ranks[3])
        b["RD 4 Ranking"] = g(round_ranks[4])
        b["Model Rank"] = g(pre_rank)
        for dst, d in live_ranks.items():
            b[dst] = g(d)
        for dst, d in season_ranks.items():
            b[dst] = g(d)
        if b.get("LIVE SG TOTAL"):
            b["STROKES GAINED TOTAL SZN / LIVE"] = f" ({b['LIVE SG TOTAL']})"
        b["COUNT OF PLAYER"] = str(n)

    def pos_sort(b):
        p = str(b.get("CURRENT PLACE") or "")
        m = re.search(r"\d+", p)
        dead = p.upper() in ("CUT", "WD", "DQ", "MDF")
        return (1 if dead or not m else 0, int(m.group()) if m else 999, fnum(b.get("Score")) if fnum(b.get("Score")) is not None else 999)

    built.sort(key=pos_sort)
    for b in built:
        for k in [k for k in b if k.startswith("_")]:
            b.pop(k, None)
    return built


SLATE_HEADER = ['Player Name', 'Slate-Tournament', 'Headshot', 'Player ID', 'Draftable ID', 'Tournament',
                'Game Start Time', 'Salary', 'Fantasy Points', 'Ownership', 'Made Cut', 'MC', 'Win', 'Top 5',
                'Top 10', 'Top 20', 'Teetime', 'Course']


def build_slates(data, header: List[str]) -> List[Dict[str, Any]]:
    rows = data.get("fantasy_points") or []
    out = []
    seen = set()
    for r in rows:
        if not (r.get("Player Name") or r.get("player_name")):
            continue
        item = {h: s(r.get(h)) for h in header}
        if not item.get("Player Name"):
            item["Player Name"] = s(r.get("player_name"))
        key = tuple(item[h] for h in header)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    if out:
        return out
    # Fallback: DK salaries from pga-tour-data (no fantasy points yet)
    for r in data.get("dk_salaries") or []:
        if not r.get("player_name"):
            continue
        slate = s(r.get("slate_type"))
        out.append({
            "Player Name": s(r.get("player_name")),
            "Slate-Tournament": f"{slate}: {s(r.get('tournament'))}".strip(": "),
            "Headshot": s(r.get("player_image")),
            "Player ID": s(r.get("player_id")),
            "Draftable ID": s(r.get("draftable_id")),
            "Tournament": s(r.get("tournament")),
            "Game Start Time": s(r.get("game_start")),
            "Salary": s(r.get("salary")),
        })
    return out


# ---- ESPN hole-by-hole -----------------------------------------------------

def _course_pars(courses: List[Dict[str, Any]]) -> Dict[str, Dict[int, Tuple[int, str]]]:
    out = {}
    for c in courses:
        holes = {}
        for h in c.get("holes") or []:
            try:
                holes[int(h["number"])] = (int(h["shotsToPar"]), s(h.get("totalYards")))
            except Exception:
                continue
        out[str(c.get("id"))] = holes
    return out


def _course_codes(courses, field_rows) -> Dict[str, str]:
    """Map ESPN course id -> Data Golf course code (e.g. DV) by matching course names."""
    dg_courses = {}
    for f in field_rows:
        try:
            for t in json.loads(f.get("teetimes") or "[]"):
                if isinstance(t, dict) and t.get("course_name"):
                    dg_courses[t["course_name"]] = t.get("course_code") or ""
        except Exception:
            pass
    codes = {}
    for c in courses:
        en = norm_event(c.get("name"))
        best = ""
        for dn, code in dg_courses.items():
            nd = norm_event(dn)
            if nd and (nd in en or en in nd):
                best = code
                break
        if not best:
            words = [w for w in re.findall(r"[A-Za-z]+", str(c.get("name") or "")) if w.lower() not in ("the", "golf", "course", "club")]
            best = "".join(w[0] for w in words[:2]).upper() or str(c.get("id"))
        codes[str(c.get("id"))] = best
    return codes


def parse_espn_players(event: Dict[str, Any]) -> List[Dict[str, Any]]:
    comps = (event.get("competitions") or [{}])[0].get("competitors") or []
    players = []
    for c in comps:
        ath = c.get("athlete") or {}
        rounds = []
        for ls in c.get("linescores") or []:
            holes = []
            for h in ls.get("linescores") or []:
                try:
                    holes.append({
                        "hole": int(h.get("period")),
                        "strokes": int(float(h.get("value"))),
                        "to_par": s((h.get("scoreType") or {}).get("displayValue")),
                    })
                except Exception:
                    continue
            tee = ""
            try:
                stats = ls["statistics"]["categories"][0]["stats"]
                for st in stats:
                    dv = s(st.get("displayValue"))
                    if re.match(r"^[A-Z][a-z]{2} [A-Z][a-z]{2} \d", dv):
                        tee = dv
            except Exception:
                pass
            rounds.append({
                "round": int(ls.get("period") or len(rounds) + 1),
                "score": fnum(ls.get("value")),
                "to_par": s(ls.get("displayValue")),
                "holes": holes,
                "tee": tee,
            })
        players.append({
            "id": s(c.get("id")),
            "name": s(ath.get("displayName") or ath.get("fullName")),
            "score": s(c.get("score")),
            "rounds": rounds,
        })
    return players


def assign_courses(players, courses) -> Dict[Tuple[str, int], str]:
    """(player id, round) -> ESPN course id, inferred from the hole pars actually played."""
    pars = _course_pars(courses)
    ids = list(pars)
    result = {}
    if not ids:
        return result
    for p in players:
        for rd in p["rounds"]:
            observed = {}
            for h in rd["holes"]:
                tp = h["to_par"]
                d = 0 if tp == "E" else fnum(tp)
                if d is None:
                    continue
                observed[h["hole"]] = h["strokes"] - int(d)
            if len(ids) == 1:
                result[(p["id"], rd["round"])] = ids[0]
                continue
            best, best_score = ids[0], -1
            for cid in ids:
                score = sum(1 for hole, par in observed.items() if pars[cid].get(hole, (None,))[0] == par)
                if score > best_score:
                    best, best_score = cid, score
            if not observed:
                # No scores yet: fall back to DG tee-time course later.
                best = ""
            result[(p["id"], rd["round"])] = best
    return result


def build_hole_files(espn, data, headers: Dict[str, List[List[str]]]):
    """Return dict filename -> full CSV rows (preamble + header + data) or None."""
    if not espn:
        return {}
    event = espn["event"]
    courses = espn.get("courses") or []
    players = parse_espn_players(event)
    pars = _course_pars(courses)
    course_of = assign_courses(players, courses)
    field_rows = data.get("dg_field") or []
    codes = _course_codes(courses, field_rows)
    fidx_name = {}
    for f in field_rows:
        fidx_name[norm_name(f.get("player_name"))] = f
    code_to_cid = {v: k for k, v in codes.items()}

    detail = []
    waves: Dict[Tuple[str, int], str] = {}
    course_code_of: Dict[Tuple[str, int], str] = {}
    for p in players:
        f = fidx_name.get(norm_name(p["name"]))
        for rd in p["rounds"]:
            cid = course_of.get((p["id"], rd["round"]), "")
            ti = tee_info(f, rd["round"])
            if not cid and ti and ti.get("course_code") in code_to_cid:
                cid = code_to_cid[ti["course_code"]]
            if not cid and len(courses) == 1:
                cid = str(courses[0].get("id"))
            course_code_of[(p["id"], rd["round"])] = codes.get(cid, "")
            wave = ""
            if ti and ti.get("wave"):
                wave = {"early": "Morning", "late": "Afternoon"}.get(s(ti["wave"]).lower(), "")
            if not wave and rd["tee"]:
                m = re.search(r"(\d{1,2}):\d{2}:\d{2}\s*([AP]M)", rd["tee"])
                if m:
                    wave = "Morning" if m.group(2) == "AM" else "Afternoon"
            waves[(p["id"], rd["round"])] = wave
            holes = rd["holes"]
            if not holes:
                continue
            completed = len(holes) >= 18
            run_score = sum(h["strokes"] for h in holes)
            round_score = int(rd["score"]) if (completed and rd["score"] is not None) else run_score
            cpars = pars.get(cid, {})
            for h in holes:
                par = cpars.get(h["hole"], (None,))[0]
                if par is None:
                    d = 0 if h["to_par"] == "E" else fnum(h["to_par"])
                    par = h["strokes"] - int(d) if d is not None else None
                if par is None:
                    continue
                diff = h["strokes"] - par
                if completed and rd["to_par"]:
                    rtp = rd["to_par"]
                else:
                    rtp = to_par_str(round_score - sum(cpars.get(x["hole"], (4,))[0] for x in holes)) if cpars else ""
                detail.append({
                    "Player": p["name"], "Player ID": p["id"], "Round": str(rd["round"]), "Hole": str(h["hole"]),
                    "Par": str(par), "Strokes": str(h["strokes"]), "Score Type": score_type(h["strokes"], par),
                    "To Par": to_par_str(diff), "Round Score": str(round_score), "Round To Par": rtp,
                    "_pid": p["id"], "_order": len(detail),
                })
    if not detail:
        return {}

    ev_name = s(event.get("name"))
    ev_id = s(event.get("id"))
    stamp = now_local_str()
    n_players = len({d["Player ID"] for d in detail})

    # scorecard summary
    by_pr: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for d in detail:
        by_pr[(d["Player"], d["Round"])].append(d)
    scorecard = []
    for (pname, rnd), hs_ in by_pr.items():
        types = [h["Score Type"] for h in hs_]
        strokes = [int(h["Strokes"]) for h in hs_]
        n = len(hs_)
        first9 = sum(strokes[:9]) if n >= 1 else ""
        last9 = sum(strokes[9:18]) if n > 9 else ""
        rnd_rows = [r for p in players if p["name"] == pname for r in p["rounds"] if str(r["round"]) == rnd]
        rtp = hs_[0]["Round To Par"]
        scorecard.append({
            "Player": pname, "Round": rnd, "Score": hs_[0]["Round Score"], "To Par": rtp,
            "Birdies": str(types.count("Birdie")),
            "Eagles": str(sum(1 for t in types if t == "Eagle")),
            "Bogeys": str(types.count("Bogey")),
            "Doubles+": str(sum(1 for t in types if t in ("Double Bogey", "Triple Bogey", "Other"))),
            "Front 9": str(first9) if n else "",
            "Back 9": str(last9) if last9 != "" else "",
            "Pars": str(types.count("Par")),
            "Thru": "F" if n >= 18 else str(n),
        })

    # holes summary
    dg_event = current_event_name(data)
    lb = data.get("dg_in_play") or []
    last_update = s(lb[0].get("last_updated")) if lb else ""
    cur_round = s(lb[0].get("current_round")) if lb else ""
    if not cur_round:
        cur_round = str(max(int(d["Round"]) for d in detail))
    agg: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = defaultdict(list)
    for d in detail:
        code = course_code_of.get((d["_pid"], int(d["Round"])), "")
        wave = waves.get((d["_pid"], int(d["Round"])), "")
        agg[(code, d["Round"], d["Hole"], "Total")].append(d)
        if wave:
            agg[(code, d["Round"], d["Hole"], wave)].append(d)
    yards = {}
    for cid, hp in pars.items():
        for hole, (par, y) in hp.items():
            yards[(codes.get(cid, ""), hole)] = (par, y)
    holes_rows = []
    codes_present = sorted({k[0] for k in agg})
    rounds_present = sorted({k[1] for k in agg}, key=lambda x: int(x))
    for code in codes_present:
        for rnd in rounds_present:
            for hole in range(1, 19):
                for wave in ("Total", "Morning", "Afternoon"):
                    items = agg.get((code, rnd, str(hole), wave))
                    if not items and wave != "Total":
                        items = []
                    if items is None:
                        continue
                    if not items and (code, rnd, str(hole), "Total") not in agg:
                        continue
                    par_y = yards.get((code, hole))
                    par = str(par_y[0]) if par_y else (items[0]["Par"] if items else "")
                    y = par_y[1] if par_y else ""
                    types = [i["Score Type"] for i in items]
                    avg = (sum(int(i["Strokes"]) for i in items) / len(items)) if items else None
                    def cnt(x):
                        return str(x) if x else ""
                    holes_rows.append({
                        "Event Name": dg_event or ev_name,
                        "Last Update": last_update,
                        "Current Round": cur_round,
                        "Course Code": code,
                        "Round": rnd,
                        "Hole": str(hole),
                        "Par": par,
                        "Yardage": y,
                        "Wave": wave,
                        "Avg Score": fmt_num(round(avg, 3), 3) if avg is not None else "",
                        "Players Thru": str(len(items)) if items else "",
                        "Eagles or Better": cnt(sum(1 for t in types if t == "Eagle")),
                        "Birdies": cnt(types.count("Birdie")),
                        "Pars": cnt(types.count("Par")),
                        "Bogeys": cnt(types.count("Bogey")),
                        "Doubles or Worse": cnt(sum(1 for t in types if t in ("Double Bogey", "Triple Bogey", "Other"))),
                    })

    out = {}
    dh = headers["hole-by-hole-detail.csv"]
    hdr = dh[-1]
    out["hole-by-hole-detail.csv"] = [
        ["HOLE-BY-HOLE DETAIL"] + [""] * (len(hdr) - 1),
        [f"Event: {ev_name} ({ev_id}) | Success: {n_players} | Failed: 0 | Updated: {stamp} | Source: ESPN"] + [""] * (len(hdr) - 1),
        [""] * len(hdr),
        hdr,
    ] + dicts_to_rows(hdr, detail)

    sh = headers["tournament-scorecard.csv"][-1]
    out["tournament-scorecard.csv"] = [
        ["TOURNAMENT SCORECARD SUMMARY"] + [""] * (len(sh) - 1),
        [f"Event: {ev_name} ({ev_id}) | Success: {n_players} | Failed: 0 | Updated: {stamp} | Source: ESPN"] + [""] * (len(sh) - 1),
        [""] * len(sh),
        sh,
    ] + dicts_to_rows(sh, scorecard)

    hh = headers["holes.csv"][-1]
    out["holes.csv"] = [hh] + dicts_to_rows(hh, holes_rows)
    return out


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def header_of(path: Path, first_cell: Optional[str] = None) -> Tuple[List[List[str]], List[str]]:
    rows = read_header(path)
    if first_cell:
        for i, r in enumerate(rows):
            if r and r[0].strip().lower() == first_cell.lower():
                return rows[: i + 1], r
    return rows[:1], rows[0]


_UNSET = object()


def run(out_dir: Path, only: Optional[Sequence[str]] = None, sources=None, espn=_UNSET, api_key=None) -> Dict[str, str]:
    only = list(only) if only else list(OUTPUTS)
    if sources is None:
        sources, origin = load_sources(api_key if api_key is not None else os.environ.get("DATAGOLF_API_KEY", "").strip() or None)
        print("Sources: " + ", ".join(f"{k}={v}" for k, v in origin.items()))
    status: Dict[str, str] = {}

    headers: Dict[str, List[List[str]]] = {}
    for fn in OUTPUTS:
        p = out_dir / fn
        if not p.exists():
            continue
        if fn in ("hole-by-hole-detail.csv", "tournament-scorecard.csv"):
            headers[fn] = header_of(p, "Player")
        else:
            headers[fn] = header_of(p)

    def commit(fn: str, dicts: List[Dict[str, Any]], full_rows: Optional[List[List[Any]]] = None) -> None:
        if fn not in only:
            return
        path = out_dir / fn
        if fn not in headers:
            status[fn] = "skipped (no existing file/header)"
            return
        pre, hdr = headers[fn]
        if full_rows is None:
            if not dicts:
                status[fn] = "preserved (no fresh data)"
                print(f"{fn}: no fresh data; keeping existing file")
                return
            full_rows = pre + dicts_to_rows(hdr, dicts)
        write_csv_rows(path, full_rows)
        status[fn] = f"updated ({len(full_rows) - len(pre)} rows)"
        print(f"{fn}: updated ({len(full_rows) - len(pre)} rows)")

    simple = {
        "live-leaderboard.csv": build_live_leaderboard,
        "tournament-stats.csv": build_tournament_stats,
        "matchup-bets.csv": build_matchups,
        "cheat-sheet-sportsbooks.csv": build_cheat_sheet,
        "pga-slates-data.csv": build_slates,
    }
    for fn, fn_build in simple.items():
        if fn not in only or fn not in headers:
            continue
        try:
            commit(fn, fn_build(sources, headers[fn][1]))
        except Exception as exc:
            status[fn] = f"preserved (error: {exc})"
            print(f"{fn}: build failed ({exc}); keeping existing file")

    hole_files = [f for f in ("hole-by-hole-detail.csv", "tournament-scorecard.csv", "holes.csv") if f in only]
    if hole_files:
        if espn is _UNSET:
            espn = load_espn(current_event_name(sources))
        try:
            built = build_hole_files(espn, sources, {k: v[0] for k, v in headers.items() if k in headers}) if espn else {}
        except Exception as exc:
            print(f"  [warn] ESPN hole build failed: {exc}")
            built = {}
        for fn in hole_files:
            if fn in built and len(built[fn]) > len(headers.get(fn, ([], []))[0]):
                commit(fn, [], full_rows=built[fn])
            else:
                status[fn] = "preserved (no fresh ESPN data)"
                print(f"{fn}: no fresh ESPN data; keeping existing file")
    return status


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", default="", help="Comma-separated output files to rebuild (default: all)")
    ap.add_argument("--out-dir", default=str(ROOT))
    args = ap.parse_args(argv)
    only = [x.strip() for x in args.only.split(",") if x.strip()] or None
    if only:
        bad = [x for x in only if x not in OUTPUTS]
        if bad:
            print(f"Unknown output(s): {bad}", file=sys.stderr)
            return 2
    status = run(Path(args.out_dir), only)
    print(json.dumps(status, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
