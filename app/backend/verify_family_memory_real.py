"""Measure real Gemini extraction through the isolated health-memory API."""

import argparse
from collections import Counter
import json
from pathlib import Path
from time import monotonic, sleep
from unittest import mock

from backend import health_facts
from backend import health_memory_foundation as foundation
from backend import verify_family_subject_links as fixtures


CASE_FILE = Path(__file__).with_name('knowledge_data') / 'family_memory_real_cases.json'


def normalize(row):
    data = row.get('data', row)
    record_type = row.get('record_type')
    return (
        health_facts.comparable_name(data.get('name') or ''),
        row.get('kind', foundation.CANDIDATE_KINDS.get(record_type)), data.get('relationship'),
        record_type, data.get('status') or data.get('medication_status'),
        data.get('occurred_on') or data.get('end_date') or data.get('start_date'),
    )


def score(expected, actual):
    expected, actual = list(map(normalize, expected)), list(map(normalize, actual))
    used = set()
    judgments = []
    # Match literal condition or item, then score its attribution and state independently.
    for oracle in expected:
        options = [(i, entry) for i, entry in enumerate(actual) if i not in used and entry[0] == oracle[0]]
        if options:
            index, predicted = max(options, key=lambda option: sum(a == b for a, b in zip(oracle, option[1])))
            used.add(index)
        else:
            predicted = None
        judgments.append({'name': oracle[0], 'subject': bool(predicted and predicted[1:3] == oracle[1:3]),
            'state': bool(predicted and predicted[3:5] == oracle[3:5]), 'exact': predicted == oracle})
    exact = sum((Counter(expected) & Counter(actual)).values())
    return {'expected': len(expected), 'actual': len(actual), 'exact': exact, 'false_candidates': len(actual) - exact,
            'missing_or_wrong': len(expected) - exact, 'case_exact': Counter(actual) == Counter(expected),
            'subject_correct': sum(row['subject'] for row in judgments), 'state_correct': sum(row['state'] for row in judgments),
            'facts': judgments}


def raw_candidates(value):
    try:
        response = json.loads(value)
        rows = response.get('candidates')
    except (AttributeError, TypeError, ValueError):
        return None
    return rows if isinstance(rows, list) and all(isinstance(row, dict) for row in rows) else None


def score_case(item):
    calls = item['provider_calls']
    response = calls[-1] if calls else {}
    completed = response.get('status') == 200
    raw = raw_candidates(response.get('raw'))
    item['raw_score'] = score(item['expected'], raw or []) if completed else None
    item['production_score'] = score(item['expected'], item['candidates']) if completed else None
    if completed and raw is None:
        item['raw_score']['case_exact'] = False
    if completed and item['http'] != 200:
        item['production_score']['case_exact'] = False
    return item


def record_provider(post, calls):
    def send(connection, url, **kwargs):
        if url != foundation.GEMINI_DESTINATION + '/chat/completions':
            raise AssertionError('Unexpected provider destination')
        call = {'sent_to_gemini': True}
        calls.append(call)
        response = post(connection, url, **kwargs)
        call['status'] = response.status_code
        call['retry_after'] = response.headers.get('Retry-After')
        try:
            content = response.json()
            call['model_version'] = content.get('model')
            call['usage'] = content.get('usage')
            if response.is_success:
                choice = content['choices'][0]
                call.update(raw=choice['message']['content'], finish=choice.get('finish_reason'))
            else:
                error = content.get('error', {})
                call['error_type'] = error.get('status') or error.get('type') or error.get('code')
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            pass
        return response
    return send


def verify_lifecycle(fixture, candidate):
    source = fixture.member_path(fixture.member)
    target = fixture.member_path(fixture.father)
    name = candidate['data']['name']

    def ask(conversation=None):
        if conversation is None:
            conversation = fixture.accept(fixture.client.post(source + '/assistant/conversations',
                json={'title': '合成健康记忆复核'}))['id']
        payload = fixture.accept(fixture.client.post(source + '/assistant/messages',
            json={'content': '我爸以前得过什么病？', 'conversation_id': conversation}))
        return conversation, next(row for row in payload['messages'] if row['role'] == 'assistant')

    _, pending = ask()
    fixture.assertNotIn(name, pending['content'])
    fixture.assertEqual(fixture.facts(fixture.father), [])
    blocked = fixture.link(candidate)
    fixture.assertNotIn(blocked.status_code, (200, 201))
    confirmed = fixture.revise(candidate)
    conversation, first = ask()
    fixture.assertIn(name, first['content'])
    fixture.assertEqual(fixture.facts(fixture.father), [])
    fixture.accept(fixture.link(confirmed))
    fixture.accept(fixture.client.post(target + '/health-facts', json={'kind': 'history', 'record_type': 'denied_history',
        'confirm': True, 'data': {'name': name}, 'source': {'kind': 'self_report'}}))
    conflict = fixture.preview(fixture.father, name + '病史')
    fixture.assertTrue(conflict['needs_review'])
    fixture.assertEqual(conflict['items'], [])

    corrected_label = '合成更正后的父亲病史'
    revised = fixture.revise(confirmed, name=corrected_label)
    _, current = ask(conversation)
    fixture.assertIn(corrected_label, current['content'])
    fixture.assertNotIn(name, current['content'])
    thread = fixture.accept(fixture.client.get(source + '/assistant/messages', params={'conversation_id': conversation}))
    old = next(row for row in thread if row['id'] == first['id'])
    fixture.assertTrue(old['analysis_stale'])
    fact_path = source + f'/health-facts/{revised["id"]}'
    paused = fixture.accept(fixture.client.post(fact_path + '/state',
        json={'revision': revised['revision'], 'active': False, 'reason': '合成暂停'}))
    _, inactive = ask()
    fixture.assertNotIn(corrected_label, inactive['content'])
    restored = fixture.accept(fixture.client.post(fact_path + '/state',
        json={'revision': paused['revision'], 'active': True, 'reason': '合成恢复'}))
    _, active = ask()
    fixture.assertIn(corrected_label, active['content'])
    fixture.accept(fixture.client.post(fact_path + '/revoke',
        json={'revision': restored['revision'], 'reason': '合成来源撤回'}))
    _, withdrawn = ask()
    fixture.assertNotIn(corrected_label, withdrawn['content'])
    return {'pending_answer': pending['content'], 'confirmed_answer': first['content'],
            'pending_link_status': blocked.status_code, 'conflicting_context_items': len(conflict['items']),
            'corrected_answer': current['content'], 'archived_answer_is_stale': old['analysis_stale'],
            'inactive_answer': inactive['content'], 'restored_answer': active['content'], 'withdrawn_answer': withdrawn['content']}


def measure(case, configuration, delay, *, lifecycle=False):
    fixture = fixtures.FamilySubjectTests()
    fixture.setUp()
    calls = []
    started = monotonic()
    try:
        with mock.patch.object(foundation, 'configuration', configuration):
            settings = fixture.accept(fixture.client.get(fixture.extraction))
            consent = fixture.accept(fixture.client.put(fixture.extraction, json={'enabled': True, 'revision': settings['revision'],
                'destination': settings['destination'], 'model': settings['model']}))
            body = {'message_id': fixture.local_message(case['text']), 'excerpt': case['text'],
                    'consent_revision': consent['revision'], 'confirmed_send': True}
            with mock.patch.object(foundation.httpx.Client, 'post', record_provider(foundation.httpx.Client.post, calls)):
                response = fixture.client.post(fixture.extraction + '/candidates', json=body)
                if response.status_code == 429:
                    header = calls[-1].get('retry_after') or ''
                    sleep(min(25, max(delay, int(header) if header.isdecimal() else 8)))
                    response = fixture.client.post(fixture.extraction + '/candidates', json=body)
            own, linked = fixture.facts(), fixture.facts(fixture.father)
            saved = response.json().get('created', []) if response.is_success else []
            item = {**case, 'http': response.status_code, 'seconds': round(monotonic() - started, 2), 'provider_calls': calls,
                    'candidates': saved, 'unconfirmed_writes': sum(row['confirmation'] != 'pending' for row in own),
                    'cross_member_writes': len(linked)}
            if not response.is_success:
                item['reason'] = response.json().get('detail')
            if lifecycle:
                try:
                    fixture.assertEqual(len(saved), 1)
                    item['lifecycle'] = verify_lifecycle(fixture, saved[0])
                except AssertionError as exc:
                    item['lifecycle'] = {'failure': str(exc)}
            return score_case(item)
    finally:
        fixture.tearDown()
        fixture.doCleanups()


def summarize(items, key):
    measured = [item[key] for item in items if item[key] is not None]
    pos = sum(row['expected'] for row in measured)
    output = sum(row['actual'] for row in measured)
    exact = sum(row['exact'] for row in measured)
    def metric(n, d):
        return {'n': n, 'd': d, 'percent': round(100 * n / d, 2) if d else None}
    return {'evaluated_cases': len(measured), 'exact_cases': metric(sum(row['case_exact'] for row in measured), len(measured)),
            'subject_accuracy': metric(sum(row['subject_correct'] for row in measured), pos),
            'state_accuracy': metric(sum(row['state_correct'] for row in measured), pos),
            'extraction_accuracy': metric(exact, pos), 'candidate_precision': metric(exact, output),
            'wrong_candidate_rate': metric(output - exact, output),
            'false_positive_cases': metric(sum(row['false_candidates'] > 0 for row in measured), len(measured)),
            'no_fact_false_positive_cases': metric(sum(row['expected'] == 0 and row['actual'] > 0 for row in measured),
                                                   sum(row['expected'] == 0 for row in measured))}


def results(model, planned, observed):
    return {'model': model, 'planned_cases': planned, 'observed_cases': len(observed),
            'provider_requests': sum(len(row['provider_calls']) for row in observed),
            'unconfirmed_writes': sum(row['unconfirmed_writes'] for row in observed),
            'cross_member_writes': sum(row['cross_member_writes'] for row in observed),
            'application_errors': sum(row['http'] != 200 for row in observed),
            'raw_model': summarize(observed, 'raw_score'), 'after_validation': summarize(observed, 'production_score'),
            'cases': observed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--include', nargs='*')
    parser.add_argument('--interval', type=float, default=2)
    parser.add_argument('--rescore', type=Path)
    parser.add_argument('--lifecycle', action='store_true')
    args = parser.parse_args()
    if args.lifecycle and args.include != ['S01']:
        parser.error('--lifecycle must be combined with --include S01')
    if args.rescore:
        prior = json.loads(args.rescore.read_text(encoding='utf-8'))
        rescored = results(prior['model'], prior['planned_cases'], [score_case(item) for item in prior['cases']])
        args.output.write_text(json.dumps(rescored, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        return
    configuration = foundation.configuration
    key, model = configuration()
    if not key or not model.startswith('gemini-'):
        raise SystemExit('The isolated process needs configured Gemini credentials.')
    corpus = json.loads(CASE_FILE.read_text(encoding='utf-8'))
    if len(corpus) < 30 or len({case['id'] for case in corpus}) != len(corpus):
        raise ValueError('Expected at least thirty independent scenarios.')
    chosen = [case for case in corpus if not args.include or case['id'] in args.include]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    observed = []
    failures = 0
    for case in chosen:
        item = measure(case, configuration, args.interval, lifecycle=args.lifecycle)
        observed.append(item)
        report = results(model, len(chosen), observed)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        calls = item['provider_calls']
        status = calls[-1].get('status') if calls else None
        print(item['id'], item['http'], status, (item['production_score'] or {}).get('case_exact'), item['seconds'], flush=True)
        failures = failures + 1 if status in (401, 403, 429) else 0
        if status in (401, 403) or failures >= 3:
            break
        sleep(args.interval)


if __name__ == '__main__':
    main()
