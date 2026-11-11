"""Tests for DailyDouVacancyDigestFunction (reporters/dou_daily)."""

import sys
import types
from unittest.mock import MagicMock, call, patch

import pytest

# ---------------------------------------------------------------------------
# Stub out AWS SDK and zoneinfo so the module can be imported without credentials
# ---------------------------------------------------------------------------
_boto3_stub = types.ModuleType("boto3")
_boto3_stub.client = MagicMock(return_value=MagicMock())
_boto3_stub.resource = MagicMock(return_value=MagicMock())
_botocore_stub = types.ModuleType("botocore")
_botocore_config_stub = types.ModuleType("botocore.config")
_botocore_config_stub.Config = MagicMock()
_boto3_dynamodb_conditions_stub = types.ModuleType("boto3.dynamodb.conditions")
_boto3_dynamodb_conditions_stub.Attr = MagicMock()
_boto3_dynamodb_conditions_stub.Key = MagicMock()
_boto3_dynamodb_stub = types.ModuleType("boto3.dynamodb")
sys.modules.setdefault("boto3", _boto3_stub)
sys.modules.setdefault("botocore", _botocore_stub)
sys.modules.setdefault("botocore.config", _botocore_config_stub)
sys.modules.setdefault("boto3.dynamodb", _boto3_dynamodb_stub)
sys.modules.setdefault("boto3.dynamodb.conditions", _boto3_dynamodb_conditions_stub)

sys.path.insert(0, "layers/common")


@pytest.fixture()
def digest_app(monkeypatch: pytest.MonkeyPatch):
    """Import src/reporters/dou_daily/app with AWS calls stubbed out."""
    import importlib

    sys.path.insert(0, "src/reporters/dou_daily")

    monkeypatch.setenv("VACANCIES_TABLE", "test-table")
    monkeypatch.setenv("TELEGRAM_GROUP_CHAT_ID", "-100123")
    monkeypatch.setenv("TELEGRAM_GROUP_THREAD_ID", "7")
    monkeypatch.setenv("NOTIFIER_FUNCTION_NAME", "notifier")

    mock_table = MagicMock()
    mock_resource = MagicMock()
    mock_resource.Table.return_value = mock_table
    _boto3_stub.resource = MagicMock(return_value=mock_resource)

    sys.modules.pop("app", None)
    import app as daily_digest_module  # noqa: PLC0415

    importlib.reload(daily_digest_module)
    daily_digest_module.table = mock_table
    return daily_digest_module, mock_table


# ---------------------------------------------------------------------------
# build_summary
# ---------------------------------------------------------------------------


class TestBuildSummary:
    def test_processed_vacancy_with_all_fields(self, digest_app) -> None:
        module, _ = digest_app
        vacancy = {
            "status": "PROCESSED",
            "seniority": "Middle",
            "english_level": "B2",
            "skills": ["Python", "FastAPI", "PostgreSQL", "Docker", "Redis", "Kubernetes"],
        }
        summary = module.build_summary(vacancy)
        assert "Middle" in summary
        assert "English B2" in summary
        assert "Python" in summary
        # Only first 5 skills should appear
        assert "Kubernetes" not in summary

    def test_processed_vacancy_not_specified_english_omitted(self, digest_app) -> None:
        module, _ = digest_app
        vacancy = {
            "status": "PROCESSED",
            "seniority": "Senior",
            "english_level": "Not specified",
            "skills": ["Go"],
        }
        summary = module.build_summary(vacancy)
        assert "English" not in summary
        assert "Senior" in summary

    def test_processed_vacancy_no_skills_shows_fallback(self, digest_app) -> None:
        module, _ = digest_app
        vacancy = {"status": "PROCESSED", "seniority": "", "english_level": "", "skills": []}
        summary = module.build_summary(vacancy)
        assert "деталі відсутні" in summary

    def test_pending_vacancy_shows_pending_label(self, digest_app) -> None:
        module, _ = digest_app
        vacancy = {"status": "PENDING", "title": "Some Job", "url": "https://example.com"}
        summary = module.build_summary(vacancy)
        assert "аналіз очікується" in summary

    def test_missing_status_treated_as_pending(self, digest_app) -> None:
        module, _ = digest_app
        vacancy = {"title": "Some Job"}
        summary = module.build_summary(vacancy)
        assert "аналіз очікується" in summary


# ---------------------------------------------------------------------------
# format_entry — URL sanitization (STR-190)
# ---------------------------------------------------------------------------


class TestFormatEntryUrl:
    def test_tracking_query_string_stripped(self, digest_app) -> None:
        module, _ = digest_app
        vacancy = {
            "status": "PROCESSED",
            "title": "Python Developer",
            "url": "https://jobs.dou.ua/companies/acme/vacancies/1/?utm_source=jobsrss",
            "seniority": "Middle",
            "english_level": "",
            "skills": [],
        }
        entry = module.format_entry(1, vacancy)
        assert "utm_source" not in entry
        assert entry.endswith("https://jobs.dou.ua/companies/acme/vacancies/1/")

    def test_odd_vacancy_count_no_longer_leaves_unmatched_underscore(self, digest_app) -> None:
        """Regression: an odd number of raw ?utm_source=... URLs in one message left an
        unmatched '_' for Telegram's legacy Markdown parser, causing sendMessage to fail
        with 'can't parse entities' and the whole digest to silently never arrive."""
        module, _ = digest_app
        vacancies = [
            {
                "status": "PROCESSED",
                "title": f"Job {i}",
                "url": f"https://jobs.dou.ua/companies/acme/vacancies/{i}/?utm_source=jobsrss",
                "seniority": "Middle",
                "english_level": "",
                "skills": [],
            }
            for i in range(7)  # odd count — used to trigger the bug
        ]
        messages = module.build_messages(vacancies, "21.08.2026")
        underscore_count = sum(msg.count("_") for msg in messages)
        assert underscore_count % 2 == 0


# ---------------------------------------------------------------------------
# build_messages — splitting logic
# ---------------------------------------------------------------------------


class TestBuildMessages:
    def test_single_vacancy_fits_in_one_message(self, digest_app) -> None:
        module, _ = digest_app
        vacancies = [{"status": "PROCESSED", "title": "Dev Job", "url": "https://dou.ua/1",
                      "seniority": "Middle", "english_level": "B1", "skills": ["Python"]}]
        messages = module.build_messages(vacancies, "01.01.2026")
        assert len(messages) == 1
        assert "Dev Job" in messages[0]

    def test_message_split_when_exceeds_4096_chars(self, digest_app) -> None:
        module, _ = digest_app
        # Create a vacancy whose entry is large enough to force a split
        long_skill = "A" * 200
        vacancies = [
            {"status": "PROCESSED", "title": f"Job {i}", "url": f"https://dou.ua/{i}",
             "seniority": "Senior", "english_level": "C1", "skills": [long_skill]}
            for i in range(25)
        ]
        messages = module.build_messages(vacancies, "01.01.2026")
        assert len(messages) > 1
        # Every message must be within the Telegram limit
        for msg in messages:
            assert len(msg) <= module.TELEGRAM_MAX_CHARS

    def test_no_vacancy_cut_mid_way(self, digest_app) -> None:
        module, _ = digest_app
        long_skill = "B" * 200
        vacancies = [
            {"status": "PROCESSED", "title": f"Job {i}", "url": f"https://dou.ua/{i}",
             "seniority": "Middle", "english_level": "B2", "skills": [long_skill]}
            for i in range(20)
        ]
        messages = module.build_messages(vacancies, "01.01.2026")
        total_titles = sum(msg.count("Job ") for msg in messages)
        assert total_titles == len(vacancies)

    def test_header_included_in_first_message(self, digest_app) -> None:
        module, _ = digest_app
        vacancies = [{"status": "PENDING", "title": "Test", "url": "https://dou.ua/1"}]
        messages = module.build_messages(vacancies, "20.08.2026")
        assert "20.08.2026" in messages[0]
        assert "1 вакансій" in messages[0]


# ---------------------------------------------------------------------------
# lambda_handler — integration paths
# ---------------------------------------------------------------------------


class TestLambdaHandler:
    def test_no_vacancies_skips_telegram(self, digest_app) -> None:
        module, mock_table = digest_app
        mock_table.query.return_value = {"Items": []}

        with patch.object(module, "notify_telegram") as mock_notify:
            result = module.lambda_handler({}, None)

        mock_notify.assert_not_called()
        assert result["statusCode"] == 200
        assert "No vacancies" in result["body"]

    def test_vacancies_sends_telegram(self, digest_app) -> None:
        module, mock_table = digest_app
        mock_table.query.return_value = {
            "Items": [
                {"status": "PROCESSED", "title": "Python Dev", "url": "https://dou.ua/1",
                 "seniority": "Middle", "english_level": "B2", "skills": ["Python", "Django"]}
            ]
        }

        with patch.object(module, "notify_telegram") as mock_notify:
            result = module.lambda_handler({}, None)

        mock_notify.assert_called_once()
        call_args = mock_notify.call_args
        assert "Python Dev" in call_args.args[2]
        assert call_args.args[1] == "-100123"
        assert call_args.kwargs["message_thread_id"] == 7
        assert result["statusCode"] == 200

    def test_multiple_messages_each_sent(self, digest_app) -> None:
        module, mock_table = digest_app
        long_skill = "C" * 200
        items = [
            {"status": "PROCESSED", "title": f"Job {i}", "url": f"https://dou.ua/{i}",
             "seniority": "Senior", "english_level": "C1", "skills": [long_skill]}
            for i in range(25)
        ]
        mock_table.query.return_value = {"Items": items}

        with patch.object(module, "notify_telegram") as mock_notify:
            module.lambda_handler({}, None)

        # Should have been called more than once due to message splitting
        assert mock_notify.call_count > 1
