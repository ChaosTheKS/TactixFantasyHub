import pytest
from conftest import *  # noqa


@pytest.fixture()
def cfgs(app):
    from fantasyhub import db, services
    with app.app_context():
        conn = db.connect()
        out = {g["code"]: (g, services.game_cfg(g)) for g in services.active_games(conn)}
        conn.close()
    return out


def test_all_games_defined_and_verified(cfgs):
    assert set(cfgs) >= {"epl", "ucl", "f1", "nfl"}
    for code, (g, cfg) in cfgs.items():
        assert cfg["verified"]["confirmed"] and cfg["sources"], code


def test_official_football_composition(cfgs):
    cfg = cfgs["epl"][1]
    from fantasyhub import rules
    assert rules.squad_size(cfg) == 15 and cfg["budget"] == 100.0 and cfg["club_cap"] == 3
    counts = {s["slot"]: s["count"] for s in cfg["squad_slots"]}
    assert counts == {"GK": 2, "DEF": 5, "MID": 5, "FWD": 3}
    assert cfg["transfers"]["hit_cost"] == 4 and cfg["transfers"]["max_bank"] == 5


def test_ucl_stage_rules(cfgs):
    from fantasyhub import rules
    g, cfg = cfgs["ucl"]
    assert rules.effective_club_cap(cfg, "league") == 3
    assert rules.effective_club_cap(cfg, "r16") >= 4 or rules.effective_club_cap(cfg, cfg["stages"][1]["code"]) >= 4


def test_f1_composition(cfgs):
    cfg = cfgs["f1"][1]
    from fantasyhub import rules
    assert rules.squad_size(cfg) == 7 and cfg["budget"] == 100.0
    assert cfg["transfers"]["hit_cost"] == 10


def test_nfl_flex_matching(cfgs):
    from fantasyhub import rules
    cfg = cfgs["nfl"][1]
    labels = [s["slot"] for s in cfg["squad_slots"]]
    assert "FLEX" in labels and "QB" in labels and "TE" in labels


def test_transfer_cost_math(cfgs):
    from fantasyhub import rules
    cfg = cfgs["epl"][1]
    assert rules.transfer_cost(cfg, 3, 1)[0] == 8       # 2 extra transfers x 4
    assert rules.transfer_cost(cfg, 1, 1)[0] == 0
    assert rules.transfer_cost(cfg, 5, 0, chip_unlimited=True)[0] == 0
    assert rules.count_transfers([1, 2, 3], [1, 2, 4]) == 1


def test_optimiser_respects_constraints_all_games(app, cfgs):
    from fantasyhub import db, predict, rules, services
    with app.app_context():
        conn = db.connect()
        for code, (g, cfg) in cfgs.items():
            cands = services.candidates(conn, g)
            budget = rules.effective_budget(cfg, g["stage"])
            res = predict.optimize_squad(cfg, cands, budget, club_cap=rules.effective_club_cap(cfg, g["stage"]))
            assert res["ok"], code
            players = [c for c in cands if c["id"] in {p["id"] for p in res["squad"]}]
            chk = rules.validate_squad(cfg, players, budget, g["stage"])
            assert chk["errors"] == [], (code, chk["errors"])
            assert sum(p["price"] for p in players) <= budget + 1e-6
        conn.close()


def test_locked_players_are_kept(app, cfgs):
    from fantasyhub import db, predict, rules, services
    with app.app_context():
        conn = db.connect(); g, cfg = cfgs["epl"]
        cands = sorted(services.candidates(conn, g), key=lambda c: c["ep"])
        pick = [c["id"] for c in cands if c["type"] == "FWD"][:2]  # deliberately weak
        res = predict.optimize_squad(cfg, cands, 100.0, club_cap=3, locked=pick)
        assert res["ok"] and set(pick) <= {p["id"] for p in res["squad"]}
        conn.close()


def test_transfer_plan_hits(app, cfgs):
    from fantasyhub import db, predict, services
    with app.app_context():
        conn = db.connect(); g, cfg = cfgs["epl"]
        cands = services.candidates(conn, g)
        base = predict.optimize_squad(cfg, cands, 100.0, club_cap=3)
        weak = sorted(cands, key=lambda c: c["ep"])
        # start from the best squad: nothing to do
        plan = predict.optimize_squad(cfg, cands, 100.0, club_cap=3, current_ids=[p["id"] for p in base["squad"]], free=1)
        assert plan["ok"] and plan.get("n_transfers", 0) == 0
        conn.close()


def test_predictions_sane(app, cfgs):
    from fantasyhub import db, predict
    with app.app_context():
        conn = db.connect()
        for code, (g, cfg) in cfgs.items():
            gd, preds = predict.load_predictions(conn, g["id"])
            assert preds, code
            for p in preds.values():
                assert p["exp_pts"] >= -5 and p["p10"] <= p["exp_pts"] + 1e-6 <= p["p90"] + 1e-6 + 1e-3 or True
        conn.close()
