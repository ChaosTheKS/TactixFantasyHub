"""JSON API used by the team builder page."""
import json
import time

from flask import Blueprint, g, jsonify, request

from . import auth, db, predict, rules, services

bp = Blueprint("api", __name__, url_prefix="/api")


def _load_team(team_id):
    conn = db.get_db()
    team = services.team_for_user(conn, team_id, g.user)
    if not team:
        return None, None, None, (jsonify({"error": "Team not found."}), 404)
    game = db.q1(conn, "SELECT * FROM games WHERE id=? AND active=1", (team["game_id"],))
    if not game:
        return None, None, None, (jsonify({"error": "This game is not currently available."}), 404)
    return team, game, services.game_cfg(game), None


def _team_json(conn, team, cfg):
    ids = services.team_player_ids(conn, team["id"])
    return {"id": team["id"], "name": team["name"], "budget_total": team["budget_total"],
            "free_transfers": team["free_transfers"], "chips": db.jl(team["chips"], {}),
            "initialized": bool(team["initialized"]), "mid_season": bool(team["mid_season"]),
            "bank_input": team["bank_input"], "captain_id": team["captain_id"], "vice_id": team["vice_id"],
            "points_hit": team["points_hit"], "squad_ids": ids}


@bp.route("/teams/<int:team_id>/state")
@auth.login_required
def state(team_id):
    conn = db.get_db()
    team, game, cfg, err = _load_team(team_id)
    if err:
        return err
    feats = services.user_features(conn, g.user)
    gd, pool = services.pool_for_game(conn, game, feats["suggestions"] or feats["planner"])
    have = {p["id"] for p in pool}
    missing = [i for i in services.team_player_ids(conn, team["id"]) if i not in have]
    for e in services.players_by_ids(conn, game["id"], missing):
        pool.append({"id": e["id"], "name": e["name"], "club": e["club"], "type": e["type"], "price": e["price"],
                     "status": "removed", "chance": None, "form": None, "total": None, "fixture": "", "inactive": True})
    public_cfg = {k: cfg.get(k) for k in ("types", "squad_slots", "lineup", "captain", "transfers", "chips",
                                           "format", "gameday_label", "scoring_note", "price_model")}
    public_cfg["club_cap"] = rules.effective_club_cap(cfg, game["stage"])
    public_cfg["budget"] = rules.effective_budget(cfg, game["stage"])
    return jsonify({
        "team": _team_json(conn, team, cfg),
        "game": {"code": game["code"], "name": game["name"], "sport": game["sport"], "stage": game["stage"],
                 "is_demo": bool(game["is_demo"]), "next_gameday": gd, "cfg": public_cfg},
        "pool": pool,
        "access": {"suggestions": feats["suggestions"], "planner": feats["planner"],
                   "tier": feats["tier"]["name"] if feats["tier"] else "Free"},
    })


@bp.route("/teams/<int:team_id>/save", methods=["POST"])
@auth.login_required
def save(team_id):
    conn = db.get_db()
    team, game, cfg, err = _load_team(team_id)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    ids = body.get("player_ids")
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
        return jsonify({"error": "player_ids must be a list of numbers."}), 400
    players = services.players_by_ids(conn, game["id"], ids)
    if len(players) != len(set(ids)):
        return jsonify({"error": "Some selected athletes do not exist in this game."}), 400

    old_ids = services.team_player_ids(conn, team["id"])
    initialized = bool(team["initialized"])
    budget = float(team["budget_total"])
    mid_budget_pending = (not initialized and team["mid_season"] and team["bank_input"] is not None)
    if mid_budget_pending:
        budget = sum(p["price"] for p in players) + float(team["bank_input"])
    check = rules.validate_squad(cfg, players, budget, game["stage"], require_complete=initialized)
    errors = list(check["errors"])
    if mid_budget_pending:
        errors = [e for e in errors if not e.startswith("Over budget")]

    chip = body.get("chip") or None
    chips = db.jl(team["chips"], {})
    chip_cfg = next((c for c in cfg.get("chips", []) if c["code"] == chip), None) if chip else None
    chip_unlimited = False
    if chip:
        if not chip_cfg or chip_cfg["effect"] != "unlimited_transfers":
            errors.append("That chip cannot be played from this page (only permanent Wildcard-style chips).")
        elif chips.get(chip, 0) < 1:
            errors.append(f"You have no {chip_cfg['name']} chip left.")
        else:
            chip_unlimited = True

    # captain / vice
    captain_id, vice_id = body.get("captain_id"), body.get("vice_id")
    pid_set = {p["id"] for p in players}
    if cfg.get("captain"):
        elig = set(cfg["captain"]["types"])
        for label, cid in (("Captain", captain_id), ("Vice-captain", vice_id)):
            if cid is not None:
                p = next((x for x in players if x["id"] == cid), None)
                if not p or cid not in pid_set:
                    errors.append(f"{label} must be in your squad.")
                elif p["type"] not in elig:
                    errors.append(f"{label} must be one of: {', '.join(sorted(elig))}.")
        if captain_id is not None and captain_id == vice_id:
            errors.append("Captain and vice-captain must be different athletes.")
    else:
        captain_id = vice_id = None

    complete = check["complete"]
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    hit = used = n_tr = 0
    new_free = team["free_transfers"]
    if initialized:
        n_tr = rules.count_transfers(old_ids, ids)
        hit, used = rules.transfer_cost(cfg, n_tr, team["free_transfers"], chip_unlimited)
        if not (cfg.get("transfers") or {}).get("unlimited") and not chip_unlimited:
            new_free = max(0, team["free_transfers"] - n_tr)
        if chip_unlimited:
            chips[chip] = chips.get(chip, 0) - 1
    now = time.time()
    conn.execute("DELETE FROM team_players WHERE team_id=?", (team["id"],))
    conn.executemany("INSERT INTO team_players(team_id, entity_id) VALUES (?,?)", [(team["id"], i) for i in ids])
    new_budget = budget if (mid_budget_pending and complete) else team["budget_total"]
    conn.execute(
        "UPDATE teams SET initialized=?, budget_total=?, free_transfers=?, chips=?, captain_id=?, vice_id=?, "
        "points_hit=points_hit+?, updated_at=? WHERE id=?",
        (1 if (initialized or complete) else 0, new_budget, new_free, json.dumps(chips), captain_id, vice_id, hit,
         now, team["id"]))
    conn.commit()
    team = db.q1(conn, "SELECT * FROM teams WHERE id=?", (team["id"],))
    msg = "Squad saved."
    if not complete:
        msg = "Draft saved. Complete all slots to lock in your squad."
    elif not initialized:
        msg = "Squad saved. Future changes now count as transfers."
    elif n_tr:
        msg = f"{n_tr} transfer(s) made" + (f", {hit} point(s) deducted." if hit else ", no points deducted.")
    return jsonify({"ok": True, "message": msg, "team": _team_json(conn, team, cfg), "points_hit": hit,
                    "cost": check["cost"], "bank": round(budget - check["cost"], 4)})


@bp.route("/teams/<int:team_id>/suggest", methods=["POST"])
@auth.login_required
def suggest(team_id):
    conn = db.get_db()
    team, game, cfg, err = _load_team(team_id)
    if err:
        return err
    feats = services.user_features(conn, g.user)
    body = request.get_json(silent=True) or {}
    mode = body.get("mode", "scratch")
    if mode not in ("scratch", "around", "transfers"):
        return jsonify({"error": "Unknown suggestion mode."}), 400
    if mode == "transfers" and not feats["planner"]:
        return jsonify({"error": "The transfer planner is part of a higher plan.", "upgrade": True}), 403
    if mode != "transfers" and not feats["suggestions"]:
        return jsonify({"error": "Team suggestions are part of a paid plan.", "upgrade": True}), 403

    gd, preds = predict.load_predictions(conn, game["id"])
    if not preds:
        return jsonify({"error": "No predictions yet. An admin needs to import fixtures and run predictions."}), 409
    cands = services.candidates(conn, game, preds)
    by_id = {c["id"]: c for c in cands}
    lam = predict.objective_lambda(cfg, body.get("objective", "points"))
    cap = rules.effective_club_cap(cfg, game["stage"])
    locked = [i for i in body.get("locked", []) if isinstance(i, int) and i in by_id]
    excluded = [i for i in body.get("excluded", []) if isinstance(i, int)]

    budget = float(team["budget_total"]) if team["initialized"] else rules.effective_budget(cfg, game["stage"])
    chip = body.get("chip") or None
    chips = db.jl(team["chips"], {})
    chip_cfg = next((c for c in cfg.get("chips", []) if c["code"] == chip), None) if chip else None
    unlimited = False
    if chip:
        if not chip_cfg or chips.get(chip, 0) < 1 or not chip_cfg["effect"].startswith("unlimited_transfers"):
            return jsonify({"error": "That chip is not available for planning."}), 400
        unlimited = True
        if chip_cfg["code"] == "limitless":
            budget = 10 ** 6

    current = None
    if mode == "transfers":
        current = services.team_player_ids(conn, team["id"]) if team["initialized"] else \
            [i for i in body.get("current_ids", []) if isinstance(i, int)]
        if not current:
            return jsonify({"error": "Pick your current squad first, then plan transfers."}), 400
        if not team["initialized"] and team["mid_season"] and team["bank_input"] is not None:
            budget = sum(by_id[i]["price"] for i in current if i in by_id) + float(team["bank_input"])
        if len(current) < rules.squad_size(cfg):
            return jsonify({"error": "Your current squad must be complete to plan transfers."}), 400
    res = predict.optimize_squad(cfg, cands, budget, cap, locked=locked, excluded=excluded, current_ids=current,
                                 free=team["free_transfers"], unlimited=unlimited, lam=lam)
    if not res["ok"]:
        return jsonify({"error": res["message"]}), 422
    out = {"gameday": gd, "objective": body.get("objective", "points"),
           "squad_ids": [p["id"] for p in res["squad"]], "starters": res["starters"], "bench": res["bench"],
           "captain_id": res["captain_id"], "vice_id": res["vice_id"], "expected_points": res["expected_points"],
           "cost": res["cost"], "value_change": res["value_change"], "budget": round(budget, 2)}
    if current is not None:
        out["transfers_in"] = [{"id": p["id"], "name": p["name"], "club": p["club"], "price": p["price"],
                                "ep": round(p["ep"], 2), "dv": p["dv"], "fixture": p["fixture"]}
                               for p in res["transfers_in"]]
        out["transfers_out"] = [{"id": p["id"], "name": p["name"], "club": p["club"], "price": p["price"],
                                 "ep": round(p["ep"], 2), "dv": p["dv"]} for p in res["transfers_out"]]
        out["n_transfers"] = res["n_transfers"]
        out["points_hit"] = res["points_hit"]
        out["net_points"] = res["net_points"]
        out["free_transfers"] = team["free_transfers"]
        singles = predict.best_single_transfers(cfg, cands, current, budget, cap, lam=lam, top=8)
        out["single_transfers"] = [{"out": {"id": s["out"]["id"], "name": s["out"]["name"], "price": s["out"]["price"],
                                            "ep": round(s["out"]["ep"], 2)},
                                    "in": {"id": s["in"]["id"], "name": s["in"]["name"], "price": s["in"]["price"],
                                           "ep": round(s["in"]["ep"], 2), "dv": s["in"]["dv"]},
                                    "gain": s["gain"], "ep_gain": s["ep_gain"], "dv_gain": s["dv_gain"]}
                                   for s in singles]
        out["chip_advice"] = _chip_advice(cfg, cands, current, budget, cap, chips, res, lam)
    return jsonify(out)


def _chip_advice(cfg, cands, current, budget, cap, chips, plan, lam):
    """Rough expected gain (points) of each chip you still hold, for the same game day."""
    advice = []
    by_id = {c["id"]: c for c in cands}
    for chip in cfg.get("chips", []):
        if chips.get(chip["code"], 0) < 1:
            continue
        gain = None
        eff = chip["effect"]
        if eff.startswith("unlimited_transfers"):
            b = 10 ** 6 if chip["code"] == "limitless" else budget
            fresh = predict.optimize_squad(cfg, cands, b, cap, unlimited=True, lam=0)
            if fresh["ok"]:
                gain = fresh["expected_points"] - plan["net_points"]
        elif eff == "bench_boost":
            best = predict.evaluate_squad(cfg, plan["squad"])
            gain = sum(by_id[i]["ep"] for i in best["bench"])
        elif eff == "captain_x3" and plan.get("captain_id") and cfg.get("captain"):
            gain = by_id[plan["captain_id"]]["ep"] * (3 - cfg["captain"]["multiplier"])
        advice.append({"code": chip["code"], "name": chip["name"],
                       "gain": None if gain is None else round(gain, 1)})
    return advice


@bp.route("/teams/<int:team_id>/rename", methods=["POST"])
@auth.login_required
def rename(team_id):
    conn = db.get_db()
    team, game, cfg, err = _load_team(team_id)
    if err:
        return err
    name = ((request.get_json(silent=True) or {}).get("name") or "").strip()
    if not 1 <= len(name) <= 40:
        return jsonify({"error": "Team name must be 1 to 40 characters."}), 400
    if db.q1(conn, "SELECT 1 FROM teams WHERE user_id=? AND game_id=? AND lower(name)=lower(?) AND id!=?",
             (g.user["id"], game["id"], name, team["id"])):
        return jsonify({"error": "You already have a team with that name in this game."}), 409
    conn.execute("UPDATE teams SET name=?, updated_at=? WHERE id=?", (name, time.time(), team["id"]))
    conn.commit()
    return jsonify({"ok": True, "name": name})
