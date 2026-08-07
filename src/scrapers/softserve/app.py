import json
import os
import re
import time
from datetime import datetime, timezone
from html import unescape
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

import boto3
from bs4 import BeautifulSoup, Tag
from market_pulse_common import DYNAMODB_REQUEST_INTERVAL_SECONDS

TABLE_NAME = os.environ["VACANCIES_TABLE"]
BASE_URL = os.environ.get(
    "SOFTSERVE_VACANCIES_URL", "https://career.softserveinc.com/en-us/vacancies"
)
MAX_PAGES = int(os.environ.get("MAX_PAGES", "21"))
SOURCE = "softserve"

PYTHON_RE = re.compile(r"\bpython\b", re.IGNORECASE)

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(TABLE_NAME)


def normalize_text(value: str) -> str:
    return " ".join(unescape(value).split())


def vacancy_url(page_number: int) -> str:
    if page_number <= 1:
        return BASE_URL.rstrip("/")
    return f"{BASE_URL.rstrip('/')}/page-{page_number}"


def fetch_html(url: str) -> str:
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 MarketPulse/1.0"})
    with urlopen(request, timeout=30) as response:
        encoding = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(encoding, errors="replace")


def extract_vacancy_key(url: str) -> str:
    path = urlparse(url).path.rstrip("/")
    return path.rsplit("/", 1)[-1]


def is_vacancy_href(href: str) -> bool:
    if not href:
        return False

    path = urlparse(urljoin(BASE_URL, href)).path.rstrip("/")
    if not path.startswith("/en-us/vacancies/"):
        return False

    vacancy_key = path.rsplit("/", 1)[-1]
    return vacancy_key not in {"", "vacancies"} and not vacancy_key.startswith("page-")


def parse_listing_cards(html: str) -> list[dict[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    cards: list[dict[str, str]] = []
    seen_keys: set[str] = set()

    for link in soup.find_all("a", href=True):
        href = link["href"]
        if not is_vacancy_href(href):
            continue

        vacancy_url_value = urljoin(BASE_URL, href)
        vacancy_key = extract_vacancy_key(vacancy_url_value)
        if vacancy_key in seen_keys:
            continue

        title_tag = link.find("h2")
        title = normalize_text(
            title_tag.get_text(" ", strip=True) if title_tag else link.get_text(" ", strip=True)
        )
        if not title:
            continue

        cards.append({"title": title, "url": vacancy_url_value, "key": vacancy_key})
        seen_keys.add(vacancy_key)

    return cards


def collect_section_lines(start_heading: Tag, stop_headings: set[str]) -> list[str]:
    lines: list[str] = []

    for sibling in start_heading.next_siblings:
        if isinstance(sibling, Tag):
            heading_text = normalize_text(sibling.get_text(" ", strip=True))
            if sibling.name in {"h1", "h2", "h3"} and heading_text.upper() in stop_headings:
                break

            if sibling.name in {"ul", "ol"}:
                for item in sibling.find_all("li", recursive=False):
                    item_text = normalize_text(item.get_text(" ", strip=True))
                    if item_text:
                        lines.append(item_text)
                continue

            text = normalize_text(sibling.get_text(" ", strip=True))
            if text:
                lines.append(text)

    return lines


def find_heading(soup: BeautifulSoup, heading_text: str) -> Tag | None:
    normalized_heading = heading_text.upper()
    for heading in soup.find_all(["h1", "h2", "h3"]):
        if normalize_text(heading.get_text(" ", strip=True)).upper() == normalized_heading:
            return heading
    return None


def build_raw_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    lines: list[str] = []

    title = soup.find("h1")
    if title:
        title_text = normalize_text(title.get_text(" ", strip=True))
        if title_text:
            lines.append(title_text)

    for heading_name, stop_headings in (
        ("ABOUT THE ROLE", {"RESPONSIBILITIES"}),
        ("RESPONSIBILITIES", {"REQUIREMENTS"}),
        ("REQUIREMENTS", {"ROLE SUMMARY"}),
        ("ROLE SUMMARY", {"APPLY NOW"}),
    ):
        heading = find_heading(soup, heading_name)
        if not heading:
            continue

        section_lines = collect_section_lines(heading, stop_headings)
        if section_lines:
            lines.append(heading_name)
            lines.extend(section_lines)

    return "\n".join(lines)


def vacancy_exists(vacancy_key: str) -> bool:
    response = table.get_item(Key={"PK": f"source#{SOURCE}", "SK": f"vacancy#{vacancy_key}"})
    return "Item" in response


def save_vacancy(vacancy_key: str, title: str, url: str, raw_text: str) -> None:
    table.put_item(
        Item={
            "PK": f"source#{SOURCE}",
            "SK": f"vacancy#{vacancy_key}",
            "source": SOURCE,
            "title": title,
            "url": url,
            "raw_text": raw_text,
            "status": "PENDING",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    )


def should_keep_vacancy(title: str, raw_text: str) -> bool:
    return bool(PYTHON_RE.search(title) or PYTHON_RE.search(raw_text))


def lambda_handler(event, context):
    print("Starting SoftServe scraper...")

    saved_count = 0
    seen_keys: set[str] = set()

    for page_number in range(1, MAX_PAGES + 1):
        listing_url = vacancy_url(page_number)

        try:
            html = fetch_html(listing_url)
        except Exception as exc:
            print(f"Error fetching listing page {page_number}: {exc}")
            continue

        cards = parse_listing_cards(html)
        if not cards:
            print(f"No vacancies found on page {page_number}, stopping pagination.")
            break

        new_cards = [card for card in cards if card["key"] not in seen_keys]
        if not new_cards:
            print(f"No new vacancies on page {page_number}, continuing to the next page.")
            continue

        for card in new_cards:
            seen_keys.add(card["key"])

            try:
                if vacancy_exists(card["key"]):
                    print(f"Vacancy {card['key']} already exists, skipping.")
                    continue

                detail_html = fetch_html(card["url"])
                raw_text = build_raw_text(detail_html)
                if not should_keep_vacancy(card["title"], raw_text):
                    continue

                save_vacancy(card["key"], card["title"], card["url"], raw_text)
                print(f"Saved vacancy: {card['title']}")
                saved_count += 1

            except Exception as exc:
                print(f"Error processing vacancy {card['key']}: {exc}")

            time.sleep(DYNAMODB_REQUEST_INTERVAL_SECONDS)

    return {
        "statusCode": 200,
        "body": json.dumps(f"Scraping finished. New vacancies saved: {saved_count}"),
    }