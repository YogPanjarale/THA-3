"""Knowledge-base index and hybrid retrieval (Chroma vectors + in-memory BM25, fused with RRF).

Chunk shape (see docs/SPEC.md):
    {id, citation, doc_id, family, title, section, heading, version, status, effective, text, score}
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
from collections import Counter
from pathlib import Path

from app import config

logging.getLogger("chromadb").setLevel(logging.WARNING)

COLLECTION = "kb_chunks"  # chroma requires names of >= 3 chars
_HASH_FILE = "kb_hash.txt"
_RRF_K = 60

_lock = threading.RLock()
_chunks: list[dict] | None = None
_docs: list[dict] | None = None
_bm25: "_BM25 | None" = None
_client = None
_collection = None
_indexed_hash: str | None = None

_STOP = set("""a an the and or of to in on for is are was were be been it its this that with as at by from
i me my we our you your he she they them their can could would should will do does did have has had not
no so if than then there what when where which who how any all please about into up out""".split())

_SECTION_RE = re.compile(r"^##\s+(\d+)\.?\s*(.*)$")


# --------------------------------------------------------------------------- parsing
def _parse_front_matter(raw: str) -> tuple[dict, str]:
    meta: dict = {}
    if raw.startswith("---"):
        end = raw.find("\n---", 3)
        if end != -1:
            for line in raw[3:end].strip().splitlines():
                line = line.split("#", 1)[0].rstrip() if " #" in line else line.rstrip()
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
            raw = raw[end + 4:]
    return meta, raw


def _kb_files() -> list[Path]:
    return sorted(Path(config.KB_DIR).glob("*.md"))


def _parse_kb() -> tuple[list[dict], list[dict]]:
    chunks: list[dict] = []
    docs: list[dict] = []
    for path in _kb_files():
        meta, body = _parse_front_matter(path.read_text(encoding="utf-8"))
        doc_id = meta.get("doc_id") or path.stem.upper()
        title = meta.get("title") or doc_id
        try:
            version = int(meta.get("version") or 1)
        except ValueError:
            version = 1
        status = (meta.get("status") or "current").lower()
        effective = meta.get("effective", "")
        superseded_by = meta.get("superseded_by", "")
        sections: list[dict] = []
        cur: dict | None = None
        for line in body.splitlines():
            m = _SECTION_RE.match(line)
            if m:
                cur = {"num": int(m.group(1)), "heading": m.group(2).strip(), "lines": []}
                sections.append(cur)
            elif cur is not None:
                cur["lines"].append(line)
        for s in sections:
            body_text = "\n".join(s["lines"]).strip()
            chunks.append({
                "id": f"{path.stem}-s{s['num']}",
                "citation": f"{doc_id} v{version} §{s['num']}",
                "doc_id": doc_id,
                "family": doc_id,
                "title": title,
                "section": s["num"],
                "heading": s["heading"],
                "version": version,
                "status": status,
                "effective": effective,
                "superseded_by": superseded_by,
                "text": f"{title} (v{version}) — {s['heading']}\n{body_text}",
                "score": 0.0,
            })
        docs.append({
            "doc_id": doc_id, "title": title, "version": version, "status": status,
            "effective": effective, "superseded_by": superseded_by, "file": path.name,
            "sections": [{"num": s["num"], "heading": s["heading"]} for s in sections],
        })
    return chunks, docs


def _kb_hash() -> str:
    h = hashlib.sha256()
    for p in _kb_files():
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()


# --------------------------------------------------------------------------- BM25
def _tokens(text: str) -> list[str]:
    out = []
    for t in re.findall(r"[a-z0-9₹]+", text.lower()):
        if t in _STOP or len(t) < 2 and not t.isdigit():
            continue
        if len(t) > 4 and t.endswith("ies"):
            t = t[:-3] + "y"
        elif len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.append(t)
    return out


class _BM25:
    def __init__(self, docs: list[str], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tf = [Counter(_tokens(d)) for d in docs]
        self.len = [sum(c.values()) for c in self.tf]
        self.avg = (sum(self.len) / len(self.len)) if self.len else 1.0
        df: Counter = Counter()
        for c in self.tf:
            df.update(c.keys())
        n = len(docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: str) -> list[float]:
        q = set(_tokens(query))
        res = []
        for tf, ln in zip(self.tf, self.len):
            s = 0.0
            for t in q:
                f = tf.get(t)
                if f:
                    s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * ln / self.avg))
            res.append(s)
        return res


# --------------------------------------------------------------------------- chroma
def _get_collection():
    global _client, _collection
    if _collection is None:
        import chromadb
        from chromadb.config import Settings
        from chromadb.utils import embedding_functions

        Path(config.CHROMA_DIR).mkdir(parents=True, exist_ok=True)
        _client = chromadb.PersistentClient(path=str(config.CHROMA_DIR),
                                            settings=Settings(anonymized_telemetry=False))
        _collection = _client.get_or_create_collection(
            COLLECTION, embedding_function=embedding_functions.DefaultEmbeddingFunction(),
            metadata={"hnsw:space": "cosine"})
    return _collection


def _load_chunks() -> list[dict]:
    global _chunks, _docs, _bm25
    with _lock:
        if _chunks is None:
            _chunks, _docs = _parse_kb()
            _bm25 = _BM25([c["text"] for c in _chunks])
        return _chunks


def build_index(force: bool = False) -> int:
    """(Re)build the Chroma index from kb/*.md if the KB changed (or force). Returns the chunk count."""
    global _chunks, _docs, _bm25, _collection, _indexed_hash
    with _lock:
        digest = _kb_hash()
        hash_path = Path(config.CHROMA_DIR) / _HASH_FILE
        if _chunks is not None and _indexed_hash != digest:
            _chunks = None  # KB changed while running: reparse
        chunks = _load_chunks()
        stored = hash_path.read_text().strip() if hash_path.exists() else ""
        coll = _get_collection()
        if not force and stored == digest and coll.count() == len(chunks):
            _indexed_hash = digest
            return len(chunks)
        try:
            _client.delete_collection(COLLECTION)
        except Exception:
            pass
        _collection = None
        coll = _get_collection()
        if chunks:
            coll.add(
                ids=[c["id"] for c in chunks],
                documents=[c["text"] for c in chunks],
                metadatas=[{"doc_id": c["doc_id"], "status": c["status"], "version": c["version"],
                            "section": c["section"]} for c in chunks],
            )
        hash_path.write_text(digest)
        _indexed_hash = digest
        return len(chunks)


def _ensure_index() -> list[dict]:
    if _indexed_hash is None:
        build_index()
    return _load_chunks()


# --------------------------------------------------------------------------- retrieval
def search(query: str, k: int = 6, include_superseded: bool = True) -> list[dict]:
    """Hybrid search: Chroma vector top-(k*3) + BM25, fused with reciprocal-rank fusion."""
    chunks = _ensure_index()
    if not query or not query.strip() or not chunks:
        return []
    by_id = {c["id"]: c for c in chunks}
    allowed = {c["id"] for c in chunks if include_superseded or c["status"] != "superseded"}
    n = min(k * 3, len(chunks))

    vec_ids: list[str] = []
    try:
        kwargs = {"query_texts": [query], "n_results": n}
        if not include_superseded:
            kwargs["where"] = {"status": {"$ne": "superseded"}}
        with _lock:
            res = _get_collection().query(**kwargs)
        vec_ids = [i for i in res["ids"][0] if i in allowed]
    except Exception as e:  # vector store unavailable -> keyword only
        logging.getLogger(__name__).warning("vector search failed: %s", e)

    bm = _bm25.scores(query)
    bm_ranked = sorted((i for i in range(len(chunks)) if chunks[i]["id"] in allowed and bm[i] > 0),
                       key=lambda i: bm[i], reverse=True)[:n]
    bm_ids = [chunks[i]["id"] for i in bm_ranked]

    fused: dict[str, float] = {}
    for ranked in (vec_ids, bm_ids):
        for r, cid in enumerate(ranked):
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (_RRF_K + r + 1)
    for cid in fused:  # small tie-break so a current version outranks its superseded twin
        if by_id[cid]["status"] == "superseded":
            fused[cid] *= 0.95
    top = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)[:k]
    out = []
    for cid, s in top:
        c = dict(by_id[cid])
        c["score"] = round(s, 5)
        out.append(c)
    return out


def resolve_versions(chunks: list[dict]) -> tuple[list[dict], list[str]]:
    """Drop superseded chunks that have a current counterpart (same family + section) in the list."""
    current = {}
    for c in chunks:
        if c.get("status") != "superseded":
            current.setdefault((c["family"], c["section"]), c)
    kept, notes = [], []
    for c in chunks:
        key = (c["family"], c["section"])
        if c.get("status") == "superseded" and key in current:
            cur = current[key]
            replaced = cur.get("effective") or "?"
            notes.append(f"{c['citation']} (superseded {replaced}) conflicts with {cur['citation']} "
                         f"— using v{cur['version']}")
            continue
        kept.append(c)
    return kept, notes


def retrieve(queries: list[str], k: int = 6) -> tuple[list[dict], list[str]]:
    """Search several queries, merge by id (best score), resolve versions, return top k + conflict notes."""
    best: dict[str, dict] = {}
    for q in queries or []:
        for c in search(q, k=k):
            if c["id"] not in best or c["score"] > best[c["id"]]["score"]:
                best[c["id"]] = c
    merged = sorted(best.values(), key=lambda c: c["score"], reverse=True)
    kept, notes = resolve_versions(merged)
    return kept[:k], notes


def get_chunk(citation_or_id: str) -> dict | None:
    """Look up by id ("pol-ref-v3-s2"), citation ("POL-REF v3 §2") or "POL-REF §2" (current version)."""
    chunks = _load_chunks()
    key = (citation_or_id or "").strip()
    for c in chunks:
        if c["id"] == key.lower() or c["citation"].lower() == key.lower():
            return dict(c)
    m = re.match(r"^\s*([A-Za-z-]+)\s*(?:v(\d+))?\s*§\s*(\d+)\s*$", key)
    if m:
        doc, ver, sec = m.group(1).upper(), m.group(2), int(m.group(3))
        cands = [c for c in chunks if c["doc_id"] == doc and c["section"] == sec
                 and (ver is None or c["version"] == int(ver))]
        cands.sort(key=lambda c: (c["status"] != "superseded", c["version"]), reverse=True)
        if cands:
            return dict(cands[0])
    return None


def list_docs() -> list[dict]:
    _load_chunks()
    return [dict(d, sections=list(d["sections"])) for d in (_docs or [])]
