# WinterMesh X — Failed Stack & Resource Cleanup Notes

## 1. Stuck Managed SAM Stack: `aws-sam-cli-managed-default`

- **Status:** `ROLLBACK_FAILED`
- **Cause:** Initial `sam deploy --resolve-s3` attempt failed because `wintermesh-deploy` intentionally does not have `s3:PutBucketPolicy` or `s3:DeleteBucketPolicy`.
- **Remaining resources:**
  - `SamCliSourceBucket` (`AWS::S3::Bucket`): `aws-sam-cli-managed-default-samclisourcebucket-1w6p1jbc8ixm` (created empty)
  - `SamCliSourceBucketBucketPolicy` (`AWS::S3::BucketPolicy`): failed create & rollback delete (`DELETE_FAILED`)
- **Workaround used:** Created dedicated private, AES256-encrypted artifact bucket `wintermesh-x-sam-artifacts-556000333331-us-east-1` (no bucket policy modification needed).
- **Safe cleanup (run as account admin when convenient — not required for app operation):**
  1. In **CloudFormation → Stacks → `aws-sam-cli-managed-default` → Delete**.
  2. When prompted for failed-to-delete resources, check **Retain** for `SamCliSourceBucketBucketPolicy` (or delete the bucket policy first), then finish deleting the stack.
  3. Confirm bucket `aws-sam-cli-managed-default-samclisourcebucket-1w6p1jbc8ixm` is empty and delete it in **S3 Console** (cost is $0 while empty).

## 2. Deployed App Stack: `wintermesh-x-dev` (LIVE)

- **Status:** `UPDATE_COMPLETE` (`us-east-1`, profile `wintermesh-deploy`)
- **Note on CORS drift:** SAM `Serverless-2016-10-31` omitted `CorsConfiguration` during `HttpApi` creation when `AllowOrigins` used `!Split`; it was applied directly via `aws apigatewayv2 update-api --api-id 6x76m9r515` (verified `204 No Content` on allowed origin and omitted header on disallowed origin).
- **To tear down after hackathon judging:**
  1. `sam delete --profile wintermesh-deploy --region us-east-1 --stack-name wintermesh-x-dev`
  2. `aws amplify delete-app --profile wintermesh-deploy --region us-east-1 --app-id d15wg9qn4c3zez`
  3. Empty & delete S3 bucket `wintermesh-x-sam-artifacts-556000333331-us-east-1`.
  4. Delete IAM role `wintermesh-x-lambda-execution`, policies `wintermesh-x-lambda-runtime-policy` / `wintermesh-x-deployment-policy`, and user `wintermesh-deploy` when no longer needed.
