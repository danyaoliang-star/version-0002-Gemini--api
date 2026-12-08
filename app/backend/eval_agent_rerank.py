"""Compare lexical, hybrid rules and local cross-encoder on held-out synthetic cases."""
import json
from collections import Counter
from hashlib import sha256
from math import ceil, log2
from pathlib import Path
from statistics import mean
from time import perf_counter

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend import knowledge
from backend.indicator_catalog import candidate_fields
from backend.knowledge_relevance import retrieve_report
from backend.medical_context import current_report_evidence
from backend.report_analysis import extract_indicators


def load_corpus(db, passages):
    ids = {}
    for key, heading, text, audience in passages:
        digest = sha256(text.encode()).hexdigest()
        document = knowledge.KnowledgeDocument(source_key=key, title=heading, version='Synthetic holdout v1',
                                               publisher='Synthetic fixture', url='https://example.test',
                                               rights='Evaluation only', review_state='approved', enabled=True)
        db.add(document)
        db.flush()
        chunk = knowledge.KnowledgeChunk(document_id=document.id, entry_key=key, title=heading, section=heading,
                                         chapter_path=heading, digest=digest, summary=text, original_text=text,
                                         category='full_text', topic='fixture', keywords=[], audience=audience,
                                         applicability='', required_facts=[], page='1', physical_page=1,
                                         review_state='approved', enabled=True)
        db.add(chunk)
        db.flush()
        ids[f'KB-{chunk.id:03}'] = key
    return ids


def discounted_gain(grades):
    return sum((2 ** grade - 1) / log2(rank + 2) for rank, grade in enumerate(grades))


def evaluate(db, cases, ids, ranking, *, joint_focus=False):
    rows, timings = [], []
    applied = Counter()
    for case in cases:
        current = current_report_evidence(1, '2025-05-06',
                                          candidate_fields(extract_indicators(case['readings'])), [])
        start = perf_counter()
        found, audit = retrieve_report(db, case['query'], [current], {'年龄': case['age']}, facts={'adult'},
                                       limit=4, ranking=ranking, joint_focus=joint_focus)
        timings.append((perf_counter() - start) * 1000)
        applied[audit['ranking_used'] if not audit.get('ranking_fallback') else 'fallback'] += 1
        grades = case['grades']
        selected = [ids[row['id']] for row in found]
        candidates = {ids[row['id']] for row in audit['recall'][:20]}
        dcg = discounted_gain([grades.get(key, 0) for key in selected])
        ideal = discounted_gain(sorted(grades.values(), reverse=True)[:4])
        rows.append({'id': case['id'], 'recall': len(candidates.intersection(grades)) / len(grades) if grades else None,
                     'ndcg': dcg / ideal if ideal else None, 'selected': selected,
                     'relevant': sum(key in grades for key in selected),
                     'unsupported_query': not grades and bool(selected)})
    return {
        'ranking_used_cases': dict(applied),
        'recall_at_20': round(mean(row['recall'] for row in rows if row['recall'] is not None), 3),
        'ndcg_at_4': round(mean(row['ndcg'] for row in rows if row['ndcg'] is not None), 3),
        'supported_results': sum(row['relevant'] for row in rows),
        'total_results': sum(len(row['selected']) for row in rows),
        'queries_without_evidence_returning_results': sum(row['unsupported_query'] for row in rows),
        'p95_ms': round(sorted(timings)[ceil(0.95 * len(timings)) - 1], 1),
        'cases': rows,
    }


def main():
    data = json.loads((Path(__file__).parent / 'knowledge_data' / 'agent_rerank_holdout.json').read_text(encoding='utf-8'))
    engine = create_engine('sqlite://')
    knowledge.Base.metadata.create_all(engine)
    with Session(engine) as db:
        ids = load_corpus(db, data['passages'])
        embedding = knowledge.build_embeddings(db)
        # Report steady-state latency; separately disclose the optional model's cold start.
        from backend.knowledge_rerank import score_passages
        start = perf_counter()
        warmed = score_passages('复查准备', ['准备已选的报告和日期。'])
        result = {'embedding': embedding, 'cases': len(data['cases']),
                  'cross_encoder_ready': warmed is not None, 'cross_encoder_warmup_ms': round((perf_counter() - start) * 1000, 1)}
        result.update({mode: evaluate(db, data['cases'], ids, mode) for mode in ('lexical', 'rule', 'cross_encoder')})
        result['rule_with_joint_focus'] = evaluate(db, data['cases'], ids, 'rule', joint_focus=True)
    engine.dispose()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
