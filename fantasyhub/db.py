"""SQLite access layer.

All SQL is plain and uses ? placeholders so a move to PostgreSQL later is a driver
swap plus a few type tweaks (AUTOINCREMENT -> SERIAL, etc.).
"""
import json
import os
import sqlite3
import time

from flask import g

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user',          -- 'user' | 'admin'
  is_primary INTEGER NOT NULL DEFAULT 0,      -- primary admins (max 2)
  perms TEXT NOT NULL DEFAULT '[]',           -- JSON list of admin page permissions
  active INTEGER NOT NULL DEFAULT 1,
  max_teams_override INTEGER,                 -- per game; NULL = follow tier
  must_change_password INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tiers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT NOT NULL UNIQUE,                  -- 'free', 'tier1', 'tier2', 'tier3'
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  price_minor INTEGER NOT NULL DEFAULT 0,     -- price in minor units (paise / cents)
  currency TEXT NOT NULL DEFAULT 'INR',
  interval TEXT NOT NULL DEFAULT 'month',     -- 'month' | 'year'
  max_teams_per_game INTEGER NOT NULL DEFAULT 1,
  allow_suggestions INTEGER NOT NULL DEFAULT 0,
  allow_planner INTEGER NOT NULL DEFAULT 0,
  games TEXT NOT NULL DEFAULT '*',            -- '*' or JSON list of game codes
  active INTEGER NOT NULL DEFAULT 1,
  sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS subscriptions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  tier_id INTEGER NOT NULL REFERENCES tiers(id),
  status TEXT NOT NULL,                       -- 'active' | 'canceled' | 'expired'
  started_at REAL NOT NULL,
  current_period_end REAL NOT NULL,
  gateway TEXT,
  gateway_ref TEXT
);

CREATE TABLE IF NOT EXISTS payments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  tier_id INTEGER REFERENCES tiers(id),
  amount_minor INTEGER NOT NULL,
  currency TEXT NOT NULL,
  status TEXT NOT NULL,                       -- 'pending' | 'succeeded' | 'failed'
  gateway TEXT NOT NULL,
  gateway_ref TEXT,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS payment_errors (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER REFERENCES users(id),
  payment_id INTEGER REFERENCES payments(id),
  gateway TEXT NOT NULL,
  code TEXT NOT NULL,
  message TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  resolved INTEGER NOT NULL DEFAULT 0,
  resolved_by INTEGER REFERENCES users(id),
  resolved_at REAL,
  note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_payment_errors_user ON payment_errors(user_id);

CREATE TABLE IF NOT EXISTS games (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  sport TEXT NOT NULL,                        -- 'football' | 'f1' | 'nfl' | 'generic'
  config TEXT NOT NULL,                       -- JSON game definition
  stage TEXT NOT NULL DEFAULT '',
  active INTEGER NOT NULL DEFAULT 1,
  is_demo INTEGER NOT NULL DEFAULT 0,
  sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS entities (          -- athletes / drivers / constructors / team defences
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  game_id INTEGER NOT NULL REFERENCES games(id),
  external_id TEXT,
  name TEXT NOT NULL,
  club TEXT NOT NULL,
  type TEXT NOT NULL,
  price REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'available',   -- available | doubt | out | suspended
  chance REAL,                                -- optional chance of playing 0..1
  active INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS ix_entities_game ON entities(game_id, type);

CREATE TABLE IF NOT EXISTS fixtures (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  game_id INTEGER NOT NULL REFERENCES games(id),
  gameday INTEGER NOT NULL,
  home TEXT NOT NULL,                         -- F1: race / circuit name
  away TEXT NOT NULL DEFAULT '',
  kickoff TEXT,
  status TEXT NOT NULL DEFAULT 'scheduled',   -- scheduled | played
  home_goals INTEGER,
  away_goals INTEGER
);
CREATE INDEX IF NOT EXISTS ix_fixtures_game ON fixtures(game_id, gameday);

CREATE TABLE IF NOT EXISTS stats (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  entity_id INTEGER NOT NULL REFERENCES entities(id),
  game_id INTEGER NOT NULL,
  gameday INTEGER NOT NULL,
  opponent TEXT,
  minutes REAL,
  goals REAL,
  assists REAL,
  clean_sheet INTEGER,
  points REAL,                                -- actual fantasy points scored
  extra TEXT NOT NULL DEFAULT '{}',           -- sport specific JSON (F1: grid, finish, dnf)
  UNIQUE(entity_id, gameday)
);
CREATE INDEX IF NOT EXISTS ix_stats_game ON stats(game_id, gameday);

CREATE TABLE IF NOT EXISTS predictions (
  game_id INTEGER NOT NULL,
  gameday INTEGER NOT NULL,
  entity_id INTEGER NOT NULL,
  exp_pts REAL NOT NULL,
  p10 REAL,
  p90 REAL,
  p_play REAL,
  dv REAL NOT NULL DEFAULT 0,                 -- predicted price change if prediction holds
  fixture TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  PRIMARY KEY (game_id, gameday, entity_id)
);

CREATE TABLE IF NOT EXISTS prediction_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  game_id INTEGER NOT NULL,
  gameday INTEGER,
  sims INTEGER,
  n_entities INTEGER,
  seconds REAL,
  status TEXT NOT NULL,
  message TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS teams (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  game_id INTEGER NOT NULL REFERENCES games(id),
  name TEXT NOT NULL,
  budget_total REAL NOT NULL,                 -- total budget (squad value + bank)
  free_transfers INTEGER NOT NULL DEFAULT 0,
  chips TEXT NOT NULL DEFAULT '{}',           -- JSON {chip_code: uses_remaining}
  mid_season INTEGER NOT NULL DEFAULT 0,
  bank_input REAL,                            -- bank the user entered when joining mid season
  initialized INTEGER NOT NULL DEFAULT 0,     -- first complete squad saved
  captain_id INTEGER,
  vice_id INTEGER,
  points_hit INTEGER NOT NULL DEFAULT 0,      -- accumulated transfer penalties
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE(user_id, game_id, name)
);

CREATE TABLE IF NOT EXISTS team_players (
  team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  entity_id INTEGER NOT NULL REFERENCES entities(id),
  PRIMARY KEY (team_id, entity_id)
);

CREATE TABLE IF NOT EXISTS imports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  game_id INTEGER,
  kind TEXT NOT NULL,
  source TEXT NOT NULL,                       -- 'file' | 'api' | 'manual'
  filename TEXT,
  rows_ok INTEGER NOT NULL DEFAULT 0,
  rows_err INTEGER NOT NULL DEFAULT 0,
  errors TEXT NOT NULL DEFAULT '[]',
  user_id INTEGER,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS connectors (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  game_id INTEGER NOT NULL REFERENCES games(id),
  kind TEXT NOT NULL,                         -- athletes | fixtures | results | stats
  url TEXT NOT NULL,
  headers TEXT NOT NULL DEFAULT '{}',         -- JSON; values may use ${ENV_VAR}
  json_path TEXT NOT NULL DEFAULT '',         -- dot path to the list inside the response
  field_map TEXT NOT NULL DEFAULT '{}',       -- JSON {source_field: our_field}
  active INTEGER NOT NULL DEFAULT 1,
  last_run REAL,
  last_status TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER,
  action TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  ip TEXT,
  created_at REAL NOT NULL
);
"""


def connect(path=None):
    path = path or config.DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


def close_db(_exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def q(conn, sql, args=()):
    return conn.execute(sql, args).fetchall()


def q1(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()


def ex(conn, sql, args=()):
    cur = conn.execute(sql, args)
    return cur.lastrowid


def jl(text, default=None):
    """Load JSON text, returning default on empty/invalid."""
    if text is None or text == "":
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def audit(conn, user_id, action, detail="", ip=None):
    conn.execute(
        "INSERT INTO audit_log(user_id, action, detail, ip, created_at) VALUES (?,?,?,?,?)",
        (user_id, action, detail[:2000], ip, time.time()),
    )
