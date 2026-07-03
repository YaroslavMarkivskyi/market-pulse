import json
import os
import re
import time
from datetime import datetime, timezone

import boto3
import feedparser
from bs4 import BeautifulSoup

# Config is read from the environment (12-factor: config in env, not in code)
RSS_URL = os.environ["DOU_RSS_URL"]
TABLE_NAME = os.environ["VACANCIES_TABLE"]
MAX_VACANCIES = int(os.environ.get("MAX_VACANCIES", "10"))
SOURCE = "dou"

# Paces requests to match the table's provisioned capacity (1 RCU / 1 WCU)
DYNAMODB_REQUEST_INTERVAL_SECONDS = 1

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(TABLE_NAME)


def extract_vacancy_id(url: str) -> str:
    """Extract the numeric vacancy ID from a DOU vacancy URL."""
    match = re.search(r"/vacancies/(\d+)/", url)
    return match.group(1) if match else url


def extract_company(title: str) -> str:
    """Extract the company name from a vacancy title ("... at Company")."""
    if " в " in title:
        return title.split(" в ")[-1].strip()
    return "Unknown"


def clean_description(html: str) -> str:
    """Strip HTML markup from the RSS description, keeping plain text."""
    soup = BeautifulSoup(html, "html.parser")
    return " ".join(soup.get_text().split())


def vacancy_exists(vacancy_id: str) -> bool:
    """Check whether a vacancy is already stored in DynamoDB."""
    response = table.get_item(
        Key={"PK": f"source#{SOURCE}", "SK": f"vacancy#{vacancy_id}"}
    )
    return "Item" in response


def save_vacancy(vacancy_id: str, title: str, company: str, url: str, raw_text: str) -> None:
    """Persist a new vacancy entity using single-table design."""
    table.put_item(
        Item={
            "PK": f"source#{SOURCE}",
            "SK": f"vacancy#{vacancy_id}",
            "title": title,
            "company": company,
            "url": url,
            "raw_text": raw_text,
            "status": "PENDING",  # Awaiting downstream LLM processing
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    )


def lambda_handler(event, context):
    print("Starting DOU scraper...")
    feed = feedparser.parse(RSS_URL)

    saved_count = 0

    for entry in feed.entries[:MAX_VACANCIES]:
        url = entry.link
        vacancy_id = extract_vacancy_id(url)
        title = entry.title
        company = extract_company(title)

        try:
            if vacancy_exists(vacancy_id):
                print(f"Vacancy {vacancy_id} already exists, skipping.")
                continue

            raw_text = clean_description(entry.description)
            if not raw_text:
                continue

            save_vacancy(vacancy_id, title, company, url, raw_text)
            print(f"Saved vacancy: {title}")
            saved_count += 1

        except Exception as exc:
            print(f"Error processing vacancy {vacancy_id}: {exc}")

        time.sleep(DYNAMODB_REQUEST_INTERVAL_SECONDS)

    return {
        "statusCode": 200,
        "body": json.dumps(f"Scraping finished. New vacancies saved: {saved_count}"),
    }
