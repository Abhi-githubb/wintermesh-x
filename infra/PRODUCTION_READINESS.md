# WinterMesh X — Production Deployment Readiness (Phase 5)

> **Status:** Ready for manual deployment once AWS CLI + SAM CLI are installed and authenticated. No cloud resources have been deployed automatically.

---

## 1. Required AWS Resources (`infra/template.yaml` + Amplify)

| Resource | Service / Mode | Purpose |
| --- | --- | --- |
| `WinterMeshTable` | DynamoDB (`PAY_PER_REQUEST`, PITR, SSE, TTL, 2 GSIs) | Single-table store (`PK`/`SK`, `entity-status-index`, `route-origin-index`) |
| `WinterMeshUserPool` + Domain + Client | Amazon Cognito (`OPERATORS`, `DRIVERS` groups, OAuth2 PKCE) | JWT authentication for all deployed user-facing APIs |
| `WinterMeshHttpApi` | API Gateway HTTP API v2 (Cognito JWT default authorizer) | `/v1/health` public; all `/v1/{proxy+}` routes fail-closed |
| `WinterMeshApiFunction` | AWS Lambda (`python3.12`, 512 MB, 20s timeout, least-privilege IAM) | Handlers + pure domain/optimizer + packaged `benchmarks_data/` |
| `WinterMeshApiLogGroup` | CloudWatch Logs (`RetentionInDays: 14`) | Structured Lambda logs |
| Amplify App | AWS Amplify Hosting (`infra/amplify.yml`) | Serves code-split React/Vite SPA over HTTPS |

*(SQS + DLQ are intentionally omitted from this initial synchronous stack to avoid idle resources and unnecessary complexity.)*

---

## 2. Estimated Monthly Hackathon / Low-Traffic Cost (us-east-1)

| Service | Estimate (Hackathon Demo Scale) | Notes |
| --- | --- | --- |
| DynamoDB (`PAY_PER_REQUEST` + PITR) | **$0 – $2 / mo** | Covered largely by free tier (25 GB storage + 25 WCU/RCU eq.); PITR bills per GB |
| AWS Lambda (512 MB, Python 3.12) | **$0 / mo** | First 1M requests + 400k GB-sec free every month |
| API Gateway HTTP API v2 | **$0 – $1 / mo** | $1.00 per million requests after free tier |
| Amazon Cognito User Pool | **$0 / mo** | Free up to 10,000 MAUs (Essentials/Lite tier) |
| CloudWatch Logs (14-day retention) | **$0 – $1 / mo** | 5 GB ingestion free tier |
| AWS Amplify Hosting | **$0 – $2 / mo** | Free tier covers 1,000 build mins + 15 GB served/mo |
| **Total Estimated** | **~$0 – $6 / mo** | Destroy stack immediately after hackathon judging to return to $0 |

*(Always set an AWS Billing Budget alert of \$5–\$10 before deploying.)*

---

## 3. Configuration Checklist

### Backend (`infra/template.yaml` Parameters)
- `Environment`: `prod` (or `dev` / `staging`) — guarantees `ALLOW_DEV_AUTH="false"` and fail-closed JWT enforcement.
- `CognitoDomainPrefix`: globally unique prefix (e.g., `wintermesh-x-forsaken`)
- `CorsAllowedOrigins`: Amplify HTTPS URL (no trailing slash)
- `CallbackUrl` & `LogoutUrl`: Amplify HTTPS URL
- `AllowSimulatedData`: `"true"` during hackathon demo, `"false"` for live-only production

### Frontend (AWS Amplify Environment Variables — see `frontend/.env.production.example`)
- `VITE_API_BASE_URL=https://<api-id>.execute-api.<region>.amazonaws.com/v1`
- `VITE_APP_ENV=prod`
- `VITE_ENABLE_LOCAL_DEV_AUTH=false` *(disables dev header switcher & enforces Cognito PKCE)*
- `VITE_COGNITO_DOMAIN=https://<prefix>.auth.<region>.amazoncognito.com`
- `VITE_COGNITO_CLIENT_ID=<UserPoolClientId output>`
- `VITE_COGNITO_REDIRECT_URI=https://<amplify-domain>`
- `VITE_COGNITO_LOGOUT_URI=https://<amplify-domain>`

---

## 4. Exact Deployment Commands (Manual Approval Required)

> [!CAUTION]
> **Never deploy using root account credentials.** Attach [`infra/iam-deployment-policy.json`](iam-deployment-policy.json) (replacing `<ACCOUNT_ID>` and `<REGION>`) to a dedicated IAM deployment user or IAM Identity Center permission set, and authenticate as that identity (`AWS_PROFILE=wintermesh-deploy`).

> [!TIP]
> **Windows → Linux Lambda Wheels:** Verified with SAM CLI `1.175.0`: `sam build --template-file infra/template.yaml` automatically resolved `_pydantic_core.cpython-312-x86_64-linux-gnu.so` with `0` Windows binaries (`33.92 MB` unzipped). Pass `--use-container` if your environment ever falls back to native Windows wheels.

```bash
# 0. Verify non-root IAM deployment identity & SAM CLI
#    (Prerequisites created manually in IAM Console before running this:
#     1. Role `wintermesh-x-lambda-execution` with infra/lambda-execution-trust-policy.json
#        and managed policy infra/lambda-execution-policy.json
#     2. User/SSO identity `wintermesh-deploy` with customer-managed policy infra/iam-deployment-policy.json)
aws sts get-caller-identity --profile wintermesh-deploy
sam --version

# 1. Validate and build Lambda artifact for Linux x86_64
cd infra
sam validate --template-file template.yaml --lint
sam build --template-file template.yaml --build-dir .aws-sam/build-verified

# 2. Deploy built SAM artifact (review changeset before confirming)
sam deploy \
  --profile wintermesh-deploy \
  --template-file .aws-sam/build-verified/template.yaml \
  --stack-name wintermesh-x-dev \
  --region us-east-1 \
  --capabilities CAPABILITY_IAM \
  --resolve-s3 \
  --confirm-changeset \
  --parameter-overrides \
    Environment=dev \
    CognitoDomainPrefix=wintermesh-x-forsaken \
    CorsAllowedOrigins=https://REPLACE_AMPLIFY_DOMAIN \
    CallbackUrl=https://REPLACE_AMPLIFY_DOMAIN \
    LogoutUrl=https://REPLACE_AMPLIFY_DOMAIN \
    RequireOperatorApproval=true \
    AllowSimulatedData=true

# 3. Create Cognito Operator & Driver users
USER_POOL_ID=$(aws cloudformation describe-stacks --profile wintermesh-deploy --stack-name wintermesh-x-dev --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" --output text)
aws cognito-idp admin-create-user --profile wintermesh-deploy --user-pool-id "$USER_POOL_ID" --username operator@example.com --user-attributes Name=email,Value=operator@example.com Name=email_verified,Value=true
aws cognito-idp admin-add-user-to-group --profile wintermesh-deploy --user-pool-id "$USER_POOL_ID" --username operator@example.com --group-name OPERATORS
aws cognito-idp admin-create-user --profile wintermesh-deploy --user-pool-id "$USER_POOL_ID" --username driver@example.com --user-attributes Name=email,Value=driver@example.com Name=email_verified,Value=true
aws cognito-idp admin-add-user-to-group --profile wintermesh-deploy --user-pool-id "$USER_POOL_ID" --username driver@example.com --group-name DRIVERS

# 4. Run authenticated cloud smoke test
export API_BASE_URL="$(aws cloudformation describe-stacks --profile wintermesh-deploy --stack-name wintermesh-x-dev --query "Stacks[0].Outputs[?OutputKey=='ApiEndpoint'].OutputValue" --output text)/v1"
export OPERATOR_ID_TOKEN="<paste-cognito-operator-id-token>"
python infra/smoke_test_cloud.py
```

---

## 5. Teardown Instructions (Post-Hackathon Cleanup)

```bash
# Delete the entire backend stack (DynamoDB table, Cognito Pool, API Gateway, Lambda, LogGroup)
sam delete --stack-name wintermesh-x-dev --region us-east-1

# Delete the Amplify Hosting app from the AWS Amplify Console (or CLI)
# aws amplify delete-app --app-id <AMPLIFY_APP_ID> --region us-east-1
```

*(Note: verify S3 SAM deployment bucket is empty or retained per your account policy if you no longer need build artifacts.)*
