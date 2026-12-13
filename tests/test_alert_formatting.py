import re
from html import unescape

import pytest

from src import discord_notifier, telegram_notifier
from src.alert_processing import consolidate_alerts
from src.species_corrections import _correction_payload


def sighting(sub_id="S1", *, species="Straw-headed Bulbul", location="Lake"):
    return {
        "subId": sub_id,
        "speciesCode": "sthbul1",
        "comName": species,
        "locName": location,
        "obsDt": "2026-02-19 07:02",
        "howMany": 2,
        "userDisplayName": "Alice",
    }


def prepared(*alerts, photos=None, durations=None):
    species = consolidate_alerts(alerts)
    for alert in species:
        for obs in alert["observations"]:
            obs["hasPhoto"] = photos is None or obs["subId"] in photos
            obs["durationMinutes"] = (durations or {}).get(obs["subId"])
    return species


def test_telegram_renders_html_with_species_and_observer_links():
    (payload, slots), = telegram_notifier.render(prepared(
        sighting(), sighting("S2", location="Park"), durations={"S1": 27},
    ))
    assert slots == ()
    assert payload == {
        "text": (
            '🐦 <b><a href="https://ebird.org/species/sthbul1">Straw-headed Bulbul</a></b> (2)\n'
            "📍 Locations: Lake, Park\n"
            '📅 Feb 19 | 07:02–07:29 | <a href="https://ebird.org/checklist/S1">Alice</a> | 📷\n'
            '📅 Feb 19 | 07:02 | <a href="https://ebird.org/checklist/S2">Alice</a> | 📷'
        ),
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }


def test_discord_escapes_display_text_and_disables_mentions_and_previews():
    obs = sighting(species="[*Bird*]", location="[#pond] @everyone\n<@123>")
    obs["userDisplayName"] = "Alice [Birder]"
    (payload, _), = discord_notifier.render(prepared(obs))
    assert payload == {
        "content": (
            "🐦 **[\\[\\*Bird\\*\\]](https://ebird.org/species/sthbul1)** (2)\n"
            "📍 \\[\\#pond\\] @everyone \\<@123\\>\n"
            "Feb 19 · 07:02 · [Alice \\[Birder\\]](https://ebird.org/checklist/S1) · 📷"
        ),
        "allowed_mentions": {"parse": []},
        "flags": 4,
    }


def test_discord_link_labels_keep_literal_parentheses():
    name = "Eastern Yellow Wagtail (Green-headed)"
    obs = sighting(species=name)
    obs.update(speciesCode="weywag8", userDisplayName="Alice (Birder)")
    (payload, _), = discord_notifier.render(prepared(obs))
    title, _, detail = payload["content"].splitlines()
    assert title == f"🐦 **[{name}](https://ebird.org/species/weywag8)** (2)"
    assert "[Alice (Birder)](https://ebird.org/checklist/S1)" in detail


def test_same_common_name_links_each_taxon_to_its_own_page():
    batch = prepared(sighting(), {**sighting("S2", location="Park"), "speciesCode": "other"})
    (telegram, _), = telegram_notifier.render(batch)
    (discord, _), = discord_notifier.render(batch)
    for message in (telegram["text"], discord["content"]):
        lake, park = message.split("\n\n")
        assert "https://ebird.org/species/sthbul1" in lake.splitlines()[0]
        assert "https://ebird.org/species/other" in park.splitlines()[0]
        assert lake.splitlines()[1] == "📍 Lake"
        assert park.splitlines()[1] == "📍 Park"


def test_telegram_correction_strikes_only_the_affected_observation():
    (payload, _), = telegram_notifier.render(prepared(sighting(), sighting("S2")))
    corrected, _ = _correction_payload(payload, {
        "destination": "telegram", "subId": "S1", "old_species": "sthbul1",
        "old_name": "Straw-headed Bulbul", "speciesCode": "other", "comName": "Other Bird",
    })
    heading, location, affected, other = payload["text"].splitlines()
    assert corrected["text"].splitlines() == [
        heading, location, f"<s>{affected}</s>",
        '<i>ID corrected to <a href="https://ebird.org/species/other">Other Bird</a></i>',
        other,
    ]


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ("<:togger:123456789012345678>", "<:togger:123456789012345678>"),
        ("<a:togger:123456789012345678>", "<a:togger:123456789012345678>"),
        ("", "📷"),
        (":togger:", "📷"),
    ],
)
def test_discord_uses_custom_emoji_only_for_observations_with_media(setting, expected):
    (payload, _), = discord_notifier.render(
        prepared(sighting(), sighting("S2"), photos={"S1"}), togger_emoji=setting
    )
    first, second = payload["content"].splitlines()[-2:]
    assert first.endswith(f"[Alice](https://ebird.org/checklist/S1) · {expected}")
    assert second.endswith("[Alice](https://ebird.org/checklist/S2)")


def test_discord_splits_between_observations_and_compacts_oversized_display_text():
    sightings = [
        sighting(f"S{i}", species="鳥📷", location=("🦆" * width) + str(i))
        for i, width in enumerate([650, 650, 2200, 650], start=1)
    ]
    messages = [payload["content"] for payload, _ in discord_notifier.render(prepared(*sightings))]
    assert len(messages) >= 3
    assert all(len(message.encode("utf-16-le")) // 2 <= 2000 for message in messages)
    assert all(message.startswith("🐦 **[鳥📷](https://ebird.org/species/sthbul1)**") for message in messages)
    assert "…" in "\n".join(messages)
    assert [
        f"checklist/{obs['subId']})"
        for message in messages
        for obs in sightings
        if f"checklist/{obs['subId']})" in message
    ] == [f"checklist/S{i})" for i in range(1, 5)]


def test_telegram_uses_safe_html_and_splits_large_species():
    sightings = [
        sighting(f"S{i}", species="Bird <&>", location="A<&" * 720 + str(i))
        for i in range(3)
    ]
    messages = telegram_notifier.render(prepared(*sightings))
    assert len(messages) == 3
    for i, (payload, _) in enumerate(messages):
        assert payload["parse_mode"] == "HTML"
        visible = unescape(re.sub(r"<[^>]+>", "", payload["text"]))
        assert len(visible.encode("utf-16-le")) // 2 <= 4096
        assert '<b><a href="https://ebird.org/species/sthbul1">Bird &lt;&amp;&gt;</a></b>' in payload["text"]
        assert "\n📍 A&lt;&amp;" in payload["text"]
        assert f'<a href="https://ebird.org/checklist/S{i}">Alice</a>' in payload["text"]


def test_no_messages_for_empty_batch():
    assert telegram_notifier.render([]) == []
    assert discord_notifier.render([]) == []


def test_telegram_rolls_end_time_forward_and_formats_count_range():
    early = {**sighting(), "obsDt": "2026-02-19 23:45", "howMany": 1}
    late = {**sighting("S2"), "obsDt": "unknown time", "howMany": 4}
    (payload, _), = telegram_notifier.render(prepared(early, late, durations={"S1": 30}, photos=set()))
    assert "Straw-headed Bulbul</a></b> (1–4)" in payload["text"]
    assert "Feb 19 | 23:45–00:15" in payload["text"]
    assert "unknown time" in payload["text"]
    assert "📷" not in payload["text"]


@pytest.mark.parametrize(
    ("comment", "expected"),
    [
        (
            "在高大的树枝间飞&#xff0c;体型中等&#xff0c;灰色&#xff0c;胸前有松散条纹",
            "在高大的树枝间飞，体型中等，灰色，胸前有松散条纹",
        ),
        ("&#42;bird&#42;&#10;&lt;@123&gt;", r"\*bird\* \<@123\>"),
        ("&amp;#xff0c;", r"&\#xff0c;"),
    ],
    ids=["fullwidth-comma", "markdown-and-newline", "double-encoded"],
)
def test_discord_decodes_comment_entities_once_before_formatting(comment, expected):
    batch = prepared(sighting())
    batch[0]["observations"][0]["comment"] = comment
    (payload, _), = discord_notifier.render(batch)
    assert payload["content"].splitlines()[-1] == f"> *{expected}*"


@pytest.mark.parametrize("translated", [False, True])
def test_discord_keeps_entire_long_comment_with_observation_context(translated):
    batch = prepared(sighting(), photos=set())
    obs = batch[0]["observations"][0]
    if translated:
        obs.update(comment="小鸟", translation="a*🐦" * 1000)
    else:
        obs["comment"] = "a&#42;🐦" * 1000
    emoji = "<:togger:123456789012345678>"
    messages = discord_notifier.render(batch, togger_emoji=emoji)
    assert len(messages) > 1
    comment_segments = []
    for position, (payload, slots) in enumerate(messages):
        content = payload["content"]
        (index, slot), = slots
        assert (slot.sub_id, slot.species_code, slot.suffix) == ("S1", "sthbul1", f" · {emoji}")
        assert content.split("\n")[index].endswith("[Alice](https://ebird.org/checklist/S1)")
        assert len((content + slot.suffix).encode("utf-16-le")) // 2 <= 2000
        note = content.split("\n")[index + 1]
        if translated and position == 0:
            assert note == "> *小鸟*"
            continue
        if translated:
            assert note.startswith("> **English translation** — ")
            segment = note.removeprefix("> **English translation** — ")
        else:
            assert note.startswith("> *") and note.endswith("*")
            segment = note[3:-1]
        assert not segment.endswith("\\")
        comment_segments.append(segment)
    assert "".join(comment_segments) == r"a\*🐦" * 1000
