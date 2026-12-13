"""Best-effort English translations for Discord observation comments."""

import logging
import unicodedata
from html import unescape
from itertools import groupby, pairwise

import requests

logger = logging.getLogger(__name__)
_TRANSLATE_URL = "https://api.cognitive.microsofttranslator.com/translate"


def _latin_letter(char):
    return char.isalpha() and "LATIN" in unicodedata.name(char, "")


def _phrases(comment):
    # Azure can classify a whole mixed comment like "Flying over 红树林" as English.
    for latin, chars in groupby(comment, _latin_letter):
        if latin:
            continue
        phrase = "".join(chars).strip()
        if any(a.isalpha() and b.isalpha() for a, b in pairwise(phrase)):
            yield phrase


def _translate(phrases, key, region):
    headers = {"Ocp-Apim-Subscription-Key": key}
    if region:
        headers["Ocp-Apim-Subscription-Region"] = region
    try:
        response = requests.post(
            _TRANSLATE_URL, params={"api-version": "3.0", "to": "en"},
            headers=headers, json=[{"Text": phrase} for phrase in phrases],
            timeout=5, allow_redirects=False,
        )
        if response.status_code != 200:
            logger.warning("Azure Translator returned HTTP %s", response.status_code)
            return {}
        results = response.json()
    except (requests.RequestException, ValueError) as error:
        logger.warning("Azure translation failed (%s)", type(error).__name__)
        return {}

    if not isinstance(results, list) or len(results) != len(phrases):
        logger.warning("Unexpected Azure translation response")
        return {}
    translations = {}
    for phrase, result in zip(phrases, results):
        match result:
            case {
                "detectedLanguage": {"language": str(language)},
                "translations": [{"to": "en", "text": str(text)}],
            }:
                text = text.strip()
                if language != "en" and text and text != phrase:
                    translations[phrase] = text
    return translations


def translate_comments(species, key, region):
    """Attach translations to this Discord job before its payloads are saved."""
    pending = []
    for alert in species:
        for obs in alert["observations"]:
            comment = unescape(obs.get("comment") or "")
            if comment.isascii():
                continue
            phrases = list(_phrases(comment))
            if phrases:
                pending.append((obs, comment, phrases))

    # Bound enrichment to one request within Azure's text and array limits.
    batch = {}
    remaining = 50_000
    for _, _, phrases in pending:
        for phrase in phrases:
            if phrase not in batch and len(batch) < 1000 and len(phrase) <= remaining:
                batch[phrase] = None
                remaining -= len(phrase)
    if not batch:
        return

    translations = _translate(batch, key, region)
    for obs, comment, phrases in pending:
        if not all(phrase in translations for phrase in phrases):
            continue
        parts = []
        start = 0
        for phrase in phrases:
            index = comment.index(phrase, start)
            parts.extend((comment[start:index], translations[phrase]))
            start = index + len(phrase)
        obs["translation"] = "".join(parts) + comment[start:]
