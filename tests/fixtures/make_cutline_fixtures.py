"""Generate realistic live-tournament fixtures for the cut-line builder tests.

The same 120-player field is evolved through the week so snapshots line up:
  r1   Thursday afternoon, Round 1 in progress
  r2a  Friday early afternoon, Round 2 in progress (about half the field done)
  r2b  Friday late afternoon, Round 2 nearly done
  r3   Saturday afternoon, Round 3 in progress (cut already made)
"""
import csv
import json
import math
import random
import sys
from pathlib import Path

FIRST = ["Scottie", "Rory", "Xander", "Collin", "Viktor", "Ludvig", "Patrick", "Wyndham", "Tommy", "Justin",
         "Hideki", "Tony", "Shane", "Russell", "Max", "Sungjae", "Corey", "Sam", "Keegan", "Brian",
         "Matt", "Cameron", "Sepp", "Adam", "Jason", "Billy", "Chris", "Tom", "Aaron", "Denny",
         "Sahith", "Akshay", "Harris", "Davis", "Ben", "Nick", "Taylor", "Si", "Min", "Eric"]
LAST = ["Scheffler", "McIlroy", "Schauffele", "Morikawa", "Hovland", "Aberg", "Cantlay", "Clark", "Fleetwood", "Thomas",
        "Matsuyama", "Finau", "Lowry", "Henley", "Homa", "Im", "Conners", "Burns", "Bradley", "Harman",
        "Fitzpatrick", "Young", "Straka", "Scott", "Day", "Horschel", "Kirk", "Kim", "Rai", "McCarthy",
        "Theegala", "Bhatia", "English", "Thompson", "Griffin", "Dunlap", "Pendrith", "Woo Kim", "Woo Lee", "Cole"]

PAR = 71
N = 120


def field():
    rng = random.Random(7)
    players = []
    for i in range(N):
        name = f"{LAST[i % len(LAST)]}, {FIRST[(i * 7) % len(FIRST)]}"
        if i >= len(LAST):
            name = f"{LAST[i % len(LAST)]} {i // len(LAST) + 1}, {FIRST[(i * 7) % len(FIRST)]}"
        skill = rng.gauss(0, 1.7)
        holes = []
        for rd in range(4):
            rr = random.Random(1000 * rd + i)
            holes.append([_hole(rr, skill) for _ in range(18)])
        players.append({"id": 1000 + i, "name": name, "skill": skill, "holes": holes, "early": i % 2 == 0})
    return players


def _hole(rr, skill):
    # hole score relative to par
    x = rr.random() - skill * 0.012
    if x < 0.025:
        return -2
    if x < 0.20:
        return -1
    if x < 0.80:
        return 0
    if x < 0.95:
        return 1
    return 2


STAGES = {
    # stage: (round, fraction of wave done, last_updated)
    "r1": (1, 0.62, "2026-06-11 3:10 PM"),
    "r2a": (2, 0.45, "2026-06-12 1:40 PM"),
    "r2b": (2, 0.88, "2026-06-12 4:25 PM"),
    "r3": (3, 0.55, "2026-06-13 2:50 PM"),
}


def thru_for(p, rnd, frac, i):
    rr = random.Random(31 * rnd + i)
    # early wave finishes first
    early = p["early"] if rnd % 2 == 1 else not p["early"]
    f = min(1.0, frac + (0.25 if early else -0.25))
    if rr.random() < f:
        return 18
    return rr.randint(1, 17)


def stage_rows(players, stage, event):
    rnd, frac, updated = STAGES[stage]
    state = []
    for i, p in enumerate(players):
        totals = [sum(h) for h in p["holes"]]
        if rnd == 1:
            thru = thru_for(p, 1, frac, i)
            today = sum(p["holes"][0][:thru])
            score = today
            pr = 1
        elif rnd == 2:
            thru = thru_for(p, 2, frac, i)
            today = sum(p["holes"][1][:thru])
            score = totals[0] + today
            pr = 2
        else:
            thru = thru_for(p, 3, frac, i)
            today = sum(p["holes"][2][:thru])
            score = totals[0] + totals[1] + today
            pr = 3
        state.append({"p": p, "score": score, "today": today, "thru": thru, "round": pr, "t": totals})

    # cut for round 3+: top 65 and ties on 36-hole totals
    cut_ids = set()
    if rnd >= 3:
        t36 = sorted(s["t"][0] + s["t"][1] for s in state)
        line = t36[64]
        cut_ids = {s["p"]["id"] for s in state if s["t"][0] + s["t"][1] > line}
    active = [s for s in state if s["p"]["id"] not in cut_ids]
    active.sort(key=lambda s: s["score"])
    pos = {}
    i = 0
    while i < len(active):
        j = i
        while j + 1 < len(active) and active[j + 1]["score"] == active[i]["score"]:
            j += 1
        label = str(i + 1) if j == i else f"T{i + 1}"
        for k in range(i, j + 1):
            pos[active[k]["p"]["id"]] = label
        i = j + 1

    # projected 36-hole score for cut odds
    proj36 = {}
    for s in state:
        hd = (s["round"] - 1) * 18 + s["thru"]
        left = max(0, 36 - hd)
        proj36[s["p"]["id"]] = s["score"] - s["p"]["skill"] * left / 18.0
    srt36 = sorted(proj36.values())
    cut_proj = srt36[64]

    lead = active[0]["score"] if active else 0
    weights = {}
    for s in active:
        hd = (s["round"] - 1) * 18 + s["thru"]
        left = max(0, 72 - hd)
        weights[s["p"]["id"]] = math.exp(-(s["score"] - s["p"]["skill"] * left / 18.0 - lead) / 1.5)
    sw = sum(weights.values()) or 1

    rows = []
    for s in state:
        p = s["p"]
        pid = p["id"]
        missed = pid in cut_ids
        rank = 1 + sum(1 for a in active if a["score"] < s["score"])
        def topk(k, scale):
            return max(0.0005, min(0.999, 1 / (1 + math.exp((rank - k - 0.5) / scale))))
        if missed:
            win = t5 = t10 = t20 = 0.0
            mc = 0.0
        else:
            win = weights[pid] / sw
            t5, t10, t20 = topk(5, 2.5), topk(10, 4), topk(20, 6.5)
            if rnd >= 3:
                mc = 1.0
            else:
                hd = (s["round"] - 1) * 18 + s["thru"]
                sd = max(0.6, 0.9 * math.sqrt(max(0, 36 - hd)) / 1.4)
                mc = 0.5 * (1 + math.erf((cut_proj + 0.5 - proj36[pid]) / (sd * math.sqrt(2))))
                mc = max(0.005, min(0.995, mc))
        rows.append({
            "tour": "pga", "event_name": event, "current_round": str(rnd), "last_updated": updated,
            "R1": s["t"][0] + PAR, "R2": "", "R3": "", "R4": "", "country": "USA", "course": "TC",
            "current_pos": "CUT" if missed else pos[pid], "current_score": s["score"], "dg_id": pid,
            "end_hole": 18, "make_cut": round(mc, 4), "player_name": p["name"], "round": s["round"],
            "thru": s["thru"], "today": s["today"],
            "top_10": round(t10, 4), "top_20": round(t20, 4), "top_5": round(t5, 4), "win": round(win, 4),
        })
    return rows


def write_stage(base, stage, event, start_date="2026-06-11"):
    players = field()
    rows = stage_rows(players, stage, event)
    out = Path(base) / stage
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "dg_in_play.csv", "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        wr.writeheader()
        wr.writerows(rows)
    with open(out / "dg_field.csv", "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["tour", "event_name", "course_name", "date_start", "current_round", "dg_id", "player_name", "teetimes"])
        for p in players:
            tts = []
            for rd, day in ((1, "2026-06-11"), (2, "2026-06-12"), (3, "2026-06-13"), (4, "2026-06-14")):
                early = p["early"] if rd % 2 == 1 else not p["early"]
                tts.append({"round_num": rd, "teetime": f"{day} {'07' if early else '12'}:{(p['id'] % 12) * 5:02d}",
                            "wave": "early" if early else "late"})
            wr.writerow(["pga", event, "Test Course", start_date, STAGES[stage][0], p["id"], p["name"], json.dumps(tts)])
    with open(out / "dg_schedule.csv", "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["country", "course", "event_id", "event_name", "start_date", "status", "tour", "season"])
        wr.writerow(["USA", "Test Course", 1, event, start_date, "upcoming", "pga", 2026])


if __name__ == "__main__":
    base = Path(sys.argv[1])
    ev = sys.argv[2] if len(sys.argv) > 2 else "Test Championship"
    for st in STAGES:
        write_stage(base, st, ev)
