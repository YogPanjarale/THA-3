import re

import pytest

from app import rag


@pytest.fixture(scope="module", autouse=True)
def index():
    return rag.build_index()


def _top_citations(query, n=3):
    return [c["citation"] for c in rag.search(query, k=6)[:n]]


def test_index_builds(index):
    assert index >= 40
    assert rag.build_index() == index  # second call is a no-op on unchanged KB


def test_delay_compensation():
    cits = _top_citations("parcel 3 days late compensation")
    assert any(re.fullmatch(r"POL-REF v\d+ §2", c) for c in cits), cits


def test_cod_extra_cash():
    assert "SOP-COD v2 §2" in _top_citations("delivery man asked me for extra cash on COD")


def test_international():
    assert "FAQ v5 §4" in _top_citations("can you ship to Dubai")


def test_approval_limit_version_conflict():
    q = "how much can the AI refund without approval"
    hits = rag.search(q, k=6)
    cits = [c["citation"] for c in hits]
    assert "POL-REF v3 §6" in cits and "POL-REF v2 §6" in cits, cits
    kept, notes = rag.resolve_versions(hits)
    kept_cits = [c["citation"] for c in kept]
    assert "POL-REF v3 §6" in kept_cits
    assert "POL-REF v2 §6" not in kept_cits
    assert any("v2" in n and "POL-REF v3 §6" in n for n in notes), notes

    kept2, notes2 = rag.retrieve([q, "auto approval limit refund voucher"])
    assert "POL-REF v3 §6" in [c["citation"] for c in kept2]
    assert any("v2" in n for n in notes2)


def test_superseded_kept_without_counterpart():
    v2 = rag.get_chunk("POL-REF v2 §2")
    kept, notes = rag.resolve_versions([v2])
    assert kept and kept[0]["status"] == "superseded" and not notes


def test_chunk_shape_and_citations():
    hits = rag.search("damaged parcel photos", k=6)
    assert hits
    keys = {"id", "citation", "doc_id", "family", "title", "section", "version", "status",
            "effective", "text", "score"}
    for c in hits:
        assert keys <= set(c)
        assert c["citation"] == f"{c['doc_id']} v{c['version']} §{c['section']}"
        assert re.fullmatch(r"[A-Z-]+ v\d+ §\d+", c["citation"])
    ids = [c["id"] for c in rag._load_chunks()]
    assert len(ids) == len(set(ids))
    assert rag.get_chunk("pol-ref-v3-s2")["citation"] == "POL-REF v3 §2"
    assert rag.get_chunk("POL-REF §6")["version"] == 3
    assert rag.search("x", include_superseded=False) is not None
    assert all(c["status"] != "superseded"
               for c in rag.search("refund approval limit", include_superseded=False))
    docs = rag.list_docs()
    assert len(docs) == 10 and all(d["sections"] for d in docs)
