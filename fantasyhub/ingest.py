"""Data ingestion: CSV / Excel uploads, manual rows and live JSON API connectors.

Every route ends in `ingest_rows`, which validates row by row, stores what is valid,
reports what is not, and writes an entry to the import log.
"""
import csv
import io
import json
import os
import re
import time

from . import db, scoring

KINDS = {
    "athletes": {
        "required": ["name", "club", "type", "price"],
        "optional": ["status", "chance", "external_id", "active"],
        "example": ["Alex Rivera", "Northbridge FC", "MID", "7.5", "available", "", "", "1"],
        "help": "One row per athlete. Existing athletes are matched on external_id, else name + club.",
    },
    "fixtures": {
        "required": ["gameday", "home"],
        "optional": ["away", "kickoff", "status"],
        "example": ["17", "Northbridge FC", "Oakhurst Town", "2026-12-20 15:00", "scheduled"],
        "help": "Matches (or races: put the race name in 'home' and leave 'away' empty).",
    },
    "results": {
        "required": ["gameday", "home", "away", "home_goals", "away_goals"],
        "optional": [],
        "example": ["16", "Northbridge FC", "Oakhurst Town", "2", "1"],
        "help": "Final scores. Marks the fixture as played, or creates it as played.",
    },
    "stats": {
        "required": ["gameday"],
        "optional": ["external_id", "name", "club", "minutes", "goals", "assists", "clean_sheet", "points",
                     "opponent", "grid", "finish", "dnf"],
        "example": ["16", "", "Alex Rivera", "Northbridge FC", "90", "1", "0", "0", "8", "Oakhurst Town", "", "", ""],
        "help": "One row per athlete per game day. Identify the athlete by external_id or name + club. "
                "F1 rows use grid, finish and dnf (1 = did not finish). Other sports usually need only points.",
    },
}

VALID_STATUS = {"available", "doubt", "out", "suspended"}


class IngestError(Exception):
    pass


# ----------------------------------------------------------------------------- reading files

def _norm_header(h):
    return re.sub(r"[^a-z0-9]+", "_", str(h or "").strip().lower()).strip("_")


def read_table(filename, data):
    """Parse CSV or XLSX bytes into a list of dicts with normalised header names."""
    name = (filename or "").lower()
    rows = []
    if name.endswith(".xlsx") or name.endswith(".xlsm"):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb[wb.sheetnames[0]]
        it = ws.iter_rows(values_only=True)
        try:
            header = [_norm_header(h) for h in next(it)]
        except StopIteration:
            return []
        for r in it:
            if r is None or all(c is None or str(c).strip() == "" for c in r):
                continue
            rows.append({header[i]: r[i] for i in range(min(len(header), len(r))) if header[i]})
    elif name.endswith(".csv") or name.endswith(".txt"):
        text = data.decode("utf-8-sig", errors="replace")
        rd = csv.DictReader(io.StringIO(text))
        for r in rd:
            if all((v or "").strip() == "" for v in r.values() if v is not None):
                continue
            rows.append({_norm_header(k): v for k, v in r.items() if k})
    else:
        raise IngestError("Unsupported file type. Upload .csv or .xlsx.")
    return rows


def template_csv(kind, cfg=None):
    spec = KINDS[kind]
    out = io.StringIO()
    w = csv.writer(out)
    cols = spec["required"] + spec["optional"]
    w.writerow(cols)
    if kind == "stats":
        cols = ["gameday", "external_id", "name", "club", "minutes", "goals", "assists", "clean_sheet",
                "points", "opponent", "grid", "finish", "dnf"]
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(cols)
        w.writerow(spec["example"])
        return out.getvalue()
    w.writerow(spec["example"][:len(cols)])
    return out.getvalue()


def template_xlsx(kind, cfg=None):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = kind
    for row in csv.reader(io.StringIO(template_csv(kind, cfg))):
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ----------------------------------------------------------------------------- value parsing

def _s(v):
    return "" if v is None else str(v).strip()


def _num(v, field, allow_none=True):
    s = _s(v)
    if s == "":
        if allow_none:
            return None
        raise ValueError(f"{field} is required")
    try:
        return float(s.replace(",", ""))
    except ValueError:
        raise ValueError(f"{field} must be a number (got '{s}')")


def _int(v, field, allow_none=True):
    x = _num(v, field, allow_none)
    if x is None:
        return None
    if abs(x - round(x)) > 1e-9:
        raise ValueError(f"{field} must be a whole number (got '{_s(v)}')")
    return int(round(x))


def _bool(v):
    return _s(v).lower() in ("1", "true", "yes", "y", "x")


# ----------------------------------------------------------------------------- ingest

def ingest_rows(conn, game, kind, rows, source="file", filename=None, user_id=None, options=None):
    """Validate and store rows. Returns dict(ok, err, errors)."""
    options = options or {}
    if kind not in KINDS:
        raise IngestError(f"Unknown data kind '{kind}'")
    cfg = db.jl(game["config"], {})
    handler = {"athletes": _do_athlete, "fixtures": _do_fixture, "results": _do_result, "stats": _do_stat}[kind]
    ctx = {"conn": conn, "game": game, "cfg": cfg,
           "types": {t["code"].upper(): t["code"] for t in cfg["types"]},
           "seen_ids": set()}
    ok, errors = 0, []
    spec = KINDS[kind]
    if rows:
        missing = [c for c in spec["required"] if c not in rows[0]]
        if missing:
            raise IngestError("Missing required column(s): " + ", ".join(missing))
    for i, row in enumerate(rows, start=2):  # row 1 is the header
        try:
            conn.execute("SAVEPOINT row")
            handler(ctx, row)
            conn.execute("RELEASE row")
            ok += 1
        except (ValueError, KeyError) as e:
            conn.execute("ROLLBACK TO row")
            conn.execute("RELEASE row")
            errors.append({"row": i, "error": str(e)})
    if kind == "athletes" and options.get("deactivate_missing") and ctx["seen_ids"]:
        marks = ",".join("?" * len(ctx["seen_ids"]))
        conn.execute(f"UPDATE entities SET active=0 WHERE game_id=? AND id NOT IN ({marks})",
                     (game["id"], *ctx["seen_ids"]))
    db.ex(conn, "INSERT INTO imports(game_id, kind, source, filename, rows_ok, rows_err, errors, user_id, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
          (game["id"], kind, source, filename, ok, len(errors), json.dumps(errors[:200]), user_id, time.time()))
    conn.commit()
    return {"ok": ok, "err": len(errors), "errors": errors[:200]}


def _find_entity(conn, game_id, row):
    ext = _s(row.get("external_id"))
    if ext:
        r = db.q1(conn, "SELECT * FROM entities WHERE game_id=? AND external_id=?", (game_id, ext))
        if r:
            return r
    name, club = _s(row.get("name")), _s(row.get("club"))
    if name and club:
        return db.q1(conn, "SELECT * FROM entities WHERE game_id=? AND lower(name)=lower(?) AND lower(club)=lower(?)",
                     (game_id, name, club))
    if name and not club:
        rs = db.q(conn, "SELECT * FROM entities WHERE game_id=? AND lower(name)=lower(?)", (game_id, name))
        if len(rs) == 1:
            return rs[0]
    return None


def _do_athlete(ctx, row):
    conn, game = ctx["conn"], ctx["game"]
    name, club = _s(row.get("name")), _s(row.get("club"))
    if not name or not club:
        raise ValueError("name and club are required")
    typ = ctx["types"].get(_s(row.get("type")).upper())
    if not typ:
        raise ValueError(f"type '{_s(row.get('type'))}' is not valid for this game "
                         f"(allowed: {', '.join(ctx['types'].values())})")
    price = _num(row.get("price"), "price", allow_none=False)
    if price <= 0:
        raise ValueError("price must be greater than 0")
    status = _s(row.get("status")).lower() or "available"
    if status not in VALID_STATUS:
        raise ValueError(f"status must be one of {sorted(VALID_STATUS)}")
    chance = _num(row.get("chance"), "chance")
    if chance is not None and not 0 <= chance <= 1:
        raise ValueError("chance must be between 0 and 1")
    active = 0 if _s(row.get("active")).lower() in ("0", "false", "no", "n") else 1
    existing = _find_entity(conn, game["id"], row)
    if existing:
        conn.execute("UPDATE entities SET name=?, club=?, type=?, price=?, status=?, chance=?, active=?, "
                     "external_id=COALESCE(NULLIF(?, ''), external_id) WHERE id=?",
                     (name, club, typ, price, status, chance, active, _s(row.get("external_id")), existing["id"]))
        ctx["seen_ids"].add(existing["id"])
    else:
        eid = db.ex(conn, "INSERT INTO entities(game_id, external_id, name, club, type, price, status, chance, active) "
                          "VALUES (?,?,?,?,?,?,?,?,?)",
                    (game["id"], _s(row.get("external_id")) or None, name, club, typ, price, status, chance, active))
        ctx["seen_ids"].add(eid)


def _do_fixture(ctx, row):
    conn, game = ctx["conn"], ctx["game"]
    gd = _int(row.get("gameday"), "gameday", allow_none=False)
    home, away = _s(row.get("home")), _s(row.get("away"))
    if not home:
        raise ValueError("home is required")
    if game["sport"] != "f1" and not away:
        raise ValueError("away is required for this game")
    status = _s(row.get("status")).lower() or "scheduled"
    if status not in ("scheduled", "played"):
        raise ValueError("status must be 'scheduled' or 'played'")
    ex = db.q1(conn, "SELECT id FROM fixtures WHERE game_id=? AND gameday=? AND home=? AND away=?",
               (game["id"], gd, home, away))
    if ex:
        conn.execute("UPDATE fixtures SET kickoff=?, status=? WHERE id=?", (_s(row.get("kickoff")) or None, status, ex["id"]))
    else:
        db.ex(conn, "INSERT INTO fixtures(game_id, gameday, home, away, kickoff, status) VALUES (?,?,?,?,?,?)",
              (game["id"], gd, home, away, _s(row.get("kickoff")) or None, status))


def _do_result(ctx, row):
    conn, game = ctx["conn"], ctx["game"]
    gd = _int(row.get("gameday"), "gameday", allow_none=False)
    home, away = _s(row.get("home")), _s(row.get("away"))
    hg = _int(row.get("home_goals"), "home_goals", allow_none=False)
    ag = _int(row.get("away_goals"), "away_goals", allow_none=False)
    if not home or not away:
        raise ValueError("home and away are required")
    if hg < 0 or ag < 0:
        raise ValueError("scores cannot be negative")
    ex = db.q1(conn, "SELECT id FROM fixtures WHERE game_id=? AND gameday=? AND home=? AND away=?",
               (game["id"], gd, home, away))
    if ex:
        conn.execute("UPDATE fixtures SET home_goals=?, away_goals=?, status='played' WHERE id=?", (hg, ag, ex["id"]))
    else:
        db.ex(conn, "INSERT INTO fixtures(game_id, gameday, home, away, status, home_goals, away_goals) "
                    "VALUES (?,?,?,?,?,?,?)", (game["id"], gd, home, away, "played", hg, ag))


def _do_stat(ctx, row):
    conn, game, cfg = ctx["conn"], ctx["game"], ctx["cfg"]
    gd = _int(row.get("gameday"), "gameday", allow_none=False)
    ent = _find_entity(conn, game["id"], row)
    if not ent:
        raise ValueError("athlete not found (use external_id, or name + club exactly as in the athlete list)")
    minutes = _num(row.get("minutes"), "minutes")
    goals = _num(row.get("goals"), "goals")
    assists = _num(row.get("assists"), "assists")
    cs = _int(row.get("clean_sheet"), "clean_sheet")
    points = _num(row.get("points"), "points")
    opp = _s(row.get("opponent")) or None
    fx = db.q1(conn, "SELECT * FROM fixtures WHERE game_id=? AND gameday=? AND (home=? OR away=?)",
               (game["id"], gd, ent["club"], ent["club"]))
    if opp is None and fx and fx["away"]:
        opp = fx["away"] if fx["home"] == ent["club"] else fx["home"]
    extra = {}
    for k in ("grid", "finish"):
        v = _int(row.get(k), k)
        if v is not None:
            extra[k] = v
    if _s(row.get("dnf")) != "":
        extra["dnf"] = 1 if _bool(row.get("dnf")) else 0
    if points is None and game["sport"] == "football" and minutes is not None:
        og = 0
        if fx and fx["home_goals"] is not None:
            og = fx["away_goals"] if fx["home"] == ent["club"] else fx["home_goals"]
            cs = cs if cs is not None else int(og == 0)
        points = float(scoring.football_points(cfg["scoring"], ent["type"], minutes, goals or 0, assists or 0,
                                               cs or 0, og))
    if points is None and not extra:
        raise ValueError("provide points, or the components needed to compute them")
    conn.execute(
        "INSERT INTO stats(entity_id, game_id, gameday, opponent, minutes, goals, assists, clean_sheet, points, extra) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(entity_id, gameday) DO UPDATE SET opponent=excluded.opponent, "
        "minutes=excluded.minutes, goals=excluded.goals, assists=excluded.assists, clean_sheet=excluded.clean_sheet, "
        "points=excluded.points, extra=excluded.extra",
        (ent["id"], game["id"], gd, opp, minutes, goals, assists, cs, points, json.dumps(extra)))


# ----------------------------------------------------------------------------- live API connectors

_ENV = re.compile(r"\$\{([A-Za-z0-9_]+)\}")


def _expand_env(value):
    def sub(m):
        v = os.environ.get(m.group(1))
        if v is None:
            raise IngestError(f"Environment variable {m.group(1)} is not set")
        return v
    return _ENV.sub(sub, value)


def rows_from_json(payload, json_path="", field_map=None):
    """Pull a list of records out of a JSON payload and rename fields via field_map."""
    node = payload
    for part in [p for p in (json_path or "").split(".") if p]:
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            raise IngestError(f"json_path '{json_path}' not found in the response (stopped at '{part}')")
    if not isinstance(node, list):
        raise IngestError("The selected JSON node is not a list of records")
    fmap = field_map or {}
    rows = []
    for item in node:
        if not isinstance(item, dict):
            continue
        row = {}
        for k, v in item.items():
            row[_norm_header(fmap.get(k, k))] = v
        rows.append(row)
    return rows


def run_connector(conn, connector_id, user_id=None):
    """Fetch one connector and ingest the rows. Safe to call from cron via the CLI."""
    import requests
    c = db.q1(conn, "SELECT * FROM connectors WHERE id=?", (connector_id,))
    if not c:
        raise IngestError("Connector not found")
    game = db.q1(conn, "SELECT * FROM games WHERE id=?", (c["game_id"],))
    status = "ok"
    try:
        if not re.match(r"^https?://", c["url"], re.I):
            raise IngestError("Only http(s) URLs are allowed")
        headers = {k: _expand_env(str(v)) for k, v in (db.jl(c["headers"], {}) or {}).items()}
        resp = requests.get(_expand_env(c["url"]), headers=headers, timeout=20)
        resp.raise_for_status()
        rows = rows_from_json(resp.json(), c["json_path"], db.jl(c["field_map"], {}))
        res = ingest_rows(conn, game, c["kind"], rows, source="api", filename=c["url"][:120], user_id=user_id)
        status = f"ok: {res['ok']} rows, {res['err']} errors"
    except Exception as e:  # network, JSON or validation problems are reported, not raised
        status = f"error: {str(e)[:300]}"
        res = {"ok": 0, "err": 0, "errors": [{"row": 0, "error": status}]}
        db.ex(conn, "INSERT INTO imports(game_id, kind, source, filename, rows_ok, rows_err, errors, user_id, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
              (game["id"], c["kind"], "api", c["url"][:120], 0, 1, json.dumps(res["errors"]), user_id, time.time()))
    conn.execute("UPDATE connectors SET last_run=?, last_status=? WHERE id=?", (time.time(), status, connector_id))
    conn.commit()
    return res
