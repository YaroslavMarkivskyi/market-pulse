import json

import boto3
from botocore.config import Config

# Paces DynamoDB scan/write loops to match the table's provisioned capacity (1 RCU / 1 WCU)
DYNAMODB_REQUEST_INTERVAL_SECONDS = 1

# Multiple stream-triggered or concurrent invocations can write to the table at once, so
# retry generously (adaptive mode backs off based on observed throttling) instead of giving
# up after boto3's default handful of attempts.
DYNAMODB_RETRY_CONFIG = Config(retries={"max_attempts": 20, "mode": "adaptive"})

_ssm_client = boto3.client("ssm")
_lambda_client = boto3.client("lambda")


def get_secret(param_name: str) -> str:
    """Fetch a SecureString parameter value from SSM Parameter Store."""
    return _ssm_client.get_parameter(Name=param_name, WithDecryption=True)["Parameter"]["Value"]


def slugify(value: str) -> str:
    """Convert a name into a key-safe slug for use in a partition key (lowercase, hyphenated)."""
    return "-".join(value.strip().lower().split())


def notify_telegram(notifier_function_name: str, chat_id, text: str, parse_mode: str | None = None) -> None:
    """Fire-and-forget a Telegram message through the shared notifier lambda."""
    payload = {"chat_id": chat_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode

    _lambda_client.invoke(
        FunctionName=notifier_function_name,
        InvocationType="Event",
        Payload=json.dumps(payload),
    )
