"""Compare local fallback, fixed tools and live Agent selection on synthetic cases."""
import argparse
import json
import os
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

# Set the isolated database before importing any application module.
if os.getenv('JIAHE_TEST_MYSQL_URL'):
    raise SystemExit('This evaluation requires SQLite. Clear JIAHE_TEST_MYSQL_URL before running.')
from backend import verify_medical_analysis as fixture
from backend import main as health, report_agent
from backend.knowledge import KnowledgeChunk, KnowledgeDocument


@dataclass(frozen=True)
class Case:
    name: str
    question: str
    reports: tuple[int, ...]
    required_text: str
    expected_tools: frozenset[str]
    followup: int | None = None
    prepare: bool = False
    waiting: bool = False
    citation: str | None = None


def seed_cases(client, sample, member):
    first = sample.report(member, 'route-first', date='2025-01-03')
    second = sample.report(member, 'route-second', date='2025-02-03',
                           text='低密度脂蛋白胆固醇 | 2.80 | mmol/L | 0.00-3.12')
    incompatible = sample.report(member, 'route-different', date='2025-03-03',
                                 text='谷丙转氨酶 | 28 | U/L | 0-40')
    date = '2027-02-08'
    result = client.post(f'/api/v1/members/{member}/care/followups',
                         json={'title': '合成复查', 'due_date': date})
    result.raise_for_status()
    visit = result.json()['id']
    with health.Session(health.engine) as db:
        doc = KnowledgeDocument(source_key='route-eval-lipid', title='合成血脂复查依据',
                                version='QA v1', publisher='QA', url='https://example.test/route-eval',
                                rights='Synthetic fixture', review_state='approved', enabled=True)
        db.add(doc)
        db.flush()
        excerpt = '低密度脂蛋白胆固醇（LDL-C）复查时，需结合既有报告的测量条件和可比性。'
        chunk = KnowledgeChunk(document_id=doc.id, entry_key='ldl', title='低密度脂蛋白胆固醇复查',
                               summary=excerpt, original_text=excerpt, category='full_text', topic='血脂',
                               keywords=['ldl', 'LDL-C', '低密度脂蛋白胆固醇'], audience='', required_facts=[],
                               applicability='', section='复查结果对照', digest='route-eval-ldl-v1',
                               review_state='approved', enabled=True)
        db.add(chunk)
        db.flush()
        citation = f'KB-{chunk.id:03d}'
        db.commit()
    compare = frozenset({'read_selected_reports', 'compare_measurements'})
    return [
        Case('compare_values', '比较两次低密度脂蛋白胆固醇 LDL-C 的数值变化，只需要差值。',
             (first, second), '减少 0.7 mmol/L', compare),
        Case('missing_second', '比较两次低密度脂蛋白胆固醇 LDL-C，我现在手头只有一份。',
             (first,), '请选择两份', frozenset(), waiting=True),
        Case('no_common_indicator', '比较这两份报告的共同指标，如果没有请说明。',
             (first, incompatible), '暂未找到日期明确、项目及单位可比的结果', compare),
        Case('followup_date', '只核对我选定的复查日期。', (), date, frozenset({'read_followup'}),
             followup=visit, prepare=True),
        Case('followup_missing', '准备复查，暂时没有选复查安排和报告。', (), '尚未选择已登记的复查安排',
             frozenset(), prepare=True),
        Case('followup_evidence', '核对这次复查日期，对比两份 LDL-C 报告，并附上已审知识库里的低密度脂蛋白胆固醇复查依据。',
             (first, second), '减少 0.7 mmol/L', compare | {'read_followup', 'search_guidelines'},
             followup=visit, prepare=True, citation=citation),
    ]


def fixed_tools(run):
    """Use report counts and the selected form fields with a fixed retrieval step."""
    def call(name, **values):
        result = run.execute(name, report_agent.TOOLS[name][0](**values))
        run.trace.append({'tool': name, 'ok': 'error' not in result})
        return result

    if run.skill.name == report_agent.COMPARE_SKILL and len(run.identifiers) < 2:
        return 'waiting_reports'
    if run.followup_id:
        call('read_followup')
    if run.identifiers:
        reports = call('read_selected_reports')['reports']
        if len(reports) == 2:
            call('compare_measurements', report_refs=[row['ref'] for row in reports])
        call('search_guidelines', topic='复查与报告结果对照')
    return 'done'


def evaluate(client, root, chat, destination, case, route):
    dry_reply = patch('backend.report_agent.request_tool_calls', return_value={'content': ''})
    fixed = patch.object(report_agent.ComparisonRun, 'investigate', fixed_tools)
    control = {'local': dry_reply, 'fixed': fixed, 'harness': nullcontext()}[route]
    with control, patch.object(report_agent, 'observe', wraps=report_agent.observe) as saved:
        response = client.post(root + '/report-comparison', json={
            'request_id': str(uuid4()), 'conversation_id': chat, 'destination': destination,
            'report_ids': case.reports, 'question': case.question, 'followup_id': case.followup,
            'skill': report_agent.FOLLOWUP_SKILL if case.prepare else report_agent.COMPARE_SKILL,
        })
    response.raise_for_status()
    result = response.json()
    state = result['comparison_task']['state']
    trace = result['comparison_task']['trace'][-1]
    _, _, _, _, _, duration, run, reason = saved.call_args.args
    returned = {row['report_id'] for row in result.get('report_sources', [])}
    expected = set() if case.waiting else set(case.reports)
    text_ok = case.required_text in result['content'] and (
        not case.citation or (f'[{case.citation}]' in result['content'] and '2027-02-08' in result['content']))
    attempted = [step['tool'] for step in trace['steps']]
    successful = {step['tool'] for step in trace['steps'] if step['ok']}
    return {'case': case.name, 'route': route, 'state': state, 'passed': (
        state == ('waiting_reports' if case.waiting else 'done') and returned == expected and text_ok),
        'report_scope_ok': returned == expected, 'tools': attempted,
        'missing_expected_tools': sorted(case.expected_tools - successful),
        'extra_calls': sum(tool not in case.expected_tools | {'load_skill'} for tool in attempted),
        'failed_tool_calls': len(attempted) - sum(step['ok'] for step in trace['steps']),
        'fallback': trace['fallback'] if route == 'harness' else None,
        'reason': (reason or run.fallback_reason) if route == 'harness' and run else reason,
        'model_calls': run.model_calls if run and route == 'harness' else 0,
        'input_tokens': run.input_tokens if run else 0, 'output_tokens': run.output_tokens if run else 0,
        'duration_ms': duration}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Send only the built-in synthetic cases to the configured model.')
    args = parser.parse_args()
    if (health.DATA.resolve() != (Path(fixture.temporary.name) / 'files').resolve()
            or health.engine.url.get_backend_name() != 'sqlite'):
        parser.error('This evaluation requires the isolated SQLite fixture.')
    if args.live and not all(health.model_configuration()):
        parser.error('--live requires an existing application model configuration in the environment.')
    destination = health.model_configuration()[2] if args.live else 'https://fixture.test/v1'
    configuration = nullcontext() if args.live else patch.object(
        health, 'model_configuration', return_value=('unused', 'offline-fixture', destination))
    with configuration, patch.dict(os.environ, {'HEALTH_INBOX_WORKER': '0', 'KNOWLEDGE_DEBUG': '0', 'KNOWLEDGE_LOG': '0'}):
        sample = fixture.MedicalAnalysisIntegrationTests()
        sample.setUp()
        try:
            member = sample.member('评测用合成成员')
            root = f'/api/v1/members/{member}/assistant'
            cases = seed_cases(sample.client, sample, member)
            routes = ('local', 'fixed', 'harness') if args.live else ('local', 'fixed')
            for route in routes:
                for case in cases:
                    response = sample.client.post(root + '/conversations', json={})
                    response.raise_for_status()
                    result = evaluate(sample.client, root, response.json()['id'], destination, case, route)
                    print(json.dumps(result), flush=True)
        finally:
            sample.tearDown()
            sample.doCleanups()
            health.engine.dispose()
            fixture.temporary.cleanup()


if __name__ == '__main__':
    main()
