import hashlib, hmac, io, json, re, time
import pytest
from conftest import A1, A2, NEWPW, Client


def build_squad(app, code, budget_frac=1.0, exclude=()):
    """A valid full squad from the optimiser; returns (team-ready ids, captain, vice)."""
    from fantasyhub import db, predict, rules, services
    with app.app_context():
        conn = db.connect()
        game = services.get_game(conn, code)
        cfg = services.game_cfg(game)
        cands = services.candidates(conn, game)
        res = predict.optimize_squad(cfg, cands, rules.effective_budget(cfg, game["stage"]),
                                     club_cap=rules.effective_club_cap(cfg, game["stage"]), excluded=exclude)
        conn.close()
    assert res["ok"], res
    ids = [p["id"] for p in res["squad"]]
    return ids, res.get("captain_id"), res.get("vice_id")


def make_team(c, code="epl", name="My Team", **extra):
    r = c.post(f"/games/{code}/teams", {"name": name, **extra})
    assert r.status_code == 302, r.data.decode()[:300]
    m = re.search(r"/teams/(\d+)", r.headers["Location"])
    assert m, r.headers["Location"]
    return int(m.group(1))


# ---------------------------------------------------------------- auth & security
def test_pages_render_anonymous(cl):
    for u in ("/", "/login", "/register", "/pricing"):
        assert cl.get(u).status_code == 200


def test_register_login_logout_and_password_policy(cl):
    assert cl.register("weak@example.com", pw="abc").status_code == 400
    assert cl.register("ok@example.com").status_code == 302
    assert cl.get("/dashboard").status_code == 200
    cl.post("/logout")
    assert cl.get("/dashboard").status_code == 302
    assert cl.login("ok@example.com", "wrong-password").status_code == 401
    assert cl.login("ok@example.com", "Str0ng-pass-123").status_code == 302
    cl.post("/logout")
    assert cl.register("ok@example.com").status_code == 400  # duplicate


def test_login_throttle(cl):
    cl.register("t@example.com")
    cl.post("/logout")
    codes = [cl.login("t@example.com", "nope-nope-nope").status_code for _ in range(12)]
    assert 429 in codes


def test_csrf_required(cl):
    r = cl.c.post("/login", data={"email": "a@b.c", "password": "x"})
    assert r.status_code in (400, 403)


def test_security_headers(cl):
    h = cl.get("/").headers
    assert "script-src 'self'" in h["Content-Security-Policy"]
    assert h["X-Frame-Options"] == "DENY"


def test_no_inline_scripts(cl):
    cl.register("s@example.com")
    for u in ("/", "/dashboard", "/games/epl", "/pricing"):
        html = cl.get(u).data.decode()
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), u


def test_user_cannot_open_admin(user):
    assert user.get("/admin/").status_code == 403


def test_xss_escaped_in_team_name(user):
    tid = make_team(user, name="<script>alert(1)</script>")
    html = user.get("/dashboard").data.decode()
    assert "<script>alert(1)" not in html and "&lt;script&gt;" in html


# ---------------------------------------------------------------- teams
def test_team_limit_and_names(user):
    make_team(user, "epl", "One")
    r = user.post("/games/epl/teams", {"name": "Two"})  # free tier = 1
    assert r.status_code == 302 and "pricing" in r.headers["Location"]
    # unique name check is per game, different game fine
    make_team(user, "f1", "One")


def test_squad_save_valid_and_rules(app, user):
    tid = make_team(user, "epl", "Valid")
    ids, cap, vice = build_squad(app, "epl")
    r = user.api("post", f"/api/teams/{tid}/save", {"player_ids": ids, "captain_id": cap, "vice_id": vice})
    assert r.status_code == 200 and r.get_json()["ok"], r.get_json()
    st = user.api("get", f"/api/teams/{tid}/state").get_json()
    assert sorted(st["team"]["squad_ids"]) == sorted(ids) and st["team"]["initialized"]
    # too many from one club / bad slot / over budget are rejected
    bad = user.api("post", f"/api/teams/{tid}/save", {"player_ids": ids[:-1] + [ids[0]]})
    assert bad.status_code == 400
    pool = st["pool"]
    gks = [p for p in pool if p["type"] == "GK"]
    only_gk = [p["id"] for p in gks[:6]]
    r = user.api("post", f"/api/teams/{tid}/save", {"player_ids": only_gk})
    assert r.status_code == 400 and r.get_json()["errors"]
    exp = sorted(pool, key=lambda p: -p["price"])[:15]
    r = user.api("post", f"/api/teams/{tid}/save", {"player_ids": [p["id"] for p in exp]})
    assert r.status_code == 400 and any("udget" in e or "slot" in e or "club" in e.lower() or "Max" in e for e in r.get_json()["errors"])


def test_cannot_touch_other_users_team(app, user):
    tid = make_team(user, "epl", "Mine")
    other = Client(app)
    other.register("o@example.com")
    assert other.api("get", f"/api/teams/{tid}/state").status_code == 404
    assert other.api("post", f"/api/teams/{tid}/save", {"player_ids": []}).status_code == 404
    assert other.api("post", f"/api/teams/{tid}/rename", {"name": "x"}).status_code == 404


def test_rename_and_delete(user):
    tid = make_team(user, "epl", "Old")
    r = user.api("post", f"/api/teams/{tid}/rename", {"name": "Shiny New Name"})
    assert r.status_code == 200
    assert "Shiny New Name" in user.get("/dashboard").data.decode()
    assert user.api("post", f"/api/teams/{tid}/rename", {"name": ""}).status_code == 400
    user.post(f"/teams/{tid}/delete")
    assert user.api("get", f"/api/teams/{tid}/state").status_code == 404


def test_mid_season_inputs(app, user):
    tid = make_team(user, "epl", "Mid", mid_season="1", free_transfers="3", bank="2.5", chip_wildcard1="0")
    st = user.api("get", f"/api/teams/{tid}/state").get_json()
    assert st["team"]["free_transfers"] == 3 and st["team"]["mid_season"] and st["team"]["bank_input"] == 2.5
    bad = user.post("/games/f1/teams", {"name": "Bad", "mid_season": "1", "free_transfers": "99"})
    assert bad.status_code == 302


def test_mid_season_budget_is_squad_plus_bank(app, user):
    tid = make_team(user, "epl", "Mid2", mid_season="1", free_transfers="1", bank="1.0")
    ids, cap, vice = build_squad(app, "epl")
    st = user.api("get", f"/api/teams/{tid}/state").get_json()
    price = {p["id"]: p["price"] for p in st["pool"]}
    r = user.api("post", f"/api/teams/{tid}/save", {"player_ids": ids, "captain_id": cap, "vice_id": vice})
    assert r.status_code == 200, r.get_json()
    st = user.api("get", f"/api/teams/{tid}/state").get_json()
    assert st["team"]["budget_total"] == pytest.approx(sum(price[i] for i in ids) + 1.0)


def test_suggestions_gated_by_tier(app, user):
    tid = make_team(user, "epl", "Gate")
    r = user.api("post", f"/api/teams/{tid}/suggest", {"mode": "scratch", "objective": "points"})
    assert r.status_code == 403 and r.get_json().get("upgrade")


# ---------------------------------------------------------------- payments
def subscribe(c, tier_id=2, card="4242 4242 4242 4242"):
    return c.post(f"/checkout/{tier_id}", {"card": card, "exp": "12/39", "cvc": "123"})


def test_purchase_success_unlocks_features_and_teams(app, user):
    r = subscribe(user, 3)
    assert r.status_code == 302
    assert "Pro" in user.get("/account").data.decode() or "Plan" in user.get("/account").data.decode()
    make_team(user, "epl", "A"); make_team(user, "epl", "B")
    tid = make_team(user, "epl", "C") if False else None
    tid = int(re.search(r"/teams/(\d+)", user.post("/games/epl/teams", {"name": "D"}).headers["Location"] or "").group(1)) if False else None
    t1 = make_team(user, "f1", "F")
    r = user.api("post", f"/api/teams/{t1}/suggest", {"mode": "scratch", "objective": "points"})
    assert r.status_code == 200, r.get_json()
    d = r.get_json()
    assert d["squad_ids"] and d["expected_points"] > 0


def test_payment_errors_reach_support(app, user, admin):
    for card in ("4000 0000 0000 0002", "4000 0000 0000 9995", "5555 5555 5555 4444"):
        r = subscribe(user, 2, card)
        assert r.status_code == 402
    # nothing activated
    assert "Free" in user.get("/account").data.decode()
    uid = 3  # first registered user after the two seeded admins
    page = admin.get(f"/admin/users/{uid}").data.decode()
    assert "card_declined" in page and "insufficient_funds" in page and "non_test_card" in page
    assert "3 open" in page
    assert "5555" not in page  # card numbers are never stored or shown
    lst = admin.get("/admin/users?filter=errors").data.decode()
    assert "u1@example.com" in lst
    # resolve one
    eid = int(re.search(r"payment-errors/(\d+)/resolve", page).group(1))
    assert admin.post(f"/admin/payment-errors/{eid}/resolve", {"note": "called customer"}).status_code == 302
    assert "called customer" in admin.get(f"/admin/users/{uid}").data.decode()


def test_cancel_keeps_access(app, user):
    subscribe(user, 2)
    user.post("/account/cancel")
    assert "cancelled" in user.get("/account").data.decode().lower()


def test_stripe_signature():
    from fantasyhub import payments
    body = b'{"id":"evt_1"}'
    ts = str(int(time.time()))
    sig = hmac.new(b"whsec_x", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    assert payments.verify_stripe_signature(body, f"t={ts},v1={sig}", "whsec_x")
    assert not payments.verify_stripe_signature(body, f"t={ts},v1={sig}", "other")
    assert not payments.verify_stripe_signature(b"tampered", f"t={ts},v1={sig}", "whsec_x")
    old = str(int(time.time()) - 4000)
    sig2 = hmac.new(b"whsec_x", f"{old}.".encode() + body, hashlib.sha256).hexdigest()
    assert not payments.verify_stripe_signature(body, f"t={old},v1={sig2}", "whsec_x")
    assert not payments.verify_stripe_signature(body, "", "whsec_x")


def test_webhook_rejects_bad_signature(cl):
    r = cl.c.post("/webhooks/stripe", data=b"{}", headers={"Stripe-Signature": "t=1,v1=bad"})
    assert r.status_code == 400


# ---------------------------------------------------------------- admin
def test_admin_pages_render(admin):
    for u in ("/admin/", "/admin/games", "/admin/athletes", "/admin/data", "/admin/tiers", "/admin/users",
              "/admin/payment-errors", "/admin/admins", "/admin/audit", "/admin/games/1", "/admin/athletes?game=2"):
        r = admin.get(u)
        assert r.status_code == 200, (u, r.status_code)


def test_primary_admins_exist_and_second_logs_in(app):
    c = Client(app)
    assert c.login("admin2@fantasyhub.local", A2).status_code == 302


def test_limited_admin_permissions(app, admin):
    r = admin.post("/admin/admins", {"name": "Support", "email": "support@example.com", "perms": ["users"]},
                   follow_redirects=True)
    m = re.search(r"Temporary password \(shown once\): ([^\s<]+)", r.data.decode())
    assert m, "temporary password should be shown once"
    pw = m.group(1)
    s = Client(app)
    assert s.login("support@example.com", pw).status_code == 302
    assert s.get("/admin/users").status_code == 302  # forced password change first
    newpw = "N3w-Support-pass!1"
    assert s.post("/account/password", {"current": pw, "new": newpw, "new2": newpw}).status_code == 302
    assert s.get("/admin/users").status_code == 200
    assert s.get("/admin/payment-errors").status_code == 200
    for denied in ("/admin/games", "/admin/athletes", "/admin/tiers", "/admin/data", "/admin/audit", "/admin/admins"):
        assert s.get(denied).status_code == 403, denied
    assert s.post("/admin/athletes/1", {"action": "remove"}).status_code == 403
    nav = s.get("/admin/").data.decode()
    assert "Subscription tiers" not in nav and ">Users<" in nav


def test_only_primary_manages_admins(app, admin):
    admin.post("/admin/admins", {"name": "L", "email": "l@example.com", "perms": ["games", "users", "athletes", "data", "tiers", "audit"]})
    from fantasyhub import db, auth
    with app.app_context():
        conn = db.connect()
        conn.execute("UPDATE users SET password_hash=?, must_change_password=0 WHERE email='l@example.com'", (auth.hash_password("L1mited-pass-999"),))
        conn.commit(); conn.close()
    l = Client(app)
    assert l.login("l@example.com", "L1mited-pass-999").status_code == 302
    assert l.get("/admin/admins").status_code == 403
    assert l.post("/admin/admins", {"name": "x", "email": "x@example.com"}).status_code == 403


def test_athlete_add_edit_remove(app, admin, user):
    r = admin.post("/admin/athletes/add", {"game": "1", "name": "Zed Test", "club": "Northbridge FC", "type": "MID", "price": "6.5"})
    assert r.status_code == 302
    page = admin.get("/admin/athletes?game=1&q=zed").data.decode()
    assert "Zed Test" in page
    from fantasyhub import db
    with app.app_context():
        conn = db.connect(); eid = db.q1(conn, "SELECT id FROM entities WHERE name='Zed Test'")["id"]; conn.close()
    admin.post(f"/admin/athletes/{eid}", {"action": "save", "name": "Zed Test", "club": "Northbridge FC", "type": "FWD", "price": "7.9", "status": "available"})
    with app.app_context():
        conn = db.connect(); e = db.q1(conn, "SELECT * FROM entities WHERE id=?", (eid,)); conn.close()
    assert e["type"] == "FWD" and e["price"] == 7.9
    tid = make_team(user, "epl", "Pool")
    pool = user.api("get", f"/api/teams/{tid}/state").get_json()["pool"]
    assert any(p["id"] == eid and p["type"] == "FWD" for p in pool)
    admin.post(f"/admin/athletes/{eid}", {"action": "remove"})
    pool = user.api("get", f"/api/teams/{tid}/state").get_json()["pool"]
    assert not any(p["id"] == eid and not p.get("inactive") for p in pool)
    assert admin.post("/admin/athletes/add", {"game": "1", "name": "Bad", "club": "X", "type": "ZZZ", "price": "5"}).status_code == 302


def test_removed_athlete_flagged_in_existing_team(app, admin, user):
    tid = make_team(user, "epl", "Rem")
    ids, cap, vice = build_squad(app, "epl")
    user.api("post", f"/api/teams/{tid}/save", {"player_ids": ids, "captain_id": cap, "vice_id": vice})
    admin.post(f"/admin/athletes/{ids[3]}", {"action": "remove"})
    pool = user.api("get", f"/api/teams/{tid}/state").get_json()["pool"]
    row = next(p for p in pool if p["id"] == ids[3])
    assert row.get("inactive")
    r = user.api("post", f"/api/teams/{tid}/save", {"player_ids": ids, "captain_id": cap, "vice_id": vice})
    assert r.status_code == 400  # must replace the removed athlete


def test_upload_csv_with_row_errors(app, admin):
    csv = "name,club,type,price\nGood One,Northbridge FC,GK,4.5\nBad Type,Northbridge FC,XX,5.0\nNo Price,Northbridge FC,DEF,\n"
    r = admin.post("/admin/data/upload", {"game": "1", "kind": "athletes", "file": (io.BytesIO(csv.encode()), "a.csv")},
                   content_type="multipart/form-data")
    assert r.status_code == 302
    page = admin.get("/admin/data?game=1").data.decode()
    assert "Good One" not in page  # it's a log, not a list
    from fantasyhub import db
    with app.app_context():
        conn = db.connect()
        assert db.q1(conn, "SELECT 1 FROM entities WHERE name='Good One'")
        assert not db.q1(conn, "SELECT 1 FROM entities WHERE name='Bad Type'")
        imp = db.q1(conn, "SELECT * FROM imports ORDER BY id DESC LIMIT 1"); conn.close()
    assert imp["rows_ok"] == 1 and imp["rows_err"] == 2


def test_upload_xlsx(app, admin):
    import openpyxl
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["name", "club", "type", "price"]); ws.append(["Excel Guy", "Northbridge FC", "DEF", 5.5])
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    r = admin.post("/admin/data/upload", {"game": "1", "kind": "athletes", "file": (buf, "a.xlsx")}, content_type="multipart/form-data")
    assert r.status_code == 302
    from fantasyhub import db
    with app.app_context():
        conn = db.connect(); assert db.q1(conn, "SELECT 1 FROM entities WHERE name='Excel Guy'"); conn.close()


def test_run_predictions_from_admin_and_templates(admin):
    assert admin.post("/admin/data/predict", {"game": "3"}).status_code == 302
    for k in ("athletes", "fixtures", "results", "stats"):
        for ext in ("csv", "xlsx"):
            assert admin.get(f"/admin/data/template/{k}.{ext}").status_code == 200


def test_tier_edit_changes_limits(app, admin, user):
    admin.post("/admin/tiers", {"id": "1", "name": "Free", "description": "x", "price": "0", "currency": "INR", "interval": "month",
                                "max_teams_per_game": "2", "games": "*"})
    make_team(user, "epl", "A")
    r = user.post("/games/epl/teams", {"name": "B"})
    assert "pricing" not in (r.headers.get("Location") or "")
    admin.post("/admin/tiers", {"id": "2", "name": "Gold", "description": "", "price": "123.50", "currency": "INR", "interval": "month",
                                "max_teams_per_game": "4", "games": "*", "allow_suggestions": "1", "active": "1"})
    assert "Gold" in user.get("/pricing").data.decode() and "123.50" in user.get("/pricing").data.decode()


def test_per_user_team_override(app, admin, user):
    admin.post("/admin/users/3/action", {"action": "max_teams", "max_teams": "3"})
    for n in "ABC":
        make_team(user, "epl", n)
    r = user.post("/games/epl/teams", {"name": "D"})
    assert "pricing" in r.headers["Location"]


def test_disabled_user_cannot_login(app, admin):
    c = Client(app); c.register("dis@example.com"); c.post("/logout")
    admin.post("/admin/users/3/action", {"action": "deactivate"})
    assert Client(app).login("dis@example.com", "Str0ng-pass-123").status_code in (401, 403)


def test_game_rules_edit_validation(admin):
    page = admin.get("/admin/games/1").data.decode()
    text = re.search(r"<textarea[^>]*>(.*?)</textarea>", page, re.S).group(1)
    import html
    cfg = json.loads(html.unescape(text))
    assert admin.post("/admin/games/1", {"name": "EPL", "config": "{not json", "active": "1"}).status_code == 400
    cfg["squad_slots"] = []
    assert admin.post("/admin/games/1", {"name": "EPL", "config": json.dumps(cfg), "active": "1"}).status_code == 400
    cfg = json.loads(html.unescape(text)); cfg["budget"] = 101.0
    assert admin.post("/admin/games/1", {"name": "EPL", "config": json.dumps(cfg), "active": "1"}).status_code == 302


def test_new_game_from_template(admin, user):
    r = admin.post("/admin/games/new", {"name": "Test League", "code": "tl", "template": "epl", "sport": "generic"})
    assert r.status_code == 302
    assert user.get("/games/tl").status_code == 200


def test_audit_log_records_admin_actions(admin):
    admin.post("/admin/athletes/add", {"game": "1", "name": "Aud Test", "club": "Northbridge FC", "type": "GK", "price": "4.0"})
    assert "athlete_added" in admin.get("/admin/audit").data.decode()
