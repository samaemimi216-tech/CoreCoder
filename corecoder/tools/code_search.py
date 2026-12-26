import os
import re
from pathlib import Path
from threading import Lock
from typing import ClassVar

from ..memory.project import RepoMap
from .base import Tool

_IDENTIFIER_PARTS = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|[^\w]+|_")


def _terms(text):
    return [word.lower() for word in _IDENTIFIER_PARTS.split(text) if word]


def _make_encoder():
    from fastembed import TextEmbedding

    return TextEmbedding(
        model_name=os.getenv("CORECODER_EMBED_MODEL", "BAAI/bge-small-en-v1.5"),
        cache_dir=os.getenv("CORECODER_EMBED_CACHE"),
        local_files_only=True,
        threads=2,
    )


class CodeSearchTool(Tool):
    read_only = True
    workspace_mutation = False
    name = "code_search"
    fail_fast = True
    description = "Find code definitions by symbol name or natural language. Returns signatures and file line ranges."
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 30}},
        "required": ["query"],
    }

    def __init__(self, root: Path, files=None):
        self.repo_map = RepoMap(root, files)
        self._lock = Lock()
        self._files = {}
        self._symbols = []
        self._encoder = None

    def _refresh(self):
        import faiss
        import numpy as np
        from rank_bm25 import BM25Okapi
        current = {}
        for name, (stamp, items) in self.repo_map.refresh().items():
            previous = self._files.get(name)
            current[name] = previous if previous is not None and previous[0] == stamp else (stamp, items, None)
        if current.keys() == self._files.keys() and all(value is self._files[name] for name, value in current.items()):
            return

        # 只为新增或改动文件重新生成向量，索引按文件顺序重排。
        symbols = [symbol for _, items, _ in current.values() for symbol in items]
        if symbols:
            if self._encoder is None:
                self._encoder = _make_encoder()
            changed = [symbol for _, items, vectors in current.values() if vectors is None for symbol in items]
            embedded = iter(self._encoder.passage_embed([symbol.document for symbol in changed], batch_size=32)) if changed else iter(())
            rows = []
            for name, (stamp, items, vectors) in current.items():
                if vectors is None:
                    vectors = [next(embedded) for _ in items]
                    current[name] = (stamp, items, vectors)
                rows.extend(vectors)
            matrix = np.asarray(rows, dtype=np.float32)
            faiss.normalize_L2(matrix)
            index = faiss.IndexFlatIP(matrix.shape[1])
            index.add(matrix)
            terms = [_terms(symbol.document) for symbol in symbols]
            self._index, self._terms, self._bm25 = index, [set(words) for words in terms], BM25Okapi(terms)
        self._files, self._symbols = current, symbols

    def execute(self, query: str, limit: int = 10) -> str:
        if not isinstance(query, str) or not query.strip() or type(limit) is not int or not 1 <= limit <= 30:
            return "Error: provide a non-empty query and a limit between 1 and 30."
        with self._lock:
            self._refresh()
            if not self._symbols:
                return "No indexed code definitions."
            return self._search(query, limit)

    def _search(self, query, limit):
        import faiss
        import numpy as np

        query_terms = _terms(query)
        count = min(len(self._symbols), max(40, 4 * limit))
        scores = self._bm25.get_scores(query_terms)
        keywords = sorted(
            (i for i, terms in enumerate(self._terms) if terms.intersection(query_terms)),
            key=lambda i: (-scores[i], i),
        )[:count]
        vector = np.asarray(list(self._encoder.query_embed([query])), dtype=np.float32)
        faiss.normalize_L2(vector)
        _, neighbors = self._index.search(vector, count)
        # 按名次融合不同量纲的分数，精确符号命中优先。
        ranks = {}
        for hits in (keywords, neighbors[0].tolist()):
            for rank, hit in enumerate(hits, 1):
                ranks[hit] = ranks.get(hit, 0) + 1 / (60 + rank)
        symbol_query = query.strip().casefold()
        hits = sorted(ranks, key=lambda i: (-ranks[i], i))
        exact = [i for i, item in enumerate(self._symbols)
                 if symbol_query in {item.name.casefold(), item.name.rsplit(".", 1)[-1].casefold()}]
        return "\n".join(
            f"{s.path}:{s.line}-{s.end} {s.name} — {s.signature}"
            for s in (self._symbols[i] for i in list(dict.fromkeys(exact + hits))[:limit])
        )
