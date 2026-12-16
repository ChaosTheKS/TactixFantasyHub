"""Squad rule engine: slot matching, budget, club caps, lineup and transfer maths.

All functions take plain dicts so they can be tested without a database.
A player dict needs: id, type, club, price. Optional: status, active.
"""
from . import gamedefs  # noqa: F401  (re-exported for convenience)


def fmt_money(cfg, value):
    f = cfg.get("format") or {}
    d = int(f.get("decimals", 1))
    return f"{f.get('prefix', '')}{value:.{d}f}{f.get('suffix', '')}"


def squad_size(cfg):
    return sum(s["count"] for s in cfg["squad_slots"])


def stage_info(game_cfg, stage_code):
    for st in game_cfg.get("stages") or []:
        if st["code"] == stage_code:
            return st
    return None


def effective_budget(cfg, stage_code=""):
    st = stage_info(cfg, stage_code)
    return float(st["budget"]) if st else float(cfg["budget"])


def effective_club_cap(cfg, stage_code=""):
    st = stage_info(cfg, stage_code)
    if st and st.get("club_cap"):
        return int(st["club_cap"])
    cap = cfg.get("club_cap")
    return int(cap) if cap else None


def slot_type_bounds(cfg):
    """Per-type (min, max) counts in a squad, derived from slots that may accept several types.

    A slot accepting a single type forces that type; a multi-type slot (FLEX) lets any of its
    types exceed its single-type minimum by up to the number of such slots.
    """
    lower, upper = {}, {}
    for t in cfg["types"]:
        lower[t["code"]] = 0
        upper[t["code"]] = 0
    for s in cfg["squad_slots"]:
        acc = s["accepts"]
        if len(acc) == 1:
            lower[acc[0]] += s["count"]
            upper[acc[0]] += s["count"]
    for s in cfg["squad_slots"]:
        acc = s["accepts"]
        if len(acc) > 1:
            for a in acc:
                upper[a] += s["count"]
    return lower, upper


def _expand_slots(cfg):
    out = []
    for s in cfg["squad_slots"]:
        for i in range(s["count"]):
            out.append({"slot": s["slot"], "idx": i, "accepts": set(s["accepts"]), "label": s["label"]})
    return out


def assign_slots(cfg, players):
    """Bipartite matching of players to slots. Returns (assignment, unmatched_players).

    assignment: list aligned with expanded slots, each item is a player id or None.
    """
    slots = _expand_slots(cfg)
    match_slot = [None] * len(slots)  # slot index -> player index

    def try_player(pi, seen):
        for si, sl in enumerate(slots):
            if players[pi]["type"] in sl["accepts"] and si not in seen:
                seen.add(si)
                if match_slot[si] is None or try_player(match_slot[si], seen):
                    match_slot[si] = pi
                    return True
        return False

    unmatched = []
    # Place single-type-slot players first by processing most constrained types first
    order = sorted(range(len(players)), key=lambda i: players[i]["type"])
    for pi in order:
        if not try_player(pi, set()):
            unmatched.append(players[pi])
    assignment = []
    for si, sl in enumerate(slots):
        pi = match_slot[si]
        assignment.append({"slot": sl["slot"], "idx": sl["idx"], "label": sl["label"],
                           "player_id": players[pi]["id"] if pi is not None else None})
    return assignment, unmatched


def validate_squad(cfg, players, budget_total, stage_code="", require_complete=True):
    """Validate a squad. Returns dict(ok, errors, cost, bank, complete, assignment)."""
    errors = []
    size = squad_size(cfg)
    ids = [p["id"] for p in players]
    if len(set(ids)) != len(ids):
        errors.append("The same athlete is selected more than once.")
    if len(players) > size:
        errors.append(f"A squad has at most {size} athletes (you have {len(players)}).")

    for p in players:
        if p.get("active", 1) in (0, False):
            errors.append(f"{p['name']} is no longer available in this game.")

    assignment, unmatched = assign_slots(cfg, players[:])
    if unmatched:
        labels = {t["code"]: t["label"] for t in cfg["types"]}
        lower, upper = slot_type_bounds(cfg)
        counts = {}
        for p in players:
            counts[p["type"]] = counts.get(p["type"], 0) + 1
        for t, c in counts.items():
            if c > upper.get(t, 0):
                errors.append(f"Too many {labels.get(t, t)}s: {c} selected, at most {upper.get(t, 0)} allowed.")
        if not any("Too many" in e for e in errors):
            errors.append("This combination does not fit the squad slots.")

    cap = effective_club_cap(cfg, stage_code)
    if cap:
        by_club = {}
        for p in players:
            by_club[p["club"]] = by_club.get(p["club"], 0) + 1
        for club, c in sorted(by_club.items()):
            if c > cap:
                errors.append(f"Too many athletes from {club}: {c} selected, at most {cap} allowed.")

    cost = round(sum(float(p["price"]) for p in players), 4)
    if cost > budget_total + 1e-6:
        errors.append(f"Over budget by {fmt_money(cfg, cost - budget_total)}.")
    complete = len(players) == size and not unmatched
    if require_complete and not complete:
        errors.append(f"Squad incomplete: {len(players)} of {size} athletes selected.")
    return {
        "ok": not errors,
        "errors": errors,
        "cost": cost,
        "bank": round(budget_total - cost, 4),
        "complete": complete,
        "assignment": assignment,
    }


def choose_lineup(cfg, players, score):
    """Pick the starting lineup maximising `score` (dict id -> value) within lineup limits.

    Returns (starter_ids, bench_ids). With no lineup config every player starts.
    """
    lu = cfg.get("lineup")
    if not lu:
        return [p["id"] for p in players], []
    mins, maxs = lu.get("min", {}), lu.get("max", {})
    by_type = {}
    for p in players:
        by_type.setdefault(p["type"], []).append(p)
    for t in by_type:
        by_type[t].sort(key=lambda p: -score.get(p["id"], 0))
    chosen, counts = [], {}
    for t, need in mins.items():
        take = by_type.get(t, [])[:need]
        chosen.extend(take)
        counts[t] = len(take)
    rest = [p for t, lst in by_type.items() for p in lst[counts.get(t, 0):]]
    rest.sort(key=lambda p: -score.get(p["id"], 0))
    for p in rest:
        if len(chosen) >= lu["size"]:
            break
        if counts.get(p["type"], 0) < maxs.get(p["type"], 99):
            chosen.append(p)
            counts[p["type"]] = counts.get(p["type"], 0) + 1
    ids = {p["id"] for p in chosen}
    return [p["id"] for p in chosen], [p["id"] for p in players if p["id"] not in ids]


def validate_lineup(cfg, players, starter_ids):
    lu = cfg.get("lineup")
    if not lu:
        return []
    errs = []
    st = [p for p in players if p["id"] in set(starter_ids)]
    if len(st) != lu["size"]:
        errs.append(f"Starting lineup must have {lu['size']} athletes.")
    counts = {}
    for p in st:
        counts[p["type"]] = counts.get(p["type"], 0) + 1
    for t, m in lu.get("min", {}).items():
        if counts.get(t, 0) < m:
            errs.append(f"Starting lineup needs at least {m} of type {t}.")
    for t, m in lu.get("max", {}).items():
        if counts.get(t, 0) > m:
            errs.append(f"Starting lineup allows at most {m} of type {t}.")
    return errs


def count_transfers(old_ids, new_ids):
    """Number of athletes replaced (net change, as in the 2026 F1 and FPL rules)."""
    return len(set(old_ids) - set(new_ids))


def transfer_cost(cfg, transfers, free, chip_unlimited=False):
    """Return (points_hit, free_used). Unlimited chips cost nothing."""
    tr = cfg.get("transfers") or {}
    if tr.get("unlimited") or chip_unlimited:
        return 0, 0
    extra = max(0, transfers - free)
    return extra * int(tr.get("hit_cost", 0)), min(transfers, free)


def roll_free_transfers(cfg, current):
    tr = cfg.get("transfers") or {}
    if tr.get("unlimited"):
        return 0
    return min(int(tr.get("max_bank", 0)), current + int(tr.get("free_per_gameday", 0)))
