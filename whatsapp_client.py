"""WhatsApp Cloud API sender for the notification function app.

Two send modes:
1. send_whatsapp()         — free-form text (test endpoint only)
2. send_whatsapp_template() — pre-approved template (production reminders)

This app only SENDS; inbound /webhook handling stays in the main app.
"""
import logging
import os
import re
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID", "")
ACCESS_TOKEN    = os.getenv("ACCESS_TOKEN", "")
GRAPH_API_URL   = f"https://graph.facebook.com/v20.0/{PHONE_NUMBER_ID}/messages"

_HEADERS = {"Authorization": f"Bearer {ACCESS_TOKEN}"}


def _check_config() -> bool:
    if not PHONE_NUMBER_ID or not ACCESS_TOKEN:
        logger.error("PHONE_NUMBER_ID / ACCESS_TOKEN not configured")
        return False
    return True


@dataclass
class SendResult:
    ok: bool
    wamid: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = False

    def __bool__(self) -> bool:
        return self.ok


# Meta error codes worth retrying (rate limit / transient server side).
_RETRYABLE_CODES = {"130429", "131056", "131016", "131000", "2"}


def _post_detailed(payload: dict) -> SendResult:
    """Send a payload to the Graph API and return the full outcome."""
    if not _check_config():
        return SendResult(False, error_code="NOT_CONFIGURED",
                          error_message="PHONE_NUMBER_ID / ACCESS_TOKEN not configured")
    try:
        response = httpx.post(GRAPH_API_URL, headers=_HEADERS, json=payload, timeout=10.0)
    except Exception as exc:
        logger.error("WhatsApp API error: %s", exc)
        return SendResult(False, error_code="NETWORK", error_message=str(exc)[:500],
                          retryable=True)

    try:
        body = response.json()
    except Exception:
        body = {}

    if response.status_code != 200:
        err = body.get("error", {}) if isinstance(body, dict) else {}
        code = str(err.get("code", response.status_code))
        logger.error("WhatsApp API failed (%s): %s", response.status_code, response.text)
        return SendResult(
            False, error_code=code,
            error_message=(err.get("message") or response.text)[:500],
            retryable=response.status_code >= 500 or code in _RETRYABLE_CODES,
        )

    messages = body.get("messages") if isinstance(body, dict) else None
    if messages:
        logger.info("WhatsApp accepted: %s", body)
        return SendResult(True, wamid=messages[0].get("id"))
    logger.warning("WhatsApp 200 but no message id in body: %s", body)
    return SendResult(True)


def _post(payload: dict) -> bool:
    """Send a payload to the Graph API. Returns True on HTTP 200."""
    return _post_detailed(payload).ok


# -----------------------------------------------------------------------
# Free-form text (test endpoint only — won't work outside 24h window)
# -----------------------------------------------------------------------

def _to_whatsapp_markdown(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)


def send_whatsapp(to_number: str, text: str) -> bool:
    """Send a free-form WhatsApp text message."""
    return _post({
        "messaging_product": "whatsapp",
        "recipient_type":    "individual",
        "to":                to_number,
        "type":              "text",
        "text":              {"body": _to_whatsapp_markdown(text), "preview_url": False},
    })


# -----------------------------------------------------------------------
# Template messages (production reminders — works outside 24h window)
# -----------------------------------------------------------------------

def _template_payload(to_number: str, template_name: str,
                      language_code: str, parameters: list[str]) -> dict:
    return {
        "messaging_product": "whatsapp",
        "recipient_type":    "individual",
        "to":                to_number,
        "type":              "template",
        "template": {
            "name": template_name,
            "language": {"code": language_code},
            "components": [{
                "type":       "body",
                "parameters": [{"type": "text", "text": v} for v in parameters],
            }],
        },
    }


def send_template_detailed(to_number: str, template_name: str,
                           language_code: str, parameters: list[str]) -> SendResult:
    """Send a pre-approved template; returns wamid / error details."""
    return _post_detailed(_template_payload(to_number, template_name, language_code, parameters))


def send_whatsapp_template(to_number: str, template_name: str,
                           language_code: str, parameters: list[str]) -> bool:
    """Send a pre-approved WhatsApp template message. Returns True on success.

    parameters: ordered list of template variable values
                ["Ramadevi", "Dr. Smith", "ORTHOPAEDICS", "10 Sep 2026", "10:30 AM"]
    """
    return send_template_detailed(to_number, template_name, language_code, parameters).ok
