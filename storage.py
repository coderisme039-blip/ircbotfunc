"""
storage.py - persistent storage for the MagicalFairy star game.

Uses SQLite from the standard library (no extra requirements needed).
Scores are numeric; the star emoji is only used when displaying them.

Every channel has its OWN scores and leaderboard: all functions take a
`channel` argument (default "#global"). Older databases that were created
before per-channel scores existed are upgraded automatically - their data
becomes the #global data.

Identity: users are keyed by lower-cased nickname (the project has no
IRC account tracking). A user who changes nick starts a new record.

Set FAIRY_DB in the environment to point the database at a persistent
disk path (e.g. /var/data/magicalfairy.db on Render with a disk attached).
"""
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone

DB_PATH = os.environ.get("FAIRY_DB", "magicalfairy.db")
DEFAULT_CHANNEL = "#global"

_lock = threading.Lock()
_initialized = False

_SCHEMA = """
CREATE TABLE IF NOT EXISTS star_users (
    channel    TEXT NOT NULL,
    user_id    TEXT NOT NULL,
    nick       TEXT NOT NULL,
    stars      INTEGER NOT NULL DEFAULT 0,
    catches    INTEGER NOT NULL DEFAULT 0,
    failed     INTEGER NOT NULL DEFAULT 0,
    last_catch TEXT,
    updated    TEXT,
    PRIMARY KEY (channel, user_id)
);
CREATE TABLE IF NOT EXISTS star_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _chan(channel):
    return str(channel or DEFAULT_CHANNEL).strip().lower()


def _migrate(conn):
    """Old databases had no `channel` column: move that data into #global."""
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(star_users)").fetchall()]
    if cols and "channel" not in cols:
        with conn:
            conn.execute("ALTER TABLE star_users RENAME TO star_users_old")
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT INTO star_users (channel, user_id, nick, stars, catches, failed, last_catch, updated) "
                "SELECT ?, user_id, nick, stars, catches, failed, last_catch, updated FROM star_users_old",
                (DEFAULT_CHANNEL,),
            )
            conn.execute("DROP TABLE star_users_old")


def _setup():
    with closing(_connect()) as conn:
        _migrate(conn)
        with conn:
            conn.executescript(_SCHEMA)


def _init_locked():
    """Create/upgrade tables. If the database file is corrupted, move it aside and start fresh."""
    global _initialized
    if _initialized:
        return
    try:
        _setup()
    except sqlite3.DatabaseError as exc:
        backup = f"{DB_PATH}.corrupt-{int(time.time())}"
        print(f"[storage] Database unreadable ({exc}); moving it to {backup} and starting fresh.")
        try:
            os.replace(DB_PATH, backup)
        except OSError:
            pass
        _setup()
    _initialized = True


def init_storage():
    with _lock:
        _init_locked()


def _uid(user_id):
    return str(user_id).strip().lower()


# ---------------------------------------------------------------
# Scores (per channel)
# ---------------------------------------------------------------
def get_user_stars(user_id, channel=DEFAULT_CHANNEL):
    """Total stars for a user in a channel (0 if they have never caught one there)."""
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            row = conn.execute(
                "SELECT stars FROM star_users WHERE channel = ? AND user_id = ?",
                (_chan(channel), _uid(user_id)),
            ).fetchone()
    return int(row["stars"]) if row else 0


def add_user_star(user_id, nick=None, amount=1, channel=DEFAULT_CHANNEL):
    """
    Atomically add `amount` stars (and one successful catch) to a user in a channel.
    Returns the user's new total there. Single UPSERT inside one transaction,
    so concurrent updates cannot lose a reward.
    """
    uid = _uid(user_id)
    nick = nick or uid
    now = _now()
    chan = _chan(channel)
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO star_users (channel, user_id, nick, stars, catches, last_catch, updated)
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(channel, user_id) DO UPDATE SET
                        nick       = excluded.nick,
                        stars      = star_users.stars + excluded.stars,
                        catches    = star_users.catches + 1,
                        last_catch = excluded.last_catch,
                        updated    = excluded.updated
                    """,
                    (chan, uid, nick, int(amount), now, now),
                )
                row = conn.execute(
                    "SELECT stars FROM star_users WHERE channel = ? AND user_id = ?", (chan, uid)
                ).fetchone()
    return int(row["stars"])


def record_failed_attempt(user_id, nick=None, channel=DEFAULT_CHANNEL):
    """Count a failed catch attempt (never changes the star total)."""
    uid = _uid(user_id)
    nick = nick or uid
    now = _now()
    chan = _chan(channel)
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO star_users (channel, user_id, nick, stars, catches, failed, updated)
                    VALUES (?, ?, ?, 0, 0, 1, ?)
                    ON CONFLICT(channel, user_id) DO UPDATE SET
                        nick    = excluded.nick,
                        failed  = star_users.failed + 1,
                        updated = excluded.updated
                    """,
                    (chan, uid, nick, now),
                )


def get_user_star_stats(user_id, channel=DEFAULT_CHANNEL):
    """Stats dict for a user in a channel. Unknown users get a valid all-zero record."""
    uid = _uid(user_id)
    chan = _chan(channel)
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            row = conn.execute(
                "SELECT user_id, nick, stars, catches, failed, last_catch "
                "FROM star_users WHERE channel = ? AND user_id = ?",
                (chan, uid),
            ).fetchone()
            if row is None:
                return {"user_id": uid, "nick": None, "stars": 0, "catches": 0,
                        "failed": 0, "last_catch": None, "rank": None}
            stats = dict(row)
            if stats["stars"] > 0:
                better = conn.execute(
                    "SELECT COUNT(*) AS c FROM star_users WHERE channel = ? AND stars > ?",
                    (chan, stats["stars"]),
                ).fetchone()["c"]
                stats["rank"] = int(better) + 1
            else:
                stats["rank"] = None
    return stats


def get_top_star_collectors(limit=10, channel=DEFAULT_CHANNEL):
    """
    Top collectors by stars in a channel (only users with at least one star).
    Ties: whoever reached the score first (earlier last_catch) ranks higher,
    then user_id, so the order is deterministic.
    """
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            rows = conn.execute(
                """
                SELECT user_id, nick, stars, catches
                FROM star_users
                WHERE channel = ? AND stars > 0
                ORDER BY stars DESC, COALESCE(last_catch, '') ASC, user_id ASC
                LIMIT ?
                """,
                (_chan(channel), int(limit)),
            ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------
# Small key/value store (used for next spawn times and settings)
# ---------------------------------------------------------------
def get_meta(key, default=None):
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            row = conn.execute("SELECT value FROM star_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(key, value):
    with _lock:
        _init_locked()
        with closing(_connect()) as conn:
            with conn:
                conn.execute(
                    "INSERT INTO star_meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, str(value)),
                )
