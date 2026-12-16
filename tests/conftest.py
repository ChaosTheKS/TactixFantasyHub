import os, re, shutil, sys, tempfile
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
A1, A2 = "Adm1n-Passw0rd!x", "Adm2n-Passw0rd!x"


@pytest.fixture()
def app(monkeypatch):
    d = tempfile.mkdtemp()
    monkeypatch.setenv("FH_DATA_DIR", d)
    monkeypatch.setenv("FH_ADMIN1_PASSWORD", A1)
    monkeypatch.setenv("FH_ADMIN2_PASSWORD", A2)
    monkeypatch.setenv("FH_PAYMENT_GATEWAY", "sandbox")
    for m in [k for k in sys.modules if k.startswith("fantasyhub")]:
        del sys.modules[m]
    from fantasyhub.app import create_app
    a = create_app({"TESTING": True})
    yield a
    shutil.rmtree(d, ignore_errors=True)


class Client:
    def __init__(self, app):
        self.c = app.test_client()
        self.app = app

    def token(self):
        for path in ("/account", "/account/password", "/login"):
            r = self.c.get(path)
            m = re.search(r'name="_csrf" value="([^"]+)"', r.data.decode())
            if m:
                return m.group(1)
        raise AssertionError("no csrf token found")

    def post(self, path, data=None, **kw):
        data = dict(data or {})
        data.setdefault("_csrf", self.token())
        return self.c.post(path, data=data, **kw)

    def get(self, path, **kw):
        return self.c.get(path, **kw)

    def login(self, email, pw):
        return self.post("/login", {"email": email, "password": pw})

    def register(self, email, name="Test User", pw="Str0ng-pass-123"):
        return self.post("/register", {"email": email, "name": name, "password": pw, "password2": pw})

    def api(self, method, path, body=None):
        return getattr(self.c, method)(path, json=body, headers={"X-CSRF-Token": self.token()})


@pytest.fixture()
def cl(app):
    return Client(app)


NEWPW = "Ch4nged-Passw0rd!z"


@pytest.fixture()
def admin(app):
    c = Client(app)
    assert c.login("admin1@fantasyhub.local", A1).status_code == 302
    r = c.post("/account/password", {"current": A1, "new": NEWPW, "new2": NEWPW})
    assert r.status_code == 302, r.data.decode()[:500]
    return c


@pytest.fixture()
def user(app):
    c = Client(app)
    assert c.register("u1@example.com").status_code == 302
    return c
