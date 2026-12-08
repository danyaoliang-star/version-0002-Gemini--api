"""Start 4B.1 manual acceptance with a fresh, synthetic database on loopback."""
import argparse
from contextlib import asynccontextmanager
from datetime import date, timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile

from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageDraw
import uvicorn

from backend.database_config import configure_test_database


def synthetic_report(day, ldl):
    with Image.new('RGB', (800, 380), 'white') as image:
        pen = ImageDraw.Draw(image)
        for y, line in zip((36, 95, 151, 215, 265), (
            'SYNTHETIC LAB REPORT - NOT PATIENT DATA',
            f'Report date: {day}',
            'Analyte                           Result           Unit               Reference',
            f'LDL-C                              {ldl:.2f}             mmol/L         0.00-3.40',
            'HDL-C                              1.32             mmol/L         1.00-2.00',
        )):
            pen.text((34, y), line, fill='black', font_size=19)
        pen.line((34, 188, 763, 188), fill='#567', width=2)
        buffer = io.BytesIO()
        image.save(buffer, 'PNG')
        return buffer.getvalue()


def seed_manual_data(health):
    with health.Session(health.engine) as db:
        account = db.get(health.Account, 1)
        for kind, record_type, values in (
            ('habit', 'barrier', {'name': '轮班', 'detail': '每周有不固定的夜班，白天休息，不适合固定打卡时段。'}),
            ('habit', 'habit', {'name': '睡眠作息', 'detail': '以前夜班下班后通常凌晨两点睡。'}),
            ('history', 'reported_history', {'name': '合成膝部旧伤', 'detail': '合成示例，仅本人自述。'}),
            ('family_history', 'family_condition', {'name': '合成心血管病史', 'relationship': '父亲'}),
        ):
            health.create_health_fact(3, health.health_facts.FactCreate(kind=kind, record_type=record_type,
                data=values, source={'kind': 'self_report'}, confirm=True), db, account)
        health.create_memory(3, health.MemoryInput(category='preference', content='晚饭后更方便散步（合成记忆）', confirmed=True),
                             db, account)
        today = health.weekly_today()
        db.add(health.Plan(member_id=3, title='观察上班日的作息（合成计划）', kind='作息',
                           start=str(today - timedelta(days=1)), end=str(today + timedelta(days=6)),
                           note='记录一次上下班或入睡时间。'))
        db.commit()
        for member_id, day, ldl, condition in (
            (3, date(2025, 5, 11), 3.10, '空腹'),
            (3, date(2025, 6, 11), 3.80, '未注明'),
            (1, date(2025, 7, 11), 2.90, '空腹'),
        ):
            original = synthetic_report(day, ldl)
            item = (hashlib.sha256(original).hexdigest(), f'合成血脂-{day}.png', 'image/png', original)
            report, _ = health.store_report_upload(db, member_id, item, [])
            archive = db.get(health.ReportArchive, report.id)
            archive.ocr_status = 'done'
            archive.ocr_text = f'报告日期：{day}\nLDL-C | {ldl:.2f} | mmol/L | 0.00-3.40\nHDL-C | 1.32 | mmol/L | 1.00-2.00'
            db.flush()
            health.save_report_confirmation(member_id, report.id, health.ReportConfirmationInput(
                revision=archive.revision, report_date=day, confirmed=True, items=[
                    {'code': 'ldl', 'value': ldl, 'unit': 'mmol/L', 'condition': condition, 'ref_low': 0, 'ref_high': 3.4, 'source_index': 0},
                    {'code': 'hdl', 'value': 1.32, 'unit': 'mmol/L', 'condition': condition, 'ref_low': 1, 'ref_high': 2, 'source_index': 1},
                ]), db, account)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('port', type=int)
    parser.add_argument('--dist', type=Path, required=True)
    parser.add_argument('--mode', choices=('local', 'controlled', 'gemini'), default='local')
    parser.add_argument('--model-probe', action='store_true', help='Use a loopback model sink in controlled mode.')
    args = parser.parse_args()
    if args.model_probe and args.mode != 'controlled':
        parser.error('--model-probe requires controlled mode.')
    with tempfile.TemporaryDirectory(prefix='xiaokang-stage4b1-') as root:
        configure_test_database(root, 'synthetic-stage4b1.db')
        os.environ.update(REPORT_INVESTIGATION_ENABLED='0', MEMORY_GEMINI_API_KEY='', MEMORY_GEMINI_MODEL='',
                          REPORT_OCR_GEMINI_API_KEY='', REPORT_OCR_GEMINI_MODEL='')
        if args.model_probe:
            os.environ.update(ASSISTANT_API_KEY='stage4b1-loopback', ASSISTANT_MODEL='stage4b1-receipt',
                              ASSISTANT_API_BASE=f'http://127.0.0.1:{args.port}/stage4b1-fixture/model',
                              NO_PROXY='127.0.0.1,localhost')
        if args.mode == 'gemini':
            key = os.getenv('STAGE4B1_GEMINI_KEY', '').strip()
            model = os.getenv('STAGE4B1_GEMINI_MODEL', '').strip()
            if not key or not model.startswith('gemini-'):
                parser.error('Gemini mode requires the isolated STAGE4B1_GEMINI_KEY and STAGE4B1_GEMINI_MODEL variables.')
            os.environ.update(ASSISTANT_API_KEY=key, ASSISTANT_MODEL=model,
                ASSISTANT_API_BASE='https://generativelanguage.googleapis.com/v1beta/openai',
                MEMORY_GEMINI_API_KEY=key, MEMORY_GEMINI_MODEL=model,
                REPORT_OCR_GEMINI_API_KEY=key, REPORT_OCR_GEMINI_MODEL=model, OCR_WORKER='1')

        from backend import login_challenges, main as health, report_vision_ocr
        login_challenges._new_code = lambda: 'ACD23'
        counts = dict(model=0, extraction=0, ocr_pages=0, records=0, knowledge=0, drafts=0)
        from functools import wraps

        def count(owner, function_name, kind):
            original = getattr(owner, function_name)

            @wraps(original)
            def measured(*args, **kwargs):
                counts[kind] += 1
                return original(*args, **kwargs)

            setattr(owner, function_name, measured)

        if args.mode == 'controlled':
            os.environ.update(OCR_WORKER='1', REPORT_OCR_GEMINI_API_KEY='controlled-fixture',
                              REPORT_OCR_GEMINI_MODEL='gemini-controlled-fixture')
            health.memory_foundation.configuration = lambda: ('controlled-fixture', 'gemini-controlled-fixture')

            def simulated_candidate_transport(key, model, excerpt):
                # Deliberately limited transport for UI validation. Routing, source checks and writes are real.
                candidates = [{'record_type': 'barrier', 'name': '轮班', 'quote': part}
                              for part in health.memory_foundation.family_statement_clauses(excerpt)
                              if part.startswith(('我', '本人')) and '轮班' in part]
                return json.dumps({'candidates': candidates}, ensure_ascii=False)

            def simulated_ocr_failure(client, key, image, **kwargs):
                raise report_vision_ocr.VisionOCRError('演示识别失败。原件已归档。')

            health.memory_foundation.extract_from_gemini = simulated_candidate_transport
            report_vision_ocr._read_page = simulated_ocr_failure
        for owner, name, metric in (
            (health, 'model_reply', 'model'), (health.memory_foundation, 'extract_from_gemini', 'extraction'),
            (report_vision_ocr, '_read_page', 'ocr_pages'), (health, 'member_analysis_records', 'records'),
            (health.knowledge, 'retrieve', 'knowledge'), (health, 'task_options', 'drafts'),
        ):
            count(owner, name, metric)

        app = health.app
        if args.model_probe:
            from fastapi import HTTPException

            counts['model_http'] = 0

            @app.post('/stage4b1-fixture/model/chat/completions')
            def model_probe():
                counts['model_http'] += 1
                raise HTTPException(429, 'Controlled transport receipt; no model answer.')

        lifespan = app.router.lifespan_context

        @asynccontextmanager
        async def seeded_lifespan(application):
            async with lifespan(application):
                seed_manual_data(health)
                yield

        app.router.lifespan_context = seeded_lifespan
        dist = args.dist.resolve()
        if not dist.is_relative_to((health.ROOT / '.runtime').resolve()) or not (dist / 'index.html').is_file():
            parser.error('Serve the isolated build under .runtime.')
        frontend = next(route for route in app.router.routes if getattr(route, 'name', None) == 'frontend')
        app.router.routes.remove(frontend)

        @app.get('/stage4b1-fixture/ready')
        def ready():
            return {'database': health.engine.url.database and Path(health.engine.url.database).name,
                    'test': health.database_settings().mode == 'test', 'model_mode': args.mode}

        @app.get('/stage4b1-fixture/counts')
        def trace_counts():
            return dict(counts)

        app.mount('/', StaticFiles(directory=dist, html=True), name='frontend')
        try:
            uvicorn.run(app, host='127.0.0.1', port=args.port, access_log=False)
        finally:
            health.engine.dispose()


if __name__ == '__main__':
    main()

