import json
import os
import re

import boto3
from market_pulse_common import get_secret

USER_PK = os.environ["USER_PK"]
TELEGRAM_WEBHOOK_SECRET_PARAM = os.environ["TELEGRAM_WEBHOOK_SECRET_PARAM"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
PROFILE_COMMANDS_FUNCTION_NAME = os.environ["PROFILE_COMMANDS_FUNCTION_NAME"]
TPV_INTERVIEW_FUNCTION_NAME = os.environ["TPV_INTERVIEW_FUNCTION_NAME"]

# Maps a Telegram command name to the domain (service) lambda that handles it.
# Add a new entry here (and a new Lambda) whenever a new feature domain is introduced,
# without touching the routing/validation logic below.
COMMAND_ROUTES = {
    "set_profile": PROFILE_COMMANDS_FUNCTION_NAME,
    "profile": PROFILE_COMMANDS_FUNCTION_NAME,
    "learned": TPV_INTERVIEW_FUNCTION_NAME,
}

lambda_client = boto3.client("lambda")

telegram_webhook_secret = get_secret(TELEGRAM_WEBHOOK_SECRET_PARAM)


def parse_command(text: str) -> tuple[str, str] | None:
    match = re.match(r"/(\w+)\s*(.*)", text.strip(), re.DOTALL)
    if not match:
        return None
    return match.group(1), match.group(2)


def dispatch(chat_id: int, command: str, args: str) -> bool:
    """Fire-and-forget the command to its domain lambda. Returns False if unrouted."""
    function_name = COMMAND_ROUTES.get(command)
    if function_name is None:
        return False

    lambda_client.invoke(
        FunctionName=function_name,
        InvocationType="Event",
        Payload=json.dumps({"chat_id": chat_id, "command": command, "args": args}),
    )
    return True


def lambda_handler(event, context):
    headers = event.get("headers", {}) or {}
    provided_secret = headers.get("x-telegram-bot-api-secret-token")
    if provided_secret != telegram_webhook_secret:
        print("Rejected request with invalid or missing secret token")
        return {"statusCode": 403, "body": json.dumps("Forbidden")}

    body = json.loads(event.get("body") or "{}")
    message = body.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    text = message.get("text", "")

    if chat_id is None or str(chat_id) != TELEGRAM_CHAT_ID:
        print(f"Ignored message from unauthorized chat_id={chat_id}")
        return {"statusCode": 200, "body": json.dumps("Ignored")}

    if not text.startswith("/"):
        # Forward plain text to the TPV interview handler — it will ignore the message
        # if there is no active session for this user.
        lambda_client.invoke(
            FunctionName=TPV_INTERVIEW_FUNCTION_NAME,
            InvocationType="Event",
            Payload=json.dumps({"chat_id": chat_id, "text": text}),
        )
        return {"statusCode": 200, "body": json.dumps("OK")}

    parsed = parse_command(text)
    if parsed is None:
        return {"statusCode": 200, "body": json.dumps("Not a command")}

    command, args = parsed
    routed = dispatch(chat_id, command, args)
    if not routed:
        print(f"No route for command: /{command}")

    return {"statusCode": 200, "body": json.dumps("OK")}
