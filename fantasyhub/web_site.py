"""User-facing pages: accounts, teams, predictions, pricing and checkout."""
import json
import re
import time

from flask import (Blueprint, abort, flash, g, jsonify, redirect, render_template, request, session, url_for)

from . import auth, config, db, payments, predict, rules, services

bp = Blueprint("site", __name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _safe_next(target):
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return None


def _after_login(user):
    session.clear()
    session["uid"] = user["id"]
    session.permanent = True
    auth.csrf_token()
    if user["must_change_password"]:
        return redirect(url_for("site.change_password"))
    if user["role"] == "admin" and not request.args.get("next"):
        return redirect(url_for("admin.dashboard"))
    return redirect(_safe_next(request.args.get("next") or request.form.get("next")) or url_for("site.dashboard"))


@bp.route("/")
def index():
    conn = db.get_db()
    games = services.active_games(conn)
    tiers = db.q(conn, "SELECT * FROM tiers WHERE active=1 ORDER BY sort_order")
    return render_template("index.html", games=games, tiers=tiers, fmt_price=payments.fmt_price)


@bp.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(url_for("site.dashboard"))
    if request.method == "POST":
        conn = db.get_db()
        email = (request.form.get("email") or "").strip().lower()
        name = (request.form.get("name") or "").strip()
        pw, pw2 = request.form.get("password", ""), request.form.get("password2", "")
        err = None
        if not EMAIL_RE.match(email) or len(email) > 200:
            err = "Enter a valid email address."
        elif not 1 <= len(name) <= 60:
            err = "Enter your name (up to 60 characters)."
        elif pw != pw2:
            err = "The two passwords do not match."
        else:
            err = auth.password_problem(pw)
        if not err and db.q1(conn, "SELECT 1 FROM users WHERE email=?", (email,)):
            err = "An account with this email already exists."
        if err:
            flash(err, "error")
            return render_template("register.html", email=email, name=name), 400
        uid = db.ex(conn, "INSERT INTO users(email, name, password_hash, role, created_at) VALUES (?,?,?,?,?)",
                    (email, name, auth.hash_password(pw), "user", time.time()))
        conn.commit()
        return _after_login(db.q1(conn, "SELECT * FROM users WHERE id=?", (uid,)))
    return render_template("register.html", email="", name="")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        conn = db.get_db()
        email = (request.form.get("email") or "").strip().lower()
        pw = request.form.get("password", "")
        ip = request.remote_addr or "?"
        if auth.throttled(ip, email):
            flash("Too many attempts. Wait a few minutes and try again.", "error")
            return render_template("login.html", email=email), 429
        u = db.q1(conn, "SELECT * FROM users WHERE email=? AND active=1", (email,))
        if not u or not auth.verify_password(u["password_hash"], pw):
            auth.note_failed_login(ip, email)
            flash("Email or password is incorrect.", "error")
            return render_template("login.html", email=email), 401
        auth.clear_failed_logins(ip, email)
        if u["role"] == "admin":
            db.audit(conn, u["id"], "admin_login", "", ip)
            conn.commit()
        return _after_login(u)
    return render_template("login.html", email="")


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("site.index"))


@bp.route("/account/password", methods=["GET", "POST"])
@auth.login_required
def change_password():
    if request.method == "POST":
        conn = db.get_db()
        cur, new, new2 = request.form.get("current", ""), request.form.get("new", ""), request.form.get("new2", "")
        err = None
        if not auth.verify_password(g.user["password_hash"], cur):
            err = "Your current password is incorrect."
        elif new != new2:
            err = "The new passwords do not match."
        else:
            err = auth.password_problem(new)
        if err:
            flash(err, "error")
            return render_template("change_password.html"), 400
        conn.execute("UPDATE users SET password_hash=?, must_change_password=0 WHERE id=?",
                     (auth.hash_password(new), g.user["id"]))
        db.audit(conn, g.user["id"], "password_changed", "", request.remote_addr)
        conn.commit()
        flash("Password updated.", "ok")
        return redirect(url_for("admin.dashboard" if g.user["role"] == "admin" else "site.dashboard"))
    return render_template("change_password.html")


# ----------------------------------------------------------------------------- teams

@bp.route("/dashboard")
@auth.login_required
def dashboard():
    conn = db.get_db()
    games = services.active_games(conn)
    teams = db.q(conn, "SELECT * FROM teams WHERE user_id=? ORDER BY updated_at DESC", (g.user["id"],))
    by_game = {}
    for t in teams:
        by_game.setdefault(t["game_id"], []).append(t)
    rows = [{"game": gm, "teams": by_game.get(gm["id"], []), "limit": services.max_teams(conn, g.user, gm)}
            for gm in games]
    return render_template("dashboard.html", rows=rows, feats=services.user_features(conn, g.user))


@bp.route("/games/<code>")
@auth.login_required
def game_page(code):
    conn = db.get_db()
    game = services.get_game(conn, code)
    if not game:
        abort(404)
    cfg = services.game_cfg(game)
    teams = db.q(conn, "SELECT * FROM teams WHERE user_id=? AND game_id=? ORDER BY created_at", (g.user["id"], game["id"]))
    limit = services.max_teams(conn, g.user, game)
    return render_template("game.html", game=game, cfg=cfg, teams=teams, limit=limit,
                           money=lambda v: rules.fmt_money(cfg, v), size=rules.squad_size(cfg),
                           feats=services.user_features(conn, g.user),
                           budget=rules.effective_budget(cfg, game["stage"]))


@bp.route("/games/<code>/teams", methods=["POST"])
@auth.login_required
def create_team(code):
    conn = db.get_db()
    game = services.get_game(conn, code)
    if not game:
        abort(404)
    cfg = services.game_cfg(game)
    name = (request.form.get("name") or "").strip()
    if not 1 <= len(name) <= 40:
        flash("Give your team a name (1 to 40 characters).", "error")
        return redirect(url_for("site.game_page", code=code))
    limit = services.max_teams(conn, g.user, game)
    have = db.q1(conn, "SELECT COUNT(*) c FROM teams WHERE user_id=? AND game_id=?", (g.user["id"], game["id"]))["c"]
    if have >= limit:
        flash(f"Your plan allows {limit} team(s) in this game. Upgrade to add more.", "error")
        return redirect(url_for("site.pricing") if limit else url_for("site.game_page", code=code))
    if db.q1(conn, "SELECT 1 FROM teams WHERE user_id=? AND game_id=? AND lower(name)=lower(?)",
             (g.user["id"], game["id"], name)):
        flash("You already have a team with that name in this game.", "error")
        return redirect(url_for("site.game_page", code=code))

    budget = rules.effective_budget(cfg, game["stage"])
    tr = cfg.get("transfers") or {}
    chips = services.default_chips(cfg)
    free = int(tr.get("free_per_gameday", 0)) if not tr.get("unlimited") else 0
    mid, bank = 0, None
    if request.form.get("mid_season"):
        mid = 1
        try:
            if not tr.get("unlimited"):
                free = int(request.form.get("free_transfers", free))
                if not 0 <= free <= int(tr.get("max_bank", 0)):
                    raise ValueError(f"Free transfers must be between 0 and {tr.get('max_bank', 0)}.")
            bank_raw = (request.form.get("bank") or "").strip()
            if bank_raw:
                bank = float(bank_raw)
                if not 0 <= bank <= budget:
                    raise ValueError(f"Money in the bank must be between 0 and {rules.fmt_money(cfg, budget)}.")
            for c in cfg.get("chips", []):
                n = int(request.form.get(f"chip_{c['code']}", c["max_uses"]))
                if not 0 <= n <= c["max_uses"]:
                    raise ValueError(f"{c['name']} uses left must be between 0 and {c['max_uses']}.")
                chips[c["code"]] = n
        except ValueError as e:
            flash(str(e) if "between" in str(e) else "Please enter whole numbers for transfers and chips and a number for the bank.", "error")
            return redirect(url_for("site.game_page", code=code))
    now = time.time()
    tid = db.ex(conn, "INSERT INTO teams(user_id, game_id, name, budget_total, free_transfers, chips, mid_season, bank_input, "
                      "initialized, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,0,?,?)",
                (g.user["id"], game["id"], name, budget, free, json.dumps(chips), mid, bank, now, now))
    conn.commit()
    return redirect(url_for("site.team_page", team_id=tid))


@bp.route("/teams/<int:team_id>")
@auth.login_required
def team_page(team_id):
    conn = db.get_db()
    team = services.team_for_user(conn, team_id, g.user)
    if not team:
        abort(404)
    game = db.q1(conn, "SELECT * FROM games WHERE id=?", (team["game_id"],))
    return render_template("team.html", team=team, game=game, cfg=services.game_cfg(game))


@bp.route("/teams/<int:team_id>/settings", methods=["POST"])
@auth.login_required
def team_settings(team_id):
    conn = db.get_db()
    team = services.team_for_user(conn, team_id, g.user)
    if not team:
        abort(404)
    game = db.q1(conn, "SELECT * FROM games WHERE id=?", (team["game_id"],))
    cfg = services.game_cfg(game)
    tr = cfg.get("transfers") or {}
    try:
        free = team["free_transfers"]
        if not tr.get("unlimited"):
            free = int(request.form.get("free_transfers", free))
            if not 0 <= free <= int(tr.get("max_bank", 0)):
                raise ValueError("Free transfers out of range.")
        chips = db.jl(team["chips"], {})
        for c in cfg.get("chips", []):
            n = int(request.form.get(f"chip_{c['code']}", chips.get(c["code"], 0)))
            if not 0 <= n <= c["max_uses"]:
                raise ValueError("Chip count out of range.")
            chips[c["code"]] = n
        budget = float(request.form.get("budget_total", team["budget_total"]))
        if budget <= 0 or budget > cfg["budget"] * 2:
            raise ValueError("Total budget looks wrong.")
    except ValueError:
        flash("Those settings are not valid. Check the numbers and try again.", "error")
        return redirect(url_for("site.team_page", team_id=team_id))
    conn.execute("UPDATE teams SET free_transfers=?, chips=?, budget_total=?, updated_at=? WHERE id=?",
                 (free, json.dumps(chips), budget, time.time(), team_id))
    conn.commit()
    flash("Team settings updated.", "ok")
    return redirect(url_for("site.team_page", team_id=team_id))


@bp.route("/teams/<int:team_id>/delete", methods=["POST"])
@auth.login_required
def team_delete(team_id):
    conn = db.get_db()
    team = services.team_for_user(conn, team_id, g.user)
    if not team:
        abort(404)
    code = db.q1(conn, "SELECT code FROM games WHERE id=?", (team["game_id"],))["code"]
    conn.execute("DELETE FROM team_players WHERE team_id=?", (team_id,))
    conn.execute("DELETE FROM teams WHERE id=?", (team_id,))
    conn.commit()
    flash("Team deleted.", "ok")
    return redirect(url_for("site.game_page", code=code))


# ----------------------------------------------------------------------------- predictions

@bp.route("/games/<code>/predictions")
@auth.login_required
def predictions(code):
    conn = db.get_db()
    game = services.get_game(conn, code)
    if not game:
        abort(404)
    cfg = services.game_cfg(game)
    feats = services.user_features(conn, g.user)
    gd, preds = predict.load_predictions(conn, game["id"])
    ents = {e["id"]: e for e in predict.load_entities(conn, game["id"])}
    rows = []
    for eid, p in preds.items():
        e = ents.get(eid)
        if e and p["p_play"] > 0:
            rows.append({**e, **p})
    limit = None if feats["suggestions"] else 3
    by_type = {}
    for t in cfg["types"]:
        lst = sorted([r for r in rows if r["type"] == t["code"]], key=lambda r: -r["exp_pts"])
        by_type[t["code"]] = lst[:(limit or 10)]
    risers = sorted([r for r in rows if r["dv"] > 0], key=lambda r: (-r["dv"], -r["exp_pts"]))[:(limit or 12)]
    fallers = sorted([r for r in rows if r["dv"] < 0], key=lambda r: (r["dv"], r["exp_pts"]))[:(limit or 8)]
    fixtures = db.q(conn, "SELECT * FROM fixtures WHERE game_id=? AND gameday=? AND status!='played' ORDER BY id",
                    (game["id"], gd))
    last_run = db.q1(conn, "SELECT * FROM prediction_runs WHERE game_id=? AND status='ok' ORDER BY id DESC LIMIT 1",
                     (game["id"],))
    return render_template("predictions.html", game=game, cfg=cfg, gameday=gd, by_type=by_type, risers=risers,
                           fallers=fallers, fixtures=fixtures, feats=feats, last_run=last_run, limited=limit is not None,
                           money=lambda v: rules.fmt_money(cfg, v), ts=services.fmt_ts)


# ----------------------------------------------------------------------------- pricing & payments

@bp.route("/pricing")
def pricing():
    conn = db.get_db()
    tiers = db.q(conn, "SELECT * FROM tiers WHERE active=1 ORDER BY sort_order")
    cur = payments.user_tier(conn, g.user["id"]) if g.user else None
    return render_template("pricing.html", tiers=tiers, current=cur, fmt_price=payments.fmt_price,
                           gateway=config.PAYMENT_GATEWAY)


@bp.route("/checkout/<int:tier_id>", methods=["GET", "POST"])
@auth.login_required
def checkout(tier_id):
    conn = db.get_db()
    tier = db.q1(conn, "SELECT * FROM tiers WHERE id=? AND active=1 AND code!='free'", (tier_id,))
    if not tier:
        abort(404)
    if config.PAYMENT_GATEWAY == "stripe":
        if request.method == "POST":
            try:
                url = payments.stripe_create_checkout(
                    conn, g.user, tier, config.BASE_URL + url_for("site.account") + "?paid=1",
                    config.BASE_URL + url_for("site.pricing"))
                return redirect(url)
            except payments.GatewayError as e:
                flash(e.message, "error")
        return render_template("checkout.html", tier=tier, fmt_price=payments.fmt_price, gateway="stripe")
    if request.method == "POST":
        res = payments.purchase_sandbox(conn, g.user["id"], tier, request.form.get("card", ""),
                                        request.form.get("exp", ""), request.form.get("cvc", ""))
        if res["ok"]:
            flash(res["message"], "ok")
            return redirect(url_for("site.account"))
        flash(res["message"], "error")
        return render_template("checkout.html", tier=tier, fmt_price=payments.fmt_price, gateway="sandbox"), 402
    return render_template("checkout.html", tier=tier, fmt_price=payments.fmt_price, gateway="sandbox")


@bp.route("/account")
@auth.login_required
def account():
    conn = db.get_db()
    sub = payments.active_subscription(conn, g.user["id"])
    tier = payments.user_tier(conn, g.user["id"])
    pays = db.q(conn, "SELECT p.*, t.name AS tier_name FROM payments p LEFT JOIN tiers t ON t.id=p.tier_id "
                      "WHERE p.user_id=? ORDER BY p.id DESC LIMIT 20", (g.user["id"],))
    msgs = {}
    for e in db.q(conn, "SELECT payment_id, message FROM payment_errors WHERE user_id=? AND payment_id IS NOT NULL",
                  (g.user["id"],)):
        msgs[e["payment_id"]] = e["message"]
    return render_template("account.html", sub=sub, tier=tier, pays=pays, msgs=msgs, fmt_price=payments.fmt_price,
                           ts=services.fmt_ts)


@bp.route("/account/cancel", methods=["POST"])
@auth.login_required
def cancel():
    conn = db.get_db()
    if payments.cancel_subscription(conn, g.user["id"]):
        conn.commit()
        flash("Your plan will not renew. You keep access until the end of the paid period.", "ok")
    return redirect(url_for("site.account"))


@bp.route("/webhooks/stripe", methods=["POST"])
def webhook_stripe():
    payload = request.get_data()
    if not payments.verify_stripe_signature(payload, request.headers.get("Stripe-Signature", ""),
                                            config.STRIPE_WEBHOOK_SECRET):
        return jsonify({"error": "bad signature"}), 400
    try:
        event = json.loads(payload)
    except ValueError:
        return jsonify({"error": "bad payload"}), 400
    conn = db.get_db()
    try:
        status = payments.handle_stripe_event(conn, event)
    except Exception as e:  # never lose a webhook silently: record it for support
        payments.record_error(conn, None, None, "stripe", "webhook_error", "Webhook handling failed.", repr(e))
        conn.commit()
        return jsonify({"error": "handler failed"}), 500
    return jsonify({"ok": True, "status": status})
