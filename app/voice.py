"""Voice notes to text (Hindi, English, Hinglish) with Sarvam AI's speech-to-text.

Romanised output ("translit"), so spoken dish names match the menu as written. Used for WhatsApp voice notes and audio uploaded on the Data screen. In the app itself the
browser's own dictation (Web Speech API) fills the note box, which needs no key at all.
Sarvam's REST endpoint is for clips under about 30 seconds, which covers a kitchen note.
"""
import logging

import httpx

from . import config

log = logging.getLogger("annaledger.voice")
SARVAM_STT_URL = "https://api.sarvam.ai/speech-to-text"


class VoiceError(Exception):
    pass


def enabled() -> bool:
    return bool(config.SARVAM_API_KEY)


def transcribe(content: bytes, filename: str = "note.ogg", content_type: str = "audio/ogg", language: str = "unknown") -> str:
    """Text of the clip. `language` is a code like hi-IN or en-IN, or unknown to detect it."""
    if not enabled():
        raise VoiceError("voice notes need SARVAM_API_KEY; type or dictate the note in the app instead")
    if len(content) > 10 * 1024 * 1024:
        raise VoiceError("that recording is too long; keep notes under 30 seconds")
    try:
        r = httpx.post(SARVAM_STT_URL, headers={"api-subscription-key": config.SARVAM_API_KEY},
                       files={"file": (filename, content, content_type)},
                       data={"model": config.SARVAM_STT_MODEL, "language_code": language, "mode": "translit"},
                       timeout=config.HTTP_TIMEOUT * 3)
    except httpx.HTTPError as exc:
        raise VoiceError(f"could not reach the speech service: {exc}") from exc
    if r.status_code >= 300:
        raise VoiceError(f"speech service error {r.status_code}: {r.text[:200]}")
    text = (r.json() or {}).get("transcript", "").strip()
    if not text:
        raise VoiceError("couldn't hear anything in that recording")
    return text
