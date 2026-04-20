"""
Local dev server for SIIP — mirrors production exactly.
- Topics served from DynamoDB _index item
- Connections served from DynamoDB per topic
- Upload pipeline runs against real DynamoDB + Claude API

Usage:
    python3 aws/dev_server.py
    Open: http://localhost:8000/visualize.html
         http://localhost:8000/upload.html
"""

import json
import re
import os
import sys
from decimal import Decimal
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import boto3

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

PORT       = 8000
REGION     = os.environ.get('AWS_REGION',  'us-east-1')
TABLE_NAME = os.environ.get('TABLE_NAME',  'siip-topics')
PUBLIC_HTML = Path(__file__).parent.parent / "public_html"

dynamodb = boto3.resource('dynamodb', region_name=REGION)
table    = dynamodb.Table(TABLE_NAME)


def decimal_to_float(obj):
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, list):
        return [decimal_to_float(i) for i in obj]
    if isinstance(obj, dict):
        return {k: decimal_to_float(v) for k, v in obj.items()}
    return obj


# ── Load _index from DynamoDB at startup ──────────────────────────────────────
print("Loading _index from DynamoDB ...")
_resp  = table.get_item(Key={'topic_key': '_index'})
_item  = _resp.get('Item')
if not _item:
    print("ERROR: _index item not found in DynamoDB. Run: python3 aws/deploy.py --load-data-only")
    sys.exit(1)
_index = json.loads(_item['data'])
print(f"  {len(_index)} topics loaded.\n")


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PUBLIC_HTML), **kwargs)

    def do_GET(self):
        parsed = urlparse(self.path)
        path   = parsed.path

        if path == '/api/topics':
            self._json({'topics': list(_index.keys()), '_metadata': _index})
            return

        if path == '/api/connections':
            params    = parse_qs(parsed.query)
            topic_key = params.get('topic', [''])[0]
            resp      = table.get_item(Key={'topic_key': topic_key})
            item      = resp.get('Item')
            if not item:
                self._json({'error': 'Topic not found'}, 404)
            else:
                self._json({
                    'definition':  item.get('definition', ''),
                    'connections': decimal_to_float(item.get('connections', [])),
                })
            return

        if path in ('/', '/visualize.html'):
            html = (PUBLIC_HTML / 'visualize.html').read_text()
            html = re.sub(r"const API_BASE_URL = '[^']*'",
                          f"const API_BASE_URL = 'http://localhost:{PORT}'", html)
            self._send(200, html.encode(), 'text/html')
            return

        if path == '/upload.html':
            html = (PUBLIC_HTML / 'upload.html').read_text()
            html = html.replace("'REPLACE_WITH_UPLOAD_URL'",
                                f"'http://localhost:{PORT}/api/upload'")
            self._send(200, html.encode(), 'text/html')
            return

        super().do_GET()

    def do_POST(self):
        if self.path == '/api/upload':
            length   = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(length)
            # Import and call the upload handler directly
            sys.path.insert(0, str(Path(__file__).parent))
            import importlib, lambda_upload
            importlib.reload(lambda_upload)
            # Patch env vars if not set
            os.environ.setdefault('TABLE_NAME', TABLE_NAME)
            fake_event = {'body': raw_body.decode(), 'isBase64Encoded': False,
                          'requestContext': {'http': {'method': 'POST'}}}
            result = lambda_upload.handler(fake_event, None)
            # Refresh in-memory index so new topics appear immediately
            if result['statusCode'] == 200:
                global _index
                resp  = table.get_item(Key={'topic_key': '_index'})
                item  = resp.get('Item')
                _index = json.loads(item['data']) if item else _index
                print(f"  [index refreshed: {len(_index)} topics]")
            self._send(result['statusCode'],
                       result['body'].encode(),
                       'application/json')
            return
        self.send_response(405)
        self.end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()

    def _json(self, data, status=200):
        body = json.dumps(data).encode()
        self._send(status, body, 'application/json')

    def _send(self, status, body, content_type):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print(f"  {fmt % args}")


if __name__ == '__main__':
    print(f"Dev server: http://localhost:{PORT}/visualize.html")
    print(f"Upload:     http://localhost:{PORT}/upload.html")
    print("Press Ctrl+C to stop.\n")
    HTTPServer(('', PORT), Handler).serve_forever()
