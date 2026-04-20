import json
import boto3
from decimal import Decimal
import os

dynamodb = boto3.resource('dynamodb')
TABLE_NAME = os.environ.get('TABLE_NAME', 'siip-topics')
table = dynamodb.Table(TABLE_NAME)

# Cached in Lambda memory — survives across warm invocations
_index_cache = None


class DecimalEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return super().default(obj)


def cors_response(status_code, body):
    return {
        'statusCode': status_code,
        'headers': {
            'Content-Type': 'application/json',
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        },
        'body': json.dumps(body, cls=DecimalEncoder),
    }


def get_topics_index():
    """One GetItem from DynamoDB, cached for the lifetime of the Lambda container."""
    global _index_cache
    if _index_cache is not None:
        return _index_cache
    resp = table.get_item(Key={'topic_key': '_index'})
    item = resp.get('Item')
    _index_cache = json.loads(item['data']) if item else {}
    return _index_cache


def handler(event, context):
    method = event.get('requestContext', {}).get('http', {}).get('method', 'GET')
    path   = event.get('rawPath', '')

    if method == 'OPTIONS':
        return cors_response(200, {})

    if path == '/api/topics':
        index = get_topics_index()
        return cors_response(200, {
            'topics':    list(index.keys()),
            '_metadata': index,
        })

    if path == '/api/connections':
        params    = event.get('queryStringParameters') or {}
        topic_key = params.get('topic', '')
        if not topic_key:
            return cors_response(400, {'error': 'topic parameter required'})
        resp = table.get_item(Key={'topic_key': topic_key})
        item = resp.get('Item')
        if not item:
            return cors_response(404, {'error': 'Topic not found'})
        return cors_response(200, {
            'definition':  item.get('definition', ''),
            'connections': item.get('connections', []),
        })

    return cors_response(404, {'error': 'Not found'})
