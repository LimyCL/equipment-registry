"""DeepSeek JSON transport; never uploads registry files or logs credentials."""
import json
import os
from urllib.request import Request, HTTPRedirectHandler, build_opener
from urllib.error import HTTPError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def chat(payload, timeout):
    key = os.getenv('DEEPSEEK_API_KEY', '').strip()
    if not key:
        raise ValueError('DEEPSEEK_API_KEY is missing')
    messages = list(payload.get('messages', []))
    schema = payload.get('format', {})
    messages = [{'role': 'system', 'content': 'Return only JSON matching this schema: '
                 + json.dumps(schema, ensure_ascii=False)}] + messages
    body = {'model': payload['model'], 'messages': messages, 'stream': False,
            'thinking': {'type': 'disabled'}, 'response_format': {'type': 'json_object'},
            'temperature': 0, 'max_tokens': 1024}
    request = Request('https://api.deepseek.com/chat/completions',
                      data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
                      headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as exc:
        # Do not propagate response bodies, authorization headers, or request data.
        raise OSError('DeepSeek HTTP ' + str(exc.code)) from None
    choices = result.get('choices', [])
    if not choices or not isinstance(choices[0], dict):
        raise ValueError('DeepSeek returned no choices')
    choice = choices[0]
    content = choice.get('message', {}).get('content')
    if not isinstance(content, str) or not content.strip():
        raise ValueError('DeepSeek returned empty JSON')
    return {'done': choice.get('finish_reason') == 'stop', 'done_reason': choice.get('finish_reason'),
            'message': {'content': content}, 'eval_count': result.get('usage', {}).get('completion_tokens', 0)}


if __name__ == '__main__':
    import sys
    try:
        result = chat({'model': os.getenv('DEEPSEEK_MODEL', 'deepseek-flash'),
                       'format': {'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok']},
                       'messages': [{'role': 'user', 'content': 'Reply in JSON only: {"ok":true}'}]}, 60)
        if not result['done'] or json.loads(result['message']['content']) != {'ok': True}:
            raise ValueError('Unexpected test response')
        print('DeepSeek API test passed. No registry data was sent.')
    except Exception as exc:
        message = str(exc) if isinstance(exc, OSError) and str(exc).startswith('DeepSeek HTTP ') else type(exc).__name__
        print('DeepSeek API test failed: ' + message, file=sys.stderr)
        sys.exit(1)
