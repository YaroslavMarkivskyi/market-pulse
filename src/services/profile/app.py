import json
import os

import boto3
from market_pulse_common import (
    LEVEL_EXPERT,
    LEVEL_LEARNING,
    SkillLevel,
    make_skill_entry,
    notify_telegram,
    slugify,
)

VACANCIES_TABLE = os.environ["VACANCIES_TABLE"]
USER_PK = os.environ["USER_PK"]
NOTIFIER_FUNCTION_NAME = os.environ["NOTIFIER_FUNCTION_NAME"]

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(VACANCIES_TABLE)

_PROFILE_KEY = {"PK": USER_PK, "SK": "PROFILE#current"}


def parse_skill_list(raw: str) -> set[str]:
    """Parse a bracketed, comma-separated skill list into a set of slugs."""
    raw = raw.strip().strip("[]")
    if not raw:
        return set()
    return {slugify(skill) for skill in raw.split(",") if skill.strip()}


def _ensure_matrix_exists() -> None:
    """Initialise competency_matrix to an empty map if the attribute is missing."""
    table.update_item(
        Key=_PROFILE_KEY,
        UpdateExpression="SET competency_matrix = if_not_exists(competency_matrix, :empty_map)",
        ExpressionAttributeValues={":empty_map": {}},
    )


def _write_skill_entries(skill_levels: dict[str, dict]) -> None:
    """Write one skill entry per slug in a single DynamoDB UpdateItem call."""
    if not skill_levels:
        return

    update_parts: list[str] = []
    expr_names: dict[str, str] = {}
    expr_values: dict[str, dict] = {}

    for i, (slug, entry) in enumerate(skill_levels.items()):
        name_key = f"#s{i}"
        val_key = f":e{i}"
        update_parts.append(f"competency_matrix.{name_key} = {val_key}")
        expr_names[name_key] = slug
        expr_values[val_key] = entry

    table.update_item(
        Key=_PROFILE_KEY,
        UpdateExpression="SET " + ", ".join(update_parts),
        ExpressionAttributeNames=expr_names,
        ExpressionAttributeValues=expr_values,
    )


def handle_set_profile(args: str) -> str:
    """Handle '/set_profile expert: [a, b] | learning: [c, d]'.

    All skills are stored at L1/unverified; true proficiency is assigned only
    by /learned (TPV interview). Verified skills are never silently downgraded.
    """
    all_slugs: set[str] = set()
    for part in args.split("|"):
        if ":" not in part:
            continue
        _, _, value = part.partition(":")
        all_slugs |= parse_skill_list(value)

    if not all_slugs:
        return "Не вдалося розпізнати команду. Формат: /set_profile expert: [python, aws] | learning: [langgraph]"

    response = table.get_item(Key=_PROFILE_KEY)
    item = response.get("Item") or {}
    matrix = item.get("competency_matrix") or {}

    verified_skipped: list[str] = []
    to_write: dict[str, dict] = {}
    for slug in all_slugs:
        if matrix.get(slug, {}).get("verified"):
            verified_skipped.append(slug)
        else:
            to_write[slug] = make_skill_entry(LEVEL_LEARNING)

    if not to_write:
        skipped_str = ", ".join(sorted(verified_skipped))
        return f"ℹ️ Усі вказані навички вже верифіковані, їх рівень залишено без змін: {skipped_str}."

    _ensure_matrix_exists()
    _write_skill_entries(to_write)

    if verified_skipped:
        skipped_str = ", ".join(sorted(verified_skipped))
        return f"✅ Профіль оновлено.\nℹ️ Верифіковані навички залишено без змін: {skipped_str}."
    return "✅ Профіль успішно оновлено."


def handle_learned(skill_name: str) -> str:
    """Handle '/learned <skill>' — mark a skill as expert (L5)."""
    slug = slugify(skill_name)
    if not slug:
        return "Вкажи назву навички: /learned langgraph"

    _ensure_matrix_exists()
    _write_skill_entries({slug: make_skill_entry(LEVEL_EXPERT)})
    return f"🎉 Вітаю! Навичку '{slug}' перенесено до експертної зони."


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

    verified: list[tuple[str, str]] = []
    unverified: list[tuple[str, str]] = []

    for slug, entry in sorted(matrix.items()):
        if not isinstance(entry, dict):
            entry = {}
        level = entry.get("level") or SkillLevel.L1.value
        if bool(entry.get("verified", False)):
            verified.append((slug, level))
        else:
            unverified.append((slug, level))

    def _render_section(items: list[tuple[str, str]]) -> str:
        return "\n".join(f"  • {slug} — {level}" for slug, level in items) if items else "—"

    return (
        "👤 Твій профіль:\n\n"
        f"✅ Верифіковані навички:\n{_render_section(verified)}\n\n"
        f"📝 Самостійно вказані:\n{_render_section(unverified)}"
    )


def lambda_handler(event: dict, context: object) -> dict:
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
