"""Exercise durable delivery through the cron and recovery entry points."""

import json
from unittest.mock import AsyncMock, Mock

import pytest
import requests

from src import main
from src.delivery_store import delivery_database, run_lock
from src.fetch_alerts import store_alerts
from src.recover_deliveries import main as recover

WEBHOOK = "https://discord.com/api/webhooks/1234/discord-test-secret"
BOT_TOKEN = "telegram-test-secret"
TARGETS = {"telegram": "-1001", "discord": "1234"}


def sighting(sub_id="S1", code="sthbul1", *, species="Straw-headed Bulbul", location="Lake"):
    return {
        "subId": sub_id,
        "speciesCode": code,
        "comName": species,
        "locName": location,
        "obsDt": "2026-02-19 07:02",
        "howMany": 2,
        "userDisplayName": "Alice",
        "hasRichMedia": True,
    }


def response(status, data, retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return Mock(status_code=status, headers=headers, json=Mock(return_value=data))


def confirmed(transport, number):
    if transport == "discord":
        return response(200, {"id": str(number)})
    return response(200, {"ok": True, "result": {"message_id": number}})


def chunk_rows(db_path):
    with delivery_database(db_path) as db:
        return [
            dict(row)
            for row in db.execute("""
                SELECT j.batch_id, j.destination, c.position, c.attempts, c.error,
                       c.retry_at, c.message_id
                FROM delivery_jobs j JOIN delivery_chunks c ON j.id = c.job_id
                ORDER BY j.batch_id, j.destination, c.position
            """)
        ]


@pytest.fixture
def cron(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "alerts.db"
    monkeypatch.setenv("EBIRD_API_KEY", "ebird-test-secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", TARGETS["telegram"])
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    monkeypatch.delenv("DISCORD_TOGGER_EMOJI", raising=False)
    monkeypatch.delenv("AZURE_TRANSLATOR_KEY", raising=False)
    monkeypatch.delenv("AZURE_TRANSLATOR_REGION", raising=False)
    monkeypatch.setattr(main, "load_dotenv", lambda: None)
    fetch = Mock(return_value=[sighting()])
    monkeypatch.setattr(main, "fetch_notable_sightings", fetch)
    checklists = AsyncMock(return_value={})
    monkeypatch.setattr("src.alert_processing.fetch_checklists_async", checklists)
    monkeypatch.setattr("src.photo_updates.fetch_checklists_async", AsyncMock(return_value={}))
    post = Mock(side_effect=AssertionError("Unexpected delivery request"))
    monkeypatch.setattr("src.delivery_http.requests.post", post)
    # Use a controllable clock for backoff without sleeps.
    now = Mock(return_value=1000)
    monkeypatch.setattr("src.delivery.time", Mock(time=now))
    monkeypatch.setattr("src.photo_updates.time", Mock(time=now))
    monkeypatch.setattr("src.species_corrections.time", Mock(time=now))
    return db_path, fetch, checklists, post, now


@pytest.mark.parametrize("transport", ["discord", "telegram"])
@pytest.mark.parametrize("edit_status", [200, 404, 429])
def test_species_correction_notifies_and_edits_original(cron, monkeypatch, transport, edit_status):
    path, fetch, checklists, post, now = cron
    discord = transport == "discord"
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN" if discord else "DISCORD_WEBHOOK_URL")
    if discord:
        monkeypatch.delenv("TELEGRAM_CHAT_ID")
    original = {
        **sighting(code="yebwar3", species="Yellow-browed Warbler", location="Dairy Farm"),
        "obsId": "OBS1", "howMany": 1,
    }
    corrected = {**original, "speciesCode": "yebwar1", "comName": "Yellow-bellied Warbler"}
    checklists.return_value = {"S1": {"durationHrs": 2, "obs": [
        {"obsId": "OBS1", "speciesCode": row["speciesCode"],
         "comments": "Attached the photos", "mediaCounts": {"P": 1}}
        for row in (original, corrected)
    ]}}
    fetch.return_value = [original]
    post.side_effect = [confirmed(transport, 10)]
    assert main.run(path) == 0
    text_key = "content" if discord else "text"
    original_text = post.call_args.kwargs["json"][text_key]

    first_edit = response(404, {}) if edit_status == 404 else (
        response(429, {}, "10") if edit_status == 429 else confirmed(transport, 10)
    )
    if discord:
        get = Mock(return_value=(
            first_edit if edit_status == 404 else response(200, {"id": "10", "content": original_text})
        ))

        def edit_message(url, *, json, **_):
            if edit_status == 429 and patch.call_count == 1:
                return first_edit
            return response(200, {"id": "10", **json})

        patch = Mock(side_effect=edit_message)
        monkeypatch.setattr("src.delivery_http.requests.get", get)
        monkeypatch.setattr("src.delivery_http.requests.patch", patch)
        post.side_effect = [confirmed(transport, 20)]
    else:
        post.side_effect = [confirmed(transport, 20), first_edit, confirmed(transport, 10)]
    post.reset_mock()

    fetch.return_value = [corrected, corrected]
    assert main.run(path) == (1 if edit_status == 429 else 0)
    notice = post.call_args_list[0].kwargs["json"][text_key]
    notice_title, notice_body = notice.split("\n", 1)
    url = "https://ebird.org/species/yebwar1"
    assert notice_title == (
        f"🐦 **[Yellow-bellied Warbler]({url}) (ID correction)**" if discord
        else f'🐦 <b><a href="{url}">Yellow-bellied Warbler</a> (ID correction)</b>'
    )
    assert notice_body == original_text.split("\n", 1)[1]

    now.return_value += 10
    assert main.run(path) == 0
    if discord:
        assert post.call_count == 1
        assert get.call_count == (2 if edit_status == 429 else 1)
        assert patch.call_count == {200: 1, 404: 0, 429: 2}[edit_status]
        last_edit = patch.call_args
    else:
        assert post.call_count == (3 if edit_status == 429 else 2)
        assert all(call.args[0].endswith("/editMessageText") for call in post.call_args_list[1:])
        last_edit = post.call_args
    if edit_status != 404:
        title, note, body = last_edit.kwargs["json"][text_key].split("\n", 2)
        assert "Yellow-browed Warbler" in title
        assert ("~~" if discord else "<s>") in title
        assert "ID corrected to " in note and "Yellow-bellied Warbler" in note
        assert body == notice_body

    assert main.run(path) == 0
    assert [row["message_id"] for row in chunk_rows(path)] == ["10", "20"]


def test_grouped_correction_preserves_other_rows_and_photo_edits(cron, monkeypatch):
    path, fetch, checklists, post, _ = cron
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    monkeypatch.delenv("TELEGRAM_CHAT_ID")
    original = {**sighting(), "obsId": "OBS1", "hasRichMedia": False}
    other = {**original, "subId": "S2", "obsId": "OBS2", "userDisplayName": "Bob"}
    fetch.return_value = [original, other]
    post.side_effect = [confirmed("discord", 10)]
    assert main.run(path) == 0
    original_text = post.call_args.kwargs["json"]["content"]
    messages = {"10": original_text}

    def get(url, **_):
        message_id = url.rsplit("/", 1)[1]
        return response(200, {"id": message_id, "content": messages[message_id]})

    def patch(url, *, json, **_):
        message_id = url.rsplit("/", 1)[1]
        messages[message_id] = json["content"]
        return response(200, {"id": message_id, **json})

    monkeypatch.setattr("src.delivery_http.requests.get", get)
    monkeypatch.setattr("src.delivery_http.requests.patch", patch)
    monkeypatch.setattr("src.photo_updates.fetch_checklists_async", AsyncMock(return_value={
        "S2": {"obs": [{"obsId": "OBS2", "speciesCode": other["speciesCode"], "mediaCounts": {"P": 1}}]},
    }))
    corrected = {**original, "speciesCode": "new", "comName": "Other Bird"}
    regular = {**corrected, "subId": "S3", "obsId": "OBS3"}
    rarer = {**sighting("S4", "rarer", species="Rarer Bird"), "obsId": "OBS4"}
    monkeypatch.setattr("src.alert_processing.SPECIES_RARITY", {"Rarer Bird": 0.01, "Other Bird": 0.1})
    fetch.return_value = [regular, corrected, rarer, {**other, "hasRichMedia": True}]
    post.reset_mock()
    post.side_effect = [confirmed("discord", 20)]
    assert main.run(path) == 0
    post.assert_called_once()
    messages["20"] = post.call_args.kwargs["json"]["content"]
    rare_sighting, new_sighting, notice = messages["20"].split("\n\n")
    assert "checklist/S4" in rare_sighting
    assert notice.count("ID correction") == 1
    assert "checklist/S1" in notice and "checklist/S3" in new_sighting
    assert "ID correction" not in new_sighting
    heading, location, alice, bob = original_text.splitlines()
    assert messages["10"].splitlines() == [
        heading, location, f"~~{alice}~~", "*ID corrected to [Other Bird](https://ebird.org/species/new)*",
        bob + " · 📷",
    ]

    # A photo can be confirmed while the old row is struck through.
    with delivery_database(path) as db, db:
        db.execute("UPDATE photo_watch SET found = 1 WHERE subId = 'S1' AND speciesCode = 'sthbul1'")
    fetch.return_value = [corrected, regular]
    post.reset_mock()
    assert main.run(path) == 0
    post.assert_not_called()
    assert messages["10"].splitlines()[2] == f"~~{alice} · 📷~~"

    fetch.return_value = [{**original, "howMany": 4}, regular]
    checklists.return_value = {"S1": {"obs": [
        {"obsId": "OBS1", "speciesCode": original["speciesCode"], "mediaCounts": {"P": 1}},
    ]}}
    post.side_effect = [confirmed("discord", 30)]
    assert main.run(path) == 0
    assert "Straw-headed Bulbul](https://ebird.org/species/sthbul1) (ID correction)** (4)" in (
        post.call_args.kwargs["json"]["content"]
    )
    assert messages["10"].splitlines() == [heading, location, alice + " · 📷", bob + " · 📷"]
    assert "ID corrected to [Straw-headed Bulbul]" in messages["20"]


def test_ingest_and_enqueue_roll_back_together(tmp_path):
    path = tmp_path / "alerts.db"
    assert store_alerts([], path, destinations=TARGETS) == []
    with delivery_database(path) as db:
        db.execute("""
            CREATE TRIGGER fail_enqueue BEFORE INSERT ON delivery_jobs
            WHEN NEW.destination = 'discord'
            BEGIN SELECT RAISE(ABORT, 'test failure'); END
        """)
    assert store_alerts([sighting()], path, destinations=TARGETS) is None
    with delivery_database(path) as db:
        for table in ("alerts", "delivery_batches", "delivery_observations", "delivery_jobs"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_upgrade_preserves_history_and_enqueues_new_sightings_once(tmp_path):
    path = tmp_path / "legacy.db"
    old, new = sighting(), sighting("S2")
    assert store_alerts([old], path) == [old]
    assert store_alerts([old, new, new], path, destinations=TARGETS) == [new]
    assert store_alerts([old, new], path, destinations=TARGETS) == []
    with delivery_database(path) as db:
        assert db.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 2
        assert db.execute("SELECT subId FROM delivery_observations").fetchone()[0] == "S2"
        assert [row[0] for row in db.execute("SELECT subId FROM photo_watch")] == ["S2"]
        assert db.execute("SELECT COUNT(*) FROM delivery_jobs").fetchone()[0] == 2


@pytest.mark.parametrize("failed", ["discord", "telegram"])
def test_partial_failure_retries_only_failed_destination_during_ebird_outage(cron, failed, caplog):
    path, fetch, checklists, post, now = cron
    post.side_effect = [
        requests.Timeout(BOT_TOKEN) if failed == "telegram" else confirmed("telegram", 1),
        requests.Timeout(WEBHOOK) if failed == "discord" else confirmed("discord", 2),
    ]
    assert main.run(path) == 1
    assert post.call_count == 2
    assert chunk_rows(path)[0 if failed == "discord" else 1]["retry_at"] == 1060

    fetch.return_value = None
    now.return_value = 1060
    post.reset_mock(side_effect=True)
    post.return_value = confirmed(failed, 3)
    assert main.run(path) == 1
    post.assert_called_once()
    url = post.call_args.args[0]
    assert (url == WEBHOOK) == (failed == "discord")
    assert all(row["message_id"] for row in chunk_rows(path))
    checklists.assert_awaited_once_with(["S1"], "ebird-test-secret")
    assert BOT_TOKEN not in caplog.text and WEBHOOK not in caplog.text


@pytest.mark.parametrize(
    ("rate_limit_response", "retry_at"),
    [(response(429, {"retry_after": 12.5}), 1012.5), (response(429, {}, "15"), 1015)],
)
def test_multi_chunk_restart_honors_retry_after_and_keeps_confirmations(
    cron, rate_limit_response, retry_at
):
    path, fetch, checklists, post, now = cron
    # All sightings fit Telegram, but each species consumes its own Discord chunk.
    first = sighting(species="First", location="A" * 1600)
    second = sighting(code="different", species="Second", location="B" * 1600)
    fetch.return_value = [first, second]
    post.side_effect = [
        confirmed("telegram", 1),
        confirmed("discord", 2),
        rate_limit_response,
    ]
    assert main.run(path) == 1
    failed_payload = post.call_args.kwargs
    assert failed_payload["params"] == {"wait": "true"}
    assert failed_payload["timeout"] == 10
    assert failed_payload["allow_redirects"] is False
    assert [row["message_id"] for row in chunk_rows(path)] == ["2", None, "1"]
    assert chunk_rows(path)[1]["retry_at"] == retry_at
    assert recover(["--db", str(path), "retry", "1", "discord"]) == 1
    with delivery_database(path) as db:
        prepared = json.loads(db.execute("SELECT prepared FROM delivery_batches").fetchone()[0])
        assert all(alert["observations"][0]["durationMinutes"] is None for alert in prepared["species"])

    post.reset_mock(side_effect=True)
    post.return_value = confirmed("discord", 3)
    fetch.return_value = []
    now.return_value = 1012
    assert main.run(path) == 1
    post.assert_not_called()

    now.return_value = retry_at
    assert main.run(path) == 0
    post.assert_called_once_with(WEBHOOK, **failed_payload)
    assert [row["attempts"] for row in chunk_rows(path)] == [1, 2, 1]
    checklists.assert_awaited_once_with(["S1"], "ebird-test-secret")


def test_parked_job_recovery_preserves_successful_destination(cron, capsys, caplog):
    path, fetch, _, post, _ = cron
    post.side_effect = [confirmed("telegram", 1), response(401, {"message": WEBHOOK})]
    assert main.run(path) == 1
    fetch.return_value = []
    post.reset_mock(side_effect=True)
    post.return_value = confirmed("discord", 2)
    assert main.run(path) == 1
    post.assert_not_called()

    assert recover(["--db", str(path), "list"]) == 0
    assert "1 discord parked HTTP 401" in capsys.readouterr().out
    assert recover(["--db", str(path), "retry", "1", "telegram"]) == 1
    assert recover(["--db", str(path), "retry", "1", "discord"]) == 0
    assert main.run(path) == 0
    post.assert_called_once()
    assert post.call_args.args == (WEBHOOK,)
    assert WEBHOOK not in caplog.text
    assert WEBHOOK.encode() not in path.read_bytes()
    assert BOT_TOKEN.encode() not in path.read_bytes()


@pytest.mark.parametrize("changed_url", ["", "https://discord.com/api/webhooks/999/other-token"])
def test_old_job_waits_for_its_original_destination(cron, monkeypatch, changed_url):
    path, fetch, _, post, now = cron
    post.side_effect = [confirmed("telegram", 1), response(500, {})]
    assert main.run(path) == 1
    fetch.return_value = []
    now.return_value = 6000
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", changed_url)
    post.reset_mock(side_effect=True)
    assert main.run(path) == 1
    post.assert_not_called()
    assert chunk_rows(path)[0]["message_id"] is None

    rotated_url = WEBHOOK.replace("discord-test-secret", "rotated-token")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", rotated_url)
    post.return_value = confirmed("discord", 2)
    assert main.run(path) == 0
    assert post.call_args.args == (rotated_url,)


@pytest.mark.parametrize(
    "settings",
    [
        {"TELEGRAM_CHAT_ID": ""},
        {"DISCORD_WEBHOOK_URL": "https://example.org/api/webhooks/1234/secret"},
        {"DISCORD_WEBHOOK_URL": "", "TELEGRAM_CHAT_ID": "", "TELEGRAM_BOT_TOKEN": ""},
    ],
)
def test_invalid_configuration_refuses_ingest(cron, monkeypatch, settings):
    path, fetch, _, post, _ = cron
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    assert main.run(path) == 1
    fetch.assert_not_called()
    post.assert_not_called()


@pytest.mark.parametrize("transport", ["telegram", "discord"])
def test_single_destination_on_fresh_install(cron, monkeypatch, transport):
    path, _, _, post, _ = cron
    custom_emoji = "<:togger:123456789012345678>"
    monkeypatch.setenv("DISCORD_TOGGER_EMOJI", custom_emoji)
    if transport == "discord":
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
        monkeypatch.delenv("TELEGRAM_CHAT_ID")
    else:
        monkeypatch.delenv("DISCORD_WEBHOOK_URL")
    details = AsyncMock(return_value={
        "S1": {"obs": [{"speciesCode": "sthbul1", "mediaCounts": {"P": 2}}]},
    })
    monkeypatch.setattr("src.alert_processing.fetch_checklists_async", details)
    post.side_effect = None
    post.return_value = confirmed(transport, 1)
    assert main.run(path) == 0
    post.assert_called_once()
    details.assert_awaited_once_with(["S1"], "ebird-test-secret")
    payload = post.call_args.kwargs["json"]
    if transport == "discord":
        assert payload["content"].endswith(f" · {custom_emoji}")
    else:
        assert payload["text"].endswith(" | 📷")
    assert [row["destination"] for row in chunk_rows(path)] == [transport]


def test_overlapping_cron_run_skips_fetch_and_delivery(cron):
    path, fetch, _, post, _ = cron
    path.parent.mkdir()
    with run_lock(path) as acquired:
        assert acquired
        assert main.run(path) == 0
        fetch.assert_not_called()
        post.assert_not_called()


def test_consolidated_comments_attach_to_matching_observations_in_discord(cron, monkeypatch):
    path, fetch, _, post, _ = cron
    monkeypatch.setenv("AZURE_TRANSLATOR_KEY", "translator-secret")
    fetch.return_value = [
        {**sighting(), "obsId": "O1", "hasComments": False},
        {**sighting("S2"), "obsId": "O2", "hasComments": False},
        {**sighting(code="other", species="Other Bird"), "obsId": "O3"},
    ]
    checklists = AsyncMock(return_value={
        "S1": {
            "durationHrs": 1.617,
            "comments": "Whole-checklist note",
            "obs": [
                {"speciesCode": "sthbul1", "obsId": "wrong", "comments": "Wrong observation"},
                {"speciesCode": "sthbul1", "obsId": "O1", "comments": "First observation. " * 12},
                {"speciesCode": "other", "obsId": "O3"},
            ],
        },
        "S2": {
            "obs": [
                {"speciesCode": "sthbul1", "obsId": "O2", "comments": "Second observation"},
            ],
        },
    })
    monkeypatch.setattr("src.alert_processing.fetch_checklists_async", checklists)
    post.side_effect = [confirmed("telegram", 1), confirmed("discord", 2)]

    assert main.run(path) == 0
    checklists.assert_awaited_once_with(["S1", "S2"], "ebird-test-secret")
    telegram, discord = [call.kwargs["json"] for call in post.call_args_list]
    assert "First observation" not in telegram["text"]
    assert "Second observation" not in telegram["text"]
    assert "Whole-checklist note" not in discord["content"]
    assert "Wrong observation" not in discord["content"]
    lines = discord["content"].splitlines()
    first = lines.index("> *" + ("First observation. " * 12).strip() + "*")
    assert "07:02–08:39" in lines[first - 1]
    assert "S1)" in lines[first - 1]
    second = next(index for index, line in enumerate(lines) if "S2)" in line)
    assert "07:02–" not in lines[second]
    assert lines[second + 1] == "> *Second observation*"


def test_discord_translates_only_non_latin_phrases_once_across_retries(cron, monkeypatch):
    path, fetch, checklists, post, now = cron
    monkeypatch.setenv("AZURE_TRANSLATOR_KEY", "translator-secret")
    monkeypatch.setenv("AZURE_TRANSLATOR_REGION", "southeastasia")
    comments = {
        "S1": "Flying over 红树&#x6797;",
        "S2": "小鸟&#xff0c;灰色",
        "S3": "Near 红树林 with 小鸟",
        "S4": "Seen at café — 湖, 山 12 🐦",
    }
    fetch.return_value = [sighting(sub_id) for sub_id in comments]
    checklists.return_value = {
        sub_id: {"obs": [{"speciesCode": "sthbul1", "comments": comment}]}
        for sub_id, comment in comments.items()
    }
    post.side_effect = [
        confirmed("telegram", 1),
        response(200, [
            {"detectedLanguage": {"language": "zh-Hans"}, "translations": [{"to": "en", "text": text}]}
            for text in ("mangroves", "Small bird,\n*grey*", "a small bird")
        ]),
        requests.Timeout(),
    ]
    assert main.run(path) == 1
    telegram, azure, discord = post.call_args_list
    assert "红树" not in telegram.kwargs["json"]["text"]
    assert azure.args[0] == "https://api.cognitive.microsofttranslator.com/translate"
    assert azure.kwargs["headers"] == {
        "Ocp-Apim-Subscription-Key": "translator-secret",
        "Ocp-Apim-Subscription-Region": "southeastasia",
    }
    assert azure.kwargs["json"] == [{"Text": "红树林"}, {"Text": "小鸟，灰色"}, {"Text": "小鸟"}]
    notes = [line for line in discord.kwargs["json"]["content"].splitlines() if line.startswith("> ")]
    assert notes == [
        "> *Flying over 红树林*",
        "> **English translation** — Flying over mangroves",
        "> *小鸟，灰色*",
        r"> **English translation** — Small bird, \*grey\*",
        "> *Near 红树林 with 小鸟*",
        "> **English translation** — Near mangroves with a small bird",
        "> *Seen at café — 湖, 山 12 🐦*",
    ]

    now.return_value += 60
    post.reset_mock(side_effect=True)
    post.return_value = confirmed("discord", 2)
    assert main.run(path) == 0
    post.assert_called_once_with(WEBHOOK, **discord.kwargs)


@pytest.mark.parametrize("failure", [
    requests.Timeout("translator-secret"),
    response(429, {}),
    response(200, []),
    response(200, [{
        "detectedLanguage": {"language": "en"}, "translations": [{"to": "en", "text": "Bird"}],
    }]),
])
def test_translation_unavailable_delivers_original(cron, monkeypatch, failure, caplog):
    path, _, checklists, post, _ = cron
    monkeypatch.setenv("AZURE_TRANSLATOR_KEY", "translator-secret")
    checklists.return_value = {"S1": {"obs": [{"speciesCode": "sthbul1", "comments": "飞鸟"}]}}
    post.side_effect = [confirmed("telegram", 1), failure, confirmed("discord", 2)]
    assert main.run(path) == 0
    assert "Ocp-Apim-Subscription-Region" not in post.call_args_list[1].kwargs["headers"]
    assert post.call_args.kwargs["json"]["content"].endswith("> *飞鸟*")
    assert "translator-secret" not in caplog.text


def test_photo_transition_edits_exact_sighting_on_both_destinations(cron, monkeypatch):
    path, fetch, _, post, _ = cron
    emoji = "<:togger:123456789012345678>"
    monkeypatch.setenv("DISCORD_TOGGER_EMOJI", emoji)
    alice = {**sighting(), "obsId": "O1", "hasRichMedia": False}
    bob = {**sighting("S2"), "obsId": "O2", "userDisplayName": "Bob"}
    other = {
        **sighting(code="other", species="Other Bird"),
        "obsId": "O3", "userDisplayName": "Charlie", "hasRichMedia": False,
    }
    fetch.return_value = [alice, bob, other]
    initial = AsyncMock(return_value={
        "S1": {"obs": [
            {"speciesCode": "sthbul1", "obsId": "O1", "comments": "Field note"},
            {"speciesCode": "other", "obsId": "O3"},
        ]},
        "S2": {"obs": [{"speciesCode": "sthbul1", "obsId": "O2", "mediaCounts": {"A": 1}}]},
    })
    monkeypatch.setattr("src.alert_processing.fetch_checklists_async", initial)
    post.side_effect = [confirmed("telegram", 10), confirmed("discord", 20)]
    assert main.run(path) == 0
    telegram, discord = [call.kwargs["json"] for call in post.call_args_list]
    assert "📷" not in telegram["text"] and emoji not in discord["content"]

    late = AsyncMock(return_value={"S1": {"obs": [
        {"speciesCode": "sthbul1", "obsId": "O1", "mediaCounts": {"P": 3}},
        {"speciesCode": "other", "obsId": "O3", "mediaCounts": {"A": 2}},
        {"speciesCode": "other", "obsId": "wrong", "mediaCounts": {"P": 1}},
    ]}})
    monkeypatch.setattr("src.photo_updates.fetch_checklists_async", late)
    post.reset_mock()
    fetch.return_value = [{**alice, "obsId": "different", "hasRichMedia": True}]
    assert main.run(path) == 0
    late.assert_not_awaited()
    post.assert_not_called()

    fetch.return_value = [{**alice, "hasRichMedia": True}, bob, {**other, "hasRichMedia": True}]
    get = Mock(return_value=response(200, {"id": "20", "content": discord["content"]}))
    patch = Mock(side_effect=lambda url, **kw: response(200, {"id": "20", **kw["json"]}))
    monkeypatch.setattr("src.delivery_http.requests.get", get)
    monkeypatch.setattr("src.delivery_http.requests.patch", patch)
    post.side_effect = [confirmed("telegram", 10)]
    assert main.run(path) == 0
    late.assert_awaited_once_with(["S1"], "ebird-test-secret")
    post.assert_called_once()
    assert post.call_args.args[0].endswith("/editMessageText")
    edited_telegram = post.call_args.kwargs["json"]
    edited_discord = patch.call_args.kwargs["json"]
    get.assert_called_once()
    patch.assert_called_once()
    assert patch.call_args.args[0] == f"{WEBHOOK}/messages/20"

    telegram_link = '<a href="https://ebird.org/checklist/S1">Alice</a>'
    discord_link = "[Alice](https://ebird.org/checklist/S1)"
    assert edited_telegram == {
        "chat_id": "-1001", "message_id": 10, "parse_mode": telegram["parse_mode"],
        "text": telegram["text"].replace(telegram_link, telegram_link + " | 📷"),
        "link_preview_options": {"is_disabled": True},
    }
    assert edited_discord == {
        **discord,
        "content": discord["content"].replace(discord_link, discord_link + f" · {emoji}"),
    }
    with delivery_database(path) as db:
        saved = {
            row["message_id"]: json.loads(row["payload"])
            for row in db.execute("SELECT message_id, payload FROM delivery_chunks")
        }
    assert saved["10"]["text"] == edited_telegram["text"]
    assert saved["20"] == edited_discord
    assert [(row["destination"], row["message_id"]) for row in chunk_rows(path)] == [
        ("discord", "20"), ("telegram", "10"),
    ]


def test_photo_lookup_retries_three_times_and_rearms_on_a_new_transition(cron, monkeypatch):
    path, fetch, _, post, _ = cron
    unmarked = {**sighting(), "hasRichMedia": False}
    marked = {**unmarked, "hasRichMedia": True}
    fetch.return_value = [unmarked]
    post.side_effect = [confirmed("telegram", 1), confirmed("discord", 2)]
    assert main.run(path) == 0
    post.reset_mock(side_effect=True)

    late = AsyncMock(return_value={})
    monkeypatch.setattr("src.photo_updates.fetch_checklists_async", late)
    fetch.return_value = [marked]
    assert main.run(path) == 0
    fetch.return_value = []
    assert main.run(path) == 0
    fetch.return_value = [{**unmarked, "hasRichMedia": None}]
    assert main.run(path) == 0
    assert late.await_count == 3

    fetch.return_value = [marked]
    assert main.run(path) == 0
    assert late.await_count == 3
    fetch.return_value = [unmarked]
    assert main.run(path) == 0
    assert late.await_count == 3
    fetch.return_value = [marked]
    assert main.run(path) == 0
    assert late.await_count == 4
    post.assert_not_called()


def test_photo_edit_rate_limit_and_already_applied_retry_leave_other_destination_complete(cron, monkeypatch):
    path, fetch, _, post, now = cron
    observation = {**sighting(), "hasRichMedia": False}
    fetch.return_value = [observation]
    post.side_effect = [confirmed("telegram", 10), confirmed("discord", 20)]
    assert main.run(path) == 0
    original = post.call_args.kwargs["json"]["content"]

    late = AsyncMock(return_value={"S1": {"obs": [{"speciesCode": "sthbul1", "mediaCounts": {"P": 1}}]}})
    monkeypatch.setattr("src.photo_updates.fetch_checklists_async", late)
    patch = Mock(side_effect=lambda url, **kw: response(200, {"id": "20", **kw["json"]}))
    monkeypatch.setattr("src.delivery_http.requests.get", Mock(
        return_value=response(200, {"id": "20", "content": original})
    ))
    monkeypatch.setattr("src.delivery_http.requests.patch", patch)
    fetch.return_value = [{**observation, "hasRichMedia": True}]
    post.reset_mock()
    post.side_effect = [response(429, {"parameters": {"retry_after": 12}})]
    assert main.run(path) == 1
    patch.assert_called_once()
    assert post.call_args.kwargs["json"]["message_id"] == 10

    fetch.return_value = []
    now.return_value = 1011
    assert main.run(path) == 0
    post.assert_called_once()
    now.return_value = 1012
    post.side_effect = [response(400, {"description": "Bad Request: message is not modified"})]
    assert main.run(path) == 0
    assert post.call_count == 2
    assert all(call.args[0].endswith("/editMessageText") for call in post.call_args_list)
    patch.assert_called_once()
    late.assert_awaited_once()
    with delivery_database(path) as db:
        assert db.execute("SELECT COUNT(*) FROM photo_edits").fetchone()[0] == 0


@pytest.mark.parametrize("live_state", ["manually changed", "deleted"])
def test_photo_edit_respects_discord_manual_changes_and_deletions(cron, monkeypatch, live_state):
    path, fetch, _, post, _ = cron
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    monkeypatch.delenv("TELEGRAM_CHAT_ID")
    observation = {**sighting(), "hasRichMedia": False}
    fetch.return_value = [observation]
    post.side_effect = [confirmed("discord", 20)]
    assert main.run(path) == 0

    late = AsyncMock(return_value={"S1": {"obs": [{"speciesCode": "sthbul1", "mediaCounts": {"P": 1}}]}})
    monkeypatch.setattr("src.photo_updates.fetch_checklists_async", late)
    get = Mock(return_value=(
        response(404, {}) if live_state == "deleted"
        else response(200, {"id": "20", "content": "user edit"})
    ))
    patch = Mock()
    monkeypatch.setattr("src.delivery_http.requests.get", get)
    monkeypatch.setattr("src.delivery_http.requests.patch", patch)
    fetch.return_value = [{**observation, "hasRichMedia": True}]
    assert main.run(path) == 0
    assert main.run(path) == 0
    get.assert_called_once()
    patch.assert_not_called()
    with delivery_database(path) as db:
        row = db.execute("SELECT retry_at, error FROM photo_edits").fetchone()
        assert row["retry_at"] is None
        assert row["error"] == (
            "HTTP 404" if live_state == "deleted" else "message content changed outside the app"
        )


def test_photo_schema_upgrade_leaves_already_confirmed_messages_untracked(cron, monkeypatch):
    path, fetch, _, post, _ = cron
    observation = {**sighting(), "hasRichMedia": False}
    fetch.return_value = [observation]
    post.side_effect = [confirmed("telegram", 10), confirmed("discord", 20)]
    assert main.run(path) == 0
    with delivery_database(path) as db:
        original = db.execute("SELECT message_id, payload FROM delivery_chunks ORDER BY 1").fetchall()
        db.executescript("DROP TABLE photo_slots; DROP TABLE photo_edits; DROP TABLE photo_watch;")

    late = AsyncMock()
    monkeypatch.setattr("src.photo_updates.fetch_checklists_async", late)
    post.reset_mock(side_effect=True)
    fetch.return_value = [{**observation, "hasRichMedia": True}]
    assert main.run(path) == 0
    late.assert_not_awaited()
    post.assert_not_called()
    with delivery_database(path) as db:
        assert db.execute("SELECT message_id, payload FROM delivery_chunks ORDER BY 1").fetchall() == original
        assert db.execute("SELECT COUNT(*) FROM photo_watch").fetchone()[0] == 0


def test_photo_lookup_limits_distinct_checklists_and_prioritizes_previous_triggers(tmp_path, monkeypatch):
    from src.photo_updates import refresh_photos

    path = tmp_path / "alerts.db"
    rows = [{**sighting(f"S{i}"), "hasRichMedia": False} for i in range(1, 22)]
    rows.append({**sighting("S21", code="other"), "hasRichMedia": False})
    assert store_alerts(rows, path, destinations=TARGETS) == rows

    first = [row for row in rows if row["subId"] == "S21"]
    remaining = [row for row in rows if row["subId"] != "S21"]
    now = Mock(return_value=100)
    monkeypatch.setattr("src.fetch_alerts.time", Mock(time=now))
    assert store_alerts([dict(row, hasRichMedia=True) for row in first], path, destinations=TARGETS) == []
    now.return_value = 101
    assert store_alerts([dict(row, hasRichMedia=True) for row in remaining], path, destinations=TARGETS) == []

    late = AsyncMock(return_value={})
    monkeypatch.setattr("src.photo_updates.fetch_checklists_async", late)
    with delivery_database(path) as db:
        assert refresh_photos(db, {}, api_key="ebird-test-secret")
        attempts = db.execute("SELECT attempts FROM photo_watch WHERE subId = 'S21'").fetchall()
    called_ids, token = late.call_args.args
    assert late.await_count == 1 and token == "ebird-test-secret"
    assert len(called_ids) == len(set(called_ids)) == 20
    assert called_ids[0] == "S21"
    assert [row[0] for row in attempts] == [1, 1]
