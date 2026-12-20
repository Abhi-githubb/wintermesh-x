# WinterMesh X — Deployment & Local Development Guide

> **Safety Notice:** Do **not** commit AWS credentials, `samconfig.toml` with account secrets, or `.env` files. Cloud deployments are intentionally NOT executed automatically.

## 1. Local Development (No AWS Account Required)

### Option A: Fast In-Memory Transactional Backend
```powershell
cd backend
$env:PYTHONPATH="src"
$env:WINTERMESH_ENV="local"
$env:ALLOW_DEV_AUTH="true"
$env:USE_IN_MEMORY_REPO="true"
python -m uvicorn "wintermesh.handlers.api:create_app" --factory --reload --port 8080
```
In local dev mode, pass `X-Actor-Id` and `X-Actor-Role` (`OPERATOR` | `DRIVER` | `ADMIN` | `SIMULATOR`) on mutating requests.

### Option B: DynamoDB Local (Requires Docker Desktop Running)
```powershell
docker compose -f infra/docker-compose.dynamodb-local.yml up -d

cd backend
python -m venv .venv
.\.venv\Scripts\pip install -r requirements-dev.txt

$env:PYTHONPATH="src"
$env:WINTERMESH_ENV="local"
$env:ALLOW_DEV_AUTH="true"
$env:USE_IN_MEMORY_REPO="false"
$env:DYNAMODB_TABLE_NAME="wintermesh-x-local"
$env:DYNAMODB_ENDPOINT_URL="http://localhost:8000"
$env:AWS_ACCESS_KEY_ID="localdummy"
$env:AWS_SECRET_ACCESS_KEY="localdummy"
$env:AWS_REGION="us-east-1"
.\.venv\Scripts\python -c "from wintermesh.infrastructure.dynamodb_repository import DynamoDBRepository; DynamoDBRepository('wintermesh-x-local', endpoint_url='http://localhost:8000').ensure_table_exists()"
```

## 2. AWS SAM Cloud Deployment (Manual Approval Required)

Prerequisites: AWS CLI v2, AWS SAM CLI, authenticated IAM/SSO session.

```bash
cd infra
cp samconfig.toml.example samconfig.toml

# 1. Validate template
sam validate --lint

# 2. Build Lambda artifact with runtime dependencies (boto3, pydantic, fastapi)
sam build

# 3. Deploy with interactive changeset confirmation
sam deploy --guided
```

Post-deploy checks:
1. Create test operator & driver users in the output `UserPoolId` and add them to `OPERATORS` / `DRIVERS` groups.
2. Verify unauthenticated `GET /v1/health` returns `200 OK`.
3. Verify unauthenticated `POST /v1/disruptions` returns `401 Unauthorized` (fail-closed!).
4. Note: **SQS + DLQ** are intentionally excluded from Phase 3's synchronous SAM stack until async replanning is explicitly required.
