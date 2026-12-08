"""Opt-in local JSONL tracing for retrieval and report context."""

from datetime import datetime, timezone
from functools import lru_cache
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import secrets


@lru_cache(maxsize=1)
def _trace_logger():
    path = Path(__file__).resolve().parents[1] / '.runtime' / 'rag-events.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=4 * 1024 * 1024, backupCount=2, encoding='utf-8')
    # The trace stays out of server logs, metrics and terminal output.
    log = logging.Logger('jiahe.rag_debug', level=logging.INFO)
    log.addHandler(handler)
    return log


def new_trace():
    return secrets.token_hex(8) if os.getenv('KNOWLEDGE_DEBUG') == '1' else None


def record(trace_id, stage, **fields):
    if not trace_id:
        return
    # Persist only bounded metadata, including for callers that still pass a payload.
    counts = ('chars', 'reports', 'sources', 'candidate_count')
    flags = ('has_profile', 'streaming')
    allowed = {key: fields[key] for key in counts if type(fields.get(key)) is int and 0 <= fields[key] <= 1_000_000}
    allowed.update({key: fields[key] for key in flags if type(fields.get(key)) is bool})
    if fields.get('retrieval_mode') in ('hybrid', 'lexical'):
        allowed['retrieval_mode'] = fields['retrieval_mode']
    if fields.get('mode') in ('model', 'archive', 'archive_hint', 'knowledge', 'report_selection', 'report_review'):
        allowed['mode'] = fields['mode']
    if isinstance(fields.get('citations'), (tuple, list)):
        allowed['citation_count'] = len(fields['citations'])
    try:
        value = {'time': datetime.now(timezone.utc).isoformat(), 'trace_id': trace_id, 'stage': stage, **allowed}
        _trace_logger().info('%s', json.dumps(value, ensure_ascii=False))
    except (OSError, TypeError, ValueError):
        logging.getLogger(__name__).warning('Could not write local RAG trace (stage=%s)', stage)
