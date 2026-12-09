"""Persist photo lookup triggers, editable observation rows, and message edits."""

import json
from itertools import groupby

from .fetch_checklists import CHECKLIST_ID

PHOTO_SCHEMA = """
    CREATE TABLE IF NOT EXISTS photo_watch (
        subId TEXT NOT NULL,
        speciesCode TEXT NOT NULL,
        last_media INTEGER,
        found INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        queued_at REAL,
        PRIMARY KEY (subId, speciesCode),
        FOREIGN KEY (subId, speciesCode) REFERENCES alerts(subId, speciesCode)
    );
    CREATE INDEX IF NOT EXISTS photo_watch_due
        ON photo_watch (queued_at, subId) WHERE queued_at IS NOT NULL;
    CREATE TABLE IF NOT EXISTS photo_slots (
        job_id INTEGER NOT NULL,
        position INTEGER NOT NULL,
        line_index INTEGER NOT NULL,
        subId TEXT NOT NULL,
        speciesCode TEXT NOT NULL,
        suffix TEXT NOT NULL,
        PRIMARY KEY (job_id, position, line_index),
        FOREIGN KEY (job_id, position) REFERENCES delivery_chunks(job_id, position),
        FOREIGN KEY (subId, speciesCode) REFERENCES photo_watch(subId, speciesCode)
    );
    CREATE INDEX IF NOT EXISTS photo_slots_observation ON photo_slots (subId, speciesCode);
    CREATE TABLE IF NOT EXISTS photo_edits (
        job_id INTEGER NOT NULL,
        position INTEGER NOT NULL,
        payload TEXT NOT NULL,
        line_indices TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        retry_at REAL DEFAULT 0,
        PRIMARY KEY (job_id, position),
        FOREIGN KEY (job_id, position) REFERENCES delivery_chunks(job_id, position)
    );
"""


def _media_flag(sighting):
    value = sighting.get("hasRichMedia")
    return int(value) if isinstance(value, (bool, int)) and value in (0, 1) else None


def watch_sightings(db, sightings):
    db.executemany("""
        INSERT OR IGNORE INTO photo_watch (subId, speciesCode, last_media) VALUES (?, ?, ?)
    """, (
        (row["subId"], row["speciesCode"], _media_flag(row))
        for row in sightings if CHECKLIST_ID.fullmatch(row["subId"])
    ))


def observe_media(db, sightings, now):
    db.executemany("""
        UPDATE photo_watch SET
            queued_at = CASE WHEN last_media = 0 AND :media = 1 AND queued_at IS NULL
                             THEN :now ELSE queued_at END,
            attempts = CASE WHEN last_media = 0 AND :media = 1 AND queued_at IS NULL
                            THEN 0 ELSE attempts END,
            last_media = :media
        WHERE subId = :sub_id AND speciesCode = :species_code
          AND found = 0 AND last_media IS NOT :media
          AND (:obs_id IS NULL OR EXISTS (
              SELECT 1 FROM alerts a WHERE a.subId = :sub_id AND a.speciesCode = :species_code
                AND (NULLIF(a.obsId, '') IS NULL OR a.obsId = :obs_id)
          ))
    """, (
        {
            "sub_id": row.get("subId"), "species_code": row.get("speciesCode"),
            "obs_id": row.get("obsId") or None, "media": flag, "now": now,
        }
        for row in sightings if (flag := _media_flag(row)) is not None
    ))


def due_observations(db, limit):
    return db.execute("""
        WITH due_checklists AS (
            SELECT subId, MIN(queued_at) AS due
            FROM photo_watch WHERE queued_at IS NOT NULL
            GROUP BY subId ORDER BY due, subId LIMIT ?
        )
        SELECT w.subId, w.speciesCode, a.obsId
        FROM due_checklists d JOIN photo_watch w USING (subId)
        JOIN alerts a USING (subId, speciesCode)
        WHERE w.queued_at IS NOT NULL
        ORDER BY d.due, w.subId, w.speciesCode
    """, (limit,)).fetchall()


def record_lookup_results(db, results):
    with db:
        db.executemany("""
            UPDATE photo_watch
            SET found = :found, attempts = attempts + 1,
                queued_at = CASE WHEN :found OR attempts >= 2 THEN NULL ELSE queued_at END
            WHERE subId = :sub_id AND speciesCode = :species_code
        """, results)


def record_initial_photos(db, species):
    db.executemany("""
        UPDATE photo_watch SET found = 1, queued_at = NULL WHERE subId = ? AND speciesCode = ?
    """, (
        (obs["subId"], obs["speciesCode"])
        for alert in species
        for obs in alert["observations"]
        if obs.get("hasPhoto")
    ))


def save_slots(db, job_id, position, slots):
    db.executemany("""
        INSERT INTO photo_slots
        SELECT :job_id, :position, :line_index, subId, speciesCode, :suffix
        FROM photo_watch WHERE subId = :sub_id AND speciesCode = :species_code
    """, (
        {
            "job_id": job_id, "position": position, "line_index": index,
            "sub_id": slot.sub_id, "species_code": slot.species_code, "suffix": slot.suffix,
        }
        for index, slot in slots
    ))


def stage_photo_edits(db):
    rows = db.execute("""
        SELECT s.job_id, s.position, s.line_index, s.suffix, c.payload, j.destination
        FROM photo_watch w JOIN photo_slots s USING (subId, speciesCode)
        JOIN delivery_chunks c USING (job_id, position)
        JOIN delivery_jobs j ON j.id = s.job_id
        WHERE w.found = 1 AND c.message_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM photo_edits e WHERE e.job_id = s.job_id AND e.position = s.position
        )
        AND NOT EXISTS (
            SELECT 1 FROM correction_edits e
            WHERE e.job_id = s.job_id AND e.position = s.position AND e.retry_at IS NOT NULL
        )
        ORDER BY s.job_id, s.position, s.line_index
    """).fetchall()
    with db:
        for (job_id, position), group in groupby(rows, key=lambda row: (row["job_id"], row["position"])):
            slots = list(group)
            payload = json.loads(slots[0]["payload"])
            discord = slots[0]["destination"] == "discord"
            text_key, strike_close = ("content", "~~") if discord else ("text", "</s>")
            lines = payload[text_key].split("\n")
            for slot in slots:
                index = slot["line_index"]
                line = lines[index]
                if line.endswith(strike_close):
                    lines[index] = line.removesuffix(strike_close) + slot["suffix"] + strike_close
                else:
                    lines[index] += slot["suffix"]
            payload[text_key] = "\n".join(lines)
            db.execute("""
                INSERT INTO photo_edits (job_id, position, payload, line_indices) VALUES (?, ?, ?, ?)
            """, (job_id, position, json.dumps(payload), json.dumps([s["line_index"] for s in slots])))


def due_photo_edits(db, now):
    return db.execute("""
        SELECT e.*, j.destination, j.target_id, c.message_id, c.payload AS previous
        FROM photo_edits e JOIN delivery_jobs j ON j.id = e.job_id
        JOIN delivery_chunks c USING (job_id, position)
        WHERE e.retry_at <= ? ORDER BY e.retry_at, e.job_id, e.position
    """, (now,)).fetchall()


def fail_photo_edit(db, edit, error, retry_at):
    with db:
        db.execute("""
            UPDATE photo_edits SET attempts = attempts + 1, error = ?, retry_at = ?
            WHERE job_id = ? AND position = ?
        """, (error, retry_at, edit["job_id"], edit["position"]))


def acknowledge_photo_edit(db, edit):
    job_id, position = edit["job_id"], edit["position"]
    with db:
        db.execute("""
            UPDATE delivery_chunks SET payload = ? WHERE job_id = ? AND position = ?
        """, (edit["payload"], job_id, position))
        db.executemany("""
            DELETE FROM photo_slots WHERE job_id = ? AND position = ? AND line_index = ?
        """, ((job_id, position, index) for index in json.loads(edit["line_indices"])))
        db.execute("DELETE FROM photo_edits WHERE job_id = ? AND position = ?", (job_id, position))
