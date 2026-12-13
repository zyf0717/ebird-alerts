# eBird Alerts setup

Create the uv environment from the [quick start](../README.md#quick-start). Run the application from the repository root so its relative paths resolve to the correct `data/` directory.

## Credentials and destinations

Copy [`.env.example`](../.env.example) to `.env` for a new install. Set `EBIRD_API_KEY` to your eBird API key and fill in the variables for the destinations you want to enable. Leave both Telegram variables blank to disable Telegram, or leave the Discord variable blank to disable Discord. Values exported in the process environment take precedence over `.env`.

| Environment variable | Value |
| --- | --- |
| `EBIRD_API_KEY` | Key for the eBird API. |
| `TELEGRAM_BOT_TOKEN` | Bot token from BotFather. Requires `TELEGRAM_CHAT_ID`. |
| `TELEGRAM_CHAT_ID` | ID of the chat or channel that receives alerts. Requires `TELEGRAM_BOT_TOKEN`. |
| `DISCORD_WEBHOOK_URL` | Full HTTPS URL for the incoming webhook on `discord.com`. |
| `DISCORD_TOGGER_EMOJI` | Optional custom emoji markup for observations with photos. |
| `AZURE_TRANSLATOR_KEY` | Optional Azure Translator key for English translations in Discord. |
| `AZURE_TRANSLATOR_REGION` | Region such as `southeastasia` for regional or multi-service resources. Leave blank for a global single-service resource. |

Keep credentials in local configuration. Git ignores `.env` and `data/`.

The authenticated checklist API supplies observation comments, photo presence, and checklist duration. If it cannot provide a duration, alerts show the start time.

### Telegram

Create a bot with BotFather and give it permission to send messages to the target chat. For a channel, grant the bot permission to post messages. [Telegram bot tutorial](https://core.telegram.org/bots/tutorial)

### Discord

In the private server, make the target text channel visible to members and disable member posting. Under **Server Settings → Integrations → Webhooks**, create an incoming webhook for that channel and copy its URL to `.env`. Review sensitive and private locations before enabling a channel that reaches beyond the current alert audience. [Discord webhook documentation](https://docs.discord.com/developers/resources/webhook) · [eBird Sensitive Species guidance](https://support.ebird.org/en/support/solutions/articles/48000803210-sensitive-species-in-ebird)

Discord uses the observer’s eBird display name as the checklist link label. When eBird returns a species note, the full text appears as an italic quote below its observation. Long notes continue in another message with the same checklist link. To use the server’s `:togger:` emoji for observations with photos, set `DISCORD_TOGGER_EMOJI` to `<:togger:EMOJI_ID>` or `<a:togger:EMOJI_ID>` for an animated emoji. Replace `EMOJI_ID` with the actual numeric ID. A blank or malformed value uses 📷. [Discord custom emoji syntax](https://docs.discord.com/developers/reference#message-formatting)

Use the [synthetic smoke test](operations.md#discord-smoke-test) to verify a test-channel webhook separately from the cron job.

### Optional English translations

With `AZURE_TRANSLATOR_KEY` set, Discord alerts keep the original note and append a labelled English translation when available. The bot sends Azure only phrases containing at least two consecutive non-Latin letters. For example, in `Flying over 红树林` it sends only `红树林`. This skips Latin-script languages such as Malay. Leave the key blank to keep all notes out of Azure.

## Schedule with cron

From the repository root, run `uv run --locked --no-dev python -m src.main` for one cycle. Running it with configured credentials can send real alerts. The application writes both to stdout and to `data/ebird_alerts.log`.

For a standalone checkout, run `uv sync --locked --no-dev` once and point cron at the environment’s Python. This example runs every 15 minutes. For managed production, use the [production launcher](operations.md#install-the-production-launcher).

```cron
*/15 * * * * cd /path/to/ebird-alerts && .venv/bin/python -m src.main
```

To enable frequency-based sorting, place a CSV at `data/species_rarity.csv` with `species` and `frequency` columns. Lower frequencies sort first. Species missing from the CSV are treated as having frequency zero.
