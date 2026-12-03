# MarketPulse

A serverless pipeline that scrapes Python job vacancies from DOU and SoftServe, analyzes them with
an LLM, tracks market trends, and compares them against your own skill profile — with a weekly
digest and a Telegram bot for managing that profile. Fully on AWS Lambda + DynamoDB, designed to
stay within the AWS Always Free Tier indefinitely.

## Architecture

```mermaid
flowchart TB
    subgraph Collection["Vacancy collection & analysis"]
        DOU["DOU RSS Feed"]
        Scraper["DouScraperFunction\n(cron 9:00, 15:00)"]
      SoftServe["SoftServe SSR listings\n(cron 9:00, 15:00)"]
        Stream["DynamoDB Streams"]
        Analyzer["DouAnalyzerFunction\n(OpenAI: skills, architecture,\nseniority, english_level)"]
    end

    subgraph Data["Data"]
        Table[("DynamoDB\nmarket_pulse_vacancies\n(single-table design)")]
    end

    subgraph Weekly["Weekly analytics"]
        Aggregator["MarketDataAggregatorFunction\n(cron Sat 23:00 UTC = Sun 02:00 Kyiv)\ncomputes market_hot / market_niche"]
        Digest["WeeklyDigestFunction\n(cron Sun 07:00 UTC = 10:00 Kyiv)\nFoundation + Movers + Gap analysis"]
    end

    subgraph TelegramIO["Telegram I/O"]
        BotFn["TelegramBotFunction\n(Lambda Function URL, router)"]
        ProfileFn["ProfileCommandsFunction\n(/set_profile, /learned)"]
        NotifierFn["TelegramNotifierFunction\n(single point of contact with Telegram API)"]
    end

    User(("You, in Telegram"))

    DOU --> Scraper --> Table
    SoftServe --> SoftServeScraper --> Table
    Table -- INSERT/PENDING --> Stream --> Analyzer --> Table
    Table --> Aggregator --> Table
    Table --> Digest --> NotifierFn --> User

    User -- "/set_profile, /learned" --> BotFn
    BotFn -- lambda:Invoke --> ProfileFn --> Table
    ProfileFn --> NotifierFn
```

**Principle:** every service owns exactly one responsibility; shared logic (SSM secret fetching,
slugify, retry config, calling the notifier) lives in a Lambda Layer instead of being duplicated
across functions.

| Lambda | Role |
|---|---|
| `DouScraperFunction` | Pulls the DOU RSS feed on a schedule, writes new vacancies (`status: PENDING`, `source: dou`) |
| `SoftServeScraperFunction` | Pulls SoftServe SSR vacancy pages on a schedule, filters Python roles, writes new vacancies (`status: PENDING`, `source: softserve`) |
| `DouAnalyzerFunction` | Triggered by the DynamoDB Stream, analyzes a vacancy via OpenAI, writes `skill#`/`architecture#` entities |
| `MarketDataAggregatorFunction` | Weekly: computes skill mention frequency → `market_hot`/`market_niche` on the profile |
| `WeeklyDigestFunction` | Weekly: builds the digest (trends + gap analysis against the profile) |
| `TelegramBotFunction` | Receives the Telegram webhook, validates it, routes the command to the right domain |
| `ProfileCommandsFunction` | Handles `/set_profile`, `/learned` — updates the profile |
| `TelegramNotifierFunction` | Single point of contact for sending messages to Telegram |

### Lambda Layers

- **`market-pulse-common`** — shared helpers (`get_secret`, `slugify`, retry config, `notify_telegram`), attached to all 8 functions.
- **`market-pulse-openai`** — the `openai` package (and its transitive `pydantic` dependency), attached only to `DouAnalyzerFunction` and `WeeklyDigestFunction`, so the other functions that don't need OpenAI aren't bloated with it.

### Single-table design (DynamoDB)

| PK | SK | What it is |
|---|---|---|
| `source#dou` | `vacancy#<id>` | A vacancy: `source`, `title`, `raw_text`, `status`, `skills`, `architecture_patterns`, `seniority`, `english_level` |
| `source#softserve` | `vacancy#<slug>` | Same shape as DOU vacancies, but scraped from SoftServe and deduped by vacancy slug |
| `skill#<slug>` | `vacancy#<id>` | Lookup entity for fast "which vacancies require X" queries |
| `architecture#<slug>` | `vacancy#<id>` | Same, for architecture patterns |
| `USER#<username>` | `PROFILE#current` | `competency_matrix`: `expert`/`learning`/`market_hot`/`market_niche` (DynamoDB String Sets) |

## Prerequisites

- An AWS account with `aws configure` set up
- [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html)
- Docker (for `sam build --use-container` — ensures a correct `arm64` build)
- A Telegram account

## Secrets — where to get them, where they go

No secret lives in git. Three values go into **AWS SSM Parameter Store** (SecureString, Standard
tier — free), one is just a deploy parameter (not a secret).

| Variable | Where to get it | Where it goes |
|---|---|---|
| `OPENAI_API_KEY` | https://platform.openai.com/api-keys | SSM `/market-pulse/openai-api-key` |
| `TELEGRAM_BOT_TOKEN` | [@BotFather](https://t.me/BotFather) → `/newbot` | SSM `/market-pulse/telegram-bot-token` |
| `TELEGRAM_WEBHOOK_SECRET` | You generate it yourself (`openssl rand -hex 32`) — an arbitrary string used to verify a webhook call actually came from Telegram | SSM `/market-pulse/telegram-webhook-secret` |
| `TelegramChatId` | Message your bot once, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` → `message.chat.id` | `samconfig.toml` (not a secret, just an ID) |

Commands to populate SSM (run these yourself — values are never logged):

```bash
aws ssm put-parameter --name "/market-pulse/openai-api-key" \
  --type SecureString --value "sk-..." --region eu-central-1

aws ssm put-parameter --name "/market-pulse/telegram-bot-token" \
  --type SecureString --value "123456:ABC-..." --region eu-central-1

aws ssm put-parameter --name "/market-pulse/telegram-webhook-secret" \
  --type SecureString --value "$(openssl rand -hex 32)" --region eu-central-1
```

## Manual deploy

```bash
# 1. Copy the config template and fill in your region + TelegramChatId
cp samconfig.toml.example samconfig.toml
vim samconfig.toml   # region, TelegramChatId

# 2. Populate the 3 SSM secrets (commands above)

# 3. Build and deploy
sam build --use-container
sam deploy --no-confirm-changeset

# 4. Copy TelegramBotWebhookUrl from the deploy output and register the Telegram webhook
BOT_TOKEN=$(aws ssm get-parameter --name "/market-pulse/telegram-bot-token" --with-decryption --query "Parameter.Value" --output text --region eu-central-1)
WEBHOOK_SECRET=$(aws ssm get-parameter --name "/market-pulse/telegram-webhook-secret" --with-decryption --query "Parameter.Value" --output text --region eu-central-1)
curl -s -X POST "https://api.telegram.org/bot${BOT_TOKEN}/setWebhook" \
  -d "url=<TelegramBotWebhookUrl from sam deploy output>" \
  -d "secret_token=${WEBHOOK_SECRET}"
```

`samconfig.toml` is already in `.gitignore` — secrets and personal values never end up in git.

## CI/CD deploy (GitHub Actions)

A push to `main` (touching `src/**` or `template.yaml`) automatically builds and deploys the stack
via OIDC (no long-lived AWS keys in GitHub).

**One-time AWS setup:** create an IAM OIDC provider for `token.actions.githubusercontent.com` and the
`market-pulse-github-actions-deploy` role scoped to this stack's resources (see
`bootstrap/github-actions-role.yaml` for the exact policy).

**GitHub → Settings → Secrets and variables → Actions:**

| Type | Name | Value |
|---|---|---|
| Secret | `AWS_DEPLOY_ROLE_ARN` | ARN of the IAM OIDC deploy role (`arn:aws:iam::<ACCOUNT_ID>:role/market-pulse-github-actions-deploy`) |
| Secret | `OPENAI_API_KEY` | same key as in SSM |
| Secret | `TELEGRAM_BOT_TOKEN` | same token as in SSM |
| Variable | `SAM_S3_BUCKET` | S3 bucket for SAM deployment artifacts |
| Variable | `AWS_REGION` | (optional, defaults to `eu-central-1`) |
| Variable | `USER_PK` | (optional, defaults to `USER#default`) |
| Variable | `TELEGRAM_CHAT_ID` | your personal chat_id |
| Variable | `TELEGRAM_GROUP_CHAT_ID` | Telegram group chat_id for daily DOU digest |
| Variable | `TELEGRAM_GROUP_THREAD_ID` | (optional) topic/thread ID in a forum supergroup |
| Variable | `DOU_RSS_URL` | (optional, workflow has a default) |
| Variable | `MAX_VACANCIES` | (optional) |
| Variable | `OPENAI_MODEL` | (optional) |

CI syncs `OPENAI_API_KEY`/`TELEGRAM_BOT_TOKEN` from GitHub Secrets into SSM before every deploy
(`aws ssm put-parameter --overwrite`), so the local `samconfig.toml` and CI never drift apart.
CI never touches `TELEGRAM_WEBHOOK_SECRET` — it's set once manually and stays constant.

## Telegram bot commands

```
/set_profile expert: [python, fastapi, aws] | learning: [langgraph, kubernetes]
/learned kubernetes
```

## Free Tier

Everything is designed to stay within the AWS Always Free Tier: DynamoDB `PROVISIONED` at 1
RCU/1 WCU (instead of `PAY_PER_REQUEST`), Lambda invocations/compute, DynamoDB Streams reads. LLM
calls (OpenAI) are the one cost outside AWS's free tier, and that's independent of which cloud
provider you pick.
