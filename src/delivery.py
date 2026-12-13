"""Configure destinations and deliver queued messages."""

import json
import logging
import os
import time
from functools import partial
from typing import Callable, NamedTuple

from . import discord_notifier, telegram_notifier
from .alert_processing import prepare_alerts
from .delivery_http import DeliveryError, retry_at
from .delivery_store import (
    acknowledge,
    batch_observations,
    get_prepared,
    next_chunk,
    pending_jobs,
    record_attempt,
    record_failure,
    save_payloads,
    save_prepared,
)
from .translation import translate_comments

logger = logging.getLogger(__name__)


class Destination(NamedTuple):
    target_id: str
    render: Callable
    send: Callable[[dict], str]
    edit: Callable[[str, dict, dict], None]


def configured_destinations():
    destinations = {}
    errors = []
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if token and chat_id:
        destinations["telegram"] = Destination(
            chat_id, telegram_notifier.render,
            partial(telegram_notifier.send_message, token, chat_id),
            partial(telegram_notifier.edit_message, token, chat_id),
        )
    elif token or chat_id:
        errors.append("Set both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")

    url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if url:
        target_id = discord_notifier.webhook_id(url)
        if target_id is None:
            errors.append("DISCORD_WEBHOOK_URL must be an HTTPS Discord webhook URL")
        else:
            togger_emoji = os.getenv("DISCORD_TOGGER_EMOJI", "")
            destinations["discord"] = Destination(
                target_id,
                partial(discord_notifier.render, togger_emoji=togger_emoji),
                partial(discord_notifier.send_message, url),
                partial(discord_notifier.edit_message, url),
            )
    if not destinations:
        errors.append("Configure at least one delivery destination")
    return destinations, errors


def _prepare_chunks(db, job, destination, checklist_api_key):
    batch_id = job["batch_id"]
    prepared = get_prepared(db, batch_id)
    if prepared is None:
        prepared = prepare_alerts(
            batch_observations(db, batch_id), checklist_api_key=checklist_api_key
        )
        save_prepared(db, batch_id, prepared)
    if job["destination"] == "discord":
        key = os.getenv("AZURE_TRANSLATOR_KEY", "").strip()
        if key:
            translate_comments(prepared, key, os.getenv("AZURE_TRANSLATOR_REGION", "").strip())
    save_payloads(db, job["id"], destination.render(prepared))


def drain(db, destinations, *, api_key=None):
    """Attempt due jobs in order and let each destination fail independently."""
    healthy = True
    deferred = set()
    for job in pending_jobs(db):
        name = job["destination"]
        batch_id = job["batch_id"]
        destination = destinations.get(name)
        if destination is None or destination.target_id != job["target_id"]:
            logger.error("Batch %s %s destination unavailable or changed", batch_id, name)
            healthy = False
            continue
        if name in deferred:
            continue

        job_id = job["id"]
        chunk = next_chunk(db, job_id)
        if chunk is None:
            _prepare_chunks(db, job, destination, api_key)
            chunk = next_chunk(db, job_id)
        if chunk["retry_at"] is None:
            logger.error("Batch %s %s needs recovery: %s", batch_id, name, chunk["error"])
            healthy = False
            continue
        if chunk["retry_at"] > time.time():
            deferred.add(name)
            healthy = False
            continue

        while chunk is not None:
            position = chunk["position"]
            record_attempt(db, job_id, position)
            try:
                message_id = destination.send(json.loads(chunk["payload"]))
            except DeliveryError as error:
                record_failure(
                    db, job_id, position, str(error), retry_at(error, chunk["attempts"], time.time())
                )
                logger.error("Batch %s %s chunk %s failed: %s", batch_id, name, position + 1, error)
                healthy = False
                deferred.add(name)
                break
            acknowledge(db, job_id, position, message_id)
            chunk = next_chunk(db, job_id)
        else:
            logger.info("Delivered batch %s to %s", batch_id, name)
    return healthy
