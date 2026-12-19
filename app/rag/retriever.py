from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from app.domain.canonical import sha256_hex

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+")


def tokenize(text: str) -> list[str]:
    """Language-agnostic-ish tokenizer: ASCII words + CJK unigrams/bigrams.

    No external embedding model is needed, which keeps evaluation deterministic and offline.
    """
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(text.lower()):
        raw = match.group(0)
        if raw.isascii():
            tokens.append(raw)
            continue
        chars = list(raw)
        tokens.extend(chars)
        tokens.extend(raw[i : i + 2] for i in range(len(raw) - 1))
    return tokens


@dataclass(frozen=True)
class RAGChunk:
    chunk_id: str
    source: str
    title: str
    section: str
    text: str
    tokens: tuple[str, ...]
    term_freqs: dict[str, int]
    length: int


@dataclass(frozen=True)
class SearchResult:
    chunk_id: str
    source: str
    title: str
    section: str
    score: float
    text: str
    kb_version: str

    def to_citation(self) -> dict[str, object]:
        return {
            "chunk_id": self.chunk_id,
            "source": self.source,
            "title": self.title,
            "section": self.section,
            "score": self.score,
            "kb_version": self.kb_version,
        }


class KnowledgeBase:
    """Chunked, versioned local policy corpus loaded from markdown files."""

    def __init__(self, chunks: list[RAGChunk], version: str, sources: list[str]) -> None:
        self.chunks = chunks
        self.version = version
        self.sources = sources
        self._chunk_ids = {chunk.chunk_id for chunk in chunks}

    @classmethod
    def from_directory(cls, directory: Path) -> KnowledgeBase:
        directory = Path(directory)
        files = sorted(directory.glob("*.md"))
        chunks: list[RAGChunk] = []
        digest_input: list[str] = []
        for path in files:
            raw = path.read_text(encoding="utf-8")
            digest_input.append(f"{path.name}:{raw}")
            source = f"data/rag/{path.name}"
            title = path.stem
            current_section: str | None = None
            current_lines: list[str] = []
            section_index = 0
            for line in raw.splitlines():
                if line.startswith("# ") and current_section is None:
                    title = line[2:].strip()
                if line.startswith("## "):
                    if current_section is not None:
                        chunks.append(
                            _make_chunk(path, source, title, current_section, section_index, current_lines)
                        )
                        section_index += 1
                    current_section = line[3:].strip()
                    current_lines = []
                elif current_section is not None:
                    current_lines.append(line)
            if current_section is not None:
                chunks.append(_make_chunk(path, source, title, current_section, section_index, current_lines))
        version = "kb-" + sha256_hex("\n".join(digest_input))[:12]
        return cls(chunks=chunks, version=version, sources=[f"data/rag/{p.name}" for p in files])

    def __len__(self) -> int:
        return len(self.chunks)

    def has_chunk(self, chunk_id: str) -> bool:
        return chunk_id in self._chunk_ids

    def citation_for(self, chunk_id: str) -> dict[str, object] | None:
        for chunk in self.chunks:
            if chunk.chunk_id == chunk_id:
                return {
                    "chunk_id": chunk.chunk_id,
                    "source": chunk.source,
                    "title": chunk.title,
                    "section": chunk.section,
                    "kb_version": self.version,
                }
        return None


def _make_chunk(path: Path, source: str, title: str, section: str, index: int, lines: list[str]) -> RAGChunk:
    body = "\n".join(lines).strip()
    text = f"{section}\n{body}".strip()
    tokens = tuple(tokenize(text))
    return RAGChunk(
        chunk_id=f"{path.stem}#c{index + 1:02d}",
        source=source,
        title=title,
        section=section,
        text=text,
        tokens=tokens,
        term_freqs=dict(Counter(tokens)),
        length=len(tokens),
    )


class RAGRetriever:
    """Okapi BM25 retriever over the local policy knowledge base."""

    def __init__(self, kb: KnowledgeBase, k1: float = 1.5, b: float = 0.75) -> None:
        self.kb = kb
        self.k1 = k1
        self.b = b
        self._avgdl = (sum(chunk.length for chunk in kb.chunks) / len(kb.chunks)) if kb.chunks else 1.0
        self._df: Counter[str] = Counter()
        for chunk in kb.chunks:
            self._df.update(set(chunk.tokens))
        self._n = len(kb.chunks)

    def _idf(self, term: str) -> float:
        df = self._df.get(term, 0)
        return math.log(1.0 + (self._n - df + 0.5) / (df + 0.5))

    def search(self, query: str, top_k: int = 3) -> list[SearchResult]:
        query_terms = tokenize(query)
        if not query_terms or not self.kb.chunks:
            return []
        scored: list[tuple[float, RAGChunk]] = []
        for chunk in self.kb.chunks:
            score = 0.0
            for term in set(query_terms):
                tf = chunk.term_freqs.get(term, 0)
                if tf == 0:
                    continue
                denom = tf + self.k1 * (1.0 - self.b + self.b * chunk.length / self._avgdl)
                score += self._idf(term) * (tf * (self.k1 + 1.0)) / denom
            if score > 0:
                scored.append((score, chunk))
        scored.sort(key=lambda item: (-item[0], item[1].chunk_id))
        return [
            SearchResult(
                chunk_id=chunk.chunk_id,
                source=chunk.source,
                title=chunk.title,
                section=chunk.section,
                score=round(score, 4),
                text=chunk.text,
                kb_version=self.kb.version,
            )
            for score, chunk in scored[: max(1, top_k)]
        ]
