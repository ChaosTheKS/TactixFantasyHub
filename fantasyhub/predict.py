"""Prediction engine.

Pipeline for the next game day of a game:
  1. read fixtures that are still scheduled and the history already ingested;
  2. fit team/driver strength from history (recent matches count more);
  3. Monte Carlo simulate every fixture thousands of times and apply the game's scoring;
  4. turn expected points into an estimated price change ("value change") per athlete;
  5. store everything in `predictions`, which the web app and optimiser read.

The optimiser (MILP) then builds a fresh squad or the best transfers under the game's
real constraints: slots, budget, club caps, lineup limits and transfer penalties.

These are statistical estimates, not guarantees. Back-test before trusting them.
"""
import json
import time

import numpy as np
from scipy.optimize import LinearConstraint, Bounds, milp
from scipy.sparse import lil_matrix

from . import config, db, rules
from .scoring import f1_driver_points, football_points

MODEL_VERSION = "1.0"


# ----------------------------------------------------------------------------- data access

def next_gameday(conn, game_id):
    row = db.q1(conn, "SELECT MIN(gameday) AS g FROM fixtures WHERE game_id=? AND status!='played'", (game_id,))
    return row["g"] if row and row["g"] is not None else None


def last_played_gameday(conn, game_id):
    row = db.q1(conn, "SELECT MAX(gameday) AS g FROM fixtures WHERE game_id=? AND status='played'", (game_id,))
    return row["g"] if row and row["g"] is not None else 0


def load_entities(conn, game_id, include_inactive=False):
    sql = "SELECT * FROM entities WHERE game_id=?" + ("" if include_inactive else " AND active=1")
    return [dict(r) for r in db.q(conn, sql, (game_id,))]


def availability(e):
    if e.get("chance") is not None:
        return float(min(1.0, max(0.0, e["chance"])))
    return {"available": 1.0, "doubt": 0.5, "out": 0.0, "suspended": 0.0}.get(e.get("status"), 1.0)


# ----------------------------------------------------------------------------- football

def fit_strengths(results, last_gd, half_life=8.0, shrink=2.0, iters=40):
    """Attack/defence multipliers per team from past results (Poisson model).

    results: list of (gameday, home, away, home_goals, away_goals).
    Returns dict(att, dfn, mu_home, mu_away).
    """
    if not results:
        return {"att": {}, "dfn": {}, "mu_home": 1.45, "mu_away": 1.15}
    teams = sorted({r[1] for r in results} | {r[2] for r in results})
    w = np.array([0.5 ** ((last_gd - r[0]) / half_life) for r in results])
    hg = np.array([r[3] for r in results], dtype=float)
    ag = np.array([r[4] for r in results], dtype=float)
    mu_h = float((w * hg).sum() / w.sum()) or 1.4
    mu_a = float((w * ag).sum() / w.sum()) or 1.1
    tix = {t: i for i, t in enumerate(teams)}
    hi = np.array([tix[r[1]] for r in results])
    ai = np.array([tix[r[2]] for r in results])
    att = np.ones(len(teams))
    dfn = np.ones(len(teams))
    avg_base = (mu_h + mu_a) / 2
    for _ in range(iters):
        # attack: goals scored / goals expected at attack=1
        num = np.zeros(len(teams)) + shrink * avg_base
        den = np.zeros(len(teams)) + shrink * avg_base
        np.add.at(num, hi, w * hg)
        np.add.at(den, hi, w * mu_h * dfn[ai])
        np.add.at(num, ai, w * ag)
        np.add.at(den, ai, w * mu_a * dfn[hi])
        att = num / den
        att /= att.mean()
        # defence: goals conceded / goals expected at defence=1
        num = np.zeros(len(teams)) + shrink * avg_base
        den = np.zeros(len(teams)) + shrink * avg_base
        np.add.at(num, hi, w * ag)
        np.add.at(den, hi, w * mu_a * att[ai])
        np.add.at(num, ai, w * hg)
        np.add.at(den, ai, w * mu_h * att[hi])
        dfn = num / den
        dfn /= dfn.mean()
    return {"att": {t: float(att[i]) for t, i in tix.items()},
            "dfn": {t: float(dfn[i]) for t, i in tix.items()},
            "mu_home": mu_h, "mu_away": mu_a}


_GOAL_PRIOR = {"GK": 0.002, "DEF": 0.04, "MID": 0.09, "FWD": 0.17}
_ASSIST_PRIOR = {"GK": 0.005, "DEF": 0.045, "MID": 0.10, "FWD": 0.09}


def _football_rates(e, rows, tg_by, og_by, sc, last_gd, half_life=6.0, k=6.0):
    """Appearance probability and per-team-goal involvement for one player."""
    typ = e["type"]
    if not rows:
        return {"pa": 0.55, "p60": 0.4, "gs": _GOAL_PRIOR.get(typ, 0.05),
                "as": _ASSIST_PRIOR.get(typ, 0.05), "other": 0.0, "n": 0}
    wsum = ps = p60 = G = A = TGg = TGa = osum = nw = 0.0
    for r in rows:
        w = 0.5 ** ((last_gd - r["gameday"]) / half_life)
        mins = r["minutes"] if r["minutes"] is not None else 0
        wsum += w
        ps += w * (mins > 0)
        p60 += w * (mins >= 60)
        if mins > 0:
            tg = tg_by.get((e["club"], r["gameday"]))
            if tg is not None:
                G += w * (r["goals"] or 0)
                A += w * (r["assists"] or 0)
                TGg += w * tg
            if r["points"] is not None:
                og = og_by.get((e["club"], r["gameday"]), 0)
                comp = float(football_points(sc, typ, mins, r["goals"] or 0, r["assists"] or 0,
                                             r["clean_sheet"] or 0, og))
                osum += w * (r["points"] - comp)
                nw += w
    pa = ps / wsum
    gs = (G + k * _GOAL_PRIOR.get(typ, 0.05)) / (TGg + k)
    asr = (A + k * _ASSIST_PRIOR.get(typ, 0.05)) / (TGg + k)
    other = float(np.clip(osum / (nw + 3.0), -1.0, 3.0)) if nw else 0.0
    return {"pa": float(pa), "p60": float(p60 / wsum), "gs": float(min(gs, 0.9)),
            "as": float(min(asr, 0.9)), "other": other, "n": len(rows)}


def _sim_football(conn, game, cfg, gd, ents, sims, rng):
    sc = cfg["scoring"]
    gid = game["id"]
    last_gd = last_played_gameday(conn, gid)
    played = [(r["gameday"], r["home"], r["away"], r["home_goals"], r["away_goals"])
              for r in db.q(conn, "SELECT gameday, home, away, home_goals, away_goals FROM fixtures "
                                  "WHERE game_id=? AND status='played' AND home_goals IS NOT NULL", (gid,))]
    st = fit_strengths(played, last_gd)
    tg_by, og_by = {}, {}
    for g, h, a, hg, ag in played:
        tg_by[(h, g)], og_by[(h, g)] = hg, ag
        tg_by[(a, g)], og_by[(a, g)] = ag, hg
    fixtures = [dict(r) for r in db.q(conn, "SELECT * FROM fixtures WHERE game_id=? AND gameday=? AND status!='played'",
                                       (gid, gd))]
    rows_by = {}
    for r in db.q(conn, "SELECT * FROM stats WHERE game_id=? ORDER BY gameday", (gid,)):
        rows_by.setdefault(r["entity_id"], []).append(dict(r))
    by_club = {}
    for e in ents:
        by_club.setdefault(e["club"], []).append(e)

    totals = {e["id"]: np.zeros(sims) for e in ents}
    label = {e["id"]: [] for e in ents}
    avail = {e["id"]: availability(e) for e in ents}
    pplay = {e["id"]: 0.0 for e in ents}
    for fx in fixtures:
        h, a = fx["home"], fx["away"]
        att, dfn = st["att"], st["dfn"]
        lam_h = st["mu_home"] * att.get(h, 1.0) * dfn.get(a, 1.0)
        lam_a = st["mu_away"] * att.get(a, 1.0) * dfn.get(h, 1.0)
        hg = rng.poisson(lam_h, sims)
        ag = rng.poisson(lam_a, sims)
        for club, tg, og, opp, venue in ((h, hg, ag, a, "H"), (a, ag, hg, h, "A")):
            for e in by_club.get(club, []):
                rt = _football_rates(e, rows_by.get(e["id"], []), tg_by, og_by, sc, last_gd)
                p_play = rt["pa"] * avail[e["id"]]
                plays = rng.random(sims) < p_play
                p60c = min(1.0, rt["p60"] / max(rt["pa"], 1e-6))
                long = plays & (rng.random(sims) < p60c)
                goals = rng.binomial(tg, rt["gs"]) * plays
                assists = rng.binomial(tg, rt["as"]) * plays
                mins = np.where(long, 75, np.where(plays, 25, 0))
                pts = football_points(sc, e["type"], mins, goals, assists, (og == 0).astype(int), og, rt["other"])
                totals[e["id"]] = totals[e["id"]] + pts
                label[e["id"]].append(f"{opp} ({venue})")
                pplay[e["id"]] = max(pplay[e["id"]], p_play)
    return _summarise(ents, totals, label, pplay)


# ----------------------------------------------------------------------------- Formula 1

def _sim_f1(conn, game, cfg, gd, ents, sims, rng):
    sc = cfg["scoring"]
    gid = game["id"]
    last_gd = last_played_gameday(conn, gid)
    races = [dict(r) for r in db.q(conn, "SELECT * FROM fixtures WHERE game_id=? AND gameday=? AND status!='played'",
                                    (gid, gd))]
    drivers = [e for e in ents if e["type"] == "DRV" and availability(e) > 0]
    cons = [e for e in ents if e["type"] == "CON"]
    rows_by = {}
    for r in db.q(conn, "SELECT * FROM stats WHERE game_id=? ORDER BY gameday", (gid,)):
        rows_by.setdefault(r["entity_id"], []).append(dict(r))

    perf, pdnf = {}, {}
    for d in drivers:
        ws = gs = fs = dn = 0.0
        for r in rows_by.get(d["id"], []):
            x = db.jl(r["extra"], {}) or {}
            w = 0.5 ** ((last_gd - r["gameday"]) / 5.0)
            ws += w
            dn += w * (1.0 if x.get("dnf") else 0.0)
            if x.get("finish") is not None and not x.get("dnf"):
                fs += w * float(x["finish"])
            else:
                fs += w * 14.0
            gs += w * float(x.get("grid") if x.get("grid") is not None else (x.get("finish") or 12))
        if ws > 0:
            perf[d["id"]] = -(0.5 * gs / ws + 0.5 * fs / ws)
            pdnf[d["id"]] = (dn + 4 * 0.08) / (ws + 4)
        else:
            perf[d["id"]], pdnf[d["id"]] = None, 0.08
    known = [v for v in perf.values() if v is not None]
    mean_perf = float(np.mean(known)) if known else 0.0
    # shrink toward the team mean so a new driver inherits some of the car's pace
    team_perf = {}
    for d in drivers:
        if perf[d["id"]] is not None:
            team_perf.setdefault(d["club"], []).append(perf[d["id"]])
    for d in drivers:
        tp = float(np.mean(team_perf[d["club"]])) if d["club"] in team_perf else mean_perf
        own = perf[d["id"]]
        perf[d["id"]] = tp if own is None else 0.8 * own + 0.2 * tp

    totals = {e["id"]: np.zeros(sims) for e in ents}
    label = {e["id"]: [] for e in ents}
    pplay = {e["id"]: 0.0 for e in ents}
    D = len(drivers)
    if races and D >= 2:
        pv = np.array([perf[d["id"]] for d in drivers])
        pd = np.array([pdnf[d["id"]] for d in drivers])
        for race in races:
            q = pv[None, :] + rng.normal(0, 2.5, (sims, D))
            qual_rank = np.argsort(np.argsort(-q, axis=1), axis=1) + 1
            r = pv[None, :] + 0.4 * (q - pv[None, :]) + rng.normal(0, 3.0, (sims, D))
            dnf = rng.random((sims, D)) < pd[None, :]
            r_m = np.where(dnf, -1e9, r)
            finish = np.argsort(np.argsort(-r_m, axis=1), axis=1) + 1
            wfl = np.where(~dnf & (finish <= 8), 9 - finish, 0).astype(float)
            wfl[wfl.sum(axis=1) == 0, 0] = 1.0
            cum = np.cumsum(wfl, axis=1) / wfl.sum(axis=1, keepdims=True)
            pick = (rng.random((sims, 1)) > cum).sum(axis=1)
            fl = np.zeros((sims, D), dtype=int)
            fl[np.arange(sims), np.minimum(pick, D - 1)] = 1
            pts = f1_driver_points(sc, qual_rank, finish, dnf, fl)
            for i, d in enumerate(drivers):
                totals[d["id"]] = totals[d["id"]] + pts[:, i]
                label[d["id"]].append(race["home"])
                pplay[d["id"]] = 1.0 - float(pd[i])
            for c in cons:
                idx = [i for i, d in enumerate(drivers) if d["club"] == c["club"]]
                if idx:
                    totals[c["id"]] = totals[c["id"]] + pts[:, idx].sum(axis=1)
                    label[c["id"]].append(race["home"])
                    pplay[c["id"]] = 1.0
    return _summarise(ents, totals, label, pplay)


# ----------------------------------------------------------------------------- NFL / generic

def _sim_generic(conn, game, cfg, gd, ents, sims, rng):
    """Form model: weighted mean of past points, adjusted for the opponent, with sampled noise."""
    gid = game["id"]
    last_gd = max(last_played_gameday(conn, gid), 1)
    fixtures = [dict(r) for r in db.q(conn, "SELECT * FROM fixtures WHERE game_id=? AND gameday=? AND status!='played'",
                                       (gid, gd))]
    opp_of = {}
    for fx in fixtures:
        if fx["away"]:
            opp_of[fx["home"]] = (fx["away"], "H")
            opp_of[fx["away"]] = (fx["home"], "A")
        else:
            opp_of[fx["home"]] = (fx["home"], "")
    rows_by = {}
    by_id = {e["id"]: e for e in ents}
    type_pts, type_n = {}, {}
    for r in db.q(conn, "SELECT * FROM stats WHERE game_id=? AND points IS NOT NULL ORDER BY gameday", (gid,)):
        e = by_id.get(r["entity_id"])
        if not e:
            continue
        rows_by.setdefault(r["entity_id"], []).append(dict(r))
        type_pts[e["type"]] = type_pts.get(e["type"], 0.0) + r["points"]
        type_n[e["type"]] = type_n.get(e["type"], 0) + 1
    type_avg = {t: type_pts[t] / type_n[t] for t in type_pts}
    # Opponent effect: how much each defence moves athletes relative to their OWN average,
    # so a team that happens to face star players is not mistaken for a weak defence.
    vs = {}
    for eid, rows in rows_by.items():
        pts = [r["points"] for r in rows]
        own = sum(pts) / len(pts)
        if len(pts) < 3 or own < 2.0:
            continue
        for r in rows:
            if r["opponent"]:
                a = vs.setdefault((r["opponent"], by_id[eid]["type"]), [0.0, 0])
                a[0] += float(np.clip(r["points"] / own, -0.5, 2.5))
                a[1] += 1
    avg_price = {}
    for e in ents:
        avg_price.setdefault(e["type"], []).append(e["price"])
    avg_price = {t: float(np.mean(v)) for t, v in avg_price.items()}

    def opp_factor(opp, typ, k=3.0):
        a = vs.get((opp, typ))
        if not a:
            return 1.0
        return float(np.clip((a[0] + k) / (a[1] + k), 0.7, 1.35))

    totals = {e["id"]: np.zeros(sims) for e in ents}
    label = {e["id"]: [] for e in ents}
    pplay = {e["id"]: 0.0 for e in ents}
    for e in ents:
        if e["club"] not in opp_of:
            continue
        opp, venue = opp_of[e["club"]]
        rows = rows_by.get(e["id"], [])
        prior = type_avg.get(e["type"], 8.0) * (e["price"] / avg_price[e["type"]]) ** 0.6
        if rows:
            w = np.array([0.5 ** ((last_gd - r["gameday"]) / 4.0) for r in rows])
            x = np.array([r["points"] for r in rows], dtype=float)
            m = float((w * x).sum() / w.sum())
            sd = float(np.sqrt((w * (x - m) ** 2).sum() / w.sum())) if len(rows) > 2 else 0.4 * max(m, 4)
            n = len(rows)
            mean = (n * m + 2.0 * prior) / (n + 2.0)
        else:
            mean, sd = prior, 0.45 * max(prior, 4)
        mean *= opp_factor(opp, e["type"])
        sd = max(sd, 1.0, 0.25 * abs(mean))
        a = availability(e)
        plays = rng.random(sims) < a
        totals[e["id"]] = np.where(plays, rng.normal(mean, sd, sims), 0.0)
        label[e["id"]].append(f"{opp} ({venue})" if venue else opp)
        pplay[e["id"]] = a
    return _summarise(ents, totals, label, pplay)


def _summarise(ents, totals, label, pplay):
    out = {}
    for e in ents:
        arr = totals[e["id"]]
        out[e["id"]] = {
            "exp": float(arr.mean()),
            "p10": float(np.percentile(arr, 10)),
            "p90": float(np.percentile(arr, 90)),
            "p_play": float(pplay[e["id"]]),
            "fixture": ", ".join(label[e["id"]]) if label[e["id"]] else "No fixture",
        }
    return out


# ----------------------------------------------------------------------------- value change

def value_changes(ents, exp_by_id, price_model):
    """Estimated price move per athlete if the prediction is correct.

    Athletes expected to score well above what their price implies are likely to rise
    (managers buy them), those below are likely to fall. The step and cap come from the
    game's price model. This is an estimate, not the official price algorithm.
    """
    step = float(price_model.get("step", 0.1))
    max_units = int(price_model.get("max_units", 3))
    dv = {e["id"]: 0.0 for e in ents}
    by_type = {}
    for e in ents:
        by_type.setdefault(e["type"], []).append(e)
    for typ, lst in by_type.items():
        pool = [e for e in lst if exp_by_id[e["id"]]["p_play"] > 0.3]
        if len(pool) < 4:
            continue
        x = np.array([e["price"] for e in pool], dtype=float)
        y = np.array([exp_by_id[e["id"]]["exp"] for e in pool], dtype=float)
        if np.ptp(x) < 1e-9:
            continue
        b, a = np.polyfit(x, y, 1)
        resid = y - (a + b * x)
        sd = max(float(resid.std()), 0.5)
        for e, r in zip(pool, resid):
            z = r / sd
            units = int(np.clip(round(z * max_units / 2.0), -max_units, max_units))
            dv[e["id"]] = round(units * step, 4)
    return dv


# ----------------------------------------------------------------------------- run

def run_predictions(conn, game_id, sims=None, seed=None, gameday=None):
    sims = sims or config.SIMULATIONS
    t0 = time.time()
    game = db.q1(conn, "SELECT * FROM games WHERE id=?", (game_id,))
    cfg = db.jl(game["config"], {})
    gd = gameday if gameday is not None else next_gameday(conn, game_id)
    if gd is None:
        msg = "No upcoming fixtures: add fixtures for the next game day first."
        db.ex(conn, "INSERT INTO prediction_runs(game_id, gameday, sims, n_entities, seconds, status, message, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)", (game_id, None, sims, 0, 0, "error", msg, time.time()))
        conn.commit()
        raise ValueError(msg)
    ents = load_entities(conn, game_id)
    if not ents:
        raise ValueError("No athletes in this game.")
    rng = np.random.default_rng(seed)
    sim_fn = {"football": _sim_football, "f1": _sim_f1}.get(game["sport"], _sim_generic)
    exp = sim_fn(conn, game, cfg, gd, ents, sims, rng)
    dv = value_changes(ents, exp, cfg.get("price_model", {}))
    now = time.time()
    conn.execute("DELETE FROM predictions WHERE game_id=? AND gameday=?", (game_id, gd))
    conn.executemany(
        "INSERT INTO predictions(game_id, gameday, entity_id, exp_pts, p10, p90, p_play, dv, fixture, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(game_id, gd, e["id"], exp[e["id"]]["exp"], exp[e["id"]]["p10"], exp[e["id"]]["p90"],
          exp[e["id"]]["p_play"], dv[e["id"]], exp[e["id"]]["fixture"], now) for e in ents])
    secs = time.time() - t0
    db.ex(conn, "INSERT INTO prediction_runs(game_id, gameday, sims, n_entities, seconds, status, message, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)", (game_id, gd, sims, len(ents), secs, "ok", "", now))
    conn.commit()
    return {"gameday": gd, "entities": len(ents), "sims": sims, "seconds": round(secs, 2)}


def load_predictions(conn, game_id, gameday=None):
    """Return (gameday, {entity_id: prediction dict}) for the latest predicted game day."""
    if gameday is None:
        gameday = next_gameday(conn, game_id)
    rows = db.q(conn, "SELECT * FROM predictions WHERE game_id=? AND gameday=?", (game_id, gameday))
    if not rows:
        row = db.q1(conn, "SELECT MAX(gameday) AS g FROM predictions WHERE game_id=?", (game_id,))
        if row and row["g"] is not None:
            gameday = row["g"]
            rows = db.q(conn, "SELECT * FROM predictions WHERE game_id=? AND gameday=?", (game_id, gameday))
    return gameday, {r["entity_id"]: dict(r) for r in rows}


# ----------------------------------------------------------------------------- optimiser

def _captain_eligible(cfg):
    cap = cfg.get("captain")
    return set(cap["types"]) if cap else set()


def evaluate_squad(cfg, players, captain_id=None):
    """Expected points of a squad: best lineup plus captain bonus. players carry ep."""
    score = {p["id"]: p["ep"] for p in players}
    starters, bench = rules.choose_lineup(cfg, players, score)
    pts = sum(score[i] for i in starters)
    cap = cfg.get("captain")
    cap_id = None
    vice_id = None
    if cap:
        elig = [p for p in players if p["id"] in set(starters) and p["type"] in cap["types"]]
        elig.sort(key=lambda p: -p["ep"])
        if captain_id and any(p["id"] == captain_id for p in elig):
            cap_id = captain_id
        elif elig:
            cap_id = elig[0]["id"]
        if cap_id is not None:
            pts += score[cap_id] * (cap["multiplier"] - 1)
        rest = [p for p in elig if p["id"] != cap_id]
        vice_id = rest[0]["id"] if rest else None
    return {"starters": starters, "bench": bench, "captain_id": cap_id, "vice_id": vice_id,
            "expected_points": round(pts, 2)}


def optimize_squad(cfg, cands, budget, club_cap=None, locked=(), excluded=(), current_ids=None, free=0,
                   unlimited=False, lam=0.0, time_limit=None, bench_weight=0.1):
    """Choose the best squad. Each candidate dict needs id, type, club, price, ep, dv.

    Objective (maximise): expected points of starters + captain bonus + a small bench credit
    + lam * predicted value change of the whole squad - transfer penalty for extra transfers.
    Returns dict(ok, ...) with the chosen squad and, if current_ids is given, the transfers.
    """
    n = len(cands)
    lower, upper = rules.slot_type_bounds(cfg)
    size = rules.squad_size(cfg)
    lu = cfg.get("lineup")
    cap = cfg.get("captain")
    cap_types = _captain_eligible(cfg)
    hit = float((cfg.get("transfers") or {}).get("hit_cost", 0))
    use_transfers = current_ids is not None and not unlimited and not (cfg.get("transfers") or {}).get("unlimited")
    nv = 3 * n + 1
    H = 3 * n
    cvec = np.zeros(nv)
    for j, p in enumerate(cands):
        ep, dv = p["ep"], p["dv"]
        if lu:
            cvec[j] = -(bench_weight * ep + lam * dv)
            cvec[n + j] = -(1 - bench_weight) * ep
        else:
            cvec[j] = -(ep + lam * dv)
        if cap and p["type"] in cap_types:
            cvec[2 * n + j] = -ep * (cap["multiplier"] - 1)
    cvec[H] = hit

    rows, lo, hi = [], [], []
    A = lil_matrix((4 * n + 64 + len({p["club"] for p in cands}), nv))
    r = 0

    def add(coefs, lb, ub):
        nonlocal r
        for col, v in coefs:
            A[r, col] = v
        lo.append(lb)
        hi.append(ub)
        r += 1

    if lu:
        for j in range(n):
            add([(n + j, 1), (j, -1)], -np.inf, 0)              # starter must be in squad
        add([(n + j, 1) for j in range(n)], lu["size"], lu["size"])
        for t in lower:
            members = [n + j for j, p in enumerate(cands) if p["type"] == t]
            add([(c, 1) for c in members], lu.get("min", {}).get(t, 0), lu.get("max", {}).get(t, size))
    if cap:
        base = (n if lu else 0)
        for j, p in enumerate(cands):
            if p["type"] in cap_types:
                add([(2 * n + j, 1), (base + j, -1)], -np.inf, 0)   # captain must start
        add([(2 * n + j, 1) for j, p in enumerate(cands) if p["type"] in cap_types], 1, 1)
    add([(j, 1) for j in range(n)], size, size)
    for t in lower:
        add([(j, 1) for j, p in enumerate(cands) if p["type"] == t], lower[t], upper[t])
    if club_cap:
        clubs = {}
        for j, p in enumerate(cands):
            clubs.setdefault(p["club"], []).append(j)
        for js in clubs.values():
            if len(js) > club_cap:
                add([(j, 1) for j in js], -np.inf, club_cap)
    add([(j, cands[j]["price"]) for j in range(n)], -np.inf, budget)
    if use_transfers:
        keep = [j for j, p in enumerate(cands) if p["id"] in set(current_ids)]
        # kept + hits >= size - free   (hits = extra transfers beyond the free ones)
        add([(j, 1) for j in keep] + [(H, 1)], size - free, np.inf)

    A = A[:r].tocsr()
    lb = np.zeros(nv)
    ub = np.ones(nv)
    ub[H] = size
    if not lu:
        ub[n:2 * n] = 0
    if not cap:
        ub[2 * n:3 * n] = 0
    else:
        for j, p in enumerate(cands):
            if p["type"] not in cap_types:
                ub[2 * n + j] = 0
    locked, excluded = set(locked), set(excluded)
    for j, p in enumerate(cands):
        if p["id"] in locked:
            lb[j] = 1
        elif p["id"] in excluded:
            ub[j] = 0
            ub[n + j] = 0
            ub[2 * n + j] = 0
    integrality = np.ones(nv)
    integrality[H] = 0
    res = milp(cvec, constraints=LinearConstraint(A, np.array(lo), np.array(hi)), bounds=Bounds(lb, ub),
               integrality=integrality,
               options={"time_limit": float(time_limit or config.OPTIMISER_TIME_LIMIT), "disp": False})
    if res.x is None or not res.success and res.status not in (1,):
        return {"ok": False, "message": "No squad satisfies the constraints (budget, club cap, locked athletes). "
                                        "Try unlocking someone or raising the budget."}
    x = np.round(res.x[:n]).astype(int)
    chosen = [cands[j] for j in range(n) if x[j] == 1]
    ev = evaluate_squad(cfg, chosen)
    out = {"ok": True, "squad": chosen, **ev, "cost": round(sum(p["price"] for p in chosen), 4),
           "value_change": round(sum(p["dv"] for p in chosen), 4)}
    if current_ids is not None:
        cur = set(current_ids)
        ids = {p["id"] for p in chosen}
        out["transfers_out"] = [p for p in cands if p["id"] in cur and p["id"] not in ids]
        out["transfers_in"] = [p for p in chosen if p["id"] not in cur]
        n_tr = len(out["transfers_in"])
        out["n_transfers"] = n_tr
        out["points_hit"], _ = rules.transfer_cost(cfg, n_tr, free, chip_unlimited=unlimited)
        out["net_points"] = round(out["expected_points"] - out["points_hit"], 2)
    return out


def best_single_transfers(cfg, cands, current_ids, budget, club_cap=None, lam=0.0, top=10):
    """Rank one-for-one swaps by expected gain (points + lam * value change)."""
    by_id = {p["id"]: p for p in cands}
    cur = [by_id[i] for i in current_ids if i in by_id]
    cur_ids = {p["id"] for p in cur}
    cost = sum(p["price"] for p in cur)
    clubs = {}
    for p in cur:
        clubs[p["club"]] = clubs.get(p["club"], 0) + 1
    out = []
    for o in cur:
        base_others = [p for p in cur if p["id"] != o["id"]]
        for c in cands:
            if c["id"] in cur_ids:
                continue
            if cost - o["price"] + c["price"] > budget + 1e-9:
                continue
            if club_cap:
                n_club = clubs.get(c["club"], 0) - (1 if c["club"] == o["club"] else 0)
                if n_club + 1 > club_cap:
                    continue
            _, unmatched = rules.assign_slots(cfg, base_others + [c])
            if unmatched:
                continue
            gain = (c["ep"] - o["ep"]) + lam * (c["dv"] - o["dv"])
            out.append({"out": o, "in": c, "gain": round(gain, 3), "ep_gain": round(c["ep"] - o["ep"], 3),
                        "dv_gain": round(c["dv"] - o["dv"], 3), "cost_change": round(c["price"] - o["price"], 3)})
    out.sort(key=lambda t: -t["gain"])
    return out[:top]


def objective_lambda(cfg, objective):
    """Weight on value change for the three objectives offered in the UI."""
    w = float((cfg.get("price_model") or {}).get("value_weight", 1.0))
    return {"points": 0.0, "balanced": w, "value": w * 6.0}.get(objective, 0.0)
