# SIIP — AWS Deployment Guide

## What this does

Migrates the site from UIUC cPanel to AWS:

| Before | After |
|--------|-------|
| 124 MB JSON loaded on every page visit | Topic names load instantly; connections fetched on click |
| Static files on cPanel free tier | Static files on S3 |
| No database | DynamoDB (pay-per-request, ~free at this scale) |

The UI looks and behaves **identically** to before.

---

## Prerequisites

1. **AWS account** — [aws.amazon.com](https://aws.amazon.com) (free tier covers everything here)
2. **Python 3** — already installed
3. **AWS CLI + boto3**:
   ```bash
   pip install boto3 awscli
   ```
4. **AWS credentials** — get your Access Key from the AWS Console:
   - Go to IAM → Users → your user → Security credentials → Create access key
   - Then run:
     ```bash
     aws configure
     ```
     Enter your Access Key ID, Secret Access Key, and region (`us-east-1`).

---

## Step 1 — Edit `aws/.env`

Open `aws/.env` and set two values:

```
AWS_REGION=us-east-1       # or whichever region you prefer
S3_BUCKET=siip-web         # must be globally unique — add a suffix if needed
                           # e.g. siip-web-uiuc-2025
```

Everything else can stay as-is.

---

## Step 2 — Run the deploy script

From the project root (`SIIP/`):

```bash
python3 aws/deploy.py
```

This will (in order):
1. Create the DynamoDB table `siip-topics`
2. Load all 1,642 topics into DynamoDB (~5–10 minutes — it's a lot of data)
3. Create an IAM role for Lambda
4. Create the Lambda function
5. Create the API Gateway HTTP API
6. Save the API URL back into `aws/.env` automatically
7. Create the S3 bucket and upload all static files
8. Print the final website URL

**Expected output at the end:**
```
DEPLOY COMPLETE
  Website:  http://siip-web.s3-website-us-east-1.amazonaws.com
  API:      https://xxxxxxxxxx.execute-api.us-east-1.amazonaws.com
```

---

## Step 3 — Done

Visit the website URL printed above. It should look and work exactly like the original.

---

## Re-deploying / updating

| Task | Command |
|------|---------|
| Changed something in `visualize.html` or other static files | `python3 aws/deploy.py --upload-site` |
| Changed `lambda_handler.py` | `python3 aws/deploy.py --infra-only` |
| Need to reload the JSON data into DynamoDB | `python3 aws/deploy.py --load-data-only` |
| Full redeploy from scratch | `python3 aws/deploy.py` |

---

## Troubleshooting

**`AccessDeniedException` on any operation**
Your IAM user needs permissions. Run these once from your terminal:
```bash
aws iam attach-user-policy --user-name YOUR_IAM_USERNAME --policy-arn arn:aws:iam::aws:policy/AmazonDynamoDBFullAccess
aws iam attach-user-policy --user-name YOUR_IAM_USERNAME --policy-arn arn:aws:iam::aws:policy/AWSLambda_FullAccess
aws iam attach-user-policy --user-name YOUR_IAM_USERNAME --policy-arn arn:aws:iam::aws:policy/AmazonAPIGatewayAdministrator
aws iam attach-user-policy --user-name YOUR_IAM_USERNAME --policy-arn arn:aws:iam::aws:policy/AmazonS3FullAccess
aws iam attach-user-policy --user-name YOUR_IAM_USERNAME --policy-arn arn:aws:iam::aws:policy/IAMFullAccess
```
Replace `YOUR_IAM_USERNAME` with your username (visible in the error message after `user/`).

**`BucketAlreadyExists` error**
S3 bucket names are global. Edit `S3_BUCKET` in `aws/.env` to something unique, e.g. `siip-web-uiuc-2025`.

**`NoCredentialsError` or `AuthFailure`**
Run `aws configure` again and make sure you entered valid credentials.

**Connections panel shows "Error loading connections"**
The API Gateway may still be propagating (takes ~30 seconds after first deploy). Wait a moment and refresh.

**Page loads but shows no courses**
Check the browser console for CORS errors. Make sure `API_BASE_URL` in `aws/.env` is set and re-run `python3 aws/deploy.py --upload-site`.

---

## AWS cost estimate

All services used here are within the AWS free tier for a project of this scale:

| Service | Usage | Cost |
|---------|-------|------|
| DynamoDB | ~115 MB storage, on-demand reads | ~$0/month |
| Lambda | ~few hundred calls/month | ~$0/month |
| API Gateway | ~few hundred HTTP calls/month | ~$0/month |
| S3 | ~17 MB static files | ~$0/month |
