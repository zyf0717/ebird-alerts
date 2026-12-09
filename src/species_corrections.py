"""Track eBird identification changes and edit previously delivered alerts."""

import json
import time
from html import escape
from urllib.parse import quote

from .alert_formatting import _escape_discord, _text, species_link
from .delivery_http import DeliveryError, retry_at
from .fetch_checklists import CHECKLIST_BASE_URL

CORRECTION_SCHEMA = """
    CREATE INDEX IF NOT EXISTS delivery_observations_sighting
        ON delivery_observations (subId, batch_id);
    CREATE TABLE IF NOT EXISTS species_corrections (
        batch_id INTEGER NOT NULL,
        position INTEGER NOT NULL,
        obs_id TEXT NOT NULL,
        observation TEXT NOT NULL,
        PRIMARY KEY (batch_id, position),
        FOREIGN KEY (batch_id, position) REFERENCES delivery_observations (batch_id, position)
    );
    CREATE INDEX IF NOT EXISTS species_corrections_observation
        ON species_corrections (obs_id, batch_id DESC);
    CREATE TABLE IF NOT EXISTS correction_edits (
        batch_id INTEGER NOT NULL,
        correction_position INTEGER NOT NULL,
        job_id INTEGER NOT NULL,
        position INTEGER NOT NULL,
        old_species TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        retry_at REAL DEFAULT 0,
        PRIMARY KEY (job_id, position, batch_id, correction_position),
        FOREIGN KEY (batch_id, correction_position) REFERENCES species_corrections (batch_id, position),
        FOREIGN KEY (job_id, position) REFERENCES delivery_chunks (job_id, position)
    );
"""


def previous_species(db, sub_id, obs_id):
    return db.execute("""
        SELECT COALESCE(
            (SELECT o.speciesCode
             FROM species_corrections k JOIN delivery_observations o USING (batch_id, position)
             WHERE k.obs_id = :obs_id AND o.subId = :sub_id
             ORDER BY k.batch_id DESC LIMIT 1),
            (SELECT speciesCode FROM alerts
             WHERE subId = :sub_id AND obsId = :obs_id ORDER BY rowid DESC LIMIT 1)
        )
    """, {"sub_id": sub_id, "obs_id": obs_id}).fetchone()[0]


def _queue_edits(db):
    # An earlier job can render its chunks after the correction was ingested.
    with db:
        db.execute("""
            INSERT OR IGNORE INTO correction_edits
                (batch_id, correction_position, job_id, position, old_species)
            SELECT k.batch_id, k.position, c.job_id, c.position, old.speciesCode
            FROM species_corrections k
            JOIN delivery_observations corrected USING (batch_id, position)
            JOIN delivery_observations old ON old.subId = corrected.subId AND old.batch_id < k.batch_id
            JOIN alerts a ON a.subId = old.subId AND a.speciesCode = old.speciesCode
            LEFT JOIN species_corrections prev ON prev.batch_id = old.batch_id AND prev.position = old.position
            JOIN delivery_jobs j ON j.batch_id = old.batch_id
            JOIN delivery_chunks c ON c.job_id = j.id
            WHERE COALESCE(prev.obs_id, a.obsId) = k.obs_id
        """)


def _due_edits(db, now):
    return db.execute("""
        SELECT e.*, j.destination, j.target_id, c.message_id, c.payload,
               new.subId, new.speciesCode, json_extract(k.observation, '$.comName') AS comName,
               original.comName AS old_name
        FROM correction_edits e
        JOIN delivery_jobs j ON j.id = e.job_id
        JOIN delivery_chunks c USING (job_id, position)
        JOIN delivery_observations new ON new.batch_id = e.batch_id
            AND new.position = e.correction_position
        JOIN species_corrections k ON k.batch_id = e.batch_id AND k.position = e.correction_position
        JOIN alerts original ON original.subId = new.subId AND original.speciesCode = e.old_species
        WHERE e.retry_at <= ? AND c.message_id IS NOT NULL
        AND NOT EXISTS (
            SELECT 1 FROM correction_edits older
            WHERE older.job_id = e.job_id AND older.position = e.position
                AND (older.batch_id, older.correction_position) < (e.batch_id, e.correction_position)
                AND older.retry_at IS NOT NULL
        )
        AND NOT EXISTS (
            SELECT 1 FROM photo_edits p WHERE p.job_id = e.job_id AND p.position = e.position
                AND p.retry_at IS NOT NULL
        )
        ORDER BY e.batch_id, e.correction_position, e.job_id, e.position
    """, (now,)).fetchall()


def _correction_payload(previous, edit):
    discord = edit["destination"] == "discord"
    key = "content" if discord else "text"
    lines = previous[key].split("\n")
    strike_open, strike_close = ("~~", "~~") if discord else ("<s>", "</s>")
    italic_open, italic_close = ("*", "*") if discord else ("<i>", "</i>")
    prefix = f"{italic_open}ID corrected to "
    current = edit["speciesCode"] == edit["old_species"]
    link = species_link(_text(edit["comName"]), edit["speciesCode"], discord)
    note = "" if current else f"{prefix}{link}{italic_close}"

    checklist = CHECKLIST_BASE_URL + edit["subId"]
    checklist_link = f"]({checklist})" if discord else f'href="{checklist}"'
    species_url = f"https://ebird.org/species/{quote(edit['old_species'], safe='')}"
    species_ref = f"]({species_url})" if discord else f'href="{species_url}"'
    names = (_text(edit["old_name"]), _text(edit["old_name"], compact=True))
    legacy_titles = tuple(
        f"**{_escape_discord(name)}**" if discord else f"<b>{escape(name)}</b>"
        for name in names
    )

    headings = [index for index, line in enumerate(lines) if line.startswith("🐦 ")]
    changes = {}
    for start, end in zip(headings, [*headings[1:], len(lines)]):
        title = lines[start].removeprefix("🐦 ")
        plain = title
        if title.startswith(strike_open):
            plain = title.removeprefix(strike_open).removesuffix(strike_close)
        if species_ref not in plain and not plain.startswith(legacy_titles):
            continue
        observations = [
            index for index in range(start + 1, end)
            if lines[index] and not lines[index].startswith(("📍 ", "> ", prefix))
        ]
        for index in observations:
            if checklist_link not in lines[index]:
                continue
            if len(observations) == 1:
                changes[start] = f"🐦 {plain if current else strike_open + plain + strike_close}"
                index = start
            else:
                row = lines[index].removeprefix(strike_open).removesuffix(strike_close)
                changes[index] = row if current else f"{strike_open}{row}{strike_close}"
            if index + 1 < len(lines) and lines[index + 1].startswith(prefix):
                changes[index + 1] = note
            elif note:
                changes[index] = changes.get(index, lines[index]) + "\n" + note

    updated = []
    line_indices = {}
    for index, line in enumerate(lines):
        replacement = changes.get(index, line)
        if replacement or index not in changes:
            line_indices[index] = len(updated)
            updated.extend(replacement.split("\n"))
    return {**previous, key: "\n".join(updated)}, line_indices


def _record_edit(db, edit, retry, *, payload=None, line_indices=None):
    job_id, position = edit["job_id"], edit["position"]
    with db:
        db.execute("""
            UPDATE correction_edits SET retry_at = ?, attempts = attempts + 1
            WHERE job_id = ? AND position = ? AND batch_id = ? AND correction_position = ?
        """, (retry, job_id, position, edit["batch_id"], edit["correction_position"]))
        if payload is not None:
            db.execute("""
                UPDATE delivery_chunks SET payload = ? WHERE job_id = ? AND position = ?
            """, (json.dumps(payload), job_id, position))
            slots = db.execute("""
                SELECT line_index, subId, speciesCode, suffix
                FROM photo_slots WHERE job_id = ? AND position = ?
            """, (job_id, position)).fetchall()
            db.execute("DELETE FROM photo_slots WHERE job_id = ? AND position = ?", (job_id, position))
            db.executemany("INSERT INTO photo_slots VALUES (?, ?, ?, ?, ?, ?)", (
                (job_id, position, line_indices[index], sub_id, species_code, suffix)
                for index, sub_id, species_code, suffix in slots
            ))


def refresh_corrections(db, destinations):
    """Apply corrections using the saved message and preserve pending photo edits."""
    _queue_edits(db)
    healthy = True
    deferred = set()
    for edit in _due_edits(db, time.time()):
        name = edit["destination"]
        destination = destinations.get(name)
        if name in deferred or destination is None or destination.target_id != edit["target_id"]:
            continue
        previous = json.loads(edit["payload"])
        payload, line_indices = _correction_payload(previous, edit)
        if payload == previous:
            _record_edit(db, edit, None)
            continue
        try:
            destination.edit(edit["message_id"], previous, payload)
        except DeliveryError as error:
            retry = retry_at(error, edit["attempts"], time.time())
            _record_edit(db, edit, retry)
            if retry is not None:
                healthy = False
                deferred.add(name)
        else:
            _record_edit(db, edit, None, payload=payload, line_indices=line_indices)
    return healthy
