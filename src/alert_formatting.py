"""Render sighting batches into independently valid message chunks."""

import re
from collections import defaultdict
from datetime import datetime, timedelta
from html import escape, unescape
from typing import NamedTuple
from urllib.parse import quote

from .fetch_checklists import CHECKLIST_BASE_URL, CHECKLIST_ID

CAMERA_EMOJI = "📷"

_DISCORD_MARKDOWN = re.compile(r"([\\`*_~|\[\]()<>#!])")


class PhotoSlot(NamedTuple):
    sub_id: str
    species_code: str
    suffix: str


class Line(NamedTuple):
    text: str
    size: int
    photo_slot: PhotoSlot | None = None


class MessageChunk(NamedTuple):
    text: str
    slots: tuple[tuple[int, PhotoSlot], ...]


def _length(text):
    # Counting UTF-16 units also fits limits for messages containing emoji.
    return len(text.encode("utf-16-le")) // 2


def _text(value, compact=False):
    text = " ".join((value or "").splitlines())
    return text[:95] + "…" if compact and len(text) > 96 else text


def _lines_size(lines):
    return sum(line.size for line in lines) + len(lines) - 1


def _escape_discord(text):
    return _DISCORD_MARKDOWN.sub(r"\\\1", text)


def _discord_link(text, url):
    # Parentheses are literal inside the square brackets of a link label.
    label = _escape_discord(text).replace(r"\(", "(").replace(r"\)", ")")
    return f"[{label}]({url})"


def _line(discord, text, visible):
    return Line(text, _length(text if discord else visible))


def species_link(name, code, discord):
    url = f"https://ebird.org/species/{quote(code, safe='')}"
    if discord:
        return _discord_link(name, url)
    return f'<a href="{url}">{escape(name)}</a>'


def _title(name, observations, discord, compact=False):
    name = _text(name, compact)
    obs = observations[0]
    suffix = " (ID correction)" if obs.get("idCorrection") else ""
    label = species_link(name, obs["speciesCode"], discord) + suffix
    if discord:
        linked_name = f"**{label}**"
    else:
        linked_name = f"<b>{label}</b>"

    counts = [obs["howMany"] for obs in observations if obs["howMany"] is not None]
    count = ""
    if counts and max(counts) > 1:
        lo, hi = min(counts), max(counts)
        count = f" ({lo}–{hi})" if lo != hi else f" ({lo})"
    return _line(discord, f"🐦 {linked_name}{count}", f"🐦 {name}{suffix}{count}")


def _location(text, discord):
    escaped = _escape_discord(text) if discord else escape(text)
    return _line(discord, f"📍 {escaped}", f"📍 {text}")


def _observation(obs, discord, media_emoji, *, compact=False):
    separator = " · " if discord else " | "
    row_prefix = "" if discord else "📅 "
    escape_text = _escape_discord if discord else escape
    sub_id = obs["subId"]
    checklist_link = CHECKLIST_ID.fullmatch(sub_id or "")
    when = _text(obs["obsDt"], compact)
    try:
        start = datetime.strptime(when, "%Y-%m-%d %H:%M")
    except ValueError:
        pass
    else:
        when = separator.join((start.strftime("%b %-d"), start.strftime("%H:%M")))
        minutes = obs.get("durationMinutes")
        if minutes is not None:
            when += "–" + (start + timedelta(minutes=minutes)).strftime("%H:%M")

    text = row_prefix + escape_text(when)
    visible = row_prefix + when
    if checklist_link:
        name = _text(obs["userDisplayName"], compact)
        url = CHECKLIST_BASE_URL + sub_id
        if discord:
            text += separator + _discord_link(name, url)
        else:
            text += f'{separator}<a href="{url}">{escape(name)}</a>'
        visible += separator + name
    suffix = separator + media_emoji
    text, visible = text.rstrip(), visible.rstrip()
    if obs.get("hasPhoto"):
        return _line(discord, text + suffix, visible + suffix)
    line = _line(discord, text, visible)
    if checklist_link and obs.get("speciesCode"):
        slot = PhotoSlot(sub_id, obs["speciesCode"], suffix)
        return Line(line.text, line.size + _length(suffix), slot)
    return line


def _comment_line(escaped_text, translated):
    if translated:
        text = f"> **English translation** — {escaped_text.strip()}"
    else:
        text = f"> *{escaped_text.strip()}*"
    return Line(text, _length(text))


def _split_comment(comment, translated, budget):
    """Fit a long note without cutting an escaped character in half."""
    parts = []
    markup_size = _comment_line("", translated).size
    size = markup_size
    for character in comment:
        escaped = _escape_discord(character)
        units = _length(escaped)
        if size + units > budget:
            yield _comment_line("".join(parts), translated)
            parts = []
            size = markup_size
        parts.append(escaped)
        size += units
    if parts:
        yield _comment_line("".join(parts), translated)


def _taxon_groups(species):
    # Prepared batches group observations by common name, which can span taxa.
    for alert in species:
        grouped = defaultdict(list)
        for obs in alert["observations"]:
            grouped[obs["speciesCode"], bool(obs.get("idCorrection"))].append(obs)
        for observations in grouped.values():
            yield alert["comName"], observations


def _species_blocks(name, observations, discord, media_emoji, limit):
    title = _title(name, observations, discord)
    unique_locations = dict.fromkeys(obs["locName"] for obs in observations)
    locations = [_text(location) for location in unique_locations]
    location_summary = locations[0] if len(locations) == 1 else "Locations: " + ", ".join(locations)
    details = []
    for obs in observations:
        lines = [_observation(obs, discord, media_emoji)]
        notes = []
        if discord and (comment := _text(unescape(obs.get("comment") or "")).strip()):
            notes.append((comment, False))
            if obs.get("translation"):
                notes.append((_text(obs["translation"]), True))
        lines.extend(_comment_line(_escape_discord(text), translated) for text, translated in notes)
        details.append((lines, notes))

    block = [title, _location(location_summary, discord)]
    for lines, _ in details:
        block.extend(lines)
    if _lines_size(block) <= limit:
        yield block
        return

    # Use each observation's location when the full species block cannot fit.
    compact_title = _title(name, observations, discord, compact=True)
    block = [title]
    size = title.size
    for obs, (lines, notes) in zip(observations, details):
        location = _location(_text(obs["locName"]), discord)
        entry = [location, *lines]
        added = _lines_size(entry) + 1
        if size + added > limit and len(block) > 1:
            yield block
            block = [title]
            size = title.size
        if size + added > limit:
            location = _location(_text(obs["locName"], compact=True), discord)
            detail = _observation(obs, discord, media_emoji, compact=True)
            compact_block = [compact_title, location, detail]
            if notes:
                budget = limit - _lines_size(compact_block) - 1
                for text, translated in notes:
                    for part in _split_comment(text, translated, budget):
                        yield [*compact_block, part]
            else:
                yield compact_block
        else:
            block.extend(entry)
            size += added
    if len(block) > 1:
        yield block


def _message_chunk(lines):
    return MessageChunk(
        "\n".join(line.text for line in lines),
        tuple((index, line.photo_slot) for index, line in enumerate(lines) if line.photo_slot),
    )


def render_message_chunks(species, *, discord=False, media_emoji=CAMERA_EMOJI):
    limit = 2000 if discord else 4096
    chunks = []
    lines = []
    size = 0
    for name, observations in _taxon_groups(species):
        for block in _species_blocks(name, observations, discord, media_emoji, limit):
            block_size = _lines_size(block)
            if lines and size + 2 + block_size > limit:
                chunks.append(_message_chunk(lines))
                lines = []
                size = 0
            if lines:
                lines.append(Line("", 0))
                size += 2
            lines.extend(block)
            size += block_size
    if lines:
        chunks.append(_message_chunk(lines))
    return chunks
