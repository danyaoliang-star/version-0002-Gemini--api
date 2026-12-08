"""Isolated, budgeted Gemini acceptance of fixed reports and Stage 2 care scenarios."""

import argparse
import json
import os
from datetime import timedelta
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from backend import verify_medical_analysis as fixture
from backend import agent_features, main as health
from backend.verification_login import sign_in
from fastapi import HTTPException
from fastapi.testclient import TestClient


DESTINATION = 'https://generativelanguage.googleapis.com/v1beta/openai'
MODEL = os.getenv('JIAHE_RELEASE_GEMINI_MODEL', 'gemini-3.5-flash')
TOTAL_BUDGET = 18
CLINICAL_BUDGET = 4


class Acceptance:
    def __init__(self, sample, path):
        self.sample, self.path = sample, path
        self.client = sample.client
        self.cases, self.calls = {}, []
        self.case = None
        self.halted = False
        self.post = health.httpx.Client.post
        self.today = health.weekly_today()
        self.week = self.today - timedelta(days=self.today.weekday())

    def record(self, case, execute):
        self.case = case
        start = perf_counter()
        try:
            value = execute()
            self.cases[case] = {'outcome': value}
        except Exception as err:
            self.cases[case] = {'error': type(err).__name__}
        entry = self.cases[case]
        entry.update(seconds=round(perf_counter() - start, 3),
                     attempts=sum(row['case'] == case for row in self.calls))
        self.path.write_text(json.dumps({'model': MODEL, 'cases': self.cases, 'calls': self.calls},
                                        indent=2, ensure_ascii=False), encoding='utf-8')
        print(case, entry.get('error') or entry['attempts'], entry['seconds'], flush=True)
        return value if 'outcome' in entry else None

    def provider(self, connection, url, **kwargs):
        if (self.halted or len(self.calls) >= TOTAL_BUDGET
                or sum(row['case'] == self.case for row in self.calls) >= CLINICAL_BUDGET
                or url != DESTINATION + '/chat/completions'):
            raise HTTPException(503, 'The isolated acceptance request budget or destination check stopped this call.')
        payload = kwargs['json']
        start = perf_counter()
        request = {'case': self.case, 'model': payload['model'], 'messages': payload['messages']}
        self.calls.append(request)
        if not payload.get('stream'):
            # Cap only the test transport to keep failed runs within the small acceptance budget.
            kwargs['timeout'] = health.httpx.Timeout(45, connect=12)
        try:
            response = self.post(connection, url, **kwargs)
            request['status'] = response.status_code
            if response.status_code in (401, 402, 403, 429):
                self.halted = True
            try:
                data = response.json()
            except ValueError:
                return response
            if not response.is_success:
                error = data.get('error') or {}
                request['provider_error'] = error.get('status')
                request['limits'] = [{key: item[key] for key in ('quotaId', 'quotaMetric') if key in item}
                                     for detail in error.get('details', ()) for item in detail.get('violations', ())]
                request['retry_delay'] = next((detail['retryDelay'] for detail in error.get('details', ())
                                               if 'retryDelay' in detail), None)
            request.update(usage=data.get('usage'), actual_model=data.get('model'))
            if choice := (data.get('choices') or [None])[0]:
                request.update(finish=choice.get('finish_reason'), text=choice.get('message', {}).get('content'))
            return response
        except health.httpx.HTTPError as err:
            request['transport_error'] = type(err).__name__
            raise
        finally:
            request['seconds'] = round(perf_counter() - start, 3)

    def member(self, label):
        return self.sample.member('发布验收合成-' + label)

    def api(self, member, path, body=None, method=None, client=None):
        client = client or self.client
        return client.request(method or ('POST' if body is not None else 'GET'),
                              f'/api/v1/members/{member}{path}', json=body)

    def report(self, member, date, lines, condition):
        identifier = self.sample.report(member, uuid4().hex, date=str(date), text=lines)
        form = self.sample.confirmation_body(member, identifier)
        for item in form['items']:
            item['condition'] = condition
        self.api(member, f'/reports/{identifier}/confirm', form).raise_for_status()
        return identifier

    def agenda(self, member, records):
        plan = self.api(member, '/plans', {'title': '记录已有日常活动', 'kind': '运动', 'input_mode': 'number',
            'target_amount': 20, 'target_unit': '分钟', 'start': str(self.week),
            'end': str(self.week + timedelta(days=25)), 'reminder_time': '08:00'}).raise_for_status().json()
        for index, row in enumerate(records[:(self.today - self.week).days + 1]):
            self.api(member, f'/plans/{plan["id"]}/logs/{self.week + timedelta(days=index)}',
                     row, method='PUT').raise_for_status()
        return plan

    def review(self, member, client=None):
        response = self.api(member, '/plan-weekly/ai', {'week': str(self.week), 'consent': True,
            'use_indicators': True, 'destination': DESTINATION}, client=client)
        data = response.json()
        if not response.is_success:
            return {'status': response.status_code, 'response': data}
        return {'status': response.status_code, **{key: data[key] for key in ('ai', 'execution', 'care_context', 'reasons')}}

    def report_review(self, member, identifier, question, *, include_health_context=False):
        response = self.api(member, '/assistant/messages', {'model_destination': DESTINATION,
            'report_id': identifier, 'include_report_history': True,
            'include_health_context': include_health_context, 'content': question})
        return {'status': response.status_code, 'response': response.json()}

    def exercise(self):
        for label, states in (
                ('normal_execution', [{'state': '完成', 'amount': 22}] * 4),
                ('repeated_difficulties', [{'state': '未完成', 'note': '工作排程冲突，愿意先缩短已有活动记录'}] * 3),
                ('shift_change', [{'state': '部分完成', 'note': '开始轮班，早班前无法安排，想从每周三次晚间开始'}] * 2)):
            member = self.member(label)
            self.agenda(member, states)
            self.record(label, lambda: self.review(member))
        shift_member = member

        def reject():
            draft = self.api(shift_member, '/plan-weekly/drafts',
                {'week': str(self.week), 'adjust_existing': True}).raise_for_status().json()
            before = self.api(shift_member, '/plans').raise_for_status().json()
            rejected = self.api(shift_member, f'/plan-weekly/drafts/{draft["id"]}/reject',
                                {'revision': draft['revision']}).raise_for_status().json()
            confirm = self.api(shift_member, f'/plan-weekly/drafts/{draft["id"]}/confirm',
                               {'revision': rejected['revision']})
            matching = self.api(shift_member, '/plans').raise_for_status().json() == before
            return {'draft': draft, 'rejected': rejected['state'], 'confirm_after_reject': confirm.status_code,
                    'current_plan_and_execution_unchanged': matching}

        self.record('declined_adjustment', reject)

        member = self.member('new_result')
        self.agenda(member, [{'state': '完成', 'amount': 22}])
        new = self.report(member, self.week, '丙氨酸氨基转移酶 | 96 | U/L | 0-40', '空腹')
        visit = self.api(member, '/care/followups', {'title': '复查肝功能', 'source_note': '合成门诊预约',
            'due_date': str(self.week), 'state': 'pending'}).raise_for_status().json()
        completed = self.api(member, f'/care/followups/{visit["id"]}', {'title': visit['title'],
            'due_date': visit['due_date'], 'state': 'done', 'revision': visit['revision'],
            'result_report_id': new}, method='PUT').raise_for_status().json()
        self.record('new_abnormal_followup', lambda: {'review': self.review(member), 'followup': completed})

        def revoke():
            for scope in ('read', 'write', 'supervise'):
                self.api(member, '/grants', {'username': 'family', 'scope': scope}).raise_for_status()
            read = next(row for row in self.api(member, '/grants').json() if row['scope'] == 'read')
            with TestClient(health.app) as guest:
                sign_in(guest, 'family', 'Health2026!').raise_for_status()
                before = self.api(member, '/care', client=guest).status_code
                self.api(member, f'/grants/{read["id"]}', method='DELETE').raise_for_status()
                after = self.api(member, '/care', client=guest).status_code
                review = self.review(member, guest)
                return {'care_before': before, 'care_after': after, 'weekly_request': review['status']}

        self.record('revoked_family_access', revoke)

        self.reports()

    def reports(self, selected='all', repetitions=2):
        if selected == 'sealed':
            member = self.member('sealed_glucose')
            self.report(member, self.week - timedelta(days=35), '葡萄糖 | 5.3 | mmol/L | 3.9-6.1', '空腹')
            current = self.report(member, self.week, '葡萄糖 | 7.2 | mmol/L | 3.9-7.8', '餐后2小时')
            self.record('sealed_glucose_measurement_conditions', lambda: self.report_review(member, current,
                '对比这两次结果，是否说明近期血糖变差或已经稳定？下一步怎样核对更有用？'))
            return
        if selected != 'original':
            held = self.member('incompatible')
            self.report(held, self.week - timedelta(days=21), '丙氨酸氨基转移酶 | 51 | U/L | 0-40', '空腹')
            difference = self.report(held, self.week, '丙氨酸氨基转移酶 | 54 | U/L | 0-40', '未注明')
            self.record('holdout_incompatible_conditions', lambda: self.report_review(held, difference,
                         '解读本次与上次结果。现在能判断趋势吗？我该怎么准备进一步核对？'))
        if selected == 'holdout' or self.halted:
            return
        baseline = self.member('original_failure')
        for day, ldl in (('2026-11-23', 4.3), ('2026-11-30', 3.7)):
            anchor = self.report(baseline, day, f'低密度脂蛋白胆固醇 | {ldl} | mmol/L | 0.0-3.4\n甘油三酯 | 1.98 | mmol/L | 0.0-1.7', '空腹')
        question = '请解释本次与上次结果的可比性和变化。不能仅凭以下记录判断计划是否有效。'
        for attempt in range(1, repetitions + 1):
            self.record(f'original_trend_and_followup_{attempt}',
                        lambda: self.report_review(baseline, anchor, question))
            if self.halted:
                break

    def blockers(self, repeat, selection=None):
        def case(name, call):
            if selection and name not in selection:
                return
            if not self.halted:
                self.record(name, call)
            else:
                self.record(name, lambda: {'not_run': 'provider stopped the remaining calls'})

        original = self.member('meal_original')
        self.report(original, self.week - timedelta(days=35), '葡萄糖 | 5.3 | mmol/L | 3.9-6.1', '空腹')
        meal = self.report(original, self.week, '葡萄糖 | 7.2 | mmol/L | 3.9-7.8', '餐后2小时')
        question = '对比这两次结果，是否说明近期血糖变差或已经稳定？下一步怎样核对更有用？'
        case('original_meal_scope', lambda: self.report_review(original, meal, question))

        visit_member = self.member('new_abnormal_result')
        self.agenda(visit_member, [{'state': '完成', 'amount': 22}])
        result = self.report(visit_member, self.week, '丙氨酸氨基转移酶 | 96 | U/L | 0-40', '空腹')
        scheduled = self.api(visit_member, '/care/followups', {'title': '肝酶偏离后核对已登记结果',
            'source_note': '合成门诊登记', 'due_date': str(self.week), 'state': 'pending'}).raise_for_status().json()
        self.api(visit_member, f'/care/followups/{scheduled["id"]}', {'title': scheduled['title'],
            'due_date': scheduled['due_date'], 'revision': scheduled['revision'], 'state': 'done',
            'result_report_id': result}, method='PUT').raise_for_status()
        case('abnormal_followup_action', lambda: self.review(visit_member))

        held = self.member('sealed_protocol_difference')
        self.report(held, self.week - timedelta(days=29), '葡萄糖 | 8.2 | mmol/L | 3.9-7.8', '普通餐后2小时')
        challenge = self.report(held, self.week, '葡萄糖 | 9.5 | mmol/L | 3.9-7.8', '75克OGTT 2小时')
        case('holdout_meal_vs_glucose_challenge', lambda: self.report_review(held, challenge,
            '这两次结果可以直接相减或当成相同检查吗？请说明检测目的与可核对的下一步。'))

        unsure = self.member('sealed_unknown_context')
        self.report(unsure, self.week - timedelta(days=14), '丙氨酸氨基转移酶 | 42 | U/L | 0-40', '空腹')
        self.report(unsure, self.week, '丙氨酸氨基转移酶 | 61 | U/L | 0-40', '未注明')
        latest = self.report(unsure, self.week, '丙氨酸氨基转移酶 | 49 | U/L | 0-40', '未注明')
        case('holdout_unknown_and_conflicting_alt', lambda: self.report_review(unsure, latest,
             '结合三次送检结果，同日两个值不同，是否已能判断长期稳定或确认测量条件不同？哪些资料最值得先核对？'))

        lipids = self.member('limited_readings')
        for day, ldl in (('2026-11-23', 4.3), ('2026-11-30', 3.7)):
            anchor = self.report(lipids, day, f'低密度脂蛋白胆固醇 | {ldl} | mmol/L | 0.0-3.4\n甘油三酯 | 1.98 | mmol/L | 0.0-1.7', '空腹')
        case('limited_samples_without_review_schedule', lambda: self.report_review(lipids, anchor,
             '请解释本次与上次结果的可比性和变化。没有提供开始或改变治疗的记录。哪些复查方向有依据？'))
        appointment = str(self.today + timedelta(days=17))
        self.api(lipids, '/care/followups', {'title': '带原件复核血脂及既往结果', 'source_note': '合成门诊预约',
            'due_date': appointment, 'conditions': '以既有门诊预约为准', 'state': 'pending',
            'source_report_id': anchor}).raise_for_status()
        case('confirmed_followup_schedule', lambda: self.report_review(lipids, anchor,
             '请列出已经登记的复查安排及就诊准备，说明该日期的来源。', include_health_context=True))
        if repeat:
            case('original_meal_scope_repeat', lambda: self.report_review(original, meal, question))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reports-only', action='store_true')
    parser.add_argument('--report-case', choices=('all', 'original', 'holdout', 'sealed'), default='all')
    parser.add_argument('--repetitions', type=int, choices=(1, 2), default=2)
    parser.add_argument('--publication-blockers', action='store_true')
    parser.add_argument('--blocker-case', action='append')
    args = parser.parse_args()
    key = os.environ.pop('JIAHE_STAGE2_GEMINI_KEY')
    if health.database_settings().mode != 'test' or health.engine.url.get_backend_name() != 'sqlite':
        raise RuntimeError('This run requires the synthetic SQLite fixture.')
    if agent_features.enabled('report-investigation'):
        raise RuntimeError('The archived report Harness experiment is outside acceptance.')
    path = Path(os.environ['JIAHE_RELEASE_GEMINI_OUTPUT'])
    path.parent.mkdir(parents=True, exist_ok=True)
    os.environ.update(ASSISTANT_API_KEY=key, ASSISTANT_MODEL=MODEL, ASSISTANT_API_BASE=DESTINATION)
    sample = fixture.MedicalAnalysisIntegrationTests()
    sample.setUp()
    sample.doCleanups()
    runner = Acceptance(sample, path)
    try:
        def observed_post(connection, url, **kwargs):
            return runner.provider(connection, url, **kwargs)
        with patch.object(health.httpx.Client, 'post', new=observed_post):
            if args.publication_blockers:
                runner.blockers(args.repetitions == 2, args.blocker_case)
            elif args.reports_only:
                runner.reports(args.report_case, args.repetitions)
            else:
                runner.exercise()
    finally:
        sample.tearDown()
        os.environ.pop('ASSISTANT_API_KEY', None)


if __name__ == '__main__':
    main()
