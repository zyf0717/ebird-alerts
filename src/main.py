#!/usr/bin/env python3
"""Fetch eBird notable sightings and run the delivery queue from cron."""

import logging
import os
import sqlite3
import sys
from pathlib import Path

from dotenv import load_dotenv

from .delivery import configured_destinations, drain
from .delivery_store import DB_PATH, delivery_database, run_lock
from .fetch_alerts import fetch_notable_sightings, store_alerts
from .photo_updates import refresh_photos
from .species_corrections import refresh_corrections

logger = logging.getLogger(__name__)


def run(db_path=DB_PATH):
    load_dotenv()
    destinations, errors = configured_destinations()
    api_key = os.getenv("EBIRD_API_KEY")
    if not api_key:
        errors.append("Set EBIRD_API_KEY")
    for error in errors:
        logger.error("%s", error)

    try:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with run_lock(db_path) as acquired:
            if not acquired:
                logger.info("Another delivery run holds the database lock")
                return 0

            ingest_ok = not errors
            if ingest_ok:
                sightings = fetch_notable_sightings(api_key, max_results=1000)
                if sightings is None:
                    logger.error("Failed to fetch sightings")
                    ingest_ok = False
                else:
                    targets = {name: dest.target_id for name, dest in destinations.items()}
                    new_alerts = store_alerts(sightings, db_path, destinations=targets)
                    ingest_ok = new_alerts is not None
                    if ingest_ok:
                        logger.info("Queued %s new sightings", len(new_alerts))

            with delivery_database(db_path) as db:
                delivery_ok = drain(db, destinations, api_key=api_key)
                corrections_ok = refresh_corrections(db, destinations)
                photos_ok = refresh_photos(db, destinations, api_key=api_key)
            return 0 if ingest_ok and delivery_ok and corrections_ok and photos_ok else 1
    except (OSError, sqlite3.Error) as error:
        logger.error("Unable to run alert delivery: %s", error)
        return 1


def main():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[
            logging.FileHandler(DB_PATH.with_suffix(".log")),
            logging.StreamHandler(sys.stdout),
        ],
    )
    return run()


if __name__ == "__main__":
    sys.exit(main())
