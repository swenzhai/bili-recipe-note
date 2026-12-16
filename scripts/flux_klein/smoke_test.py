"""Exercise authenticated HTTP generation and reference editing without logging tokens."""
import base64
import json
import time
import urllib.request
from pathlib import Path

root = Path(__file__).resolve().parent


def call(body):
    headers = {'Authorization': 'Bearer ' + (root / 'api-token').read_text().strip(), 'Content-Type': 'application/json'}
    start = time.monotonic()
    request = urllib.request.Request('http://127.0.0.1:8766/generate', data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(request, timeout=1800) as response:
        result = json.load(response)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    result['http_seconds'] = time.monotonic() - start
    return result


def main():
    first = call({'prompts': ['Professional food photography of Chinese tomato and egg stir fry, soft yellow scrambled eggs and juicy red tomato wedges on a plain white ceramic plate, natural window light, appetizing, close up, no text, no people'], 'width': 1024, 'height': 1024, 'seed': 42})
    reference = root / 'outputs' / first['job_id'] / first['images'][0]['file']
    second = call({'prompts': ['Keep the same tomato and egg dish and its ingredients. Change only the plate to a blue ceramic plate and the background to a light wooden table, natural food photography, no text.'], 'reference_images': [base64.b64encode(reference.read_bytes()).decode()], 'width': 1024, 'height': 1024, 'seed': 43})
    (root / 'smoke-results.json').write_text(json.dumps({'text_to_image': first, 'image_edit': second}, indent=2))
    print('SMOKE_COMPLETE', flush=True)


if __name__ == '__main__':
    main()
