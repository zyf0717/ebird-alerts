#!/usr/bin/env python3
"""
eBird Notable Sightings Alert System
Fetches notable bird sightings from eBird API and stores new records in SQLite database.
Designed to run as a cron job.
"""

import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime

import requests

from .delivery_store import DB_PATH, enqueue, initialize_schema
from .photo_store import observe_media
from .species_corrections import previous_species

logger = logging.getLogger(__name__)


def fetch_notable_sightings(api_key, region="SG", max_results=100):
    """Fetch notable bird sightings from eBird API."""
    url = f"https://api.ebird.org/v2/data/obs/{region}/recent/notable"
    headers = {"X-eBirdApiToken": api_key}
    params = {"maxResults": max_results, "detail": "full"}

    try:
        response = requests.get(url, headers=headers, params=params, timeout=10)
        response.raise_for_status()
        sightings = response.json()
        if not isinstance(sightings, list):
            logger.error("Unexpected response from eBird")
            return None
        return sightings
    except requests.RequestException as error:
        logger.error("Failed to fetch sightings (%s)", type(error).__name__)
        return None


def store_alerts(sightings, db_path=DB_PATH, *, destinations=None):
    """Insert new sightings and, when destinations are supplied, queue their delivery."""
    if destinations:
        sightings = list(sightings)
    try:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            _create_alerts_table(conn)
            if destinations:
                initialize_schema(conn)

            with conn:
                new_alerts = _insert_sightings(conn, sightings, track_corrections=bool(destinations))
                if destinations:
                    observe_media(conn, sightings, time.time())
                    if new_alerts:
                        enqueue(conn, new_alerts, destinations)
            return new_alerts
    except sqlite3.Error as error:
        logger.error("Database error: %s", error)
        return None


def _create_alerts_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS alerts (
            subId TEXT,
            speciesCode TEXT,
            comName TEXT,
            sciName TEXT,
            locId TEXT,
            locName TEXT,
            obsDt TEXT,
            howMany INTEGER,
            lat REAL,
            lng REAL,
            obsValid INTEGER,
            obsReviewed INTEGER,
            locationPrivate INTEGER,
            subnational2Code TEXT,
            subnational2Name TEXT,
            subnational1Code TEXT,
            subnational1Name TEXT,
            countryCode TEXT,
            countryName TEXT,
            userDisplayName TEXT,
            obsId TEXT,
            checklistId TEXT,
            presenceNoted INTEGER,
            hasComments INTEGER,
            firstName TEXT,
            lastName TEXT,
            hasRichMedia INTEGER,
            lastUpdated TEXT,
            PRIMARY KEY (subId, speciesCode)
        )
        """
    )


def _insert_sightings(conn, sightings, *, track_corrections):
    new_alerts = []
    seen = set()

    timestamp = datetime.now().astimezone().replace(microsecond=0).isoformat()

    for sighting in sightings:
        if not sighting.get("subId") or not sighting.get("speciesCode"):
            logger.warning("Skipping sighting with a missing observation key")
            continue
        correction = False
        if track_corrections and sighting.get("obsId"):
            identity = sighting["subId"], sighting["obsId"]
            if identity in seen:
                continue
            seen.add(identity)
            prior = previous_species(conn, *identity)
            correction = prior is not None and prior != sighting["speciesCode"]
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO alerts
            (subId, speciesCode, comName, sciName, locId, locName, obsDt,
             howMany, lat, lng, obsValid, obsReviewed, locationPrivate,
             subnational2Code, subnational2Name, subnational1Code, subnational1Name,
             countryCode, countryName, userDisplayName, obsId, checklistId,
             presenceNoted, hasComments, firstName, lastName, hasRichMedia, lastUpdated)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sighting.get("subId"),
                sighting.get("speciesCode"),
                sighting.get("comName"),
                sighting.get("sciName"),
                sighting.get("locId"),
                sighting.get("locName"),
                sighting.get("obsDt"),
                sighting.get("howMany"),
                sighting.get("lat"),
                sighting.get("lng"),
                sighting.get("obsValid"),
                sighting.get("obsReviewed"),
                sighting.get("locationPrivate"),
                sighting.get("subnational2Code"),
                sighting.get("subnational2Name"),
                sighting.get("subnational1Code"),
                sighting.get("subnational1Name"),
                sighting.get("countryCode"),
                sighting.get("countryName"),
                sighting.get("userDisplayName"),
                sighting.get("obsId"),
                sighting.get("checklistId"),
                sighting.get("presenceNoted"),
                sighting.get("hasComments"),
                sighting.get("firstName"),
                sighting.get("lastName"),
                sighting.get("hasRichMedia"),
                timestamp,
            ),
        )

        if correction:
            new_alerts.append({**sighting, "idCorrection": True})
        elif cursor.rowcount > 0:
            new_alerts.append(sighting)
    return new_alerts
