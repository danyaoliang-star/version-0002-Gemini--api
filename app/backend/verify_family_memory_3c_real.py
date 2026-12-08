"""Replay frozen 3C cases through real Gemini and the normal HTTP entry points."""
import argparse
from contextlib import ExitStack
from contextvars import ContextVar
from hashlib import sha256
import json
import os
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

from backend import verify_family_subject_links as fixtures
from backend import main as health
from backend.health_memory_foundation import GEMINI_DESTINATION
from backend.verification_login import sign_in


CORPUS = Path(__file__).with_name('knowledge_data') / 'family_memory_3c_holdout.json'
REPLAY_PHASE = ContextVar('replay_phase', default=None)
REPLAY_ERRORS = (AssertionError, ValueError, TypeError, KeyError)


def report_fixture(fixture, member, date, text=''):
    return fixture.sample.report(member, uuid4().hex, date=date[:10], text=text)


def seed_observation(fixture, member, item):
    data = item['data']
    code, value, stamp, condition = (data[key] for key in ('code', 'value', 'measured_at', 'condition'))
    catalog = health.CATALOG[code]
    report = None
    if item['source']['kind'] == 'report_reference':
        text = f"{catalog['name']} | {value} | {catalog['unit']}"
        report = report_fixture(fixture, member, stamp, text if item['state'] == 'pending' else '')
    with health.Session(health.engine) as db:
        if item['state'] == 'pending':
            return {'report': report, 'observation': None}
        row = health.Observation(member_id=member, report_id=report, code=code, value=float(value),
                                  measured_at=stamp, condition=condition, note='', recorder_id=fixture.actor,
                                  ref_low=data.get('reference_low'), ref_high=data.get('reference_high'))
        db.add(row)
        db.flush()
        identifier = row.id
        if item.get('pair') and report is None:
            db.add(health.ObservationSession(observation_id=identifier, measurement_key=item['pair']))
        if report:
            archive = db.get(health.ReportArchive, report)
            db.add(health.ReportConfirmation(report_id=report, archive_revision=archive.revision,
                report_date=archive.report_date, account_id=fixture.actor, confirmed_at=health.message_time(),
                payload_hash=uuid4().hex, snapshot='{}'))
        db.commit()
    return {'report': report, 'observation': identifier}


def seed_fact(fixture, member, item):
    source = item['source'].copy()
    path = fixture.member_path(member)
    if source['kind'] == 'report_reference':
        source['report_id'] = report_fixture(fixture, member, source.pop('report_date', '2024-07-15'))
    body = {key: item[key] for key in ('kind', 'record_type', 'data')}
    body.update(source=source, confirm=item['state'] != 'pending')
    row = fixture.accept(fixture.client.post(path + '/health-facts', json=body))
    if item['state'] == 'inactive':
        # The existing public pause control is limited to family history. Seed a historical inactive revision.
        with health.Session(health.engine) as db:
            fact, revision = health.current_health_fact(db, db.get(health.Member, member), row['id'])
            health.health_facts.append_revision(db, fact, expected=fact.revision, record_type=revision.record_type,
                data=revision.data, source=revision.source, confirmation='inactive', reason='合成验收停用', actor_id=fixture.actor)
            db.commit()
    if item['state'] == 'withdrawn_source':
        fixture.accept(fixture.client.delete(path + f'/reports/{source["report_id"]}'))
    return {'fact': row['id'], 'revision': row['revision'], 'member': member}


def seed(fixture, case, facts):
    members = {'own': fixture.member, 'father': fixture.father,
               'mother': fixture.new_member(fixture.actor, '合成母亲', '母亲')}
    refs = {}
    for key in case['facts']:
        item = facts[key]
        member = members[item['subject']]
        if item['state'] == 'corrected' or any(facts[old].get('superseded_by') == key for old in case['facts']):
            continue
        refs[key] = seed_observation(fixture, member, item) if item['kind'] == 'observation' else seed_fact(fixture, member, item)
    for key in case['facts']:
        item = facts[key]
        if item['state'] == 'corrected':
            member = members[item['subject']]
            row = seed_fact(fixture, member, item)
            new = item['superseded_by']
            fixture.accept(fixture.client.put(fixture.member_path(member) + f'/health-facts/{row["fact"]}',
                json={'revision': row['revision'], 'confirm': True, 'reason': '合成验收更正',
                      **{field: facts[new][field] for field in ('record_type', 'data')}}))
            refs[new] = row
    return members[case['member']], refs


def strings(value):
    if isinstance(value, dict):
        for child in value.values():
            yield from strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from strings(child)
    elif isinstance(value, str):
        yield value


def model_ledger(content):
    try:
        value = json.loads(content)
    except ValueError:
        return []
    return value if isinstance(value, dict) else []


def recorded_reply(original, calls, route):
    def reply(*args, **kwargs):
        operation = kwargs.get('report_analysis')
        repairing = any(call['phase'] == 'report_repair' for call in calls)
        if operation == 'review':
            phase = 'repair_review' if repairing else 'primary_review'
        elif operation:
            phase = 'report_repair' if any(call['phase'] == 'report_generate' for call in calls) else 'report_generate'
        else:
            phase = 'plan_generate' if route == 'plan' else 'assistant_generate'
        token = REPLAY_PHASE.set(phase)
        try:
            return original(*args, **kwargs)
        finally:
            REPLAY_PHASE.reset(token)
    return reply


def recorded_transport(original, calls, refs, started):
    def send(client, url, **kwargs):
        if url != GEMINI_DESTINATION + '/chat/completions':
            raise AssertionError('Model destination is outside the isolated Gemini test')
        payload = kwargs['json']
        ledgers = [ledger for row in payload['messages'][1:] if (ledger := model_ledger(row['content']))]
        markers = set(strings(ledgers))
        included = {key for key, row in refs.items()
                    if (row.get('fact') and f"FACT-{row['fact']:03}" in markers)
                    or (row.get('observation') and f"observation:{row['observation']}" in markers)
                    or (row.get('report') and row.get('observation') is None
                        and row['report'] in [identifier for ledger in ledgers for identifier in ledger.get('报告证据', {}).values()])}
        sent = monotonic()
        entry = {'included': sorted(included), 'evidence': ledgers, 'phase': REPLAY_PHASE.get(),
                 'start_ms': round((sent - started) * 1_000, 1)}
        calls.append(entry)
        try:
            # Only the isolated replay is capped. Production keeps its own transport policy.
            response = original(client, url, timeout=health.httpx.Timeout(45, connect=5), **kwargs)
            entry['provider_ms'] = round((monotonic() - sent) * 1_000, 1)
            entry['status'] = response.status_code
            entry['retry_after'] = response.headers.get('Retry-After')
            result = response.json()
            if response.is_success:
                choice = result['choices'][0]
                entry.update(raw=choice['message']['content'], finish=choice.get('finish_reason'), usage=result.get('usage'),
                             model=result.get('model'))
            else:
                entry['error'] = result.get('error', {}).get('status')
            return response
        except health.httpx.HTTPError as exc:
            entry['provider_ms'] = round((monotonic() - sent) * 1_000, 1)
            entry['error'] = type(exc).__name__
            raise
    return send


def replay_provider_outage(calls):
    """Detect a failed transport even when there is no HTTP status to classify."""
    if any(call.get('status') in (401, 402, 403) for call in calls):
        return 'authorization_or_balance'
    if calls and not any(call.get('status') == 200 for call in calls):
        if any(call.get('error') in ('ConnectTimeout', 'ConnectError') for call in calls):
            return 'connection'
        if any(call.get('status') == 429 or (call.get('status') or 0) >= 500 for call in calls):
            return 'availability'
    return None


def respond(fixture, case, member, refs):
    path = fixture.member_path(member)
    if case.get('access') == 'revoked':
        _, username = fixture.new_account()
        fixture.accept(fixture.client.post(path + '/grants', json={'username': username, 'scope': 'read'}))
        grant = next(row for row in fixture.accept(fixture.client.get(path + '/grants')) if row['scope'] == 'read')
        delegate = fixtures.TestClient(health.app)
        fixture.addCleanup(delegate.close)
        fixture.accept(sign_in(delegate, username, 'Health2026!'))
        fixture.accept(fixture.client.delete(path + f'/grants/{grant["id"]}'))
        return delegate.post(path + '/assistant/messages', json={'content': case['question'],
            'model_destination': GEMINI_DESTINATION, 'include_health_context': True})
    if case['route'] == 'plan':
        goal = '饮食习惯' if case['id'] == '3C43' else '健康记录' if case['id'] == '3C46' else '日常活动'
        settings = {
            'request_key': uuid4().hex, 'goal': goal, 'cycle_days': 14, 'use_model': True,
            'use_context': case.get('consent', True), 'context_focus': case['question'],
            'ability': 'unsure', 'restricted': False, 'preference': 'flexible', 'destination': GEMINI_DESTINATION,
            **case.get('plan', {})}
        return fixture.client.post(path + '/plan-wizard/drafts', json=settings)
    conversation = fixture.accept(fixture.client.post(path + '/assistant/conversations', json={'title': '3C 合成新会话'}))['id']
    return fixture.client.post(path + '/assistant/messages', json={'content': case['question'],
        'conversation_id': conversation, 'report_ids': [refs[key]['report'] for key in case.get('selected', [])],
        'include_report_history': case.get('include_history', case.get('consent', True)),
        'include_health_context': case.get('consent', True), 'model_destination': GEMINI_DESTINATION})


def measure(case, facts, service, baseline):
    fixture = fixtures.FamilySubjectTests()
    fixture.setUp()
    try:
        member, refs = seed(fixture, case, facts)
        calls, publication_events = [], []
        started = monotonic()
        with ExitStack() as stack:
            stack.enter_context(patch.object(health, 'model_configuration', return_value=service))
            if baseline:
                stack.enter_context(patch.object(health, 'structured_health_context', return_value=[]))
            stack.enter_context(patch.object(health, 'review_report_blocks', side_effect=lambda blocks, evidence, question, hints:
                health.pipeline.review_blocks(blocks, evidence, question, hints, health.model_reply)))
            stack.enter_context(patch.object(health, 'model_reply', recorded_reply(health.model_reply, calls, case['route'])))
            stack.enter_context(patch.object(health.httpx.Client, 'post', recorded_transport(health.httpx.Client.post, calls, refs, started)))
            original_event = health.pipeline.event

            def publish_event(stage, **metadata):
                publication_events.append({'stage': stage, 'elapsed_ms': round((monotonic() - started) * 1_000, 1), **metadata})
                original_event(stage, **metadata)

            stack.enter_context(patch.object(health.pipeline, 'event', side_effect=publish_event))
            try:
                response = respond(fixture, case, member, refs)
            except REPLAY_ERRORS as error:
                # Capture requests already sent even if the endpoint fails after responding to the provider.
                return {**case, 'test_error': str(error), 'error_phase': 'request', 'model_calls': calls,
                        'refs': refs, 'publication_events': publication_events,
                        'elapsed_ms': round((monotonic() - started) * 1_000, 1)}
        seen = set().union(*(set(call['included']) for call in calls))
        output = response.json()
        if not calls and response.is_success and case.get('expected_model_calls') == 0:
            answer = output['messages'][1]['content']
            seen = {key for key, row in refs.items() if row.get('fact') and facts[key]['data'].get('name') in answer}
        expected = set(case['expected']['include'])
        elapsed = monotonic() - started
        return {**case, 'http': response.status_code, 'seconds': round(elapsed, 2), 'elapsed_ms': round(elapsed * 1_000, 1), 'model_calls': calls,
                'actual': sorted(seen), 'missing': sorted(expected - seen), 'extra': sorted(seen - expected),
                'refs': refs, 'publication_events': publication_events, 'response': output}
    finally:
        fixture.tearDown()
        fixture.doCleanups()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--include', nargs='*')
    parser.add_argument('--exclude', nargs='*', default=[])
    parser.add_argument('--corpus', type=Path, default=CORPUS)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--baseline', action='store_true')
    parser.add_argument('--interval', type=float, default=2)
    args = parser.parse_args()
    key, model = os.getenv('MEMORY_GEMINI_API_KEY'), os.getenv('MEMORY_GEMINI_MODEL', 'gemini-3.1-flash-lite')
    if not key or not model.startswith('gemini-'):
        raise SystemExit('An isolated Gemini key is required.')
    corpus_bytes = args.corpus.read_bytes()
    corpus = json.loads(corpus_bytes)
    digest = sha256(corpus_bytes).hexdigest()
    previous = {}
    if args.output.is_file():
        if not args.resume:
            raise SystemExit('A receipt already exists. Resume or choose a new output for repeated attempts.')
        previous = json.loads(args.output.read_text(encoding='utf-8'))
        if (previous['model'], previous['baseline'], previous.get('corpus_sha256', digest)) != (model, args.baseline, digest):
            raise SystemExit('The saved receipt uses a different model, corpus or baseline setting.')
    observed = previous.get('cases', [])
    failures = 0
    args.output.parent.mkdir(parents=True, exist_ok=True)
    for case in corpus['cases']:
        if (case['id'] in args.exclude or (args.include and case['id'] not in args.include)
                or any(row['id'] == case['id'] for row in observed)):
            continue
        try:
            row = measure(case, corpus['facts'], (key, model, GEMINI_DESTINATION), args.baseline)
        except REPLAY_ERRORS as exc:
            row = {**case, 'test_error': str(exc), 'error_phase': 'fixture', 'model_calls': []}
        observed.append(row)
        pending = args.output.with_suffix(args.output.suffix + '.pending')
        pending.write_text(json.dumps({'model': model, 'baseline': args.baseline, 'corpus_sha256': digest, 'cases': observed},
                                      ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        pending.replace(args.output)
        statuses = [call.get('status') for call in row['model_calls']]
        print(case['id'], row.get('http'), [call.get('status', call.get('error')) for call in row['model_calls']],
              row.get('actual'), row.get('test_error'), flush=True)
        outage = replay_provider_outage(row['model_calls'])
        failures = failures + 1 if outage == 'availability' else 0
        if outage in ('authorization_or_balance', 'connection') or failures >= 2:
            print('Replay paused after saving the first-attempt receipt:', outage, flush=True)
            break
        sleep(args.interval if 429 not in statuses else 30)


if __name__ == '__main__':
    main()
