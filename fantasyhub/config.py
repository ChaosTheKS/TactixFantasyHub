"""Runtime configuration. Everything can be overridden with environment variables."""
import os
import secrets

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(PKG_DIR)
DATA_DIR = os.environ.get("FH_DATA_DIR", os.path.join(ROOT_DIR, "instance"))
DB_PATH = os.environ.get("FH_DB", os.path.join(DATA_DIR, "fantasyhub.sqlite3"))

# Payment gateway: "sandbox" (default, test cards only) or "stripe".
PAYMENT_GATEWAY = os.environ.get("FH_PAYMENT_GATEWAY", "sandbox")
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")

# Prediction defaults
SIMULATIONS = int(os.environ.get("FH_SIMULATIONS", "3000"))
OPTIMISER_TIME_LIMIT = float(os.environ.get("FH_OPTIMISER_SECONDS", "20"))

# Public base URL (used for payment redirect URLs)
SEED_DEMO = os.environ.get("FH_SEED_DEMO", "1") == "1"
COOKIE_SECURE = os.environ.get("FH_COOKIE_SECURE", "0") == "1"
BASE_URL = os.environ.get("FH_BASE_URL", "http://127.0.0.1:5000")


def get_secret_key():
    """Secret key from env, else a persistent random key stored in the data dir."""
    env = os.environ.get("FH_SECRET_KEY")
    if env:
        return env
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, "secret_key")
    if os.path.exists(path):
        with open(path) as f:
            return f.read().strip()
    key = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key)
    return key
