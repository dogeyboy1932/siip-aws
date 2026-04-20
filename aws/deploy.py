"""
SIIP AWS Deployment Script

Usage:
    python3 aws/deploy.py                    # full deploy (first time)
    python3 aws/deploy.py --load-data-only   # reload DynamoDB from JSON (skip infra)
    python3 aws/deploy.py --infra-only       # create/update infra (skip data load)
    python3 aws/deploy.py --upload-site      # re-upload static files to S3 only
"""

import argparse
import json
import os
import time
import zipfile
import io
from decimal import Decimal
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

# ── Load .env ─────────────────────────────────────────────────────────────────
ENV_FILE = Path(__file__).parent / ".env"

def load_env():
    if not ENV_FILE.exists():
        return
    with open(ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, _, val = line.partition('=')
                key, val = key.strip(), val.strip()
                if val:
                    os.environ.setdefault(key, val)

load_env()

# ── Config (reads from .env / environment) ────────────────────────────────────
REGION       = os.environ.get('AWS_REGION',    'us-east-1')
TABLE_NAME   = os.environ.get('TABLE_NAME',    'siip-topics')
LAMBDA_NAME  = os.environ.get('LAMBDA_NAME',   'siip-api')
LAMBDA_ROLE  = os.environ.get('LAMBDA_ROLE',   'siip-lambda-role')
S3_BUCKET    = os.environ.get('S3_BUCKET',     'siip-web')

HANDLER_FILE        = Path(__file__).parent / "lambda_handler.py"
UPLOAD_HANDLER_FILE = Path(__file__).parent / "lambda_upload.py"
DATA_FILE           = Path(__file__).parent.parent / "public_html" / "data" / "MechSE_Results_top50.json"
STATIC_DIR          = Path(__file__).parent.parent / "public_html"
LAMBDA_UPLOAD_NAME  = 'siip-upload'
AI_PROVIDER         = os.environ.get('AI_PROVIDER',       'claude')
ANTHROPIC_API_KEY   = os.environ.get('ANTHROPIC_API_KEY', '')
GEMINI_API_KEY      = os.environ.get('GEMINI_API_KEY',    '')
GEMINI_MODEL        = os.environ.get('GEMINI_MODEL',      'gemini-2.0-flash')
API_URL_PLACEHOLDER    = 'REPLACE_WITH_API_ENDPOINT'
UPLOAD_URL_PLACEHOLDER = 'REPLACE_WITH_UPLOAD_URL'
# ──────────────────────────────────────────────────────────────────────────────


def make_clients():
    session = boto3.Session(region_name=REGION)
    return {
        'dynamodb': session.resource('dynamodb'),
        'lambda':   session.client('lambda'),
        'apigw':    session.client('apigatewayv2'),
        'iam':      session.client('iam'),
        's3':       session.client('s3'),
        'sts':      session.client('sts'),
    }


# ── .env writer ───────────────────────────────────────────────────────────────

def update_env_value(key, value):
    """Update or append a key=value line in .env."""
    lines = ENV_FILE.read_text().splitlines()
    found = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(f'{key}=') or stripped == f'{key}=':
            lines[i] = f'{key}={value}'
            found = True
            break
    if not found:
        lines.append(f'{key}={value}')
    ENV_FILE.write_text('\n'.join(lines) + '\n')


# ── DynamoDB ──────────────────────────────────────────────────────────────────

def create_table(dynamodb):
    try:
        table = dynamodb.create_table(
            TableName=TABLE_NAME,
            KeySchema=[{'AttributeName': 'topic_key', 'KeyType': 'HASH'}],
            AttributeDefinitions=[{'AttributeName': 'topic_key', 'AttributeType': 'S'}],
            BillingMode='PAY_PER_REQUEST',
        )
        print(f"  Creating DynamoDB table '{TABLE_NAME}' ...")
        table.wait_until_exists()
        print("  Table ready.")
    except ClientError as e:
        if e.response['Error']['Code'] == 'ResourceInUseException':
            print(f"  Table '{TABLE_NAME}' already exists.")
        else:
            raise
    return dynamodb.Table(TABLE_NAME)


def float_to_decimal(obj):
    if isinstance(obj, float):
        return Decimal(str(obj))
    if isinstance(obj, list):
        return [float_to_decimal(i) for i in obj]
    if isinstance(obj, dict):
        return {k: float_to_decimal(v) for k, v in obj.items()}
    return obj


def load_data(dynamodb):
    print(f"  Reading {DATA_FILE.name} ...")
    with open(DATA_FILE) as f:
        raw = json.load(f)

    metadata = raw.pop('_metadata', {})
    table = dynamodb.Table(TABLE_NAME)

    items = []
    for topic_key, connections in raw.items():
        meta = metadata.get(topic_key, {})
        course, _, topic_name = topic_key.partition(':')
        items.append({
            'topic_key':   topic_key,
            'course':      course.strip(),
            'topic_name':  topic_name.strip(),
            'category':    meta.get('category', ''),
            'definition':  meta.get('definition', ''),
            'index':       meta.get('index', 0),
            'connections': float_to_decimal(connections),
        })

    total = len(items)
    print(f"  Writing {total} items to DynamoDB (takes a few minutes) ...")
    with table.batch_writer() as batch:
        for i, item in enumerate(items):
            batch.put_item(Item=item)
            if (i + 1) % 200 == 0:
                print(f"    {i + 1}/{total} written ...")
    print(f"  Done — {total} items loaded.")

    # Write _index item to DynamoDB — replaces topics-index.json entirely.
    # Lambda's /api/topics does a single GetItem on this, cached in Lambda memory.
    index_data = {item['topic_key']: {'category': item['category'], 'index': item['index']} for item in items}
    dynamodb.Table(TABLE_NAME).put_item(Item={
        'topic_key': '_index',
        'data': json.dumps(index_data, default=str),
    })
    size_kb = len(json.dumps(index_data)) // 1024
    print(f"  Stored _index item in DynamoDB ({size_kb} KB, {len(index_data)} topics)")


# ── IAM Role ──────────────────────────────────────────────────────────────────

TRUST_POLICY = json.dumps({
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]
})

DYNAMO_POLICY = json.dumps({
    "Version": "2012-10-17",
    "Statement": [
        {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:Scan", "dynamodb:PutItem"], "Resource": "*"},
        {"Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"], "Resource": "*"},
    ]
})


def ensure_role(iam):
    try:
        arn = iam.get_role(RoleName=LAMBDA_ROLE)['Role']['Arn']
        print(f"  IAM role exists: {arn}")
    except ClientError:
        print(f"  Creating IAM role '{LAMBDA_ROLE}' ...")
        arn = iam.create_role(RoleName=LAMBDA_ROLE, AssumeRolePolicyDocument=TRUST_POLICY)['Role']['Arn']
        iam.put_role_policy(RoleName=LAMBDA_ROLE, PolicyName='siip-dynamo-logs', PolicyDocument=DYNAMO_POLICY)
        print("  Waiting for role to propagate ...")
        time.sleep(12)
    return arn


# ── Lambda ────────────────────────────────────────────────────────────────────

def zip_lambda():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.write(HANDLER_FILE, 'lambda_handler.py')
    buf.seek(0)
    return buf.read()


def wait_lambda_ready(lam, fn_name=None):
    fn_name = fn_name or LAMBDA_NAME
    for _ in range(30):
        cfg = lam.get_function(FunctionName=fn_name)['Configuration']
        if cfg.get('LastUpdateStatus', 'Successful') != 'InProgress' and cfg.get('State') == 'Active':
            return
        time.sleep(3)


def deploy_lambda(lam, role_arn):
    code = zip_lambda()
    env  = {'Variables': {'TABLE_NAME': TABLE_NAME}}
    exists = True
    try:
        lam.get_function(FunctionName=LAMBDA_NAME)
    except ClientError:
        exists = False

    if exists:
        print(f"  Updating Lambda '{LAMBDA_NAME}' ...")
        wait_lambda_ready(lam)
        lam.update_function_code(FunctionName=LAMBDA_NAME, ZipFile=code)
        wait_lambda_ready(lam)
        lam.update_function_configuration(FunctionName=LAMBDA_NAME, Environment=env)
    else:
        print(f"  Creating Lambda '{LAMBDA_NAME}' ...")
        lam.create_function(
            FunctionName=LAMBDA_NAME, Runtime='python3.12', Role=role_arn,
            Handler='lambda_handler.handler', Code={'ZipFile': code},
            Timeout=30, MemorySize=256, Environment=env,
        )
    wait_lambda_ready(lam)
    return lam.get_function(FunctionName=LAMBDA_NAME)['Configuration']['FunctionArn']


# ── Upload Lambda (with pypdf, longer timeout, Function URL) ──────────────────

def zip_upload_lambda():
    """Build upload Lambda zip with pypdf installed."""
    import subprocess, tempfile, shutil
    tmpdir = Path(tempfile.mkdtemp())
    print("  Installing pypdf into Lambda package ...")
    subprocess.run(
        ['pip', 'install', 'pypdf', '-t', str(tmpdir), '-q', '--no-cache-dir'],
        check=True,
    )
    shutil.copy(UPLOAD_HANDLER_FILE, tmpdir / 'lambda_upload.py')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for p in tmpdir.rglob('*'):
            if p.is_file():
                zf.write(p, str(p.relative_to(tmpdir)))
    buf.seek(0)
    shutil.rmtree(tmpdir)
    return buf.read()


def deploy_upload_lambda(lam, role_arn):
    code = zip_upload_lambda()
    env  = {'Variables': {
        'TABLE_NAME':        TABLE_NAME,
        'AI_PROVIDER':       AI_PROVIDER,
        'ANTHROPIC_API_KEY': ANTHROPIC_API_KEY,
        'GEMINI_API_KEY':    GEMINI_API_KEY,
        'GEMINI_MODEL':      GEMINI_MODEL,
        'DYNAMO_REGION':     REGION,
    }}
    exists = True
    try:
        lam.get_function(FunctionName=LAMBDA_UPLOAD_NAME)
    except ClientError:
        exists = False

    if exists:
        print(f"  Updating upload Lambda '{LAMBDA_UPLOAD_NAME}' ...")
        wait_lambda_ready(lam, LAMBDA_UPLOAD_NAME)
        lam.update_function_code(FunctionName=LAMBDA_UPLOAD_NAME, ZipFile=code)
        wait_lambda_ready(lam, LAMBDA_UPLOAD_NAME)
        lam.update_function_configuration(FunctionName=LAMBDA_UPLOAD_NAME, Environment=env)
    else:
        print(f"  Creating upload Lambda '{LAMBDA_UPLOAD_NAME}' ...")
        lam.create_function(
            FunctionName=LAMBDA_UPLOAD_NAME, Runtime='python3.12', Role=role_arn,
            Handler='lambda_upload.handler', Code={'ZipFile': code},
            Timeout=300, MemorySize=512, Environment=env,
        )
    wait_lambda_ready(lam, LAMBDA_UPLOAD_NAME)  # must be active before creating Function URL

    # Ensure a Function URL exists (bypasses API Gateway's 30-second timeout)
    try:
        fn_url = lam.get_function_url_config(FunctionName=LAMBDA_UPLOAD_NAME)['FunctionUrl']
        print(f"  Function URL already exists: {fn_url}")
    except ClientError:
        fn_url = lam.create_function_url_config(
            FunctionName=LAMBDA_UPLOAD_NAME,
            AuthType='NONE',
            Cors={
                'AllowOrigins':  ['*'],
                'AllowMethods':  ['*'],   # OPTIONS is not a valid explicit value here
                'AllowHeaders':  ['Content-Type'],
            },
        )['FunctionUrl']
        try:
            lam.add_permission(
                FunctionName=LAMBDA_UPLOAD_NAME,
                StatementId='allow-public-url',
                Action='lambda:InvokeFunctionUrl',
                Principal='*',
                FunctionUrlAuthType='NONE',
            )
        except ClientError as e:
            if e.response['Error']['Code'] != 'ResourceConflictException':
                raise
        print(f"  Function URL created: {fn_url}")

    return fn_url.rstrip('/')


# ── API Gateway ───────────────────────────────────────────────────────────────

def deploy_api(apigw, lam, lambda_arn, account_id):
    apis = apigw.get_apis()['Items']
    existing = next((a for a in apis if a['Name'] == 'siip-api'), None)

    if existing:
        api_endpoint = existing['ApiEndpoint']
        print(f"  API Gateway already exists: {api_endpoint}")
        return api_endpoint

    print("  Creating API Gateway HTTP API ...")
    api = apigw.create_api(
        Name='siip-api', ProtocolType='HTTP',
        CorsConfiguration={'AllowOrigins': ['*'], 'AllowMethods': ['GET', 'OPTIONS'], 'AllowHeaders': ['Content-Type']},
    )
    api_id       = api['ApiId']
    api_endpoint = api['ApiEndpoint']

    int_id = apigw.create_integration(
        ApiId=api_id, IntegrationType='AWS_PROXY',
        IntegrationUri=lambda_arn, PayloadFormatVersion='2.0',
    )['IntegrationId']

    for route in ('GET /api/topics', 'GET /api/connections'):
        apigw.create_route(ApiId=api_id, RouteKey=route, Target=f'integrations/{int_id}')

    apigw.create_stage(ApiId=api_id, StageName='$default', AutoDeploy=True)

    try:
        lam.add_permission(
            FunctionName=LAMBDA_NAME, StatementId='apigw-invoke',
            Action='lambda:InvokeFunction', Principal='apigateway.amazonaws.com',
            SourceArn=f'arn:aws:execute-api:{REGION}:{account_id}:{api_id}/*/*',
        )
    except ClientError as e:
        if e.response['Error']['Code'] != 'ResourceConflictException':
            raise

    print(f"  API endpoint: {api_endpoint}")
    return api_endpoint


# ── S3 Static Hosting ─────────────────────────────────────────────────────────

CONTENT_TYPES = {
    '.html': 'text/html', '.css': 'text/css', '.js': 'application/javascript',
    '.json': 'application/json', '.png': 'image/png', '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg', '.gif': 'image/gif', '.ico': 'image/x-icon',
    '.svg': 'image/svg+xml', '.txt': 'text/plain',
}
SKIP_FILES = {'MechSE_Results_top50.json', '.DS_Store', 'Thumbs.db'}


def setup_bucket(s3):
    try:
        if REGION == 'us-east-1':
            s3.create_bucket(Bucket=S3_BUCKET)
        else:
            s3.create_bucket(Bucket=S3_BUCKET, CreateBucketConfiguration={'LocationConstraint': REGION})
        print(f"  Created bucket '{S3_BUCKET}'")
    except ClientError as e:
        code = e.response['Error']['Code']
        if code in ('BucketAlreadyOwnedByYou', 'BucketAlreadyExists'):
            print(f"  Bucket '{S3_BUCKET}' already exists")
        else:
            raise

    s3.delete_public_access_block(Bucket=S3_BUCKET)
    s3.put_bucket_policy(Bucket=S3_BUCKET, Policy=json.dumps({
        "Version": "2012-10-17",
        "Statement": [{"Sid": "PublicRead", "Effect": "Allow", "Principal": "*",
                       "Action": "s3:GetObject", "Resource": f"arn:aws:s3:::{S3_BUCKET}/*"}]
    }))
    s3.put_bucket_website(Bucket=S3_BUCKET, WebsiteConfiguration={
        'IndexDocument': {'Suffix': 'visualize.html'},
        'ErrorDocument': {'Key': 'visualize.html'},
    })


def upload_site(s3, api_endpoint, upload_url=''):
    api_url    = api_endpoint.rstrip('/')
    upload_url = upload_url.rstrip('/')
    count = 0
    for path in STATIC_DIR.rglob('*'):
        if not path.is_file() or path.name in SKIP_FILES:
            continue
        # Skip the old static data file — data lives in DynamoDB now
        if path.name == 'topics-index.json':
            continue
        key          = str(path.relative_to(STATIC_DIR))
        content_type = CONTENT_TYPES.get(path.suffix.lower(), 'application/octet-stream')

        if path.name in ('visualize.html', 'upload.html'):
            body = path.read_text()
            body = body.replace(f"'{API_URL_PLACEHOLDER}'",    f"'{api_url}'")
            body = body.replace(f"'{UPLOAD_URL_PLACEHOLDER}'", f"'{upload_url}'")
            s3.put_object(Bucket=S3_BUCKET, Key=key, Body=body.encode(), ContentType=content_type)
        else:
            s3.upload_file(str(path), S3_BUCKET, key, ExtraArgs={'ContentType': content_type})
        count += 1

    print(f"  Uploaded {count} files.")
    return f"http://{S3_BUCKET}.s3-website-{REGION}.amazonaws.com"


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--load-data-only', action='store_true', help='Reload DynamoDB only')
    parser.add_argument('--infra-only',     action='store_true', help='Infra + site upload only (skip data load)')
    parser.add_argument('--upload-site',    action='store_true', help='Re-upload static files to S3 only')
    args = parser.parse_args()

    c = make_clients()
    account_id = c['sts'].get_caller_identity()['Account']
    print(f"AWS account: {account_id}   region: {REGION}\n")

    # ── Upload site only ──────────────────────────────────────────────────────
    if args.upload_site:
        api_endpoint = os.environ.get('API_BASE_URL', '')
        upload_url   = os.environ.get('UPLOAD_URL', '')
        if not api_endpoint:
            print("ERROR: API_BASE_URL not set in aws/.env — run a full deploy first.")
            return
        print("=== S3 Upload ===")
        setup_bucket(c['s3'])
        website_url = upload_site(c['s3'], api_endpoint, upload_url)
        print(f"\nWebsite: {website_url}")
        return

    # ── Data load ─────────────────────────────────────────────────────────────
    if not args.infra_only:
        print("=== DynamoDB ===")
        create_table(c['dynamodb'])
        load_data(c['dynamodb'])   # writes _index item to DynamoDB

    # ── Infrastructure ────────────────────────────────────────────────────────
    if not args.load_data_only:
        print("\n=== IAM Role ===")
        role_arn = ensure_role(c['iam'])

        print("\n=== Read API Lambda ===")
        lambda_arn = deploy_lambda(c['lambda'], role_arn)
        print(f"  ARN: {lambda_arn}")

        print("\n=== Upload Lambda ===")
        upload_url = deploy_upload_lambda(c['lambda'], role_arn)
        update_env_value('UPLOAD_URL', upload_url)
        print(f"  Saved UPLOAD_URL to aws/.env")

        print("\n=== API Gateway ===")
        api_endpoint = deploy_api(c['apigw'], c['lambda'], lambda_arn, account_id)
        update_env_value('API_BASE_URL', api_endpoint)
        print(f"  Saved API_BASE_URL to aws/.env")

        print("\n=== S3 Static Hosting ===")
        setup_bucket(c['s3'])
        website_url = upload_site(c['s3'], api_endpoint, upload_url)
        print(f"  Website: {website_url}")

        print("\n" + "=" * 60)
        print("DEPLOY COMPLETE")
        print(f"  Website:     {website_url}")
        print(f"  API:         {api_endpoint}")
        print(f"  Upload URL:  {upload_url}")
        print("=" * 60)


if __name__ == '__main__':
    main()
