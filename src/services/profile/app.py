import json
import os

import boto3
from market_pulse_common import notify_telegram, slugify

VACANCIES_TABLE = os.environ["VACANCIES_TABLE"]
USER_PK = os.environ["USER_PK"]
NOTIFIER_FUNCTION_NAME = os.environ["NOTIFIER_FUNCTION_NAME"]

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(VACANCIES_TABLE)


def parse_skill_list(raw: str) -> set[str]:
    """Parse a bracketed, comma-separated skill list into a set of slugs."""
    raw = raw.strip().strip("[]")
    if not raw:
        return set()
    return {slugify(skill) for skill in raw.split(",") if skill.strip()}


def handle_set_profile(args: str) -> str:
    """Handle '/set_profile expert: [a, b] | learning: [c, d]'."""
    sections = {}
    for part in args.split("|"):
        if ":" not in part:
            continue
        key, _, value = part.partition(":")
        sections[key.strip().lower()] = parse_skill_list(value)

    update_expression_parts = []
    expression_values = {}
    if "expert" in sections:
        update_expression_parts.append("competency_matrix.expert = :expert")
        expression_values[":expert"] = sections["expert"]
    if "learning" in sections:
        update_expression_parts.append("competency_matrix.learning = :learning")
        expression_values[":learning"] = sections["learning"]

    if not update_expression_parts:
        return "Не вдалося розпізнати команду. Формат: /set_profile expert: [python, aws] | learning: [langgraph]"

    table.update_item(
        Key={"PK": USER_PK, "SK": "PROFILE#current"},
        UpdateExpression="SET competency_matrix = if_not_exists(competency_matrix, :empty_map)",
        ExpressionAttributeValues={":empty_map": {}},
    )
    table.update_item(
        Key={"PK": USER_PK, "SK": "PROFILE#current"},
        UpdateExpression="SET " + ", ".join(update_expression_parts),
        ExpressionAttributeValues=expression_values,
    )
    return "✅ Профіль успішно оновлено."


def handle_profile() -> str:
    """Handle '/profile' — display current competency profile."""
    response = table.get_item(Key={"PK": USER_PK, "SK": "PROFILE#current"})
    item = response.get("Item")

    if not item:
        return (
            "Профіль ще не налаштовано.\n"
            "Щоб задати навички: /set_profile expert: [python, aws] | learning: [langgraph]"
        )

    matrix = item.get("competency_matrix") or {}
    expert = sorted(matrix.get("expert") or set())
    learning = sorted(matrix.get("learning") or set())

    expert_str = ", ".join(expert) if expert else "—"
    learning_str = ", ".join(learning) if learning else "—"

    return f"👤 Твій профіль:\n\n🏆 Expert: {expert_str}\n📚 Learning: {learning_str}"


def handle_learned(skill_name: str) -> str:
    """Handle '/learned <skill>' — move a skill from learning to expert."""
    slug = slugify(skill_name)
    if not slug:
        return "Вкажи назву навички: /learned langgraph"

    table.update_item(
        Key={"PK": USER_PK, "SK": "PROFILE#current"},
        UpdateExpression="SET competency_matrix = if_not_exists(competency_matrix, :empty_map)",
        ExpressionAttributeValues={":empty_map": {}},
    )
    table.update_item(
        Key={"PK": USER_PK, "SK": "PROFILE#current"},
        UpdateExpression="ADD competency_matrix.expert :skill DELETE competency_matrix.learning :skill",
        ExpressionAttributeValues={":skill": {slug}},
    )
    return f"🎉 Вітаю! Навичку '{slug}' перенесено до експертної зони."


def lambda_handler(event, context):
    """Expected event: {"chat_id": int, "command": str, "args": str}"""
    chat_id = event["chat_id"]
    command = event["command"]
    args = event.get("args", "")

    if command == "set_profile":
        reply = handle_set_profile(args)
    elif command == "learned":
        reply = handle_learned(args)
    elif command == "profile":
        reply = handle_profile()
    else:
        reply = f"Невідома команда для профілю: /{command}"

    notify_telegram(NOTIFIER_FUNCTION_NAME, chat_id, reply)
    return {"statusCode": 200, "body": json.dumps("Processed")}
