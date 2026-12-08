"""Optional local scoring for candidates that pass clinical evidence rules."""
import logging
import math
import os
from functools import lru_cache
from pathlib import Path


MODEL = 'BAAI/bge-reranker-base'
TOP_CANDIDATES = 20


@lru_cache(maxsize=2)
def load_reranker(cache_dir):
    from fastembed.rerank.cross_encoder import TextCrossEncoder
    return TextCrossEncoder(MODEL, cache_dir=cache_dir, threads=2, local_files_only=True)


def score_passages(query, passages):
    cache_dir = os.getenv('KNOWLEDGE_RERANK_CACHE',
                          str(Path(__file__).resolve().parents[1] / '.runtime' / 'reranker'))
    try:
        scores = [float(value) for value in load_reranker(cache_dir).rerank(query, passages, batch_size=8)]
        if len(scores) == len(passages) and all(math.isfinite(score) for score in scores):
            return scores
    except Exception as exc:
        logging.getLogger(__name__).warning('Local evidence reranker unavailable (%s)', type(exc).__name__)
    return None
