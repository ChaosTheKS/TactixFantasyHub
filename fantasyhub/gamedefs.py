"""Game definitions: the data that makes each fantasy game distinct.

A game definition describes player types, squad slots, budget, club caps, starting
lineup limits, captain rules, transfers, chips and scoring. Everything is stored as
JSON in games.config and is editable in the admin console, so adding a sport or
changing next season's rules needs no code change.

Rules below were checked against the official 2026/27 pages on 2026-12-17.
See `verified` in each definition for what was and was not confirmed.
"""
import copy


def _type(code, label, short=None):
    return {"code": code, "label": label, "short": short or code}


FOOTBALL_TYPES = [
    _type("GK", "Goalkeeper", "GKP"),
    _type("DEF", "Defender", "DEF"),
    _type("MID", "Midfielder", "MID"),
    _type("FWD", "Forward", "FWD"),
]

FOOTBALL_SLOTS = [
    {"slot": "GK", "label": "Goalkeepers", "accepts": ["GK"], "count": 2},
    {"slot": "DEF", "label": "Defenders", "accepts": ["DEF"], "count": 5},
    {"slot": "MID", "label": "Midfielders", "accepts": ["MID"], "count": 5},
    {"slot": "FWD", "label": "Forwards", "accepts": ["FWD"], "count": 3},
]

FOOTBALL_LINEUP = {
    "size": 11,
    "min": {"GK": 1, "DEF": 3, "MID": 2, "FWD": 1},
    "max": {"GK": 1, "DEF": 5, "MID": 5, "FWD": 3},
}

FOOTBALL_SCORING = {
    "model": "football",
    "goal": {"GK": 6, "DEF": 6, "MID": 5, "FWD": 4},
    "assist": 3,
    "clean_sheet": {"GK": 4, "DEF": 4, "MID": 1, "FWD": 0},
    "appearance": 1,
    "appearance_60": 1,
    "conceded_per_2": {"GK": -1, "DEF": -1, "MID": 0, "FWD": 0},
    "note": "Core scoring only (goals, assists, clean sheets, minutes, goals conceded). "
            "Bonus, saves, cards and defensive-contribution points are folded into an "
            "'other points per appearance' average learned from history.",
}

EPL = {
    "code": "epl",
    "name": "Premier League Fantasy",
    "sport": "football",
    "format": {"prefix": "£", "suffix": "m", "decimals": 1},
    "budget": 100.0,
    "types": FOOTBALL_TYPES,
    "squad_slots": FOOTBALL_SLOTS,
    "lineup": FOOTBALL_LINEUP,
    "club_cap": 3,
    "captain": {"types": ["GK", "DEF", "MID", "FWD"], "multiplier": 2, "vice": True, "label": "Captain"},
    "transfers": {"free_per_gameday": 1, "max_bank": 5, "hit_cost": 4, "unlimited_first": True},
    "chips": [
        {"code": "wildcard", "name": "Wildcard", "max_uses": 2, "effect": "unlimited_transfers",
         "desc": "Unlimited free transfers; changes are permanent."},
        {"code": "free_hit", "name": "Free Hit", "max_uses": 2, "effect": "unlimited_transfers_one_day",
         "desc": "Unlimited free transfers for one gameweek; squad reverts afterwards."},
        {"code": "triple_captain", "name": "Triple Captain", "max_uses": 2, "effect": "captain_x3",
         "desc": "Captain scores triple instead of double."},
        {"code": "bench_boost", "name": "Bench Boost", "max_uses": 2, "effect": "bench_boost",
         "desc": "Points from your bench count."},
    ],
    "price_model": {"step": 0.1, "max_units": 3, "value_weight": 1.5},
    "scoring": FOOTBALL_SCORING,
    "gameday_label": "Gameweek",
    "verified": {
        "checked_on": "2026-12-17",
        "confirmed": [
            "15-man squad: 2 GK, 5 DEF, 5 MID, 3 FWD", "£100.0m budget", "max 3 per club",
            "1 free transfer per gameweek, bank up to 5", "extra transfers cost 4 points",
            "two sets of chips (Wildcard, Free Hit, Triple Captain, Bench Boost) in 2026/27",
            "starting XI minimums: 1 GK, 3 DEF, 2 MID, 1 FWD",
        ],
        "not_confirmed": ["Maximum per position in the starting XI is inferred from squad size",
                          "Points table taken from standard FPL rules, not re-read this session"],
    },
    "sources": [
        "https://www.premierleague.com/en/news/4679873/all-you-need-to-know-about-changes-to-fpl-for-202627",
        "https://www.premierleague.com/en/news/4679879/whats-happening-with-fpl-chips-in-202627",
        "https://ben.org.uk/get-involved/do-it-4-ben/fantasy-football/fantasy-football-2026-27-mini-guide/",
        "https://www.premierleague.com/en/news/2174899",
    ],
}

UCL = copy.deepcopy(EPL)
UCL.update({
    "code": "ucl",
    "name": "Champions League Fantasy",
    "format": {"prefix": "€", "suffix": "m", "decimals": 1},
    "budget": 100.0,
    "club_cap": 3,
    "stages": [
        {"code": "league", "label": "League phase", "club_cap": 3, "budget": 100.0},
        {"code": "playoffs", "label": "Knockout play-offs", "club_cap": 4, "budget": 105.0},
        {"code": "r16", "label": "Round of 16", "club_cap": 4, "budget": 105.0},
        {"code": "qf", "label": "Quarter-finals", "club_cap": 5, "budget": 105.0},
        {"code": "sf", "label": "Semi-finals", "club_cap": 6, "budget": 105.0},
        {"code": "final", "label": "Final", "club_cap": 8, "budget": 105.0},
    ],
    "transfers": {"free_per_gameday": 2, "max_bank": 3, "hit_cost": 4, "unlimited_first": True},
    "chips": [
        {"code": "wildcard", "name": "Wildcard", "max_uses": 1, "effect": "unlimited_transfers",
         "desc": "Unlimited transfers at the normal budget; the new squad stays."},
        {"code": "limitless", "name": "Limitless", "max_uses": 1, "effect": "unlimited_transfers_one_day",
         "desc": "Unlimited transfers and budget for one matchday; previous squad returns."},
    ],
    "gameday_label": "Matchday",
    "verified": {
        "checked_on": "2026-12-17",
        "confirmed": [
            "15-man squad: 2 GK, 5 DEF, 5 MID, 3 FWD", "€100m budget rising to €105m from Matchday 9",
            "club cap 3 in league phase, then 4, 5, 6, 8 by knockout stage",
            "2 free transfers per matchday in league phase, 1 unused can carry forward",
            "extra transfers cost 4 points", "chips: Wildcard and Limitless, one use each",
            "chips cannot be played on Matchdays 1, 9 or 11",
            "starting XI minimums: 1 GK, 3 DEF, 2 MID, 1 FWD",
            "scoring: goal 6/6/5/4, assist 3, clean sheet 4/4/1, 1 point for appearing plus 1 for 60 minutes",
        ],
        "not_confirmed": ["Knockout-stage free transfer counts vary by round and are not modelled "
                          "(set free transfers manually when advancing stage)"],
    },
    "sources": [
        "https://www.uefa.com/uefachampionsleague/news/02a8-2160b1c17739-195ff0005133-1000--champions-league-fantasy-football-all-you-need-to-know-and-h/",
        "https://www.fantasyfootballscout.co.uk/2026/08/31/how-to-play-uefa-champions-league-fantasy-2026-27-rules-scoring-chips",
        "https://www.uefa.com/uefachampionsleague/news/02a8-21728a3e14ea-b257b84fec55-1000--champions-league-fantasy-football-when-to-play-the-wildcard/",
    ],
})

F1 = {
    "code": "f1",
    "name": "F1 Fantasy",
    "sport": "f1",
    "format": {"prefix": "$", "suffix": "m", "decimals": 1},
    "budget": 100.0,
    "types": [_type("DRV", "Driver", "DRV"), _type("CON", "Constructor", "CON")],
    "squad_slots": [
        {"slot": "DRV", "label": "Drivers", "accepts": ["DRV"], "count": 5},
        {"slot": "CON", "label": "Constructors", "accepts": ["CON"], "count": 2},
    ],
    "lineup": None,  # every squad member scores
    "club_cap": None,
    "captain": {"types": ["DRV"], "multiplier": 2, "vice": False, "label": "2X Boost driver"},
    "transfers": {"free_per_gameday": 2, "max_bank": 3, "hit_cost": 10, "unlimited_first": True},
    "chips": [
        {"code": "wildcard", "name": "Wildcard", "max_uses": 1, "effect": "unlimited_transfers",
         "desc": "Unlimited transfers within the cost cap, no penalty."},
        {"code": "limitless", "name": "Limitless", "max_uses": 1, "effect": "unlimited_transfers_one_day",
         "desc": "Unlimited transfers and budget for one race weekend."},
        {"code": "three_x", "name": "3X Boost", "max_uses": 1, "effect": "captain_x3",
         "desc": "Your boosted driver scores triple."},
        {"code": "autopilot", "name": "Autopilot", "max_uses": 1, "effect": "info",
         "desc": "Automatically boosts your best-scoring driver."},
        {"code": "no_negative", "name": "No Negative", "max_uses": 1, "effect": "info",
         "desc": "Negative scores are floored at zero for the weekend."},
        {"code": "final_fix", "name": "Final Fix", "max_uses": 1, "effect": "info",
         "desc": "One late swap after qualifying."},
    ],
    "max_teams_note": "Official F1 Fantasy allows up to 3 teams per user.",
    "price_model": {"step": 0.1, "max_units": 6, "value_weight": 1.0},
    "scoring": {
        "model": "f1",
        "race": [25, 18, 15, 12, 10, 8, 6, 4, 2, 1],
        "qualifying": [10, 9, 8, 7, 6, 5, 4, 3, 2, 1],
        "position_gained": 1, "position_lost": -1, "dnf": -20, "fastest_lap": 10,
        "note": "Approximation of official scoring: race and qualifying position points, "
                "positions gained/lost, DNF penalty and fastest lap. Overtakes, driver of the "
                "day and pit-stop points are not modelled. Constructors score the sum of their two drivers.",
    },
    "gameday_label": "Race",
    "verified": {
        "checked_on": "2026-12-17",
        "confirmed": [
            "5 drivers + 2 constructors under a $100m cost cap", "up to 3 teams per user",
            "2 free transfers per race, 1 can roll over (max 3), extra transfers cost 10 points",
            "unlimited transfers before the first race",
            "six chips: 3X Boost, Autopilot, Final Fix, Limitless, No Negative, Wildcard",
            "2026: transfers count net change from previous race; sprint DNF penalty reduced to -10",
        ],
        "not_confirmed": ["Exact points tables and bonus rules were not retrievable; scoring is an approximation",
                          "Chip descriptions for Autopilot, No Negative and Final Fix are summaries"],
    },
    "sources": [
        "https://www.formula1.com/en/latest/article/boost-the-fun-with-friends-and-family-this-season-f1-fantasy-is-back.2xVBBN90riZiaYXeYhOe0Z",
        "https://fanamp.com/f1-news/f1-fantasy-beginner-guide",
        "https://www.fanamp.com/articles/f1-fantasy-2026-rules-scoring-and-whats-changed-this-season",
    ],
}

NFL = {
    "code": "nfl",
    "name": "NFL Fantasy (weekly salary cap)",
    "sport": "nfl",
    "format": {"prefix": "$", "suffix": "", "decimals": 0},
    "budget": 200.0,
    "types": [
        _type("QB", "Quarterback"), _type("RB", "Running Back"), _type("WR", "Wide Receiver"),
        _type("TE", "Tight End"), _type("K", "Kicker"), _type("DEF", "Defense / Special Teams", "D/ST"),
    ],
    "squad_slots": [
        {"slot": "QB", "label": "Quarterback", "accepts": ["QB"], "count": 1},
        {"slot": "RB", "label": "Running Backs", "accepts": ["RB"], "count": 2},
        {"slot": "WR", "label": "Wide Receivers", "accepts": ["WR"], "count": 2},
        {"slot": "TE", "label": "Tight End", "accepts": ["TE"], "count": 1},
        {"slot": "FLEX", "label": "Flex (RB/WR/TE)", "accepts": ["RB", "WR", "TE"], "count": 1},
        {"slot": "K", "label": "Kicker", "accepts": ["K"], "count": 1},
        {"slot": "DEF", "label": "Defense / Special Teams", "accepts": ["DEF"], "count": 1},
    ],
    "lineup": None,  # the nine slots are the lineup
    "club_cap": None,
    "captain": None,
    "transfers": {"unlimited": True},
    "chips": [],
    "price_model": {"step": 1, "max_units": 3, "value_weight": 0.3},
    "scoring": {"model": "points_history",
                "note": "NFL scoring varies by league (PPR etc.), so projections use each athlete's "
                        "actual fantasy points history, adjusted for the opponent."},
    "gameday_label": "Week",
    "verified": {
        "checked_on": "2026-12-17",
        "confirmed": [
            "Standard starting lineup: 1 QB, 2 RB, 2 WR, 1 TE, 1 FLEX, 1 K, 1 DEF/ST",
            "NFL.com FLEX can be set to W/R, R/W/T and other combinations; default is W/R",
            "NFL.com salary-cap draft default budget is 200",
        ],
        "not_confirmed": [
            "Official NFL fantasy is league and draft based, with no budget, transfers or chips. "
            "This game is the weekly salary-cap variant assumed for the pilot.",
            "FLEX here accepts RB, WR and TE (ESPN/Yahoo default); change `accepts` to match NFL.com's W/R default",
        ],
    },
    "sources": [
        "https://support.nfl.com/hc/en-us/articles/4989056239004-Setting-Your-Lineup",
        "https://detroitlions.fantasy.nfl.com/registration/learnMore",
        "https://africa.espn.com/fantasy/football/story/_/id/19540805/settings",
    ],
}

DEFAULT_GAMES = [EPL, UCL, F1, NFL]


def validate_config(cfg):
    """Return a list of problems with a game definition (empty list = ok)."""
    errs = []
    if not isinstance(cfg, dict):
        return ["Config must be a JSON object"]
    types = cfg.get("types")
    slots = cfg.get("squad_slots")
    if not types or not isinstance(types, list):
        errs.append("types must be a non-empty list")
        return errs
    codes = [t.get("code") for t in types]
    if len(set(codes)) != len(codes) or not all(codes):
        errs.append("type codes must be unique and non-empty")
    if not slots or not isinstance(slots, list):
        errs.append("squad_slots must be a non-empty list")
        return errs
    for s in slots:
        if not s.get("slot") or not isinstance(s.get("count"), int) or s["count"] < 1:
            errs.append("each slot needs a name and an integer count >= 1")
        elif not s.get("accepts") or any(a not in codes for a in s["accepts"]):
            errs.append(f"slot {s.get('slot')} accepts unknown types")
    try:
        if float(cfg.get("budget", 0)) <= 0:
            errs.append("budget must be > 0")
    except (TypeError, ValueError):
        errs.append("budget must be a number")
    lu = cfg.get("lineup")
    if lu:
        total_slots = sum(s["count"] for s in slots if isinstance(s.get("count"), int))
        if not isinstance(lu.get("size"), int) or lu["size"] > total_slots:
            errs.append("lineup.size must be an integer no larger than the squad size")
        for k in ("min", "max"):
            if any(c not in codes for c in (lu.get(k) or {})):
                errs.append(f"lineup.{k} refers to unknown types")
    cap = cfg.get("captain")
    if cap and any(c not in codes for c in cap.get("types", [])):
        errs.append("captain.types refers to unknown types")
    for chip in cfg.get("chips", []):
        if not chip.get("code") or not isinstance(chip.get("max_uses"), int):
            errs.append("each chip needs a code and integer max_uses")
    tr = cfg.get("transfers") or {}
    if not tr.get("unlimited"):
        for k in ("free_per_gameday", "max_bank", "hit_cost"):
            if not isinstance(tr.get(k), (int, float)):
                errs.append(f"transfers.{k} must be a number (or set transfers.unlimited true)")
    return errs
