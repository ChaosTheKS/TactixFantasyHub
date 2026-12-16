"""Bootstrap data: games, subscription tiers, the two primary admins and DEMO data.

The demo dataset is entirely fictional (invented clubs, drivers and players) so that nothing
in the pilot pretends to be real current data. Replace it through Admin > Data import.
"""
import json
import os
import secrets
import time

import numpy as np

from . import auth, config, db, gamedefs, scoring

FIRST = ("Alex Ben Carlos Dario Elias Felix Gabriel Hugo Ivan Jonas Kai Leo Mateo Nico Omar Pablo Quinn Rafael "
         "Samir Tomas Ugo Viktor Wes Xavier Yusuf Zane Aiden Bruno Cedric Dmitri Emil Fabian Gustavo Hassan "
         "Idris Jamal Kofi Lucas Marco Niels Oscar Pedro Rui Stefan Theo Umar Vince Willem").split()
LAST = ("Alder Brandt Castell Dorsey Eriksen Farrow Galvez Hartmann Ivanov Jorgensen Kovac Lindqvist Moreau "
        "Novak Okafor Petrov Quintero Rasmus Silva Tanaka Ueda Varga Weiss Xu Yilmaz Zielinski Adeyemi Bianchi "
        "Costa Duarte Esposito Fontaine Greco Haruki Ibarra Jansen Kessler Lemaire Marin Nakamura Ortega Pires "
        "Quaranta Rossi Santos Torres Urbano Vidal Wagner Yamada Zoric").split()

EPL_CLUBS = ["Ashford Rovers", "Brightmoor United", "Carrowdale City", "Dunmere Athletic", "Eastlake Town",
             "Fenwick Albion", "Glenhaven FC", "Harcourt Wanderers", "Ironvale County", "Jesmond Park",
             "Kingsmere Borough", "Lowfield Rangers", "Marlowe Hotspur", "Northbridge FC", "Oakhurst Town",
             "Pennington Villa", "Queensway United", "Ridgecroft City", "Stonebrook Athletic", "Thornbury Wanderers"]
UCL_CLUBS = ["Alpenrose SC", "Baltica 1910", "Corvina Calcio", "Dalmore FK", "Estrela Lisboa", "Fjordby IF",
             "Granada Sol", "Helmstad 04", "Isar München", "Jadran Split", "Kestrel Athletic", "Lumière Lyon",
             "Montclair FC", "Nordhavn BK", "Olympos Piraeus", "Porto Bianco"]
F1_TEAMS = ["Aurora Racing", "Boreal Motorsport", "Cinder GP", "Delta Apex", "Ember Racing", "Falcon Works",
            "Gale Dynamics", "Helix Speed", "Ion Racing", "Jade Motorsport"]
F1_RACES = ["Harbour GP", "Desert GP", "Alpine GP", "Coastal GP", "Forest GP", "Metro GP", "Island GP",
            "Canyon GP", "Lakeside GP", "Summit GP", "Prairie GP", "Neon GP", "Glacier GP", "Bayou GP"]
NFL_TEAMS = ["Ashport Harbor Kings", "Blue Ridge Foxes", "Capitol Wolves", "Dunes Scorpions", "Eastgate Ironmen",
             "Foxhollow Rangers", "Granite Bears", "Highland Falcons", "Iron Coast Titans", "Juniper Stags",
             "Keystone Miners", "Lakeshore Pilots"]


class NameGen:
    def __init__(self, rng):
        self.rng, self.used = rng, set()

    def next(self):
        while True:
            n = f"{self.rng.choice(FIRST)} {self.rng.choice(LAST)}"
            if n not in self.used:
                self.used.add(n)
                return n


def _sig(x):
    return 1 / (1 + np.exp(-x))


# ----------------------------------------------------------------------------- core data

def seed_games(conn):
    for i, g in enumerate(gamedefs.DEFAULT_GAMES):
        if db.q1(conn, "SELECT 1 FROM games WHERE code=?", (g["code"],)):
            continue
        stage = g["stages"][0]["code"] if g.get("stages") else ""
        db.ex(conn, "INSERT INTO games(code, name, sport, config, stage, active, is_demo, sort_order) VALUES (?,?,?,?,?,1,1,?)",
              (g["code"], g["name"], g["sport"], json.dumps(g), stage, i))
    conn.commit()


def seed_tiers(conn):
    if db.q1(conn, "SELECT 1 FROM tiers LIMIT 1"):
        return
    rows = [
        ("free", "Free", "Build and manage one team per game by hand.", 0, 1, 0, 0, 0),
        ("tier1", "Starter", "Two teams per game and team suggestions.", 29900, 2, 1, 0, 1),
        ("tier2", "Pro", "Three teams per game, suggestions and the transfer planner.", 59900, 3, 1, 1, 2),
        ("tier3", "Elite", "Five teams per game with every tool unlocked.", 99900, 5, 1, 1, 3),
    ]
    for code, name, desc, price, teams, sug, plan, order in rows:
        db.ex(conn, "INSERT INTO tiers(code, name, description, price_minor, currency, interval, max_teams_per_game, "
                    "allow_suggestions, allow_planner, games, active, sort_order) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
              (code, name, desc, price, "INR", "month", teams, sug, plan, "*", 1, order))
    conn.commit()


def seed_admins(conn):
    """Create the two primary admins if none exist. Returns list of (email, password) created."""
    if db.q1(conn, "SELECT 1 FROM users WHERE is_primary=1"):
        return []
    created = []
    emails = [os.environ.get("FH_ADMIN1_EMAIL", "admin1@fantasyhub.local"),
              os.environ.get("FH_ADMIN2_EMAIL", "admin2@fantasyhub.local")]
    for n, email in enumerate(emails, 1):
        pw = os.environ.get(f"FH_ADMIN{n}_PASSWORD") or (secrets.token_urlsafe(9) + "Aa1")
        db.ex(conn, "INSERT INTO users(email, name, password_hash, role, is_primary, perms, must_change_password, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
              (email.lower(), f"Primary admin {n}", auth.hash_password(pw), "admin", 1, "[]", 1, time.time()))
        created.append((email, pw))
    conn.commit()
    os.makedirs(config.DATA_DIR, exist_ok=True)
    path = os.path.join(config.DATA_DIR, "initial_credentials.txt")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("Initial primary admin logins. You must change each password at first login.\n"
                "Delete this file after you have done so.\n\n")
        for e, p in created:
            f.write(f"{e}   {p}\n")
    return created


# ----------------------------------------------------------------------------- demo: football

def _pair(rng, items):
    items = list(items)
    rng.shuffle(items)
    return [(items[i], items[i + 1]) if rng.random() < 0.5 else (items[i + 1], items[i])
            for i in range(0, len(items) - 1, 2)]


def demo_football(conn, game, clubs, rng, past=16, future=2):
    cfg = db.jl(game["config"])
    sc = cfg["scoring"]
    names = NameGen(rng)
    nprng = np.random.default_rng(rng.randint(0, 10 ** 9))
    gid = game["id"]
    comp = [("GK", 2), ("DEF", 6), ("MID", 6), ("FWD", 4)]
    starters = {"GK": 1, "DEF": 4, "MID": 4, "FWD": 2}
    price_rng = {"GK": (4.0, 5.5), "DEF": (4.0, 7.0), "MID": (4.5, 12.0), "FWD": (4.5, 12.5)}
    gw = {"GK": 0.0, "DEF": 0.06, "MID": 0.12, "FWD": 0.25}
    aw = {"GK": 0.0, "DEF": 0.07, "MID": 0.16, "FWD": 0.14}
    club_t = {}
    players = {}
    for c in clubs:
        club_t[c] = {"att": float(np.exp(nprng.normal(0, 0.25))), "dfn": float(np.exp(nprng.normal(0, 0.2))),
                     "q": float(nprng.normal(0, 1))}
        plist = []
        for typ, cnt in comp:
            sk = sorted((float(nprng.normal(0, 1)) for _ in range(cnt)), reverse=True)
            for rank, s in enumerate(sk):
                lo, hi = price_rng[typ]
                price = round(lo + (hi - lo) * float(_sig(0.9 * (s + 0.8 * club_t[c]["q"]))), 1)
                p_start = 0.9 if rank < starters[typ] else 0.2
                eid = db.ex(conn, "INSERT INTO entities(game_id, name, club, type, price, status) VALUES (?,?,?,?,?, 'available')",
                            (gid, names.next(), c, typ, price))
                plist.append({"id": eid, "type": typ, "skill": s, "p_start": p_start})
        gws = np.array([gw[p["type"]] * np.exp(0.5 * p["skill"]) for p in plist])
        aws = np.array([aw[p["type"]] * np.exp(0.5 * p["skill"]) for p in plist])
        for p, a, b in zip(plist, gws / gws.sum(), aws / aws.sum()):
            p["gshare"], p["ashare"] = float(a), float(b)
        players[c] = plist
    mu_h, mu_a = 1.45, 1.15
    for gd in range(1, past + future + 1):
        for h, a in _pair(rng, clubs):
            if gd > past:
                db.ex(conn, "INSERT INTO fixtures(game_id, gameday, home, away, status) VALUES (?,?,?,?, 'scheduled')",
                      (gid, gd, h, a))
                continue
            hg = int(nprng.poisson(mu_h * club_t[h]["att"] * club_t[a]["dfn"]))
            ag = int(nprng.poisson(mu_a * club_t[a]["att"] * club_t[h]["dfn"]))
            db.ex(conn, "INSERT INTO fixtures(game_id, gameday, home, away, status, home_goals, away_goals) "
                        "VALUES (?,?,?,?, 'played', ?, ?)", (gid, gd, h, a, hg, ag))
            for club, tg, og in ((h, hg, ag), (a, ag, hg)):
                pl = players[club]
                minutes = []
                for p in pl:
                    if nprng.random() < p["p_start"]:
                        minutes.append(90 if nprng.random() < 0.65 else int(nprng.integers(55, 89)))
                    else:
                        minutes.append(0 if nprng.random() < 0.75 else int(nprng.integers(12, 40)))
                m = np.array(minutes)
                gws = np.array([p["gshare"] for p in pl]) * (m > 0)
                goals = np.zeros(len(pl), dtype=int)
                assists = np.zeros(len(pl), dtype=int)
                if tg and gws.sum() > 0:
                    for _ in range(tg):
                        scorer = int(nprng.choice(len(pl), p=gws / gws.sum()))
                        goals[scorer] += 1
                        if nprng.random() < 0.7:
                            aws2 = np.array([p["ashare"] for p in pl]) * (m > 0)
                            aws2[scorer] = 0
                            if aws2.sum() > 0:
                                assists[int(nprng.choice(len(pl), p=aws2 / aws2.sum()))] += 1
                for i, p in enumerate(pl):
                    if m[i] == 0 and nprng.random() < 0.8:
                        continue  # unused substitute: no row, like a real data feed
                    other = float(nprng.choice([0, 0, 0, 1, 1, 2, 3])) * (0.5 if p["type"] != "GK" else 1.0)
                    pts = float(scoring.football_points(sc, p["type"], int(m[i]), int(goals[i]), int(assists[i]),
                                                        int(og == 0), og, other))
                    conn.execute(
                        "INSERT INTO stats(entity_id, game_id, gameday, opponent, minutes, goals, assists, clean_sheet, points, extra) "
                        "VALUES (?,?,?,?,?,?,?,?,?, '{}')",
                        (p["id"], gid, gd, a if club == h else h, int(m[i]), int(goals[i]), int(assists[i]),
                         int(og == 0), pts))


# ----------------------------------------------------------------------------- demo: F1

def demo_f1(conn, game, rng, past=10, future=2):
    cfg = db.jl(game["config"])
    sc = cfg["scoring"]
    nprng = np.random.default_rng(rng.randint(0, 10 ** 9))
    names = NameGen(rng)
    gid = game["id"]
    team_pace = sorted((float(nprng.normal(0, 3)) for _ in F1_TEAMS), reverse=True)
    drivers = []
    for t, tp in zip(F1_TEAMS, team_pace):
        for _ in range(2):
            pace = tp + float(nprng.normal(0, 1.5))
            drivers.append({"team": t, "name": names.next(), "pace": pace})
    order = sorted(range(len(drivers)), key=lambda i: -drivers[i]["pace"])
    for rank, i in enumerate(order):
        d = drivers[i]
        d["price"] = round(30.0 - 24.0 * rank / (len(drivers) - 1), 1)
        d["id"] = db.ex(conn, "INSERT INTO entities(game_id, name, club, type, price) VALUES (?,?,?,'DRV',?)",
                        (gid, d["name"], d["team"], d["price"]))
    cons = {}
    for t, tp in zip(F1_TEAMS, team_pace):
        pace = np.mean([d["pace"] for d in drivers if d["team"] == t])
        cons[t] = {"pace": pace}
    for rank, t in enumerate(sorted(cons, key=lambda x: -cons[x]["pace"])):
        cons[t]["price"] = round(30.0 - 24.0 * rank / (len(cons) - 1), 1)
        cons[t]["id"] = db.ex(conn, "INSERT INTO entities(game_id, name, club, type, price) VALUES (?,?,?,'CON',?)",
                              (gid, t, t, cons[t]["price"]))
    D = len(drivers)
    pace = np.array([d["pace"] for d in drivers])
    for gd in range(1, past + future + 1):
        race = F1_RACES[(gd - 1) % len(F1_RACES)]
        if gd > past:
            db.ex(conn, "INSERT INTO fixtures(game_id, gameday, home, away, status) VALUES (?,?,?,'', 'scheduled')",
                  (gid, gd, race))
            continue
        db.ex(conn, "INSERT INTO fixtures(game_id, gameday, home, away, status) VALUES (?,?,?,'', 'played')",
              (gid, gd, race))
        q = pace + nprng.normal(0, 2.5, D)
        qual = np.argsort(np.argsort(-q)) + 1
        r = pace + 0.4 * (q - pace) + nprng.normal(0, 3.0, D)
        dnf = nprng.random(D) < 0.08
        finish = np.argsort(np.argsort(-np.where(dnf, -1e9, r))) + 1
        fl = np.zeros(D, dtype=int)
        cand = [i for i in range(D) if not dnf[i] and finish[i] <= 8]
        if cand:
            fl[int(nprng.choice(cand))] = 1
        pts = scoring.f1_driver_points(sc, qual, finish, dnf, fl)
        team_pts = {t: 0.0 for t in F1_TEAMS}
        for i, d in enumerate(drivers):
            team_pts[d["team"]] += float(pts[i])
            conn.execute("INSERT INTO stats(entity_id, game_id, gameday, points, extra) VALUES (?,?,?,?,?)",
                         (d["id"], gid, gd, float(pts[i]),
                          json.dumps({"grid": int(qual[i]), "finish": int(finish[i]), "dnf": int(dnf[i])})))
        for t, c in cons.items():
            conn.execute("INSERT INTO stats(entity_id, game_id, gameday, points, extra) VALUES (?,?,?,?, '{}')",
                         (c["id"], gid, gd, team_pts[t]))


# ----------------------------------------------------------------------------- demo: NFL

def demo_nfl(conn, game, rng, past=10, future=2):
    nprng = np.random.default_rng(rng.randint(0, 10 ** 9))
    names = NameGen(rng)
    gid = game["id"]
    comp = {"QB": (2, 18, 4.0), "RB": (3, 11, 4.0), "WR": (4, 10, 4.0), "TE": (2, 7, 3.0), "K": (1, 7, 1.2),
            "DEF": (1, 7, 2.5)}
    defense = {t: float(np.exp(nprng.normal(0, 0.15))) for t in NFL_TEAMS}
    ents = []
    for t in NFL_TEAMS:
        for typ, (cnt, mean, spread) in comp.items():
            for rank in range(cnt):
                z = float(nprng.normal(0, 1))
                m = max(2.0, mean + spread * z) * (1.0 if rank == 0 else 0.35)
                name = f"{t.split()[-1]} D/ST" if typ == "DEF" else names.next()
                price = max(3, int(round(m * 2.4)))
                eid = db.ex(conn, "INSERT INTO entities(game_id, name, club, type, price) VALUES (?,?,?,?,?)",
                            (gid, name, t, typ, price))
                ents.append({"id": eid, "club": t, "type": typ, "mean": m, "p": 0.97 if rank == 0 else 0.15})
    for wk in range(1, past + future + 1):
        pairs = _pair(rng, NFL_TEAMS)
        opp = {}
        for h, a in pairs:
            opp[h], opp[a] = a, h
            if wk > past:
                db.ex(conn, "INSERT INTO fixtures(game_id, gameday, home, away, status) VALUES (?,?,?,?, 'scheduled')",
                      (gid, wk, h, a))
            else:
                db.ex(conn, "INSERT INTO fixtures(game_id, gameday, home, away, status, home_goals, away_goals) "
                            "VALUES (?,?,?,?, 'played', ?, ?)",
                      (gid, wk, h, a, int(nprng.integers(7, 38)), int(nprng.integers(7, 38))))
        if wk > past:
            continue
        for e in ents:
            if nprng.random() > e["p"]:
                continue
            m = e["mean"] * defense[opp[e["club"]]]
            pts = round(float(max(-2.0, nprng.normal(m, 0.45 * m))), 1)
            conn.execute("INSERT INTO stats(entity_id, game_id, gameday, opponent, points, extra) VALUES (?,?,?,?,?, '{}')",
                         (e["id"], gid, wk, opp[e["club"]], pts))


def seed_demo(conn, seed=7, predict=True):
    """Fill every game that has no athletes yet with fictional demo data."""
    import random
    from . import predict as pred
    rng = random.Random(seed)
    for g in db.q(conn, "SELECT * FROM games ORDER BY sort_order"):
        if db.q1(conn, "SELECT 1 FROM entities WHERE game_id=? LIMIT 1", (g["id"],)):
            continue
        {"epl": lambda: demo_football(conn, g, EPL_CLUBS, rng),
         "ucl": lambda: demo_football(conn, g, UCL_CLUBS, rng, past=6, future=2),
         "f1": lambda: demo_f1(conn, g, rng),
         "nfl": lambda: demo_nfl(conn, g, rng)}.get(g["code"], lambda: None)()
        conn.commit()
        if predict and db.q1(conn, "SELECT 1 FROM entities WHERE game_id=? LIMIT 1", (g["id"],)):
            try:
                pred.run_predictions(conn, g["id"], sims=2000, seed=1)
            except ValueError:
                pass


def bootstrap(conn, demo=True):
    seed_games(conn)
    seed_tiers(conn)
    created = seed_admins(conn)
    if demo:
        seed_demo(conn)
    return created
