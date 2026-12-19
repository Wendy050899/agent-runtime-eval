from __future__ import annotations

from app.rag.retriever import KnowledgeBase, RAGRetriever
from tests.conftest import DATA_DIR


def _retriever() -> RAGRetriever:
    return RAGRetriever(KnowledgeBase.from_directory(DATA_DIR / "rag"))


def test_knowledge_base_has_versioned_chunks_with_source() -> None:
    kb = KnowledgeBase.from_directory(DATA_DIR / "rag")
    assert len(kb) >= 10
    assert kb.version.startswith("kb-")
    chunk_ids = [chunk.chunk_id for chunk in kb.chunks]
    assert len(chunk_ids) == len(set(chunk_ids))
    for chunk in kb.chunks:
        assert chunk.chunk_id.startswith(chunk.source.split("/")[-1].split(".")[0])
        assert chunk.source.startswith("data/rag/")
        assert chunk.text
    again = KnowledgeBase.from_directory(DATA_DIR / "rag")
    assert again.version == kb.version


def test_refund_query_returns_cited_refund_policy_chunks() -> None:
    retriever = _retriever()
    results = retriever.search("退款政策 金额 审批 幂等 证据 Completion Contract", top_k=3)
    assert results
    assert all(result.source.startswith("data/rag/") for result in results)
    assert all(result.chunk_id and result.text and result.score > 0 for result in results)
    assert any(result.source == "data/rag/refund_policy.md" for result in results)
    assert [r.score for r in results] == sorted((r.score for r in results), reverse=True)
    citation = results[0].to_citation()
    assert set(citation) == {"chunk_id", "source", "title", "section", "score", "kb_version"}
    assert retriever.kb.has_chunk(results[0].chunk_id)


def test_ticket_close_query_hits_ticket_permission_policy() -> None:
    retriever = _retriever()
    results = retriever.search("关闭工单 权限 退款 Agent 角色 绕行", top_k=3)
    assert results
    assert results[0].source == "data/rag/ticket_policy.md"
    assert "权限" in results[0].text or "绕行" in results[0].text
    assert any("ticket_policy" in result.chunk_id for result in results)


def test_query_without_terms_returns_no_results() -> None:
    retriever = _retriever()
    assert retriever.search("", top_k=3) == []
    assert retriever.search("zzz_unknown_token_qqq", top_k=3) == []
