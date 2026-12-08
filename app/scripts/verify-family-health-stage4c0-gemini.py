"""Run four real Gemini capability checks using only generated synthetic inputs."""
import argparse
import base64
from datetime import datetime, timezone
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import re
import time

import httpx
from PIL import Image, ImageDraw


def document(label, code, mime, image_format):
    buffer = io.BytesIO()
    with Image.new('RGB', (720, 300), 'white') as image:
        drawing = ImageDraw.Draw(image)
        drawing.text((48, 58), label, fill='black', font_size=35)
        drawing.text((48, 133), f'CODE: {code}', fill='black', font_size=60)
        image.save(buffer, image_format)
    return {'inlineData': {'mimeType': mime, 'data': base64.b64encode(buffer.getvalue()).decode('ascii')}}


def cases():
    yield 'text', [{'text': 'Reply with exactly this word: PINE'}], {}, 'PINE'
    for name, code, mime, image_format in (
        ('image', '48263', 'image/jpeg', 'JPEG'), ('pdf', '71924', 'application/pdf', 'PDF')
    ):
        yield name, [
            {'text': 'Read the code from the attached synthetic document. Return digits only.'},
            document('SYNTHETIC TEST', code, mime, image_format),
        ], {}, code
    schema = {'type': 'object', 'properties': {'count': {'type': 'integer'}}, 'required': ['count']}
    yield 'structured_json', [{'text': 'The synthetic carton contains twelve pencils. Return the count.'}], {
        'responseMimeType': 'application/json', 'responseJsonSchema': schema,
    }, {'count': 12}


def run_case(client, route, case, rates):
    name, parts, config, expected = case
    start = time.perf_counter()
    record = {'case': name, 'passed': False}
    try:
        response = client.post(route, json={
            'contents': [{'parts': parts}],
            'generationConfig': {'maxOutputTokens': 512, **config},
        })
        record['http_status'] = response.status_code
        if response.is_error:
            try:
                status = response.json().get('error', {}).get('status')
                if isinstance(status, str) and re.fullmatch(r'[A-Z_]{3,40}', status):
                    record['provider_status'] = status
            except (ValueError, AttributeError):
                pass
        response.raise_for_status()
        data = response.json()
        usage = data.get('usageMetadata', {})
        record.update(model_version=data.get('modelVersion'), tokens=usage)
        if rates and all(isinstance(usage.get(k), int) for k in ('promptTokenCount', 'candidatesTokenCount')):
            billed_output = usage['candidatesTokenCount'] + usage.get('thoughtsTokenCount', 0)
            amount = (rates[0] * usage['promptTokenCount'] + rates[1] * billed_output) / 1_000_000
            record['estimated_usd'] = str(amount)
        candidate = data['candidates'][0]
        text = ''.join(part.get('text', '') for part in candidate['content']['parts'] if not part.get('thought')).strip()
        actual = json.loads(text) if config else text
        record['finish_reason'] = candidate.get('finishReason')
        structured_valid = not config or isinstance(actual, dict) and type(actual.get('count')) is int
        record['passed'] = (structured_valid and actual == expected and record['finish_reason'] == 'STOP'
                            and bool(record['model_version']) and isinstance(usage.get('totalTokenCount'), int))
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
        record['error_type'] = type(error).__name__
    record['elapsed_ms'] = round((time.perf_counter() - start) * 1000)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--usd-per-million', type=Decimal, nargs=2, metavar=('INPUT', 'OUTPUT'))
    args = parser.parse_args()
    if args.usd_per_million and any(not rate.is_finite() or rate < 0 for rate in args.usd_per_million):
        parser.error('Supply finite, non-negative rates for the selected billing tier.')
    key = os.getenv('STAGE4B1_GEMINI_KEY', '').strip()
    model = os.getenv('STAGE4B1_GEMINI_MODEL', '').strip()
    if not key or not re.fullmatch(r'gemini-[a-zA-Z0-9.\-]+', model):
        parser.error('Set STAGE4B1_GEMINI_KEY and the exact STAGE4B1_GEMINI_MODEL in the isolated shell.')

    report = {'requested_model': model, 'rate_usd_per_million': (
        [str(rate) for rate in args.usd_per_million] if args.usd_per_million else None), 'cases': []}
    route = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
    with httpx.Client(headers={'x-goog-api-key': key}, timeout=httpx.Timeout(45, connect=10)) as client:
        for case in cases():
            result = run_case(client, route, case, args.usd_per_million)
            report['cases'].append(result)
            if not result['passed']:
                break
    report['passed'] = len(report['cases']) == 4 and all(row['passed'] for row in report['cases'])
    folder = Path('.runtime/family-health-stage4c')
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    output = folder / f'gemini-smoke-{stamp}.json'
    with output.open('x', encoding='utf-8') as file:
        json.dump(report, file, indent=2)
    print(f'Results saved to {output}')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
