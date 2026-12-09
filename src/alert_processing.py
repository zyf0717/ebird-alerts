"""Prepare one batch of sightings for all delivery destinations."""

import asyncio
import csv
import logging
import math
from collections import defaultdict
from pathlib import Path

from .fetch_checklists import CHECKLIST_ID, fetch_checklists_async

logger = logging.getLogger(__name__)


def load_rarity_data(path: Path) -> dict[str, float]:
    try:
        with path.open(encoding="utf-8-sig", newline="") as source:
            frequencies = {
                row["species"]: float(row["frequency"])
                for row in csv.DictReader(source) if row["frequency"]
            }
        return {species: value for species, value in frequencies.items() if math.isfinite(value)}
    except FileNotFoundError:
        logger.warning("Rarity data file not found at %s", path)
        return {}
    except (OSError, csv.Error, KeyError, ValueError) as error:
        logger.error("Failed to load rarity data: %s", error)
        return {}


SPECIES_RARITY = load_rarity_data(Path(__file__).resolve().parents[1] / "data/species_rarity.csv")


def consolidate_alerts(alerts):
    """Group observations by species and sort rarest first."""
    grouped = defaultdict(list)
    for alert in alerts:
        grouped[alert["comName"]].append({
            "locName": alert.get("locName"),
            "obsDt": alert.get("obsDt"),
            "howMany": alert.get("howMany"),
            "subId": alert["subId"],
            "speciesCode": alert["speciesCode"],
            "obsId": alert.get("obsId"),
            "idCorrection": bool(alert.get("idCorrection")),
            "userDisplayName": alert.get("userDisplayName") or "Anonymous",
        })

    return [
        {
            "comName": name,
            "locations": list(dict.fromkeys(obs["locName"] for obs in grouped[name])),
            "observations": grouped[name],
        }
        for name in sorted(grouped, key=lambda name: SPECIES_RARITY.get(name, 0))
    ]


def _checklist_duration(checklist):
    hours = checklist.get("durationHrs")
    if type(hours) in (int, float) and math.isfinite(hours) and hours > 0:
        return round(hours * 60)
    return None


def checklist_observation(checklist, species_code, obs_id):
    records = checklist.get("obs")
    if not isinstance(records, list):
        return {}
    candidates = [
        item for item in records
        if isinstance(item, dict) and item.get("speciesCode") == species_code
    ]
    if obs_id:
        return next((item for item in candidates if item.get("obsId") == obs_id), {})
    return candidates[0] if len(candidates) == 1 else {}


def has_photo(observation):
    counts = observation.get("mediaCounts")
    count = counts.get("P") if isinstance(counts, dict) else None
    return type(count) is int and count > 0


def prepare_alerts(alerts: list[dict], *, checklist_api_key: str | None = None) -> list[dict]:
    """Consolidate sightings and enrich each distinct checklist."""
    species = consolidate_alerts(alerts)
    sub_ids = list(
        dict.fromkeys(
            obs["subId"]
            for alert in species
            for obs in alert["observations"]
            if CHECKLIST_ID.fullmatch(obs["subId"] or "")
        )
    )
    checklists = {}
    if sub_ids and checklist_api_key:
        checklists = asyncio.run(fetch_checklists_async(sub_ids, checklist_api_key))
    durations = {sub_id: _checklist_duration(data) for sub_id, data in checklists.items()}
    for alert in species:
        for obs in alert["observations"]:
            match = checklist_observation(
                checklists.get(obs["subId"], {}), obs["speciesCode"], obs["obsId"]
            )
            obs["hasPhoto"] = has_photo(match)
            obs["durationMinutes"] = durations.get(obs["subId"])
            comment = match.get("comments")
            if isinstance(comment, str):
                obs["comment"] = comment
    return species
