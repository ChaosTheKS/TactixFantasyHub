"""Admin console. Every page is gated by a permission; primary admins have all of them.

Permissions (see auth.ADMIN_PERMS): games, athletes, data, tiers, users, audit.
Managing other admins ('admins') is reserved for the two primary admins.
"""
import copy
import json
import re
import secrets
import time

from flask import (Blueprint, Response, abort, flash, g, redirect, render_template, request, url_for)

from . import auth, db, gamedefs, ingest, ops, payments, predict, rules, services

bp = Blueprint("admin", __name__, url_prefix="/admin")


def log(action, detail=""):
    db.audit(db.get_db(), g.user["id"], action, detail, request.remote_addr)


def _int(v, default=None):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _selected_game(conn):
    games = db.q(conn, "SELECT * FROM games ORDER BY sort_order, id")
    gid = _int(request.values.get("game"))
    cur = next((x for x in games if x["id"] == gid), games[0] if games else None)
    return games, cur


@bp.app_context_processor
def _inject():
    return {"admin_perms": auth.user_perms(g.user) if g.get("user") else set(), "ADMIN_PERMS": auth.ADMIN_PERMS}


# ----------------------------------------------------------------------------- dashboard

@bp.route("/")
@auth.admin_required()
def dashboard():
    conn = db.get_db()
    stats = {
        "users": db.q1(conn, "SELECT COUNT(*) c FROM users WHERE role='user'")["c"],
        "teams": db.q1(conn, "SELECT COUNT(*) c FROM teams")["c"],
        "subs": db.q1(conn, "SELECT COUNT(*) c FROM subscriptions WHERE status IN ('active','canceled') "
                            "AND current_period_end>?", (time.time(),))["c"],
        "errors": db.q1(conn, "SELECT COUNT(*) c FROM payment_errors WHERE resolved=0")["c"],
    }
    games = db.q(conn, "SELECT g.*, (SELECT COUNT(*) FROM entities e WHERE e.game_id=g.id AND e.active=1) AS n_ent, "
                       "(SELECT MAX(created_at) FROM prediction_runs r WHERE r.game_id=g.id AND r.status='ok') AS last_pred "
                       "FROM games g ORDER BY sort_order")
    return render_template("admin/dashboard.html", stats=stats, games=games, ts=services.fmt_ts)


# ----------------------------------------------------------------------------- games

@bp.route("/games")
@auth.admin_required("games")
def games():
    conn = db.get_db()
    rows = db.q(conn, "SELECT * FROM games ORDER BY sort_order, id")
    return render_template("admin/games.html", games=rows, templates=gamedefs.DEFAULT_GAMES)


@bp.route("/games/new", methods=["POST"])
@auth.admin_required("games")
def game_new():
    conn = db.get_db()
    code = re.sub(r"[^a-z0-9_-]", "", (request.form.get("code") or "").lower())[:20]
    name = (request.form.get("name") or "").strip()[:80]
    base = next((t for t in gamedefs.DEFAULT_GAMES if t["code"] == request.form.get("template")), None)
    if not code or not name or not base:
        flash("Code, name and a starting template are required.", "error")
        return redirect(url_for("admin.games"))
    if db.q1(conn, "SELECT 1 FROM games WHERE code=?", (code,)):
        flash("A game with that code already exists.", "error")
        return redirect(url_for("admin.games"))
    cfg = copy.deepcopy(base)
    cfg.update({"code": code, "name": name})
    sport = request.form.get("sport") or base["sport"]
    if sport not in ("football", "f1", "nfl", "generic"):
        sport = base["sport"]
    cfg["sport"] = sport
    if sport == "generic":
        cfg["scoring"] = {"model": "points_history", "note": "Uses each athlete's points history."}
    stage = cfg["stages"][0]["code"] if cfg.get("stages") else ""
    gid = db.ex(conn, "INSERT INTO games(code, name, sport, config, stage, active, is_demo, sort_order) VALUES (?,?,?,?,?,1,0,?)",
                (code, name, sport, json.dumps(cfg), stage, 100))
    log("game_created", f"{code} from {base['code']}")
    conn.commit()
    flash("Game created. Review its rules, then add athletes and data.", "ok")
    return redirect(url_for("admin.game_edit", game_id=gid))


@bp.route("/games/<int:game_id>", methods=["GET", "POST"])
@auth.admin_required("games")
def game_edit(game_id):
    conn = db.get_db()
    game = db.q1(conn, "SELECT * FROM games WHERE id=?", (game_id,))
    if not game:
        abort(404)
    text = json.dumps(db.jl(game["config"]), indent=2)
    if request.method == "POST":
        text = request.form.get("config", "")
        try:
            cfg = json.loads(text)
        except ValueError as e:
            flash(f"Config is not valid JSON: {e}", "error")
            return render_template("admin/game_edit.html", game=game, text=text), 400
        problems = gamedefs.validate_config(cfg)
        if problems:
            for p in problems:
                flash(p, "error")
            return render_template("admin/game_edit.html", game=game, text=text), 400
        cfg["code"] = game["code"]
        name = (request.form.get("name") or game["name"]).strip()[:80]
        cfg["name"] = name
        conn.execute("UPDATE games SET name=?, config=?, active=? WHERE id=?",
                     (name, json.dumps(cfg), 1 if request.form.get("active") else 0, game_id))
        log("game_rules_edited", f"{game['code']}")
        conn.commit()
        flash("Game rules saved. Existing teams are re-validated the next time their owners save.", "ok")
        return redirect(url_for("admin.game_edit", game_id=game_id))
    cfg = db.jl(game["config"], {})
    n_teams = db.q1(conn, "SELECT COUNT(*) c FROM teams WHERE game_id=?", (game_id,))["c"]
    return render_template("admin/game_edit.html", game=game, text=text, cfg=cfg, n_teams=n_teams,
                           stages=cfg.get("stages") or [])


@bp.route("/games/<int:game_id>/stage", methods=["POST"])
@auth.admin_required("games")
def game_stage(game_id):
    conn = db.get_db()
    try:
        delta = ops.advance_stage(conn, game_id, request.form.get("stage", ""))
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("admin.game_edit", game_id=game_id))
    log("stage_advanced", f"game {game_id} -> {request.form.get('stage')} (budget {delta:+})")
    conn.commit()
    flash(f"Stage updated. Team budgets changed by {delta:+.1f}.", "ok")
    return redirect(url_for("admin.game_edit", game_id=game_id))


# ----------------------------------------------------------------------------- athletes

@bp.route("/athletes")
@auth.admin_required("athletes")
def athletes():
    conn = db.get_db()
    games, game = _selected_game(conn)
    if not game:
        return render_template("admin/athletes.html", games=games, game=None, rows=[], cfg={}, types=[], clubs=[],
                               page=1, pages=1, total=0)
    cfg = services.game_cfg(game)
    where, args = ["game_id=?"], [game["id"]]
    typ = request.args.get("type")
    club = request.args.get("club")
    qtxt = (request.args.get("q") or "").strip()
    show = request.args.get("show", "active")
    if typ:
        where.append("type=?")
        args.append(typ)
    if club:
        where.append("club=?")
        args.append(club)
    if qtxt:
        where.append("lower(name) LIKE ?")
        args.append(f"%{qtxt.lower()}%")
    if show == "active":
        where.append("active=1")
    elif show == "inactive":
        where.append("active=0")
    page = max(1, _int(request.args.get("page"), 1))
    total = db.q1(conn, f"SELECT COUNT(*) c FROM entities WHERE {' AND '.join(where)}", args)["c"]
    rows = db.q(conn, f"SELECT * FROM entities WHERE {' AND '.join(where)} ORDER BY club, type, name LIMIT 50 OFFSET ?",
                (*args, (page - 1) * 50))
    clubs = [r["club"] for r in db.q(conn, "SELECT DISTINCT club FROM entities WHERE game_id=? ORDER BY club", (game["id"],))]
    return render_template("admin/athletes.html", games=games, game=game, rows=rows, cfg=cfg, types=cfg["types"],
                           clubs=clubs, page=page, pages=max(1, (total + 49) // 50), total=total,
                           sel={"type": typ, "club": club, "q": qtxt, "show": show})


def _athlete_fields(cfg):
    name = (request.form.get("name") or "").strip()
    club = (request.form.get("club") or "").strip()
    typ = request.form.get("type")
    status = request.form.get("status", "available")
    if not name or not club:
        raise ValueError("Name and club are required.")
    if typ not in [t["code"] for t in cfg["types"]]:
        raise ValueError("Pick a valid type for this game.")
    try:
        price = float(request.form.get("price", ""))
    except ValueError:
        raise ValueError("Price must be a number.")
    if price <= 0:
        raise ValueError("Price must be greater than zero.")
    if status not in ingest.VALID_STATUS:
        raise ValueError("Invalid status.")
    chance = request.form.get("chance", "").strip()
    chance = float(chance) if chance else None
    if chance is not None and not 0 <= chance <= 1:
        raise ValueError("Chance of playing must be between 0 and 1.")
    return name, club, typ, price, status, chance


@bp.route("/athletes/add", methods=["POST"])
@auth.admin_required("athletes")
def athlete_add():
    conn = db.get_db()
    game = db.q1(conn, "SELECT * FROM games WHERE id=?", (_int(request.form.get("game")),))
    if not game:
        abort(404)
    try:
        name, club, typ, price, status, chance = _athlete_fields(services.game_cfg(game))
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("admin.athletes", game=game["id"]))
    eid = db.ex(conn, "INSERT INTO entities(game_id, name, club, type, price, status, chance) VALUES (?,?,?,?,?,?,?)",
                (game["id"], name, club, typ, price, status, chance))
    log("athlete_added", f"{game['code']}: {name} ({typ}, {price})")
    conn.commit()
    flash(f"Added {name}.", "ok")
    return redirect(url_for("admin.athletes", game=game["id"]))


@bp.route("/athletes/<int:eid>", methods=["POST"])
@auth.admin_required("athletes")
def athlete_edit(eid):
    conn = db.get_db()
    e = db.q1(conn, "SELECT * FROM entities WHERE id=?", (eid,))
    if not e:
        abort(404)
    game = db.q1(conn, "SELECT * FROM games WHERE id=?", (e["game_id"],))
    action = request.form.get("action", "save")
    if action == "remove":
        used = db.q1(conn, "SELECT COUNT(*) c FROM team_players WHERE entity_id=?", (eid,))["c"]
        hist = db.q1(conn, "SELECT COUNT(*) c FROM stats WHERE entity_id=?", (eid,))["c"]
        if used or hist:
            conn.execute("UPDATE entities SET active=0 WHERE id=?", (eid,))
            flash(f"{e['name']} is on {used} team(s) or has history, so they were deactivated, not erased. "
                  "Owners must replace them on their next save.", "ok")
        else:
            conn.execute("DELETE FROM predictions WHERE entity_id=?", (eid,))
            conn.execute("DELETE FROM entities WHERE id=?", (eid,))
            flash(f"{e['name']} was deleted.", "ok")
        log("athlete_removed", f"{game['code']}: {e['name']}")
    elif action == "restore":
        conn.execute("UPDATE entities SET active=1 WHERE id=?", (eid,))
        log("athlete_restored", f"{game['code']}: {e['name']}")
    else:
        try:
            name, club, typ, price, status, chance = _athlete_fields(services.game_cfg(game))
        except ValueError as ex_:
            flash(str(ex_), "error")
            return redirect(request.referrer or url_for("admin.athletes", game=game["id"]))
        conn.execute("UPDATE entities SET name=?, club=?, type=?, price=?, status=?, chance=? WHERE id=?",
                     (name, club, typ, price, status, chance, eid))
        log("athlete_edited", f"{game['code']}: {name} type={typ} price={price} status={status}")
        flash(f"Saved {name}.", "ok")
    conn.commit()
    return redirect(request.referrer or url_for("admin.athletes", game=game["id"]))


# ----------------------------------------------------------------------------- data

@bp.route("/data")
@auth.admin_required("data")
def data():
    conn = db.get_db()
    games, game = _selected_game(conn)
    imports = db.q(conn, "SELECT i.*, u.email FROM imports i LEFT JOIN users u ON u.id=i.user_id "
                         "WHERE i.game_id=? ORDER BY i.id DESC LIMIT 15", (game["id"],)) if game else []
    runs = db.q(conn, "SELECT * FROM prediction_runs WHERE game_id=? ORDER BY id DESC LIMIT 5", (game["id"],)) if game else []
    conns = db.q(conn, "SELECT * FROM connectors WHERE game_id=? ORDER BY id", (game["id"],)) if game else []
    nxt = predict.next_gameday(conn, game["id"]) if game else None
    return render_template("admin/data.html", games=games, game=game, imports=imports, runs=runs, connectors=conns,
                           kinds=ingest.KINDS, next_gd=nxt, ts=services.fmt_ts, errors_of=lambda r: db.jl(r["errors"], []))


@bp.route("/data/template/<kind>.<ext>")
@auth.admin_required("data")
def data_template(kind, ext):
    if kind not in ingest.KINDS or ext not in ("csv", "xlsx"):
        abort(404)
    if ext == "csv":
        return Response(ingest.template_csv(kind), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename={kind}_template.csv"})
    return Response(ingest.template_xlsx(kind),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename={kind}_template.xlsx"})


@bp.route("/data/upload", methods=["POST"])
@auth.admin_required("data")
def data_upload():
    conn = db.get_db()
    game = db.q1(conn, "SELECT * FROM games WHERE id=?", (_int(request.form.get("game")),))
    kind = request.form.get("kind")
    f = request.files.get("file")
    if not game or kind not in ingest.KINDS or not f or not f.filename:
        flash("Choose a game, a data type and a file.", "error")
        return redirect(url_for("admin.data", game=game["id"] if game else None))
    try:
        rows = ingest.read_table(f.filename, f.read())
        res = ingest.ingest_rows(conn, game, kind, rows, source="file", filename=f.filename[:120], user_id=g.user["id"],
                                 options={"deactivate_missing": bool(request.form.get("deactivate_missing"))})
    except ingest.IngestError as e:
        flash(str(e), "error")
        return redirect(url_for("admin.data", game=game["id"]))
    except Exception:
        flash("That file could not be read. Check it is a valid .csv or .xlsx matching the template.", "error")
        return redirect(url_for("admin.data", game=game["id"]))
    log("data_upload", f"{game['code']} {kind} {f.filename}: {res['ok']} ok, {res['err']} errors")
    conn.commit()
    flash(f"Imported {res['ok']} row(s); {res['err']} row(s) had errors (see the log below).",
          "ok" if not res["err"] else "error")
    return redirect(url_for("admin.data", game=game["id"]))


@bp.route("/data/manual", methods=["POST"])
@auth.admin_required("data")
def data_manual():
    conn = db.get_db()
    game = db.q1(conn, "SELECT * FROM games WHERE id=?", (_int(request.form.get("game")),))
    kind = request.form.get("kind")
    if not game or kind not in ingest.KINDS:
        abort(400)
    row = {k: v for k, v in request.form.items() if k not in ("game", "kind", "_csrf")}
    try:
        res = ingest.ingest_rows(conn, game, kind, [row], source="manual", user_id=g.user["id"])
    except ingest.IngestError as e:
        flash(str(e), "error")
        return redirect(url_for("admin.data", game=game["id"]))
    log("data_manual", f"{game['code']} {kind}: {res['ok']} ok")
    conn.commit()
    flash("Row saved." if res["ok"] else "Row rejected: " + (res["errors"][0]["error"] if res["errors"] else ""),
          "ok" if res["ok"] else "error")
    return redirect(url_for("admin.data", game=game["id"]))


@bp.route("/data/connectors", methods=["POST"])
@auth.admin_required("data")
def data_connectors():
    conn = db.get_db()
    action = request.form.get("action")
    game_id = _int(request.form.get("game"))
    if action == "add":
        try:
            headers = json.loads(request.form.get("headers") or "{}")
            fmap = json.loads(request.form.get("field_map") or "{}")
            assert isinstance(headers, dict) and isinstance(fmap, dict)
        except (ValueError, AssertionError):
            flash("Headers and field map must be JSON objects.", "error")
            return redirect(url_for("admin.data", game=game_id))
        url_ = (request.form.get("url") or "").strip()
        kind = request.form.get("kind")
        if not re.match(r"^https?://", url_, re.I) or kind not in ingest.KINDS:
            flash("Enter an http(s) URL and choose a data type.", "error")
            return redirect(url_for("admin.data", game=game_id))
        db.ex(conn, "INSERT INTO connectors(game_id, kind, url, headers, json_path, field_map) VALUES (?,?,?,?,?,?)",
              (game_id, kind, url_, json.dumps(headers), (request.form.get("json_path") or "").strip(), json.dumps(fmap)))
        log("connector_added", f"game {game_id} {kind} {url_[:80]}")
        flash("Connector saved. Put API keys in environment variables and reference them as ${NAME}.", "ok")
    elif action == "run":
        res = ingest.run_connector(conn, _int(request.form.get("id")), g.user["id"])
        log("connector_run", f"id {request.form.get('id')}: {res['ok']} ok")
        flash(f"Fetched: {res['ok']} row(s), {res['err']} error(s).", "ok" if not res["err"] else "error")
    elif action == "delete":
        conn.execute("DELETE FROM connectors WHERE id=?", (_int(request.form.get("id")),))
        log("connector_deleted", request.form.get("id", ""))
        flash("Connector removed.", "ok")
    conn.commit()
    return redirect(url_for("admin.data", game=game_id))


@bp.route("/data/predict", methods=["POST"])
@auth.admin_required("data")
def data_predict():
    conn = db.get_db()
    game_id = _int(request.form.get("game"))
    try:
        res = predict.run_predictions(conn, game_id)
        log("predictions_run", f"game {game_id}: gameday {res['gameday']}, {res['entities']} athletes")
        conn.commit()
        flash(f"Predictions updated for game day {res['gameday']} ({res['entities']} athletes, "
              f"{res['sims']} simulations, {res['seconds']}s).", "ok")
    except ValueError as e:
        flash(str(e), "error")
    return redirect(url_for("admin.data", game=game_id))


@bp.route("/data/close", methods=["POST"])
@auth.admin_required("data")
def data_close():
    conn = db.get_db()
    game_id, gd = _int(request.form.get("game")), _int(request.form.get("gameday"))
    if gd is None:
        flash("Enter the game day to close.", "error")
    else:
        n = ops.close_gameday(conn, game_id, gd)
        log("gameday_closed", f"game {game_id} gameday {gd}; {n} teams rolled")
        conn.commit()
        flash(f"Game day {gd} closed. Free transfers rolled for {n} team(s). Import results, then rerun predictions.", "ok")
    return redirect(url_for("admin.data", game=game_id))


# ----------------------------------------------------------------------------- tiers

@bp.route("/tiers", methods=["GET", "POST"])
@auth.admin_required("tiers")
def tiers():
    conn = db.get_db()
    if request.method == "POST":
        tid = _int(request.form.get("id"))
        t = db.q1(conn, "SELECT * FROM tiers WHERE id=?", (tid,))
        if not t:
            abort(404)
        try:
            name = (request.form.get("name") or "").strip()[:40]
            if not name:
                raise ValueError("Tier name is required.")
            price = round(float(request.form.get("price") or 0) * 100) if t["code"] != "free" else 0
            if price < 0:
                raise ValueError("Price cannot be negative.")
            maxt = int(request.form.get("max_teams_per_game"))
            if not 0 <= maxt <= 50:
                raise ValueError("Teams per game must be between 0 and 50.")
            cur = (request.form.get("currency") or "INR").upper()
            if not re.match(r"^[A-Z]{3}$", cur):
                raise ValueError("Currency must be a 3-letter code such as INR or USD.")
            interval = request.form.get("interval")
            if interval not in ("month", "year"):
                raise ValueError("Interval must be month or year.")
            games_txt = (request.form.get("games") or "*").strip()
            games_val = "*" if games_txt in ("", "*") else json.dumps([x.strip() for x in games_txt.split(",") if x.strip()])
        except (ValueError, TypeError) as e:
            flash(str(e) if str(e).endswith(".") else "Check that price and team limit are numbers.", "error")
            return redirect(url_for("admin.tiers"))
        conn.execute("UPDATE tiers SET name=?, description=?, price_minor=?, currency=?, interval=?, max_teams_per_game=?, "
                     "allow_suggestions=?, allow_planner=?, games=?, active=? WHERE id=?",
                     (name, (request.form.get("description") or "")[:200], price, cur, interval, maxt,
                      1 if request.form.get("allow_suggestions") else 0, 1 if request.form.get("allow_planner") else 0,
                      games_val, 1 if (request.form.get("active") or t["code"] == "free") else 0, tid))
        log("tier_edited", f"{t['code']}: {name} price {price} teams {maxt}")
        conn.commit()
        flash(f"Saved {name}.", "ok")
        return redirect(url_for("admin.tiers"))
    rows = db.q(conn, "SELECT * FROM tiers ORDER BY sort_order")
    return render_template("admin/tiers.html", tiers=rows,
                           games_txt=lambda t: "*" if t["games"] == "*" else ", ".join(db.jl(t["games"], [])))


# ----------------------------------------------------------------------------- users & payment errors

@bp.route("/users")
@auth.admin_required("users")
def users():
    conn = db.get_db()
    qtxt = (request.args.get("q") or "").strip().lower()
    flt = request.args.get("filter")
    where, args = ["u.role='user'"], []
    if qtxt:
        where.append("(lower(u.email) LIKE ? OR lower(u.name) LIKE ?)")
        args += [f"%{qtxt}%", f"%{qtxt}%"]
    if flt == "errors":
        where.append("(SELECT COUNT(*) FROM payment_errors e WHERE e.user_id=u.id AND e.resolved=0) > 0")
    rows = db.q(conn, f"""SELECT u.*,
        (SELECT COUNT(*) FROM teams t WHERE t.user_id=u.id) AS n_teams,
        (SELECT COUNT(*) FROM payment_errors e WHERE e.user_id=u.id AND e.resolved=0) AS n_errors,
        (SELECT t2.name FROM subscriptions s JOIN tiers t2 ON t2.id=s.tier_id WHERE s.user_id=u.id
            AND s.status IN ('active','canceled') AND s.current_period_end>? ORDER BY s.current_period_end DESC LIMIT 1) AS tier_name
        FROM users u WHERE {' AND '.join(where)} ORDER BY u.id DESC LIMIT 200""", (time.time(), *args))
    return render_template("admin/users.html", users=rows, q=qtxt, flt=flt, ts=services.fmt_ts)


@bp.route("/users/<int:uid>")
@auth.admin_required("users")
def user_detail(uid):
    conn = db.get_db()
    u = db.q1(conn, "SELECT * FROM users WHERE id=? AND role='user'", (uid,))
    if not u:
        abort(404)
    tier = payments.user_tier(conn, uid)
    sub = payments.active_subscription(conn, uid)
    teams = db.q(conn, "SELECT t.*, g.name AS game_name FROM teams t JOIN games g ON g.id=t.game_id WHERE t.user_id=? "
                       "ORDER BY t.game_id, t.id", (uid,))
    pays = db.q(conn, "SELECT p.*, t.name AS tier_name FROM payments p LEFT JOIN tiers t ON t.id=p.tier_id "
                      "WHERE p.user_id=? ORDER BY p.id DESC LIMIT 50", (uid,))
    errs = db.q(conn, "SELECT e.*, r.email AS resolver FROM payment_errors e LEFT JOIN users r ON r.id=e.resolved_by "
                      "WHERE e.user_id=? ORDER BY e.id DESC LIMIT 100", (uid,))
    return render_template("admin/user_detail.html", u=u, tier=tier, sub=sub, teams=teams, pays=pays, errs=errs,
                           fmt_price=payments.fmt_price, ts=services.fmt_ts)


@bp.route("/users/<int:uid>/action", methods=["POST"])
@auth.admin_required("users")
def user_action(uid):
    conn = db.get_db()
    u = db.q1(conn, "SELECT * FROM users WHERE id=? AND role='user'", (uid,))
    if not u:
        abort(404)
    action = request.form.get("action")
    if action == "max_teams":
        raw = (request.form.get("max_teams") or "").strip()
        val = None if raw == "" else _int(raw)
        if raw != "" and (val is None or not 0 <= val <= 50):
            flash("Enter a whole number from 0 to 50, or leave empty to follow the plan.", "error")
        else:
            conn.execute("UPDATE users SET max_teams_override=? WHERE id=?", (val, uid))
            log("user_max_teams", f"user {uid}: {val}")
            flash("Team limit updated." if val is not None else "Team limit now follows the user's plan.", "ok")
    elif action in ("deactivate", "activate"):
        conn.execute("UPDATE users SET active=? WHERE id=?", (1 if action == "activate" else 0, uid))
        log(f"user_{action}d", f"user {uid}")
        flash("User " + ("re-enabled." if action == "activate" else "disabled; they can no longer log in."), "ok")
    elif action == "reset_password":
        temp = secrets.token_urlsafe(9) + "Aa1"
        conn.execute("UPDATE users SET password_hash=?, must_change_password=1 WHERE id=?", (auth.hash_password(temp), uid))
        log("user_password_reset", f"user {uid}")
        flash(f"Temporary password (shown once, give it to the user securely): {temp}", "ok")
    conn.commit()
    return redirect(url_for("admin.user_detail", uid=uid))


@bp.route("/payment-errors")
@auth.admin_required("users")
def payment_errors():
    conn = db.get_db()
    show = request.args.get("show", "open")
    where = "e.resolved=0" if show == "open" else ("e.resolved=1" if show == "resolved" else "1=1")
    rows = db.q(conn, f"SELECT e.*, u.email, u.name FROM payment_errors e LEFT JOIN users u ON u.id=e.user_id "
                      f"WHERE {where} ORDER BY e.id DESC LIMIT 200")
    return render_template("admin/payment_errors.html", rows=rows, show=show, ts=services.fmt_ts)


@bp.route("/payment-errors/<int:eid>/resolve", methods=["POST"])
@auth.admin_required("users")
def payment_error_resolve(eid):
    conn = db.get_db()
    e = db.q1(conn, "SELECT * FROM payment_errors WHERE id=?", (eid,))
    if not e:
        abort(404)
    reopen = request.form.get("reopen")
    note = (request.form.get("note") or "").strip()[:500]
    if reopen:
        conn.execute("UPDATE payment_errors SET resolved=0, resolved_by=NULL, resolved_at=NULL WHERE id=?", (eid,))
    else:
        conn.execute("UPDATE payment_errors SET resolved=1, resolved_by=?, resolved_at=?, note=? WHERE id=?",
                     (g.user["id"], time.time(), note, eid))
    log("payment_error_" + ("reopened" if reopen else "resolved"), f"error {eid}")
    conn.commit()
    return redirect(request.referrer or url_for("admin.payment_errors"))


# ----------------------------------------------------------------------------- admins (primary only)

@bp.route("/admins", methods=["GET", "POST"])
@auth.admin_required("admins")
def admins():
    conn = db.get_db()
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        name = (request.form.get("name") or "").strip()[:60]
        perms = [p for p in request.form.getlist("perms") if p in auth.ADMIN_PERMS]
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email) or not name:
            flash("Enter a name and a valid email.", "error")
        elif db.q1(conn, "SELECT 1 FROM users WHERE email=?", (email,)):
            flash("That email already has an account. Promote it by deleting the account first, or use another email.", "error")
        else:
            temp = secrets.token_urlsafe(9) + "Aa1"
            db.ex(conn, "INSERT INTO users(email, name, password_hash, role, is_primary, perms, must_change_password, created_at) "
                        "VALUES (?,?,?,?,0,?,1,?)",
                  (email, name, auth.hash_password(temp), "admin", json.dumps(perms), time.time()))
            log("admin_created", f"{email} perms={perms}")
            conn.commit()
            flash(f"Admin created. Temporary password (shown once): {temp}", "ok")
        return redirect(url_for("admin.admins"))
    rows = db.q(conn, "SELECT * FROM users WHERE role='admin' ORDER BY is_primary DESC, id")
    return render_template("admin/admins.html", admins=rows, perms_of=lambda u: db.jl(u["perms"], []),
                           ts=services.fmt_ts)


@bp.route("/admins/<int:uid>", methods=["POST"])
@auth.admin_required("admins")
def admin_update(uid):
    conn = db.get_db()
    u = db.q1(conn, "SELECT * FROM users WHERE id=? AND role='admin'", (uid,))
    if not u:
        abort(404)
    if u["is_primary"]:
        flash("Primary admins cannot be edited here.", "error")
        return redirect(url_for("admin.admins"))
    action = request.form.get("action")
    if action == "perms":
        perms = [p for p in request.form.getlist("perms") if p in auth.ADMIN_PERMS]
        conn.execute("UPDATE users SET perms=? WHERE id=?", (json.dumps(perms), uid))
        log("admin_perms", f"{u['email']}: {perms}")
        flash("Access updated.", "ok")
    elif action in ("disable", "enable"):
        conn.execute("UPDATE users SET active=? WHERE id=?", (1 if action == "enable" else 0, uid))
        log(f"admin_{action}d", u["email"])
        flash("Admin " + ("enabled." if action == "enable" else "disabled."), "ok")
    elif action == "reset_password":
        temp = secrets.token_urlsafe(9) + "Aa1"
        conn.execute("UPDATE users SET password_hash=?, must_change_password=1 WHERE id=?", (auth.hash_password(temp), uid))
        log("admin_password_reset", u["email"])
        flash(f"Temporary password (shown once): {temp}", "ok")
    conn.commit()
    return redirect(url_for("admin.admins"))


# ----------------------------------------------------------------------------- audit

@bp.route("/audit")
@auth.admin_required("audit")
def audit():
    conn = db.get_db()
    rows = db.q(conn, "SELECT a.*, u.email FROM audit_log a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT 300")
    return render_template("admin/audit.html", rows=rows, ts=services.fmt_ts)
