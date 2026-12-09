"""SQLite storage for observation batches and delivery progress."""

import fcntl
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .photo_store import PHOTO_SCHEMA, record_initial_photos, save_slots, watch_sightings
from .species_corrections import CORRECTION_SCHEMA

DB_PATH = Path("data/ebird_alerts.db")


@contextmanager
def run_lock(db_path):
    """Try to lock the database's cron and recovery operations on this host."""
    path = Path(db_path).resolve()
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


@contextmanager
def delivery_database(db_path):
    with closing(sqlite3.connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        initialize_schema(db)
        yield db


def initialize_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS delivery_batches (
            id INTEGER PRIMARY KEY,
            prepared TEXT
        );
        CREATE TABLE IF NOT EXISTS delivery_observations (
            batch_id INTEGER NOT NULL REFERENCES delivery_batches(id),
            position INTEGER NOT NULL,
            subId TEXT NOT NULL,
            speciesCode TEXT NOT NULL,
            PRIMARY KEY (batch_id, position),
            FOREIGN KEY (subId, speciesCode) REFERENCES alerts(subId, speciesCode)
        );
        CREATE TABLE IF NOT EXISTS delivery_jobs (
            id INTEGER PRIMARY KEY,
            batch_id INTEGER NOT NULL REFERENCES delivery_batches(id),
            destination TEXT NOT NULL,
            target_id TEXT NOT NULL,
            completed INTEGER NOT NULL DEFAULT 0,
            UNIQUE (batch_id, destination)
        );
        CREATE INDEX IF NOT EXISTS delivery_jobs_pending
            ON delivery_jobs (batch_id, id) WHERE completed = 0;
        CREATE TABLE IF NOT EXISTS delivery_chunks (
            job_id INTEGER NOT NULL REFERENCES delivery_jobs(id),
            position INTEGER NOT NULL,
            payload TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            retry_at REAL DEFAULT 0,
            message_id TEXT,
            PRIMARY KEY (job_id, position)
        );
    """ + PHOTO_SCHEMA + CORRECTION_SCHEMA)


def enqueue(db, observations, destinations):
    """Create a batch inside the caller's observation transaction."""
    watch_sightings(db, observations)
    batch_id = db.execute("INSERT INTO delivery_batches DEFAULT VALUES").lastrowid
    db.executemany(
        "INSERT INTO delivery_observations VALUES (?, ?, ?, ?)",
        (
            (batch_id, position, obs["subId"], obs["speciesCode"])
            for position, obs in enumerate(observations)
        ),
    )
    db.executemany(
        "INSERT INTO species_corrections VALUES (?, ?, ?, ?)",
        (
            (batch_id, position, obs["obsId"], json.dumps({
                key: obs.get(key) for key in ("comName", "locName", "obsDt", "howMany", "userDisplayName")
            }))
            for position, obs in enumerate(observations) if obs.get("idCorrection")
        ),
    )
    db.executemany(
        "INSERT INTO delivery_jobs (batch_id, destination, target_id) VALUES (?, ?, ?)",
        ((batch_id, name, target_id) for name, target_id in destinations.items()),
    )


def pending_jobs(db):
    return db.execute("""
        SELECT id, batch_id, destination, target_id
        FROM delivery_jobs WHERE completed = 0 ORDER BY batch_id, id
    """).fetchall()


def batch_observations(db, batch_id):
    observations = []
    for row in db.execute("""
            SELECT a.comName, a.locName, a.obsDt, a.howMany,
                   a.subId, a.speciesCode, COALESCE(k.obs_id, a.obsId) AS obsId, a.userDisplayName,
                   k.observation AS correction
            FROM delivery_observations o JOIN alerts a USING (subId, speciesCode)
            LEFT JOIN species_corrections k USING (batch_id, position)
            WHERE o.batch_id = ? ORDER BY o.position
        """, (batch_id,)):
        obs = dict(row)
        correction = obs.pop("correction")
        if correction is not None:
            obs.update(json.loads(correction), idCorrection=True)
        observations.append(obs)
    return observations


def get_prepared(db, batch_id):
    prepared = db.execute(
        "SELECT prepared FROM delivery_batches WHERE id = ?", (batch_id,)
    ).fetchone()["prepared"]
    return json.loads(prepared)["species"] if prepared is not None else None


def save_prepared(db, batch_id, prepared):
    with db:
        record_initial_photos(db, prepared)
        db.execute(
            "UPDATE delivery_batches SET prepared = ? WHERE id = ?",
            (json.dumps({"species": prepared}), batch_id),
        )


def save_payloads(db, job_id, messages):
    with db:
        for position, (payload, slots) in enumerate(messages):
            db.execute(
                "INSERT INTO delivery_chunks (job_id, position, payload) VALUES (?, ?, ?)",
                (job_id, position, json.dumps(payload)),
            )
            save_slots(db, job_id, position, slots)


def next_chunk(db, job_id):
    return db.execute("""
        SELECT position, payload, attempts, error, retry_at
        FROM delivery_chunks
        WHERE job_id = ? AND message_id IS NULL ORDER BY position LIMIT 1
    """, (job_id,)).fetchone()


def record_attempt(db, job_id, position):
    with db:
        db.execute("""
            UPDATE delivery_chunks SET attempts = attempts + 1
            WHERE job_id = ? AND position = ?
        """, (job_id, position))


def record_failure(db, job_id, position, error, retry_at):
    with db:
        db.execute("""
            UPDATE delivery_chunks SET error = ?, retry_at = ?
            WHERE job_id = ? AND position = ?
        """, (error, retry_at, job_id, position))


def acknowledge(db, job_id, position, message_id):
    with db:
        db.execute("""
            UPDATE delivery_chunks SET message_id = ?, error = NULL, retry_at = NULL
            WHERE job_id = ? AND position = ?
        """, (message_id, job_id, position))
        db.execute("""
            UPDATE delivery_jobs SET completed = 1 WHERE id = ? AND NOT EXISTS (
                SELECT 1 FROM delivery_chunks WHERE job_id = ? AND message_id IS NULL
            )
        """, (job_id, job_id))


def retry_failed_job(db, batch_id, destination):
    for job in pending_jobs(db):
        if (job["batch_id"], job["destination"]) == (batch_id, destination):
            chunk = next_chunk(db, job["id"])
            if chunk is not None and chunk["retry_at"] is None:
                record_failure(db, job["id"], chunk["position"], chunk["error"], 0)
                return True
            break
    return False
