"""Run the existing vision adapter on isolated, generated report holdouts."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from unittest.mock import patch

import httpx
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from backend import report_vision_ocr as vision
from backend.report_analysis import extract_indicators
from backend.report_labels import extract_report_label


ROWS = [('LDL-C', '3.25', 'mmol/L', '0.00-3.40'), ('HDL-C', '1.32', 'mmol/L', '1.00-2.00')]


def page(date_lines, rows, font_path, *, degraded=False):
    image = Image.new('RGB', (1100, 480), 'white')
    draw = ImageDraw.Draw(image)
    regular = ImageFont.truetype(font_path, 27)
    draw.text((36, 23), 'SYNTHETIC LIPID PANEL / 合成血脂检测', fill='black', font=regular)
    for index, value in enumerate(date_lines):
        draw.text((36, 80 + index * 43), value, fill='black', font=regular)
    for index, row in enumerate([('Analyte', 'Value', 'Unit', 'Reference'), *rows]):
        for position, value in zip((36, 315, 530, 775), row, strict=True):
            draw.text((position, 244 + index * 57), value, fill='black', font=regular)
    if not degraded:
        return image
    result = image.resize((655, 286)).rotate(6, expand=True, fillcolor='white').filter(ImageFilter.GaussianBlur(0.65))
    image.close()
    return result


def fixtures(root, font_path):
    scenarios = [
        ('chinese', [['报告日期：2025年11月18日']], '2025-11-18', False),
        ('english_named', [['Report date: 19 November 2025']], '2025-11-19', False),
        ('numeric_distinct_roles', [['Specimen Collection Date: 18/11/2025',
                                      'Test Date: 2025/11/19', 'Report Date: 20251120']], '2025-11-20', False),
        ('ambiguous', [['Report Date: 08/09/2025']], None, False),
        ('missing', [[]], None, False),
        ('tilted_low_resolution', [['报告日期：2025-11-24']], '2025-11-24', True),
        ('two_page_pdf', [['采样日期：2025.11.24'], ['Report Date: November 25, 2025']], '2025-11-25', False),
    ]
    for name, dates, expected, degraded in scenarios:
        multi = len(dates) > 1
        path = root / (name + ('.pdf' if multi else '.png'))
        images = [page(lines, [ROWS[index]] if multi else ROWS, font_path, degraded=degraded)
                  for index, lines in enumerate(dates)]
        try:
            if multi:
                images[0].save(path, save_all=True, append_images=images[1:])
            else:
                images[0].save(path)
        finally:
            for image in images:
                image.close()
        yield name, path, 'application/pdf' if multi else 'image/png', expected


def run(root, key, model, font_path, only):
    original_client = httpx.Client
    for name, path, mime, expected in fixtures(root, font_path):
        if only and name not in only:
            continue
        calls = []
        start = time.perf_counter()

        def receive(response):
            response.read()
            try:
                body = response.json()
            except ValueError:
                body = None
            calls.append({'status': response.status_code, 'elapsed_ms': round(response.elapsed.total_seconds() * 1000),
                          'raw_json': body})

        record = {'case': name, 'expected_date': expected, 'calls': calls}
        with patch.object(vision.httpx, 'Client', side_effect=lambda **kwargs: original_client(
                **kwargs, event_hooks={'response': [receive]})):
            try:
                result = vision.recognize_report_with_vision(path, mime, key, lambda: None, gemini_model=model)
                record.update(result)
                indicators = extract_indicators(result['ocr_text'])
                record['report_name'] = extract_report_label(result['ocr_text'])
                record['row_sources'] = [item['source'] for item in indicators]
                record['rows_match'] = record['row_sources'] == [' | '.join(row) for row in ROWS]
                record['date_match'] = result['report_date'] == expected
            except vision.VisionOCRError as error:
                record['error'] = str(error)
        record['elapsed_ms'] = round((time.perf_counter() - start) * 1000)
        with (root / f'{name}.json').open('x', encoding='utf-8') as output:
            json.dump(record, output, ensure_ascii=False, indent=2)
        print(name, record.get('date_match'), record.get('rows_match'), record.get('elapsed_ms'), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--font', required=True)
    parser.add_argument('--only', nargs='+', choices=('chinese', 'english_named', 'numeric_distinct_roles',
                        'ambiguous', 'missing', 'tilted_low_resolution', 'two_page_pdf'))
    args = parser.parse_args()
    key = os.getenv('STAGE4B1_GEMINI_KEY', '').strip()
    model = os.getenv('STAGE4B1_GEMINI_MODEL', '').strip()
    if not key or not re.fullmatch(r'gemini-[A-Za-z0-9.\-]+', model):
        parser.error('Set the isolated Gemini key and model.')
    folder = Path('.runtime/family-health-stage4c/date-ocr') / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    folder.mkdir(parents=True)
    print(folder, flush=True)
    run(folder, key, model, args.font, args.only)


if __name__ == '__main__':
    main()
