"""Flask application factory and CLI commands."""
import time

import click
from flask import Flask, g, redirect, render_template, request, url_for

from . import auth, config, db, payments, rules, seed, services
from . import web_admin, web_api, web_site


def create_app(test_config=None):
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config.update(
        SECRET_KEY=config.get_secret_key(),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=config.COOKIE_SECURE,
        MAX_CONTENT_LENGTH=10 * 1024 * 1024,
        PERMANENT_SESSION_LIFETIME=14 * 86400,
        JSON_SORT_KEYS=False,
    )
    if test_config:
        app.config.update(test_config)

    conn = db.connect()
    db.init_db(conn)
    created = seed.bootstrap(conn, demo=app.config.get("SEED_DEMO", config.SEED_DEMO))
    conn.close()
    for email, pw in created:
        print(f"[fantasyhub] Created primary admin {email}. Initial password is in {config.DATA_DIR}/initial_credentials.txt")

    app.teardown_appcontext(db.close_db)
    app.jinja_env.filters["from_json"] = lambda s: db.jl(s, {})

    @app.before_request
    def _before():
        auth.load_user()
        auth.check_csrf()
        u = g.user
        if (u and u["must_change_password"] and request.endpoint
                and request.endpoint not in ("site.change_password", "site.logout", "static")):
            return redirect(url_for("site.change_password"))

    @app.after_request
    def _headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "form-action 'self'; frame-ancestors 'none'")
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.context_processor
    def _ctx():
        user = g.get("user")
        nav_games = []
        feats = None
        if user is not None:
            c = db.get_db()
            nav_games = services.active_games(c)
        return {"csrf_token": auth.csrf_token, "me": user, "nav_games": nav_games,
                "is_admin": bool(user and user["role"] == "admin"), "now": time.time()}

    app.register_blueprint(web_site.bp)
    app.register_blueprint(web_api.bp)
    app.register_blueprint(web_admin.bp)

    @app.errorhandler(403)
    def _403(e):
        return render_template("error.html", code=403, msg="You do not have access to this page."), 403

    @app.errorhandler(404)
    def _404(e):
        return render_template("error.html", code=404, msg="That page does not exist."), 404

    @app.errorhandler(400)
    def _400(e):
        return render_template("error.html", code=400, msg=getattr(e, "description", "Bad request.")), 400

    @app.errorhandler(413)
    def _413(e):
        return render_template("error.html", code=413, msg="That file is too large (10 MB limit)."), 413

    register_cli(app)
    return app


def register_cli(app):
    @app.cli.command("predict")
    @click.option("--game", "code", default=None, help="Game code; default all active games")
    def predict_cmd(code):
        """Rerun predictions (schedule this nightly or after each data import)."""
        from . import predict
        c = db.connect()
        games = db.q(c, "SELECT * FROM games WHERE active=1" + (" AND code=?" if code else ""), (code,) if code else ())
        for gm in games:
            try:
                res = predict.run_predictions(c, gm["id"])
                click.echo(f"{gm['code']}: game day {res['gameday']}, {res['entities']} athletes, {res['seconds']}s")
            except ValueError as e:
                click.echo(f"{gm['code']}: skipped ({e})")

    @app.cli.command("fetch-live")
    def fetch_live():
        """Run every active live-data connector, then rerun predictions."""
        from . import ingest, predict
        c = db.connect()
        for row in db.q(c, "SELECT * FROM connectors WHERE active=1"):
            res = ingest.run_connector(c, row["id"])
            click.echo(f"connector {row['id']} ({row['kind']}): {res['ok']} ok, {res['err']} errors")
        for gm in db.q(c, "SELECT * FROM games WHERE active=1"):
            try:
                predict.run_predictions(c, gm["id"])
            except ValueError:
                pass

    @app.cli.command("expire-subscriptions")
    def expire_cmd():
        """Mark subscriptions past their paid period as expired."""
        c = db.connect()
        payments.expire_subscriptions(c)
        c.commit()
        click.echo("done")
