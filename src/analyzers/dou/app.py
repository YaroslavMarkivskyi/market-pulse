import json
import os
import time
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.config import Config
from openai import OpenAI
from pydantic import BaseModel, Field

# Multiple stream-triggered invocations can write to the table concurrently, so retry
# generously (adaptive mode backs off based on observed throttling) instead of giving
# up after boto3's default handful of attempts.
DYNAMODB_RETRY_CONFIG = Config(retries={"max_attempts": 20, "mode": "adaptive"})

# Paces requests to match the table's provisioned capacity (1 RCU / 1 WCU)
DYNAMODB_REQUEST_INTERVAL_SECONDS = 1

# Config is read from the environment (12-factor: config in env, not in code)
VACANCIES_TABLE = os.environ["VACANCIES_TABLE"]
OPENAI_API_KEY_PARAM = os.environ["OPENAI_API_KEY_PARAM"]
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")

SYSTEM_INSTRUCTION = (
    "You are a technical recruiter assistant extracting structured data from a job vacancy "
    "description. Only report facts explicitly present in the text.\n\n"
    "Extract two separate lists:\n"
    "1. skills: concrete technologies, tools, languages, frameworks, protocols, and platforms. "
    "One specific technology per item — never bundle several technologies into one string. "
    "If the text lists several tools together (in parentheses, or separated by commas/slashes, "
    "e.g. 'CI/CD (Jenkins, GitHub Actions)' or 'Git (GitHub, GitLab, Bitbucket)'), split them into "
    "separate items ('Jenkins', 'GitHub Actions', 'Git', 'GitHub', 'GitLab', 'Bitbucket'). Strip "
    "version numbers and qualifiers (e.g. 'Python 3.10+' -> 'Python'). Use the canonical product "
    "name, translated to English if the source text is in another language.\n"
    "2. architecture_patterns: architectural approaches and design patterns (e.g. Microservices, "
    "Event-Driven Architecture, CQRS, DDD, Multi-tenant, Event Sourcing). Do not put these in skills.\n\n"
    "Exclude entirely from both lists: soft skills (communication, mentoring, leadership), generic "
    "responsibilities or full sentences (e.g. 'writing test cases', 'using Jira for tracking'), and "
    "vague non-technical phrases."
)

dynamodb = boto3.resource("dynamodb", config=DYNAMODB_RETRY_CONFIG)
table = dynamodb.Table(VACANCIES_TABLE)
deserializer = TypeDeserializer()

ssm_client = boto3.client("ssm")
openai_api_key = ssm_client.get_parameter(Name=OPENAI_API_KEY_PARAM, WithDecryption=True)[
    "Parameter"
]["Value"]
openai_client = OpenAI(api_key=openai_api_key)


class VacancyAnalysis(BaseModel):
    skills: list[str] = Field(
        description="Concrete technologies, tools, languages, frameworks, and protocols"
    )
    architecture_patterns: list[str] = Field(
        description="Architectural approaches and design patterns, e.g. Microservices, DDD, CQRS"
    )
    seniority: str = Field(description="Position seniority level, e.g. Junior, Middle, Senior, Lead")
    english_level: str = Field(
        description="Required English level, e.g. A2, B1, B2, C1, or 'Not specified'"
    )


def slugify(value: str) -> str:
    """Convert a skill name into a key-safe slug for use in a partition key."""
    return "-".join(value.strip().lower().split())


def deserialize_image(image: dict) -> dict:
    """Convert a DynamoDB stream NewImage into a plain Python dict."""
    return {key: deserializer.deserialize(value) for key, value in image.items()}


def analyze_vacancy(raw_text: str) -> VacancyAnalysis:
    """Ask the LLM to extract structured data from the vacancy description."""
    completion = openai_client.chat.completions.parse(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_INSTRUCTION},
            {"role": "user", "content": raw_text},
        ],
        response_format=VacancyAnalysis,
    )
    return completion.choices[0].message.parsed


def dedupe_by_slug(values: list[str]) -> dict[str, str]:
    """Map slug -> one display name, deduping case/spacing variants of the same tag."""
    return {slugify(value): value for value in values}


def write_tag_entities(
    batch, prefix: str, tags_by_slug: dict[str, str], sk: str, title: str, company: str, url: str, created_at: str
) -> None:
    """Write one lookup entity per tag (skill or architecture pattern)."""
    for slug in tags_by_slug:
        batch.put_item(
            Item={
                "PK": f"{prefix}#{slug}",
                "SK": sk,
                "title": title,
                "company": company,
                "url": url,
                "created_at": created_at,
            }
        )


def save_analysis(
    pk: str, sk: str, title: str, company: str, url: str, analysis: VacancyAnalysis
) -> None:
    """Create skill/architecture entities for fast lookups, then mark the vacancy as processed.

    Tag entities are written first: if this step fails partway, the vacancy stays
    PENDING and the stream retry will redo the whole analysis, instead of silently
    skipping a vacancy whose tag mapping never got written.
    """
    skills_by_slug = dedupe_by_slug(analysis.skills)
    patterns_by_slug = dedupe_by_slug(analysis.architecture_patterns)
    created_at = datetime.now(timezone.utc).isoformat()

    with table.batch_writer() as batch:
        write_tag_entities(batch, "skill", skills_by_slug, sk, title, company, url, created_at)
        write_tag_entities(
            batch, "architecture", patterns_by_slug, sk, title, company, url, created_at
        )

    table.update_item(
        Key={"PK": pk, "SK": sk},
        UpdateExpression=(
            "SET #status = :status, skills = :skills, architecture_patterns = :patterns, "
            "seniority = :seniority, english_level = :english_level"
        ),
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":status": "PROCESSED",
            ":skills": sorted(skills_by_slug.values()),
            ":patterns": sorted(patterns_by_slug.values()),
            ":seniority": analysis.seniority,
            ":english_level": analysis.english_level,
        },
    )


def lambda_handler(event, context):
    for record in event["Records"]:
        if record.get("eventName") != "INSERT":
            continue

        image = deserialize_image(record["dynamodb"]["NewImage"])
        if image.get("status") != "PENDING":
            continue

        pk, sk = image["PK"], image["SK"]

        try:
            analysis = analyze_vacancy(image["raw_text"])
            save_analysis(pk, sk, image["title"], image["company"], image["url"], analysis)
            print(f"Analyzed vacancy: {image['title']}")
        except Exception as exc:
            print(f"Error analyzing vacancy {sk}: {exc}")

        time.sleep(DYNAMODB_REQUEST_INTERVAL_SECONDS)

    return {"statusCode": 200, "body": json.dumps("Analysis batch processed")}
