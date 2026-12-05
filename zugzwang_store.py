"""
zugzwang_store.py - SQLite storage for the Zugzwang shop/economy bot.

Its own database file (ZUG_DB, default zugzwang.db), separate from the
MagicalFairy and Sudoku databases. Standard library only.

Users are keyed by lower-cased nickname. Anyone who has not been seen for
30 days is removed by prune() (balance, items and greeting included).
"""
import os
import sqlite3
import threading
import time
from contextlib import closing

DB_PATH = os.environ.get("ZUG_DB", "zugzwang.db")

_lock = threading.Lock()
_ready = False

_SCHEMA = """
CREATE TABLE IF NOT EXISTS zug_users (
    user_id    TEXT PRIMARY KEY,
    nick       TEXT NOT NULL,
    balance    INTEGER NOT NULL DEFAULT 0,
    greet      TEXT,
    first_seen REAL NOT NULL,
    last_seen  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS zug_items (
    user_id   TEXT NOT NULL,
    item      TEXT NOT NULL,
    bought_at REAL NOT NULL,
    PRIMARY KEY (user_id, item)
);
"""


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _setup():
    with closing(_connect()) as conn:
        with conn:
            conn.executescript(_SCHEMA)


def _init_locked():
    global _ready
    if _ready:
        return
    try:
        _setup()
    except sqlite3.DatabaseError as exc:
        backup = f"{DB_PATH}.corrupt-{int(time.time())}"
        print(f"[zugzwang_store] Database unreadable ({exc}); moving it to {backup} and starting fresh.")
        try:
            os.replace(DB_PATH, backup)
        except OSError:
            pass
        _setup()
    _ready = True


def init_store():
    with _lock:
        _init_locked()


def _uid(nick):
    return str(nick).strip().lower()


# ---------------- users ----------------
def get_user(nick):
    """User row as a dict, or None if we have never seen this nick (or it was pruned)."""
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            row = conn.execute("SELECT * FROM zug_users WHERE user_id = ?", (_uid(nick),)).fetchone()
    return dict(row) if row else None


def create_user(nick, balance=0):
    """Create the user if missing. Returns True if it was created now (first time seen)."""
    now = time.time()
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            with conn:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO zug_users (user_id, nick, balance, first_seen, last_seen) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (_uid(nick), nick, int(balance), now, now),
                )
                return cur.rowcount > 0


def touch(nick):
    """Mark a user as seen now (keeps their data from being pruned)."""
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            with conn:
                conn.execute(
                    "UPDATE zug_users SET last_seen = ?, nick = ? WHERE user_id = ?",
                    (time.time(), nick, _uid(nick)),
                )


def add_balance(nick, amount):
    """Add (or, if negative, remove) dollars. Creates the user if needed. Returns the new balance."""
    uid, now = _uid(nick), time.time()
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO zug_users (user_id, nick, balance, first_seen, last_seen)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        nick      = excluded.nick,
                        balance   = zug_users.balance + ?,
                        last_seen = excluded.last_seen
                    """,
                    (uid, nick, int(amount), now, now, int(amount)),
                )
                row = conn.execute("SELECT balance FROM zug_users WHERE user_id = ?", (uid,)).fetchone()
    return int(row["balance"])


def rename_user(old_nick, new_nick):
    """Move a record to a new nick (only if the new nick has no record yet)."""
    old, new = _uid(old_nick), _uid(new_nick)
    if old == new:
        return False
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            with conn:
                if conn.execute("SELECT 1 FROM zug_users WHERE user_id = ?", (new,)).fetchone():
                    return False
                if not conn.execute("SELECT 1 FROM zug_users WHERE user_id = ?", (old,)).fetchone():
                    return False
                conn.execute("UPDATE zug_users SET user_id = ?, nick = ? WHERE user_id = ?", (new, new_nick, old))
                conn.execute("UPDATE zug_items SET user_id = ? WHERE user_id = ?", (new, old))
    return True


def richest(limit=10):
    """Users with money, richest first."""
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            rows = conn.execute(
                "SELECT nick, balance FROM zug_users WHERE balance > 0 "
                "ORDER BY balance DESC, first_seen ASC, user_id ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
    return [dict(r) for r in rows]


# ---------------- items ----------------
def owned_items(nick):
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            rows = conn.execute("SELECT item FROM zug_items WHERE user_id = ?", (_uid(nick),)).fetchall()
    return {r["item"] for r in rows}


def owns(nick, item):
    return item in owned_items(nick)


def buy(nick, item, price, free=False):
    """
    Buy an item. One atomic transaction: checks ownership and funds, then charges and grants.
    free=True (admin gift) skips the funds check and the charge.
    Returns (status, balance) where status is "ok", "owned" or "poor".
    """
    uid, now = _uid(nick), time.time()
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO zug_users (user_id, nick, balance, first_seen, last_seen) "
                    "VALUES (?, ?, 0, ?, ?)",
                    (uid, nick, now, now),
                )
                if conn.execute("SELECT 1 FROM zug_items WHERE user_id = ? AND item = ?", (uid, item)).fetchone():
                    bal = conn.execute("SELECT balance FROM zug_users WHERE user_id = ?", (uid,)).fetchone()["balance"]
                    return "owned", int(bal)
                bal = conn.execute("SELECT balance FROM zug_users WHERE user_id = ?", (uid,)).fetchone()["balance"]
                if not free:
                    if bal < price:
                        return "poor", int(bal)
                    bal -= price
                    conn.execute("UPDATE zug_users SET balance = ? WHERE user_id = ?", (bal, uid))
                conn.execute(
                    "INSERT INTO zug_items (user_id, item, bought_at) VALUES (?, ?, ?)", (uid, item, now)
                )
    return "ok", int(bal)


# ---------------- custom greeting ----------------
def set_greet(nick, text):
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            with conn:
                conn.execute("UPDATE zug_users SET greet = ? WHERE user_id = ?", (text, _uid(nick)))


def get_greet(nick):
    user = get_user(nick)
    return user["greet"] if user else None


# ---------------- housekeeping ----------------
def prune(days=30):
    """Delete everyone not seen for `days` days. Returns how many users were removed."""
    cutoff = time.time() - days * 86400
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            with conn:
                old = [r["user_id"] for r in conn.execute(
                    "SELECT user_id FROM zug_users WHERE last_seen < ?", (cutoff,)).fetchall()]
                for uid in old:
                    conn.execute("DELETE FROM zug_items WHERE user_id = ?", (uid,))
                    conn.execute("DELETE FROM zug_users WHERE user_id = ?", (uid,))
    return len(old)
