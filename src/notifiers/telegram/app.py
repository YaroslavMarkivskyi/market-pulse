import json
import os
import urllib.error
import urllib.request

from market_pulse_common import get_secret

TELEGRAM_BOT_TOKEN_PARAM = os.environ["TELEGRAM_BOT_TOKEN_PARAM"]

telegram_bot_token = get_secret(TELEGRAM_BOT_TOKEN_PARAM)


def lambda_handler(event, context):
    """Single point of contact with the Telegram Bot API.

    Expected event: {"chat_id": int|str, "text": str, "parse_mode": str (optional),
    "message_thread_id": int (optional, topic id in a forum supergroup)}
    """
    chat_id = event["chat_id"]
    text = event["text"]
    parse_mode = event.get("parse_mode")

    payload = {"chat_id": chat_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    message_thread_id = event.get("message_thread_id")
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id

    request = urllib.request.Request(
        f"https://api.telegram.org/bot{telegram_bot_token}/sendMessage",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Telegram API error {exc.code}: {exc.read().decode()}") from exc

    return {"statusCode": 200, "body": json.dumps("Message sent")}
