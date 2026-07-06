# SQS Admin Panel

Web administration panel for Amazon SQS — 100% serverless.

## Features

- 📋 List queues (Standard + FIFO) with real-time metrics
- ➕ Create / delete queues
- ⚙️ Edit attributes (visibility timeout, retention, redrive policy)
- 🗑️ Purge queues
- 📨 Send messages (with FIFO group/dedup ID and delay support)
- 📦 Batch send (JSON array)
- 👁️ Peek messages (view without removing from queue)
- ✏️ Edit message body in place (best-effort peek-and-edit, delete/send race exists; preserves MessageAttributes, not all SQS attributes)
- 🔍 Filter messages by content
- ❌ Delete individual messages
- 🔄 DLQ redrive (reprocess failed messages)
- 🔀 Move messages between queues (by `messageId`, with `MessageAttributes` preserved)
- ⏱️ Long polling with configurable retries for reliable message fetching
- 📤 Export / Import messages (JSON)
- 📤 Export All — batch export of all messages (batched loop with progress, cancellation, and timestamp cutoff)
- 📊 Dashboard with KPIs and overview of all queues
- 🔐 Cognito authentication (on AWS deploy)

## Architecture

- **Frontend**: React + Vite → S3 + CloudFront
- **Backend**: API Gateway + Lambda (Python) → AWS SAM
- **Auth**: Amazon Cognito User Pool
- **Local**: Docker Compose (LocalStack + Backend + Frontend)

## Local Setup

### Prerequisite

- Docker

### Configure the environment

Copy the example env file and choose a mode:

```bash
cp .env.example .env
```

`.env.example` documents two modes:

- **Mode A — Real AWS SQS**: leave `SQS_ENDPOINT_URL` empty and fill in your
  `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, optional `AWS_SESSION_TOKEN`
  (for SSO / assumed roles), and `AWS_DEFAULT_REGION`. The backend talks
  directly to AWS.
- **Mode B — LocalStack** (default local development): set
  `SQS_ENDPOINT_URL=http://localstack:4566` and use the dummy `test`
  credentials.

> ⚠️ `SQS_ENDPOINT_URL` must be the service endpoint only — never a queue URL.
> Putting a queue URL there triggers `InvalidAction ... ListQueues is not valid
> for this endpoint`.

### Start the environment

Mode A (real AWS SQS) — run only the backend and frontend:

```bash
docker compose up --build -d backend frontend
```

Mode B (LocalStack) — run all three services:

```bash
docker compose --profile localstack up --build
```

Open `http://localhost:5173`. Done.

Services:
- **localstack** (port 4566) — emulated SQS (Mode B only)
- **backend** (port 3001) — Python API that invokes the same Lambda handler
- **frontend** (port 5173) — Vite dev server with proxy to the backend

> Authentication is automatically disabled in the local environment.

### Run tests

```bash
# Locally (with containers already running)
bash tests.sh

# Via Docker (starts everything and runs the tests)
docker compose --profile test run --rm tests
```

Tests cover: queue CRUD, send/receive, batch, export/import, export-all, move, DLQ/redrive, purge and delete.

## Deploy to AWS

### Prerequisites

- AWS CLI configured
- AWS SAM CLI (`brew install aws-sam-cli`)
- Node.js 18+

### One-click deploy

```bash
./deploy.sh sqs-admin-panel admin@example.com
```

Parameters:
- `sqs-admin-panel` — CloudFormation stack name (optional, default: `sqs-admin-panel`)
- `admin@example.com` — initial admin email (optional, receives temporary password via email)

The script does everything automatically:
1. `sam build` + `sam deploy` (Lambda, API Gateway, Cognito, S3, CloudFront)
2. Frontend build with Cognito and API URL variables
3. Upload frontend to S3
4. Displays the panel URL

### Manual deploy

```bash
# 1. Deploy the backend
sam build
sam deploy --guided

# 2. Copy the outputs (ApiUrl, UserPoolId, UserPoolClientId, FrontendBucket)

# 3. Build the frontend
cd frontend
VITE_API_URL=https://xxx.execute-api.us-east-1.amazonaws.com/api \
VITE_COGNITO_USER_POOL_ID=us-east-1_xxx \
VITE_COGNITO_CLIENT_ID=xxx \
  npm run build

# 4. Upload to S3
aws s3 sync dist/ s3://BUCKET_NAME/ --delete
```

## Remove from AWS

```bash
./destroy.sh sqs-admin-panel
```

Empties the S3 bucket and deletes the entire CloudFormation stack (Lambda, API Gateway, Cognito, S3, CloudFront).

## Project Structure

```
sqs_admin_painel/
├── backend/
│   ├── app.py              # Lambda handler — full SQS API
│   ├── local_server.py     # Local HTTP server that emulates API Gateway
│   ├── Dockerfile
│   └── requirements.txt
├── frontend/
│   ├── src/
│   │   ├── App.tsx         # Main component (queue detail)
│   │   ├── App.css         # Global styles
│   │   ├── Dashboard.tsx   # Dashboard with KPIs and queue table
│   │   ├── Dashboard.css   # Dashboard styles
│   │   ├── Login.tsx       # Login screen (Cognito)
│   │   ├── api.ts          # HTTP client for the API
│   │   ├── auth.ts         # Authentication module (Cognito)
│   │   ├── main.tsx        # Entry point with auth flow
│   │   └── vite-env.d.ts
│   ├── index.html
│   ├── vite.config.ts
│   ├── tsconfig.json
│   ├── Dockerfile
│   └── package.json
├── template.yaml           # SAM template (Lambda, API GW, Cognito, S3, CloudFront)
├── samconfig.toml
├── docker-compose.yml      # Local environment (LocalStack + Backend + Frontend + Tests)
├── deploy.sh               # One-click deploy script
├── destroy.sh              # Tear-down script
├── tests.sh                # Integration tests
├── .env.example            # Local env template (Mode A: real AWS / Mode B: LocalStack)
├── .gitignore
└── README.md
```

## Environment Variables (Frontend)

| Variable | Description | Required |
|---|---|---|
| `VITE_API_URL` | API Gateway URL | Yes (deploy) |
| `VITE_COGNITO_USER_POOL_ID` | Cognito User Pool ID | Yes (deploy) |
| `VITE_COGNITO_CLIENT_ID` | Cognito App Client ID | Yes (deploy) |

> When Cognito variables are not set, authentication is disabled (local mode).

## Environment Variables (Backend / Local)

Loaded automatically by `docker compose` from `.env` at the project root.
See `.env.example` for the full template.

| Variable | Description | Default |
|---|---|---|
| `SQS_ENDPOINT_URL` | SQS service endpoint. Empty = real AWS; `http://localstack:4566` = LocalStack. **Never a queue URL.** | _(empty)_ |
| `AWS_ACCESS_KEY_ID` | AWS access key | `test` |
| `AWS_SECRET_ACCESS_KEY` | AWS secret key | `test` |
| `AWS_SESSION_TOKEN` | Session token (only for SSO / temporary credentials) | _(empty)_ |
| `AWS_DEFAULT_REGION` | AWS region where the queues live | `us-east-1` |

## Operational Notes

### Export All

**Export All** reads all messages from a queue in batches without deleting them. It is designed for standard queues and supports up to 5000+ messages.

**How it works:**
1. The frontend loops calling the backend in batches of 100 messages.
2. Each batch uses `VisibilityTimeout=900` (15 min) — received messages become temporarily invisible so the next batch receives different messages.
3. A `startTimestamp` is captured when the button is clicked — messages arriving after that point are excluded.
4. After all batches complete, the accumulated JSON is downloaded. Messages auto-return to the queue after the visibility timeout expires.

**FIFO queues:** Export All is not directly supported for FIFO queues with a single MessageGroupId (SQS locks the entire group when any message is in-flight). The recommended workflow is:
1. **Move All** from FIFO → a temporary standard queue
2. **Export All** from the standard queue

**Edge case:** If the total export time exceeds 900 seconds, early messages become visible again and could be re-received. The frontend deduplicates by `messageId`, but might stop prematurely thinking it's done. For most workloads (≤5000 messages) this is not a concern.

### Move All

**Move All** moves all messages from one queue to another by receiving, sending to the target, and deleting from the source — in batches of 100 with progress tracking and cancellation.

**Edge case:** If a message is successfully sent to the target queue but the subsequent delete from the source fails, the message remains invisible in the source for 300 seconds (the receive `VisibilityTimeout`). If the overall Move All operation takes longer than 300 seconds, that message could become visible again, be re-received, and sent to the target a second time — creating a duplicate. This requires both a delete failure **and** >300s total operation time, making it extremely unlikely in practice.

## Security

- API protected by Cognito Authorizer (JWT)
- Frontend served via CloudFront (HTTPS)
- Private S3 bucket (access only via CloudFront OAC)
- Lambda with `sqs:*` policy — intentional, as this is an admin panel
- CORS configured on API Gateway

## License

MIT
