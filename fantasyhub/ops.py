"""Game operations an admin triggers: close a game day, advance a competition stage."""
import json

from . import db, rules


def close_gameday(conn, game_id, gameday):
    """Mark a game day's fixtures played and grant the next set of free transfers to every team.

    Returns the number of teams updated.
    """
    game = db.q1(conn, "SELECT * FROM games WHERE id=?", (game_id,))
    cfg = db.jl(game["config"], {})
    conn.execute("UPDATE fixtures SET status='played' WHERE game_id=? AND gameday=?", (game_id, gameday))
    n = 0
    for t in db.q(conn, "SELECT id, free_transfers FROM teams WHERE game_id=? AND initialized=1", (game_id,)):
        conn.execute("UPDATE teams SET free_transfers=? WHERE id=?",
                     (rules.roll_free_transfers(cfg, t["free_transfers"]), t["id"]))
        n += 1
    conn.commit()
    return n


def advance_stage(conn, game_id, new_stage):
    """Move a competition to a new stage; raises team budgets by the stage's budget increase."""
    game = db.q1(conn, "SELECT * FROM games WHERE id=?", (game_id,))
    cfg = db.jl(game["config"], {})
    old = rules.effective_budget(cfg, game["stage"])
    new_info = rules.stage_info(cfg, new_stage)
    if not new_info:
        raise ValueError("Unknown stage")
    delta = float(new_info["budget"]) - old
    if delta:
        conn.execute("UPDATE teams SET budget_total = budget_total + ? WHERE game_id=?", (delta, game_id))
    conn.execute("UPDATE games SET stage=? WHERE id=?", (new_stage, game_id))
    conn.commit()
    return delta
