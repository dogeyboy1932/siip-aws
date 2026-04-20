"""
Upload Lambda — processes syllabus uploads.
Runs separately from the read API with a longer timeout (5 minutes).
Exposed via a Lambda Function URL (no API Gateway timeout limit).
"""

import base64
import io
import json
import os
import urllib.request
import urllib.error
import boto3
from decimal import Decimal

TABLE_NAME        = os.environ.get('TABLE_NAME',        'siip-topics')
AI_PROVIDER       = os.environ.get('AI_PROVIDER',       'claude').lower()
ANTHROPIC_API_KEY = os.environ.get('ANTHROPIC_API_KEY', '')
ANTHROPIC_MODEL   = 'claude-sonnet-4-6'
GEMINI_API_KEY    = os.environ.get('GEMINI_API_KEY',    '')
GEMINI_MODEL      = os.environ.get('GEMINI_MODEL',      'gemini-2.0-flash')

dynamodb = boto3.resource('dynamodb', region_name=os.environ.get('DYNAMO_REGION', 'us-east-1'))
table    = dynamodb.Table(TABLE_NAME)

_index_cache = None


# ── Helpers ───────────────────────────────────────────────────────────────────

def cors_headers():
    return {
        'Content-Type': 'application/json',
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Methods': 'POST, OPTIONS',
        'Access-Control-Allow-Headers': 'Content-Type',
    }


def respond(status, body):
    return {
        'statusCode': status,
        'headers': cors_headers(),
        'body': json.dumps(body),
    }


def float_to_decimal(obj):
    if isinstance(obj, float):
        return Decimal(str(obj))
    if isinstance(obj, list):
        return [float_to_decimal(i) for i in obj]
    if isinstance(obj, dict):
        return {k: float_to_decimal(v) for k, v in obj.items()}
    return obj


# ── DynamoDB index ────────────────────────────────────────────────────────────

def get_topics_index():
    global _index_cache
    if _index_cache is not None:
        return _index_cache
    resp = table.get_item(Key={'topic_key': '_index'})
    item = resp.get('Item')
    _index_cache = json.loads(item['data']) if item else {}
    return _index_cache


def update_topics_index(new_items):
    """Merge new_items into the index and persist to DynamoDB."""
    global _index_cache
    index = get_topics_index()
    index.update(new_items)
    table.put_item(Item={'topic_key': '_index', 'data': json.dumps(index)})
    _index_cache = index


# ── PDF text extraction ───────────────────────────────────────────────────────

def extract_text(file_bytes, filename):
    if filename.lower().endswith('.pdf'):
        try:
            import pypdf
            reader = pypdf.PdfReader(io.BytesIO(file_bytes))
            return '\n'.join(page.extract_text() or '' for page in reader.pages)
        except Exception as e:
            raise ValueError(f'Could not parse PDF: {e}')
    return file_bytes.decode('utf-8', errors='ignore')


# ── AI API ────────────────────────────────────────────────────────────────────

def call_claude(system_prompt, user_message, max_tokens=4096):
    if not ANTHROPIC_API_KEY:
        raise RuntimeError('ANTHROPIC_API_KEY not set')
    payload = json.dumps({
        'model':      ANTHROPIC_MODEL,
        'max_tokens': max_tokens,
        'system':     system_prompt,
        'messages':   [{'role': 'user', 'content': user_message}],
    }).encode()
    req = urllib.request.Request(
        'https://api.anthropic.com/v1/messages',
        data=payload,
        headers={
            'x-api-key':         ANTHROPIC_API_KEY,
            'anthropic-version': '2023-06-01',
            'content-type':      'application/json',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read())['content'][0]['text']
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', errors='ignore')
        raise RuntimeError(f'Claude API {e.code}: {body}')


def call_gemini(system_prompt, user_message, max_tokens=4096):
    if not GEMINI_API_KEY:
        raise RuntimeError('GEMINI_API_KEY not set')
    payload = json.dumps({
        'systemInstruction': {'parts': [{'text': system_prompt}]},
        'contents': [{'parts': [{'text': user_message}]}],
        'generationConfig': {'maxOutputTokens': max_tokens},
    }).encode()
    url = (
        f'https://generativelanguage.googleapis.com/v1beta/models/'
        f'{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}'
    )
    req = urllib.request.Request(
        url,
        data=payload,
        headers={'content-type': 'application/json'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read())
            return data['candidates'][0]['content']['parts'][0]['text']
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', errors='ignore')
        raise RuntimeError(f'Gemini API {e.code}: {body}')


def call_ai(system_prompt, user_message, max_tokens=4096):
    if AI_PROVIDER == 'gemini':
        return call_gemini(system_prompt, user_message, max_tokens)
    return call_claude(system_prompt, user_message, max_tokens)


def extract_topics(course_name, syllabus_text, blurb):
    combined = syllabus_text[:10000]   # stay within token budget
    if blurb:
        combined += f'\n\nAdditional context provided by uploader:\n{blurb}'

    system = (
        'You are extracting course topics from syllabi for an engineering education database. '
        'Return only valid JSON, no explanation.'
    )
    user = f"""Extract all distinct topics/concepts from this syllabus for course "{course_name}".

For each topic provide:
- name: concise topic name (2-8 words)
- definition: 2-3 sentence technical definition suitable for an undergraduate engineering student

Return ONLY this JSON structure:
{{"topics": [{{"name": "topic name", "definition": "definition text"}}, ...]}}

Syllabus content:
{combined}"""

    raw = call_ai(system, user, max_tokens=4096)
    # Strip any markdown code fences Claude might add
    raw = raw.strip()
    if raw.startswith('```'):
        raw = raw.split('```')[1]
        if raw.startswith('json'):
            raw = raw[4:]
    return json.loads(raw.strip())['topics']


def find_connections(course_name, new_topics, existing_index):
    """Ask Claude to score new topics against existing ones. Returns {topic_key: [connections]}."""
    # Build a compact existing-topics list (names only keeps prompt small)
    existing_names = '\n'.join(list(existing_index.keys())[:1500])

    new_topics_text = '\n'.join(
        f'KEY: "{course_name}: {t["name"]}"\nDefinition: {t["definition"]}'
        for t in new_topics
    )

    system = (
        'You find conceptual connections between engineering course topics. '
        'Return only valid JSON, no explanation.'
    )
    user = f"""For each new topic below, find the top 15 most conceptually related topics from the existing list.
Score 0.0–1.0 (1.0 = nearly identical concept, 0.0 = unrelated).
Only include connections with score >= 0.7.

NEW TOPICS:
{new_topics_text}

EXISTING TOPICS (one per line):
{existing_names}

Return ONLY this JSON (use the exact KEY strings provided):
{{
  "course: topic_name": [
    {{"topic": "existing course: topic", "score": 0.95}},
    ...up to 15...
  ],
  ...one entry per new topic...
}}"""

    raw = call_ai(system, user, max_tokens=4096)
    raw = raw.strip()
    if raw.startswith('```'):
        raw = raw.split('```')[1]
        if raw.startswith('json'):
            raw = raw[4:]
    return json.loads(raw.strip())


# ── Upload handler ────────────────────────────────────────────────────────────

def handle_upload(event):
    # Parse body
    body_raw = event.get('body', '{}') or '{}'
    if event.get('isBase64Encoded'):
        body_raw = base64.b64decode(body_raw).decode()
    try:
        body = json.loads(body_raw)
    except json.JSONDecodeError:
        return respond(400, {'error': 'Invalid JSON body'})

    course_name     = body.get('course', '').strip()
    blurb           = body.get('blurb', '').strip()
    file_b64        = body.get('file_content', '')
    filename        = body.get('filename', 'syllabus.txt')

    if not course_name:
        return respond(400, {'error': 'course name is required'})
    if not file_b64:
        return respond(400, {'error': 'file_content is required'})

    # Decode and extract text
    try:
        file_bytes    = base64.b64decode(file_b64)
        syllabus_text = extract_text(file_bytes, filename)
    except Exception as e:
        return respond(400, {'error': str(e)})

    if not syllabus_text.strip():
        return respond(400, {'error': 'Could not extract text from file'})

    # Extract topics with Claude
    try:
        extracted = extract_topics(course_name, syllabus_text, blurb)
    except Exception as e:
        return respond(500, {'error': f'Topic extraction failed: {e}'})

    if not extracted:
        return respond(200, {'message': 'No topics found in syllabus.', 'added': [], 'skipped': []})

    # Split into new vs existing
    index      = get_topics_index()
    new_topics = []
    skipped    = []
    for t in extracted:
        key = f"{course_name}: {t['name']}"
        if key in index:
            skipped.append(t['name'])
        else:
            new_topics.append(t)

    if not new_topics:
        return respond(200, {
            'message': f'All {len(skipped)} topics already exist for {course_name}.',
            'added':   [],
            'skipped': skipped,
        })

    # Find connections for new topics
    connections_map = {}
    try:
        connections_map = find_connections(course_name, new_topics, index)
    except Exception:
        pass  # connections are optional; proceed without them

    # Write new topics to DynamoDB + build index update
    added      = []
    index_patch = {}
    for t in new_topics:
        key   = f"{course_name}: {t['name']}"
        conns = connections_map.get(key, [])
        table.put_item(Item={
            'topic_key':   key,
            'course':      course_name,
            'topic_name':  t['name'],
            'category':    '',
            'definition':  t['definition'],
            'index':       0,
            'connections': float_to_decimal(conns),
        })
        added.append(t['name'])
        index_patch[key] = {'category': '', 'index': 0}

    update_topics_index(index_patch)

    return respond(200, {
        'message': f'Added {len(added)} new topic(s) to {course_name}.',
        'added':   added,
        'skipped': skipped,
    })


# ── Entry point ───────────────────────────────────────────────────────────────

def handler(event, context):
    method = (event.get('requestContext') or {}).get('http', {}).get('method', 'POST')
    if method == 'OPTIONS':
        return {'statusCode': 200, 'headers': cors_headers(), 'body': ''}
    return handle_upload(event)
