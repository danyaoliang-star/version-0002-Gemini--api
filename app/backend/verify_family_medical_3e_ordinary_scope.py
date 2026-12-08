"""Exercise the shared reviewed reading scope through the ordinary chat endpoint."""

import json
import unittest
from unittest.mock import patch
from uuid import uuid4

from backend import verify_family_subject_links as fixtures
from backend import clinical_evidence, knowledge, main as health


class OrdinaryReviewedScopeTests(unittest.TestCase):
    def setUp(self):
        self.sample = fixtures.FamilySubjectTests()
        self.sample.setUp()
        self.addCleanup(self.sample.doCleanups)
        self.member = self.sample.member
        self.destination = 'https://provider.example.test/v1'
        key = 'scope-' + uuid4().hex
        with health.Session(health.engine) as db:
            document = knowledge.KnowledgeDocument(source_key=key, title='合成证据', version='qa-v1',
                publisher='测试夹具', url='https://provider.example.test/source', rights='测试夹具',
                review_state='approved', enabled=True)
            db.add(document)
            db.flush()
            excerpt = '对已评估的合成测试人群，每三个月按计划复查。'
            chunk = knowledge.KnowledgeChunk(document_id=document.id, entry_key='qa-scope', title='合成证据',
                summary=excerpt, original_text=excerpt, category='full_text', topic='Fixture', keywords=[],
                audience='', required_facts=[], applicability='', section='Scope', digest=key,
                review_state='approved', enabled=True)
            db.add(chunk)
            db.flush()
            review = clinical_evidence.register(db, clinical_evidence.ClinicalReviewInput(
                chunk_id=chunk.id, chunk_digest=chunk.digest, document_version=document.version,
                source_key=key, purpose='followup', reviewer='合成测试夹具', review_note='验证检测日期对应年龄。',
                scope=clinical_evidence.Scope(indicator='alt', min_age=18, limits='合成成年测试人群。')))
            self.source = {'id': f'KB-{chunk.id:03}', 'chunk_id': chunk.id, 'excerpt': excerpt,
                           'title': chunk.title, 'document': document.title}
            self.review_id = review.id
            for stamp in ('2005-02-14', '2025-02-14'):
                db.add(health.Observation(member_id=self.member, code='alt', value=12, measured_at=stamp,
                    condition='静脉采血', recorder_id=self.sample.actor))
            db.commit()

    def test_existing_report_preview_accepts_knowledge_without_any_report_findings(self):
        with health.Session(health.engine) as db:
            self.assertEqual(clinical_evidence.reviewed_comparisons(db, [self.source], [], [{}]), ([], ()))

    def ask(self, answer, *, include_background):
        path = self.sample.member_path(self.member) + '/assistant/messages'
        with (patch.object(health, 'model_configuration', return_value=('unused', 'test-model', self.destination)),
              patch.object(knowledge, 'retrieve', return_value=[self.source]),
              patch.object(health, 'grounded_chat_reply', side_effect=answer)):
            return self.sample.client.post(path, json={'content': '我的 ALT 指标为什么偏高，需要考虑哪些检测条件？',
                'include_report_history': True, 'include_health_context': include_background,
                'model_destination': self.destination})

    def test_each_measurement_has_its_own_age_and_tracks_the_review(self):
        def reply(_, __, evidence, **kwargs):
            projected = {row['measurement']: row['scope'] for row in evidence['临床审核与对照']}
            self.assertEqual({row['date']: projected[row['id']] for row in evidence['指标']},
                             {'2005-02-14': 'outside_scope', '2025-02-14': 'applicable'})
            return '这两条是各自检测日的记录。'

        result = self.sample.accept(self.ask(reply, include_background=True))
        with health.Session(health.engine) as db:
            link = db.get(health.MessageKnowledge, result['messages'][-1]['id'])
            dependencies = json.loads(link.sources)['dependencies']
            self.assertEqual(dependencies['clinical_reviews'], [self.review_id])
            self.assertTrue(dependencies['member_profile'])

    def test_without_opt_in_age_is_unknown_and_a_review_revocation_blocks_sealing(self):
        def reply(_, __, evidence, **kwargs):
            self.assertEqual({row['scope'] for row in evidence['临床审核与对照']}, {'conditional'})
            self.assertTrue(all('年龄' in row['missing'] for row in evidence['临床审核与对照']))
            with health.Session(health.engine) as db:
                db.get(clinical_evidence.ClinicalEvidenceReview, self.review_id).active = False
                db.commit()
            return '这两条是各自检测日的记录。'

        result = self.ask(reply, include_background=False)
        self.assertEqual(result.status_code, 409)


if __name__ == '__main__':
    unittest.main()
