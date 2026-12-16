"""Shared helpers used by the site, API and admin blueprints."""
import json
import time

from . import db, payments, predict, rules


def get_game(conn, code, active_only=True):
    sql = "SELECT * FROM games WHERE code=?" + (" AND active=1" if active_only else "")
    return db.q1(conn, sql, (code,))


def game_cfg(game):
    return db.jl(game["config"], {})


def active_games(conn):
    return db.q(conn, "SELECT * FROM games WHERE active=1 ORDER BY sort_order, id")


def tier_covers_game(tier, game_code):
    g = tier["games"]
    if g == "*":
        return True
    return game_code in (db.jl(g, []) or [])


def max_teams(conn, user, game):
    """How many teams this user may have in this game (admin override beats tier)."""
    tier = payments.user_tier(conn, user["id"])
    if user["max_teams_override"] is not None:
        return int(user["max_teams_override"])
    if not tier or not tier_covers_game(tier, game["code"]):
        return 0
    return int(tier["max_teams_per_game"])


def user_features(conn, user):
    tier = payments.user_tier(conn, user["id"])
    return {"tier": tier,
            "suggestions": bool(tier and tier["allow_suggestions"]),
            "planner": bool(tier and tier["allow_planner"])}


def team_for_user(conn, team_id, user):
    t = db.q1(conn, "SELECT * FROM teams WHERE id=? AND user_id=?", (team_id, user["id"]))
    return t


def team_player_ids(conn, team_id):
    return [r["entity_id"] for r in db.q(conn, "SELECT entity_id FROM team_players WHERE team_id=? ORDER BY rowid",
                                         (team_id,))]


def players_by_ids(conn, game_id, ids):
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = db.q(conn, f"SELECT * FROM entities WHERE game_id=? AND id IN ({marks})", (game_id, *ids))
    by = {r["id"]: dict(r) for r in rows}
    return [by[i] for i in ids if i in by]


def form_map(conn, game_id, last=5):
    """Average points over each athlete's last `last` recorded game days, and season total."""
    rows = db.q(conn, "SELECT entity_id, gameday, points FROM stats WHERE game_id=? AND points IS NOT NULL "
                      "ORDER BY entity_id, gameday DESC", (game_id,))
    out, cnt = {}, {}
    tot = {}
    for r in rows:
        tot[r["entity_id"]] = tot.get(r["entity_id"], 0.0) + r["points"]
        c = cnt.get(r["entity_id"], 0)
        if c < last:
            out[r["entity_id"]] = out.get(r["entity_id"], 0.0) + r["points"]
            cnt[r["entity_id"]] = c + 1
    return ({k: round(v / cnt[k], 2) for k, v in out.items()},
            {k: round(v, 1) for k, v in tot.items()})


def pool_for_game(conn, game, include_predictions):
    ents = predict.load_entities(conn, game["id"])
    form, total = form_map(conn, game["id"])
    gd, preds = predict.load_predictions(conn, game["id"])
    out = []
    for e in ents:
        p = preds.get(e["id"])
        row = {"id": e["id"], "name": e["name"], "club": e["club"], "type": e["type"], "price": e["price"],
               "status": e["status"], "chance": e["chance"], "form": form.get(e["id"]),
               "total": total.get(e["id"]), "fixture": p["fixture"] if p else ""}
        if include_predictions and p:
            row.update({"ep": round(p["exp_pts"], 2), "dv": round(p["dv"], 2), "p_play": round(p["p_play"], 2),
                        "p10": round(p["p10"], 1), "p90": round(p["p90"], 1)})
        out.append(row)
    return gd, out


def candidates(conn, game, preds=None):
    """Optimiser candidates: active athletes with predictions merged in."""
    gd, preds = (None, preds) if preds is not None else predict.load_predictions(conn, game["id"])
    out = []
    for e in predict.load_entities(conn, game["id"]):
        p = preds.get(e["id"])
        if not p:
            continue
        out.append({"id": e["id"], "name": e["name"], "club": e["club"], "type": e["type"], "price": e["price"],
                    "status": e["status"], "ep": p["exp_pts"], "dv": p["dv"], "p_play": p["p_play"],
                    "fixture": p["fixture"]})
    return out


def default_chips(cfg):
    return {c["code"]: c["max_uses"] for c in cfg.get("chips", [])}


def team_budget_for_game(game, cfg):
    return rules.effective_budget(cfg, game["stage"])


def fmt_ts(ts):
    if not ts:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
