"""Embedded tenant-scoped Vector DB (SQLite + numpy cosine search) with multi-provider embeddings."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
import numpy as np

logger = logging.getLogger("runtime.vector_store")

DEFAULT_VECTOR_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "voice_agent_vectors.db"


def chunk_text(text: str, chunk_size: int = 700, overlap: int = 120) -> List[str]:
    """Split document text into overlapping chunks along sentence/paragraph boundaries."""
    cleaned = re.sub(r"\r\n?", "\n", (text or "").strip())
    if not cleaned:
        return []
    if len(cleaned) <= chunk_size:
        return [cleaned]

    chunks: List[str] = []
    start = 0
    n = len(cleaned)
    while start < n:
        end = min(n, start + chunk_size)
        if end < n:
            split_pos = max(
                cleaned.rfind("\n\n", start, end),
                cleaned.rfind(". ", start, end),
                cleaned.rfind("\n", start, end),
                cleaned.rfind(" ", start, end),
            )
            if split_pos > start + chunk_size // 3:
                end = split_pos + 1
        part = cleaned[start:end].strip()
        if part:
            chunks.append(part)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def _hash_fallback_embedding(text: str, dim: int = 256) -> np.ndarray:
    """Deterministic local n-gram hashing embedding when external embedding API is unavailable."""
    vec = np.zeros(dim, dtype=np.float32)
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    if not tokens:
        return vec
    grams = list(tokens) + [f"{tokens[i]}_{tokens[i+1]}" for i in range(len(tokens) - 1)]
    for g in grams:
        digest = hashlib.sha256(g.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = float(np.linalg.norm(vec))
    if norm > 0.0:
        vec /= norm
    return vec


class Embedder:
    """Computes normalized float32 embeddings using synced embedding_config (GEMINI/OPENAI/OPENROUTER/OLLAMA)."""

    async def _embed_single_config(self, texts: List[str], cfg: Dict[str, Any]) -> Optional[List[np.ndarray]]:
        provider = str(cfg.get("provider") or "").strip().upper()
        model = str(cfg.get("model") or "").strip()
        api_key = str(cfg.get("api_key") or "").strip()
        base_url = str(cfg.get("base_url") or "").strip()
        dimensions_raw = cfg.get("dimensions")
        dimensions = int(dimensions_raw) if dimensions_raw else None

        if provider == "GEMINI" and api_key:
            return await self._embed_gemini(texts, model or "text-embedding-004", api_key)
        if provider == "OPENAI" and api_key:
            return await self._embed_openai(
                texts,
                model or "text-embedding-3-small",
                api_key,
                base_url or "https://api.openai.com/v1",
                dimensions=dimensions,
            )
        if provider == "OPENROUTER" and api_key:
            return await self._embed_openai(
                texts,
                model or "openai/text-embedding-3-small",
                api_key,
                base_url or "https://openrouter.ai/api/v1",
                dimensions=dimensions,
            )
        if provider == "OLLAMA":
            ollama_base = (base_url or os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")).rstrip("/")
            if ollama_base.endswith("/v1"):
                ollama_base = ollama_base[:-3]
            return await self._embed_ollama(texts, model or "nomic-embed-text", ollama_base)
        return None

    async def embed_texts(self, texts: List[str], embedding_config: Optional[Dict[str, Any]] = None) -> List[np.ndarray]:
        if not texts:
            return []
        cfg = embedding_config or {}
        candidates = [cfg]
        if isinstance(cfg.get("fallback"), dict):
            candidates.append(cfg["fallback"])

        for cand in candidates:
            provider = str(cand.get("provider") or "").strip().upper()
            model = str(cand.get("model") or "").strip()
            try:
                vecs = await self._embed_single_config(texts, cand)
                if vecs is not None:
                    return vecs
            except Exception as exc:
                logger.warning("External embedding (%s/%s) failed: %s", provider, model, exc)

        return [_hash_fallback_embedding(t) for t in texts]

    async def _embed_gemini(self, texts: List[str], model: str, api_key: str) -> List[np.ndarray]:
        model_path = model if model.startswith("models/") else f"models/{model}"
        url = f"https://generativelanguage.googleapis.com/v1beta/{model_path}:batchEmbedContents?key={api_key}"
        requests_body = [
            {"model": model_path, "content": {"parts": [{"text": t}]}}
            for t in texts
        ]
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json={"requests": requests_body}) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"Gemini embed HTTP {resp.status}: {await resp.text()}")
                data = await resp.json()
                out: List[np.ndarray] = []
                for emb in data.get("embeddings", []):
                    arr = np.asarray(emb.get("values", []), dtype=np.float32)
                    norm = float(np.linalg.norm(arr))
                    if norm > 0:
                        arr = arr / norm
                    out.append(arr)
                if len(out) != len(texts):
                    raise RuntimeError("Gemini embed returned unexpected count")
                return out

    async def _embed_openai(
        self,
        texts: List[str],
        model: str,
        api_key: str,
        base_url: str,
        dimensions: Optional[int] = None,
    ) -> List[np.ndarray]:
        url = f"{base_url.rstrip('/')}/embeddings"
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        body: Dict[str, Any] = {"model": model, "input": texts}
        if dimensions and dimensions > 0:
            body["dimensions"] = dimensions
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, headers=headers, json=body) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI embed HTTP {resp.status}: {await resp.text()}")
                data = await resp.json()
                items = sorted(data.get("data", []), key=lambda x: x.get("index", 0))
                out: List[np.ndarray] = []
                for item in items:
                    arr = np.asarray(item.get("embedding", []), dtype=np.float32)
                    norm = float(np.linalg.norm(arr))
                    if norm > 0:
                        arr = arr / norm
                    out.append(arr)
                if len(out) != len(texts):
                    raise RuntimeError("OpenAI embed returned unexpected count")
                return out

    async def _embed_ollama(self, texts: List[str], model: str, base_url: str) -> List[np.ndarray]:
        url = f"{base_url.rstrip('/')}/api/embed"
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json={"model": model, "input": texts}) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"Ollama embed HTTP {resp.status}: {await resp.text()}")
                data = await resp.json()
                out: List[np.ndarray] = []
                for vec in data.get("embeddings", []):
                    arr = np.asarray(vec, dtype=np.float32)
                    norm = float(np.linalg.norm(arr))
                    if norm > 0:
                        arr = arr / norm
                    out.append(arr)
                if len(out) != len(texts):
                    raise RuntimeError("Ollama embed returned unexpected count")
                return out


class TenantVectorStore:
    """Tenant-isolated embedded vector store backed by SQLite + numpy cosine search."""

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        resolved = Path(db_path or os.getenv("VECTOR_DB_PATH") or DEFAULT_VECTOR_DB_PATH)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = resolved
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.embedder = Embedder()
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS knowledge_chunks (
                    id TEXT PRIMARY KEY,
                    tenant_key TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    title TEXT,
                    source_type TEXT,
                    visibility_scope TEXT NOT NULL DEFAULT 'PUBLIC_CUSTOMER',
                    language TEXT NOT NULL DEFAULT 'en',
                    content TEXT NOT NULL,
                    metadata_json TEXT,
                    embedding BLOB NOT NULL,
                    dim INTEGER NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_kc_tenant ON knowledge_chunks(tenant_key);
                CREATE INDEX IF NOT EXISTS idx_kc_tenant_doc ON knowledge_chunks(tenant_key, document_id);
                """
            )
            self._conn.commit()

    def is_connected(self) -> bool:
        try:
            with self._lock:
                self._conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    async def upsert_document(
        self,
        tenant_key: str,
        doc_id: str,
        payload: Dict[str, Any],
        embedding_config: Optional[Dict[str, Any]] = None,
    ) -> int:
        key = tenant_key.strip().lower()
        title = str(payload.get("title") or "").strip()
        content = str(payload.get("content") or "").strip()
        source_type = str(payload.get("source_type") or "TEXT")
        visibility = str(payload.get("visibility_scope") or "PUBLIC_CUSTOMER").upper()
        language = str(payload.get("language") or "en")
        version = int(payload.get("version") or 1)
        metadata_json = json.dumps(payload.get("metadata") or {})

        raw_chunks = chunk_text(content)
        if not raw_chunks and title:
            raw_chunks = [title]
        texts_to_embed = [f"{title}\n\n{c}" if title else c for c in raw_chunks]
        embeddings = await self.embedder.embed_texts(texts_to_embed, embedding_config)

        now = time.time()
        with self._lock:
            self._conn.execute(
                "DELETE FROM knowledge_chunks WHERE tenant_key = ? AND document_id = ?",
                (key, doc_id),
            )
            for idx, (chunk_str, emb) in enumerate(zip(raw_chunks, embeddings)):
                chunk_id = f"{key}:{doc_id}:{idx}"
                self._conn.execute(
                    """
                    INSERT INTO knowledge_chunks (
                        id, tenant_key, document_id, chunk_index, version, title,
                        source_type, visibility_scope, language, content,
                        metadata_json, embedding, dim, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chunk_id,
                        key,
                        doc_id,
                        idx,
                        version,
                        title,
                        source_type,
                        visibility,
                        language,
                        chunk_str,
                        metadata_json,
                        emb.astype(np.float32).tobytes(),
                        int(emb.shape[0]),
                        now,
                    ),
                )
            self._conn.commit()
        return len(raw_chunks)

    def delete_document(self, tenant_key: str, doc_id: str) -> int:
        key = tenant_key.strip().lower()
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM knowledge_chunks WHERE tenant_key = ? AND document_id = ?",
                (key, doc_id),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def reindex_tenant(self, tenant_key: str) -> int:
        key = tenant_key.strip().lower()
        with self._lock:
            cur = self._conn.execute("DELETE FROM knowledge_chunks WHERE tenant_key = ?", (key,))
            self._conn.commit()
            return int(cur.rowcount)

    def delete_tenant(self, tenant_key: str) -> int:
        return self.reindex_tenant(tenant_key)

    def document_count(self, tenant_key: Optional[str] = None) -> int:
        with self._lock:
            if tenant_key:
                row = self._conn.execute(
                    "SELECT COUNT(DISTINCT document_id) AS cnt FROM knowledge_chunks WHERE tenant_key = ?",
                    (tenant_key.strip().lower(),),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(DISTINCT tenant_key || ':' || document_id) AS cnt FROM knowledge_chunks"
                ).fetchone()
            return int(row["cnt"]) if row else 0

    async def search(
        self,
        tenant_key: str,
        query: str,
        top_k: int = 5,
        similarity_threshold: float = 0.0,
        visibility_scope: Optional[str] = None,
        embedding_config: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        key = tenant_key.strip().lower()
        if not query or not query.strip():
            return []

        with self._lock:
            if visibility_scope:
                rows = self._conn.execute(
                    """
                    SELECT document_id, title, content, visibility_scope, language, embedding, dim
                    FROM knowledge_chunks
                    WHERE tenant_key = ? AND visibility_scope = ?
                    """,
                    (key, visibility_scope.upper()),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT document_id, title, content, visibility_scope, language, embedding, dim
                    FROM knowledge_chunks
                    WHERE tenant_key = ?
                    """,
                    (key,),
                ).fetchall()

        if not rows:
            return []

        q_emb = (await self.embedder.embed_texts([query.strip()], embedding_config))[0]
        q_dim = int(q_emb.shape[0])

        scored: List[Dict[str, Any]] = []
        query_terms = set(re.findall(r"[a-z0-9]+", query.lower()))
        for r in rows:
            if int(r["dim"]) != q_dim:
                continue
            vec = np.frombuffer(r["embedding"], dtype=np.float32)
            cos = float(np.dot(q_emb, vec))
            # Lexical overlap boost helps deterministic fallback & exact-term queries
            content_terms = set(re.findall(r"[a-z0-9]+", f"{r['title'] or ''} {r['content']}".lower()))
            overlap = (len(query_terms & content_terms) / max(1, len(query_terms))) if query_terms else 0.0
            score = max(cos, 0.5 * cos + 0.5 * overlap) if cos >= 0 else 0.5 * overlap
            if score >= similarity_threshold:
                scored.append({
                    "document_id": r["document_id"],
                    "title": r["title"] or "",
                    "content": r["content"],
                    "score": round(float(score), 4),
                })

        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[: max(1, top_k)]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_DEFAULT_VECTOR_STORE: Optional[TenantVectorStore] = None
_VS_LOCK = threading.Lock()


def get_vector_store() -> TenantVectorStore:
    global _DEFAULT_VECTOR_STORE
    with _VS_LOCK:
        if _DEFAULT_VECTOR_STORE is None:
            _DEFAULT_VECTOR_STORE = TenantVectorStore()
        return _DEFAULT_VECTOR_STORE
