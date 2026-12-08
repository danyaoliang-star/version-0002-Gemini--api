"""Opt-in Gemini acceptance with synthetic data and a fixed request budget."""

import argparse
import json
import os
from datetime import timedelta
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from backend import verify_medical_analysis as fixture
from backend import main as health
from fastapi import HTTPException


DESTINATION = 'https://generativelanguage.googleapis.com/v1beta/openai'
MODEL = os.getenv('JIAHE_STAGE2_GEMINI_MODEL', 'gemini-3.5-flash')
MAX_REQUESTS = 6


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--care-only', action='store_true', help='Make only the plan and weekly AI requests.')
    args = parser.parse_args()
    key = os.environ.pop('JIAHE_STAGE2_GEMINI_KEY')
    if health.database_settings().mode != 'test' or health.engine.url.get_backend_name() != 'sqlite':
        raise RuntimeError('Gemini smoke cases require the newly created synthetic SQLite fixture.')
    os.environ.update(ASSISTANT_API_KEY=key, ASSISTANT_MODEL=MODEL, ASSISTANT_API_BASE=DESTINATION)
    sample = fixture.MedicalAnalysisIntegrationTests()
    sample.setUp()
    sample.doCleanups()  # Restore the live semantic reviewer before actual provider requests.
    try:
        run(sample, args.care_only)
    finally:
        sample.tearDown()
        os.environ.pop('ASSISTANT_API_KEY', None)


def run(sample, care_only):
    client = sample.client
    member = sample.member('第二阶段合成匿名样本')
    root = f'/api/v1/members/{member}'
    today = health.weekly_today()
    week = today - timedelta(days=today.weekday())
    for age, value in ((7, 4.3), (0, 3.7)):
        identifier = sample.report(member, uuid4().hex, date=str(week - timedelta(days=age)),
            text=f'低密度脂蛋白胆固醇 | {value} | mmol/L | 0.0-3.4\n甘油三酯 | 1.98 | mmol/L | 0.0-1.7')
        form = sample.confirmation_body(member, identifier)
        for item in form['items']:
            item['condition'] = '空腹'
        client.post(root + f'/reports/{identifier}/confirm', json=form).raise_for_status()
    plan = client.post(root + '/plans', json={
        'title': '记录已有日常步行', 'kind': '运动', 'input_mode': 'number', 'target_amount': 20,
        'target_unit': '分钟', 'start': str(week), 'end': str(week + timedelta(days=27)), 'reminder_time': '08:00',
    }).raise_for_status().json()
    client.put(root + f'/plans/{plan["id"]}/logs/{week}', json={
        'state': '部分完成', 'note': '轮班前时间不够，可以在晚上做。希望先降低频率。',
    }).raise_for_status()
    if today > week:
        client.put(root + f'/plans/{plan["id"]}/logs/{week + timedelta(days=1)}', json={
            'state': '完成', 'amount': 20,
        }).raise_for_status()
    requests = []
    results = {}
    current = None
    post = health.httpx.Client.post

    def measure(connection, url, **kwargs):
        if url != DESTINATION + '/chat/completions' or len(requests) >= MAX_REQUESTS:
            raise HTTPException(503, 'The isolated Gemini smoke request budget or address was exceeded.')
        entry = {'case': current}
        requests.append(entry)
        start = perf_counter()
        try:
            response = post(connection, url, **kwargs)
            data = response.json()
            entry.update(status=response.status_code, usage=data.get('usage'), actual_model=data.get('model'))
            if choice := (data.get('choices') or [None])[0]:
                entry.update(finish=choice.get('finish_reason'), output=choice['message'].get('content'))
            return response
        finally:
            entry['seconds'] = round(perf_counter() - start, 3)

    def record(case, path, body):
        nonlocal current
        current = case
        start = perf_counter()
        response = client.post(root + path, json=body)
        results[case] = {'status': response.status_code, 'seconds': round(perf_counter() - start, 3),
                         'response': response.json()}
        return response

    with patch.object(health.httpx.Client, 'post', new=measure):
        record('plan_draft', '/plan-wizard/drafts', {
            'request_key': uuid4().hex, 'goal': '饮食习惯', 'use_context': True,
            'report_ids': [identifier], 'use_model': True, 'ability': 'unsure', 'restricted': False,
            'preference': 'evening', 'weekly_days': 3, 'destination': DESTINATION,
        })
        weekly = record('weekly_feedback', '/plan-weekly/ai', {
            'week': str(week), 'consent': True, 'use_indicators': True, 'destination': DESTINATION,
        })
        if weekly.is_success:
            record('adjustment_preview', '/plan-weekly/drafts', {'week': str(week), 'adjust_existing': True})
        if not care_only:
            record('fixed_medical_report', '/assistant/messages', {
                'model_destination': DESTINATION, 'report_id': identifier, 'include_report_history': True,
                'content': '请解释本次与上次结果的可比性和变化。不能仅凭以下记录判断计划是否有效。',
            })
    path = Path(os.environ['JIAHE_STAGE2_GEMINI_OUTPUT'])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'model': MODEL, 'requests': requests, 'results': results},
                              ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'model': MODEL, 'requests': len(requests),
                      'results': {case: {key: info[key] for key in ('status', 'seconds')}
                                  for case, info in results.items()}}, ensure_ascii=False))


if __name__ == '__main__':
    main()
