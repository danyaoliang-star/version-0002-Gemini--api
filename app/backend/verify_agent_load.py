"""Compare full chat refresh and targeted task polling using synthetic conversations."""
import json
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter

from backend import verify_medical_analysis as fixture
from backend import main as health
from backend.agent_metrics import percentile


def sample(client, url, params, expected):
    started = perf_counter()
    response = client.get(url, params=params)
    elapsed = (perf_counter() - started) * 1000
    response.raise_for_status()
    assert len(response.json()) == expected
    return round(elapsed, 2), len(response.content)


def benchmark(client, url, params, expected, count=48):
    sample(client, url, params, expected)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: sample(client, url, params, expected), range(count)))
    timings, byte_counts = zip(*results)
    return {'requests': count, 'concurrency': 8, 'server_p50_ms': percentile(timings, 0.5),
            'server_p95_ms': percentile(timings, 0.95), 'response_bytes': max(byte_counts)}


def main():
    with fixture.TestClient(health.app) as client:
        fixture.sign_in(client, 'demo', 'Health2026!')
        member = client.post('/api/v1/members', json={'name': 'Synthetic load case', 'relation': 'QA',
                                                     'birthday': '2000-01-01'}).json()['id']
        root = f'/api/v1/members/{member}/assistant'
        chat_id = client.post(root + '/conversations', json={}).json()['id']
        with health.Session(health.engine) as db:
            rows = [health.AssistantMessage(member_id=member, account_id=1,
                                           role='user' if i % 2 == 0 else 'assistant',
                                           mode=None if i % 2 == 0 else 'archive',
                                           content=f'Synthetic turn {i}. ' + '测试文字占位。' * 35)
                    for i in range(240)]
            db.add_all(rows)
            db.flush()
            db.add_all(health.ConversationMessage(conversation_id=chat_id, message_id=row.id) for row in rows)
            db.add_all(health.MessageMetadata(message_id=row.id, created_at=health.message_time()) for row in rows)
            targets = [rows[-1].id, rows[-3].id]
            db.commit()
        url = root + '/messages'
        full = benchmark(client, url, {'conversation_id': chat_id}, expected=len(rows))
        filtered = benchmark(client, url, {'conversation_id': chat_id, 'message_ids': targets}, expected=len(targets))
        print(json.dumps({'database': health.engine.dialect.name, 'conversation_messages': len(rows), 'full_history': full,
                          'targeted_poll': filtered}, indent=2))


if __name__ == '__main__':
    try:
        main()
    finally:
        health.engine.dispose()
        fixture.temporary.cleanup()
