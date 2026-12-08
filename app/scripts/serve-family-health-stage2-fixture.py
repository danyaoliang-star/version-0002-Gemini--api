"""Serve only a freshly isolated, synthetic browser-test database on loopback."""

import sys
import tempfile
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from backend.database_config import configure_test_database


def configure_medical_browser_model(health, port, *, stage4b=False):
    """Keep the real app pipeline and substitute the model at the call boundary."""
    destination = f'http://127.0.0.1:{port}/stage3d-fixture/model'
    calls = {'chat': 0, 'report': 0, 'review': 0, 'plan': 0}
    if stage4b:
        calls['chat_fact_names'] = []
        calls['chat_legacy_notes'] = []
    health.model_configuration = lambda: ('local-browser-fixture', 'stage3d-browser-fixture', destination)

    def reply(system, history, question, *, report_analysis=False, evidence=None, cancellable=False, delta=None):
        from fastapi import HTTPException

        health.check_model_send()
        if report_analysis == 'review':
            calls['review'] += 1
            payload = json.loads(question)
            blocks = list(map(int, payload['草稿']))
            return json.dumps({'issues': [], 'independent': blocks, 'time_checks': [],
                'observation_scope': [{'block': block, 'kind': 'none'} for block in blocks]}, ensure_ascii=False)
        if report_analysis:
            calls['report'] += 1
            reference, = evidence.get('报告证据', {})
            return (f'这次报告记录的低密度脂蛋白胆固醇为 3.8 mmol/L [{reference}]。'
                    '这只是本次的实测结果。\n\n虚构报告来源 [REPORT-888888]。')
        if evidence is None:
            calls['plan'] += 1
            choice = json.loads(question)['choices'][0]
            return json.dumps({'tasks': [{'id': choice['id'], 'days': 7,
                'sessions': 1 if choice.get('once') else 3, 'focus': 'measurement',
                'fact_ids': choice.get('fact_ids', [])}]}, ensure_ascii=False)
        calls['chat'] += 1
        facts = evidence.get('个体化背景', {}).get('结构化健康事实', [])
        if stage4b:
            if '连接失败演练' in question:
                raise HTTPException(502, '模型连接失败，请稍后重试。')
            calls['chat_fact_names'] = [item['name'] for item in facts]
            calls['chat_legacy_notes'] = [item['内容'] for item in
                evidence.get('个体化背景', {}).get('用户自述健康记忆', [])]
            lines = [f"档案填报记录了{item['name']} [{item['id']}]。" for item in facts]
            lines += [f"{item['name']} {item['value']:g} {item['unit']}。" for item in evidence.get('指标', [])]
            return '\n\n'.join(lines) or '当前暂无相关档案记录。'
        if not facts:
            return '本次没有可用的已确认用药档案。'
        fact, = facts
        return (f"本人自述记录显示，{fact['name']}登记为在用 [{fact['id']}]。"
                '仅凭该条登记无法确认是否连续服用。')

    health.model_reply = reply
    return calls


def main():
    with tempfile.TemporaryDirectory(prefix='xiaokang-stage2-ui-') as root:
        configure_test_database(root, 'synthetic-browser.db')
        if '--mock-medical' in sys.argv[2:]:
            os.environ['REPORT_STRUCTURED_ANALYSIS'] = '0'
        from backend import health_inbox, login_challenges, main as health
        from fastapi import HTTPException

        login_challenges._new_code = lambda: 'ACD23'
        app = health.app
        if '--mock-medical' in sys.argv[2:]:
            medical_calls = configure_medical_browser_model(health, int(sys.argv[1]), stage4b='--stage4b' in sys.argv)

            @app.get('/stage3d-fixture/model-calls')
            def model_calls():
                return medical_calls

        if '--mock-memory' in sys.argv[2:]:
            import httpx
            from backend import health_memory_foundation as foundation

            foundation.configuration = lambda: ('browser-fixture', 'gemini-browser-fixture')
            extracts = {'requests': 0}

            def synthetic_memory(key, model, excerpt):
                extracts['requests'] += 1
                if '提取连接失败演练' in excerpt:
                    raise httpx.ConnectError('synthetic provider connection failure')
                examples = {
                    '我曾有合成病史甲。': {'kind': 'history', 'record_type': 'reported_history', 'name': '合成病史甲'},
                    '我父亲患有合成家族病史乙。': {'kind': 'family_history', 'record_type': 'family_condition',
                        'name': '合成家族病史乙', 'relationship': '父亲'},
                    '我正在服用合成药品丙。': {'record_type': 'actual_use', 'name': '合成药品丙',
                        'medication_status': 'active'},
                    '我轮班时睡眠时间不固定。': {'record_type': 'barrier', 'name': '轮班'},
                    '我没有合成病史甲。': {'record_type': 'denied_history', 'name': '合成病史甲'},
                }
                return json.dumps({'candidates': [{**candidate, 'quote': quote}
                    for quote, candidate in examples.items() if quote in excerpt]}, ensure_ascii=False)

            foundation.extract_from_gemini = synthetic_memory
            if '--stage4b' in sys.argv:
                @app.get('/stage4b-fixture/extraction-calls')
                def extraction_calls():
                    return extracts

        @app.get('/stage2-fixture/ready')
        def ready():
            return {'test': health.database_settings().mode == 'test', 'database': 'synthetic-browser.db'}

        @app.post('/stage2-fixture/report/{identifier}')
        def report_fixture(identifier: int, body: dict):
            with health.Session(health.engine) as db:
                report = db.get(health.Report, identifier)
                if not report or body.get('member_id') != report.member_id:
                    raise HTTPException(404)
                archive = db.get(health.ReportArchive, identifier)
                member = db.get(health.Member, report.member_id)
                archive.ocr_status = 'done'
                archive.report_date = body['date']
                archive.date_source = 'manual'
                archive.ocr_text = '低密度脂蛋白胆固醇 | 3.8 | mmol/L | 0.0-3.4'
                db.merge(health.ReportSubjectCheck(report_id=identifier, state='confirmed',
                    profile_digest=health.subject_profile_digest(member), checked_by=member.owner_id,
                    checked_at=health.message_time()))
                db.commit()
            return {'seeded': True}

        @app.post('/stage2-fixture/tick')
        def tick():
            at = datetime.now(timezone.utc)
            health_inbox.tick(at)
            return {'ticked': True}

        # Make the fixture routes reachable before the static catch-all.
        mount = next(route for route in app.router.routes if getattr(route, 'name', None) == 'frontend')
        app.router.routes.remove(mount)
        if directory := os.getenv('FAMILY_HEALTH_UI_DIST'):
            from fastapi.staticfiles import StaticFiles

            dist = Path(directory).resolve()
            runtime = (health.ROOT / '.runtime').resolve()
            if not dist.is_relative_to(runtime) or not (dist / 'index.html').is_file():
                raise RuntimeError('The isolated UI distribution must be built under .runtime.')

            @app.get('/stage2-fixture/isolated-ui')
            def isolated_ui():
                return {'isolated_ui': True}

            app.mount('/', StaticFiles(directory=dist, html=True), name='frontend')
        else:
            app.router.routes.append(mount)
        uvicorn.run(app, host='127.0.0.1', port=int(sys.argv[1]), access_log=False)
        health.engine.dispose()


if __name__ == '__main__':
    main()
