import json
import os
import random
import re
import sqlite3

from flask import current_app, g

import geometry
import hold_names
from constants import GRADES

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB_PATH = os.path.join(HERE, "homewall.db")
SCHEMA_PATH = os.path.join(HERE, "schema.sql")

# Columns added to `holds` after the first release, for databases that predate them.
HOLD_COLUMNS = [
    ("name", "TEXT"),
    ("image", "TEXT"),
    ("size", "REAL NOT NULL DEFAULT 6"),
    ("rotation", "REAL NOT NULL DEFAULT 0"),
    ("color", "TEXT"),
    ("removed_at", "TEXT"),
]
# Columns no longer used, dropped from databases that still have them.
DROPPED_COLUMNS = [
    ("holds", "color_opacity"),   # every hold's color now shows at one opacity, set in the browser
]

# The grades a climb can have, as schema.sql checks them. Warm-up came later,
# so older `routes` and `drafts` tables check for the four others (widen_grades).
GRADE_CHECK = "CHECK (grade IN (%s))" % ", ".join("'%s'" % g for g in GRADES)

# Columns added to `volumes` later.
VOLUME_COLUMNS = [
    ("faces", "TEXT NOT NULL DEFAULT '[]'"),
]

# Columns added to `routes` and `drafts` later.
ROUTE_COLUMNS = [
    ("free_feet", "INTEGER NOT NULL DEFAULT 0"),
    ("no_matching", "INTEGER NOT NULL DEFAULT 0"),
]
DRAFT_COLUMNS = [
    ("free_feet", "INTEGER NOT NULL DEFAULT 0"),
    ("no_matching", "INTEGER NOT NULL DEFAULT 0"),
]

OUTDOOR_CLIMB_COLUMNS = [
    ("prior_sessions", "INTEGER NOT NULL DEFAULT 0 CHECK (prior_sessions >= 0)"),
]

# The color list a new database starts with (and an older one, when it first
# gains the `colors` table). After that the list is edited in the app.
DEFAULT_COLORS = [
    ("Red", "#7a0404"),
    ("Orange", "#e8590c"),
    ("Yellow", "#f2c200"),
    ("Lime", "#7cb518"),
    ("Green", "#1e8a3c"),
    ("Teal", "#0f8b8d"),
    ("Blue", "#1e3a8a"),
    ("Navy", "#1e2a78"),
    ("Purple", "#4c1d95"),
    ("Pink", "#e64980"),
    ("Brown", "#7a4a1d"),
    ("Wood", "#eecbb0"),
    ("Black", "#111111"),
    ("Grey", "#8a8f98"),
    ("White", "#f1f1f1"),
]

# The exercise list a new database starts with (and an older one, when it first
# gains the `exercises` table): (name, kind, variants). After that the list is
# edited in the Workout tab.
DEFAULT_EXERCISES = [
    ("Bench press", "weight", ["Barbell", "Dumbbell"]),
    ("Overhead press", "weight", ["Barbell", "Dumbbell"]),
    ("Deadlift", "weight", ["Barbell", "Trap bar"]),
    ("Squat", "weight", ["Barbell", "Goblet"]),
    ("Row", "weight", ["Barbell", "Dumbbell", "Cable"]),
    ("Pull-up", "bodyweight", ["Overhand", "Chin-up"]),
    ("Push-up", "bodyweight", []),
    ("Dip", "bodyweight", []),
    ("Plank", "timed", []),
    ("L-sit", "timed", []),
    ("Max hang", "hang", ["Half crimp", "Open hand", "Full crimp"]),
]


def connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def init_db(conn):
    # Only a database that has never had the color list gets the defaults, so
    # an edited list (even an emptied one) is never refilled. Likewise exercises.
    had_colors = has_table(conn, "colors")
    had_exercises = has_table(conn, "exercises")
    with open(SCHEMA_PATH) as f:
        conn.executescript(f.read())
    if not had_colors:
        conn.executemany("INSERT INTO colors (name, hex, position) VALUES (?, ?, ?)",
                         [(name, hex_, i) for i, (name, hex_) in enumerate(DEFAULT_COLORS)])
    if not had_exercises:
        for name, kind, variants in DEFAULT_EXERCISES:
            exercise_id = conn.execute("INSERT INTO exercises (name, kind) VALUES (?, ?)", (name, kind)).lastrowid
            conn.executemany("INSERT INTO exercise_variants (exercise_id, name, position) VALUES (?, ?, ?)",
                             [(exercise_id, v, i) for i, v in enumerate(variants)])
    migrate(conn)
    conn.commit()


def widen_grades(conn):
    """Lets an older `routes` or `drafts` table take the Warm-up grade. SQLite
    can't change a table's CHECK, so the table is rebuilt (SQLite's own recipe:
    a new table with the wider CHECK, the rows copied over, the old table
    dropped and the new one renamed), keeping every row and id. Foreign keys
    are off meanwhile, so nothing that points at a climb is touched."""
    old = {}
    for name in ("routes", "drafts"):
        r = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
        if r and "'warmup'" not in r["sql"]:
            old[name] = r["sql"]
    if not old:
        return
    conn.commit()   # foreign keys can only be switched outside a transaction
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN")
        # Draft ids are never reused (schema.sql), so their counter carries over.
        seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'drafts'").fetchone() if "drafts" in old else None
        for name, sql in old.items():
            sql = re.sub(r"CHECK\s*\(\s*grade\s+IN\s*\([^)]*\)\s*\)", GRADE_CHECK, sql, count=1)
            sql = re.sub(r'^CREATE TABLE\s+"?%s"?' % name, "CREATE TABLE %s_new" % name, sql, count=1)
            conn.execute(sql)
            conn.execute("INSERT INTO %s_new SELECT * FROM %s" % (name, name))
            conn.execute("DROP TABLE %s" % name)
            conn.execute("ALTER TABLE %s_new RENAME TO %s" % (name, name))
        if seq:
            conn.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'drafts'", (seq["seq"],))
            if not conn.execute("SELECT 1 FROM sqlite_sequence WHERE name = 'drafts'").fetchone():
                conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('drafts', ?)", (seq["seq"],))
        conn.execute("CREATE INDEX IF NOT EXISTS idx_routes_parent ON routes(parent_id)")
        broken = conn.execute("PRAGMA foreign_key_check").fetchall()
        if broken:
            raise sqlite3.IntegrityError("Foreign keys broken by the grade migration: %r" % [tuple(b) for b in broken])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def migrate(conn):
    widen_grades(conn)
    for table, columns in (("holds", HOLD_COLUMNS), ("volumes", VOLUME_COLUMNS), ("outdoor_climbs", OUTDOOR_CLIMB_COLUMNS),
                           ("routes", ROUTE_COLUMNS), ("drafts", DRAFT_COLUMNS)):
        have = {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}
        for column, decl in columns:
            if column not in have:
                conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))

    # Holds on a side panel or the ceiling have no t-nut, so they keep none.
    for h in conn.execute("SELECT id, x, y FROM holds WHERE tnut_col IS NULL OR tnut_row IS NULL").fetchall():
        if geometry.tnut_free(h["x"], h["y"]):
            continue
        col, row, _ = geometry.nearest_tnut(h["x"], h["y"])
        conn.execute("UPDATE holds SET tnut_col = ?, tnut_row = ? WHERE id = ?", (col, row, h["id"]))

    # No two holds share a name, removed ones included. Older databases only
    # kept names unique on the wall, so where two holds share one, the hold
    # on the wall (or else the older one) keeps it and the other gets a new
    # name; then the index keeps it that way.
    holds = conn.execute("SELECT id, name, x, y FROM holds ORDER BY removed_at IS NOT NULL, id").fetchall()
    taken = {h["name"].lower() for h in holds if h["name"]}
    kept = set()
    rng = random.Random(0)
    for h in holds:
        if h["name"] and h["name"].lower() not in kept:
            kept.add(h["name"].lower())
            continue
        name = hold_names.suggest_name(taken, geometry.hold_letter(h["x"], h["y"]), rng=rng)
        taken.add(name.lower())
        kept.add(name.lower())
        conn.execute("UPDATE holds SET name = ? WHERE id = ?", (name, h["id"]))
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_holds_name ON holds (name COLLATE NOCASE)")
    # Names were once unique only on the wall; idx_holds_name covers that now.
    conn.execute("DROP INDEX IF EXISTS idx_holds_active_name")

    # SQLite can drop a column from 3.35 on; an older one just keeps it, unused.
    if sqlite3.sqlite_version_info >= (3, 35, 0):
        for table, column in DROPPED_COLUMNS:
            if column in {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}:
                conn.execute("ALTER TABLE %s DROP COLUMN %s" % (table, column))

    # Finger scores once ran from 1 (healthy) to 10; healthy is 0 now. A 1 is
    # a score again afterwards, so the database's user_version says it's done.
    if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
        for c in conn.execute("SELECT id, scores FROM finger_checks").fetchall():
            scores = [0 if s == 1 else s for s in json.loads(c["scores"])]
            conn.execute("UPDATE finger_checks SET scores = ? WHERE id = ?", (json.dumps(scores), c["id"]))
        conn.execute("PRAGMA user_version = 1")


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(_exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def in_clause(ids):
    """The placeholders for `IN (...)`: one ? per item."""
    return ",".join("?" * len(ids))


def rows(cursor):
    return [dict(r) for r in cursor.fetchall()]


def row(cursor):
    r = cursor.fetchone()
    return dict(r) if r is not None else None
