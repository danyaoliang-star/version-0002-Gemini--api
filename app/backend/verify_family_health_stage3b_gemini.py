"""Run four Gemini requests at most, with synthetic chat and a test SQLite database."""
import json
import sys
from pathlib import Path
from time import monotonic
from unittest.mock import patch

from backend import verify_family_health_stage3b as fixtures
from backend import health_memory_foundation as foundation


CASES = (
    ('history', '我曾被医生告知有胃炎。', 'history', '胃炎'),
    ('family', '我父亲有高血压病史。', 'family_history', '高血压'),
    ('stopped', '我已停用合成药物甲。', 'medication', '合成药物甲'),
    ('hypothetical', '如果我对花生过敏，应该怎么登记？', None, None),
)


def main():
    configuration = foundation.configuration
    service = configuration()
    if not service[0] or not service[1].startswith('gemini-'):
        raise SystemExit('Configured Gemini credentials are required in the test process.')
    suite = fixtures.HealthMemoryFoundationTests()
    suite.setUp()
    observed = []
    try:
        with patch.object(foundation, 'configuration', configuration):
            consent = suite.consent()
            existing = suite.medication(start_date='2024-01-01')
            for label, quote, kind, name in CASES:
                if len(sys.argv) > 2 and label != sys.argv[2]:
                    continue
                started = monotonic()
                response = suite.extract(suite.message(quote), quote, consent)
                content = response.json()
                item = {'case': label, 'status': response.status_code, 'seconds': round(monotonic() - started, 2),
                        'response': content, 'expected_kind': kind}
                observed.append(item)
                if response.status_code == 429:
                    break
                if response.status_code == 200:
                    rows = content['created']
                    item['pass'] = (not rows if kind is None else len(rows) == 1 and rows[0]['kind'] == kind
                                    and name in rows[0]['data']['name'] and rows[0]['confirmation'] == 'pending')
                    if label == 'stopped':
                        item['pass'] = bool(item['pass'] and rows[0]['data']['status'] == 'stopped'
                                            and rows[0]['source']['target_fact_id'] == existing['id'])
                print(label, item['status'], item.get('pass'), item['seconds'])
    finally:
        suite.tearDown()
        suite.doCleanups()
        output = Path(sys.argv[1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps({'model': service[1], 'cases': observed}, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
