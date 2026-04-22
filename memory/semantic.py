"""
memory/semantic.py — Mémoire sémantique locale (ChromaDB + sentence-transformers).

Dégradation gracieuse : si les dépendances ne sont pas installées, toutes les
méthodes retournent des résultats vides sans lever d'exception.

Installation :
    pip install chromadb sentence-transformers
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


class SemanticMemory:
    """Base vectorielle locale pour retrouver les échanges passés par similarité."""

    MODEL_NAME = "all-MiniLM-L6-v2"   # 80 Mo, rapide, bon en français

    def __init__(self, db_path: Path):
        self._db_path = db_path
        self._db_path.mkdir(parents=True, exist_ok=True)
        self._local_only = os.environ.get("ORION_SEMANTIC_LOCAL_ONLY", "").strip().lower() in {"1", "true", "yes"}
        self._available = False
        self._chroma: Any = None
        self._collection: Any = None
        self._doc_collection: Any = None
        self._encoder: Any = None
        self._encoder_lock = threading.Lock()
        self._init()

    # ── Init ──────────────────────────────────────────────────────────────────

    def _init(self):
        try:
            import chromadb as _chroma
            # Évite de charger torch/transformers au démarrage.
            if importlib.util.find_spec("sentence_transformers") is None:
                self._available = False
                return
            self._chroma = _chroma.PersistentClient(path=str(self._db_path))
            self._collection = self._chroma.get_or_create_collection(
                name="orion_exchanges",
                metadata={"hnsw:space": "cosine"},
            )
            self._doc_collection = self._chroma.get_or_create_collection(
                name="orion_documents",
                metadata={"hnsw:space": "cosine"},
            )
            self._available = True
        except ImportError:
            self._available = False
        except Exception:
            self._available = False

    def _ensure_encoder(self) -> bool:
        """Charge l'encodeur à la demande, en CPU, pour un démarrage rapide."""
        if self._encoder is not None:
            return True
        if not self._available:
            return False
        with self._encoder_lock:
            if self._encoder is not None:
                return True
            if not self._available:
                return False
            try:
                from sentence_transformers import SentenceTransformer
                if self._local_only:
                    # Force un mode hors-ligne strict (autonomie locale).
                    os.environ.setdefault("HF_HUB_OFFLINE", "1")
                    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
                try:
                    if self._local_only:
                        self._encoder = SentenceTransformer(
                            self.MODEL_NAME,
                            device="cpu",
                            local_files_only=True,
                        )
                    else:
                        self._encoder = SentenceTransformer(
                            self.MODEL_NAME,
                            device="cpu",
                        )
                except TypeError:
                    # Compatibilité avec versions qui n'exposent pas local_files_only.
                    self._encoder = SentenceTransformer(self.MODEL_NAME, device="cpu")
                return True
            except Exception:
                # Si le modèle HF est inaccessible, on coupe proprement la feature.
                self._available = False
                self._encoder = None
                return False

    def prewarm(self) -> bool:
        """Précharge l'encodeur (best effort) pour éviter la latence au 1er chat."""
        return self._ensure_encoder()

    # ── Propriétés ────────────────────────────────────────────────────────────

    @property
    def available(self) -> bool:
        return self._available

    def count(self) -> int:
        if not self._available or self._collection is None:
            return 0
        try:
            return self._collection.count()
        except Exception:
            return 0

    def document_count(self) -> int:
        if not self._available or self._doc_collection is None:
            return 0
        try:
            return self._doc_collection.count()
        except Exception:
            return 0

    def _encode_texts(self, texts: List[str]) -> Optional[List[List[float]]]:
        if not texts:
            return []
        if not self._ensure_encoder():
            return None
        encoder = self._encoder
        if encoder is None:
            return None
        try:
            raw = encoder.encode(texts)
            if hasattr(raw, "tolist"):
                raw = raw.tolist()
            return [[float(v) for v in row] for row in raw]
        except Exception:
            return None

    def _stable_id(self, prefix: str, *parts: str) -> str:
        blob = "\n".join(str(part) for part in parts)
        digest = hashlib.sha1(blob.encode("utf-8")).hexdigest()
        return f"{prefix}_{digest}"

    # ── Ajout ─────────────────────────────────────────────────────────────────

    def add(
        self,
        session_id: str,
        user_msg: str,
        assistant_msg: str,
        model_used: str = "",
        timestamp: Optional[str] = None,
    ) -> bool:
        """Indexe un échange. Retourne True si OK."""
        if not self._available:
            return False
        if not self._ensure_encoder():
            return False
        encoder = self._encoder
        collection = self._collection
        if encoder is None or collection is None:
            return False
        try:
            ts = timestamp or datetime.now(timezone.utc).isoformat()
            text = f"{user_msg}\n{assistant_msg}"
            embeddings = self._encode_texts([text])
            if not embeddings:
                return False
            embedding = embeddings[0]
            doc_id = f"{session_id}_{ts}_{abs(hash(text)) % 10**9}"
            collection.add(
                ids=[doc_id],
                embeddings=[embedding],
                documents=[text],
                metadatas=[{
                    "session_id": session_id,
                    "user":       user_msg[:512],
                    "assistant":  assistant_msg[:512],
                    "model_used": model_used,
                    "timestamp":  ts,
                }],
            )
            return True
        except Exception:
            return False

    def add_document(
        self,
        source_id: str,
        path: str,
        title: str,
        chunks: List[str],
        timestamp: Optional[str] = None,
    ) -> bool:
        """Indexe un document chunké. Remplace les anciennes entrées du même source_id."""
        if not self._available or self._doc_collection is None:
            return False
        clean_chunks = [str(chunk).strip() for chunk in chunks if str(chunk).strip()]
        if not clean_chunks:
            return False
        embeddings = self._encode_texts(clean_chunks)
        collection = self._doc_collection
        if embeddings is None or collection is None or len(embeddings) != len(clean_chunks):
            return False
        try:
            ts = timestamp or datetime.now(timezone.utc).isoformat()
            try:
                collection.delete(where={"source_id": {"$eq": source_id}})
            except Exception:
                pass
            ids = [
                self._stable_id("doc", source_id, str(idx))
                for idx in range(1, len(clean_chunks) + 1)
            ]
            metadatas = [
                {
                    "source_id": source_id[:1024],
                    "path": path[:1024],
                    "title": title[:256],
                    "chunk_index": idx,
                    "chunk_count": len(clean_chunks),
                    "timestamp": ts,
                }
                for idx in range(1, len(clean_chunks) + 1)
            ]
            collection.add(
                ids=ids,
                embeddings=embeddings,
                documents=clean_chunks,
                metadatas=metadatas,
            )
            return True
        except Exception:
            return False

    def delete_document(self, source_id: str) -> bool:
        if not self._available or self._doc_collection is None:
            return False
        try:
            self._doc_collection.delete(where={"source_id": {"$eq": source_id}})
            return True
        except Exception:
            return False

    # ── Recherche ─────────────────────────────────────────────────────────────

    def search(
        self,
        query: str,
        n_results: int = 5,
        session_id: Optional[str] = None,
        min_score: float = 0.3,
    ) -> List[Dict]:
        """Retourne les échanges les plus similaires à la requête."""
        if not self._available or self.count() == 0:
            return []
        if not self._ensure_encoder():
            return []
        encoder = self._encoder
        collection = self._collection
        if encoder is None or collection is None:
            return []
        try:
            embedding = encoder.encode([query])[0].tolist()
            n = min(n_results, self.count())
            if session_id:
                results: Any = collection.query(
                    query_embeddings=[embedding],
                    n_results=n,
                    where={"session_id": {"$eq": session_id}},
                )
            else:
                results = collection.query(
                    query_embeddings=[embedding],
                    n_results=n,
                )
            documents = (results.get("documents") or [[]])[0]
            metadatas = (results.get("metadatas") or [[]])[0]
            distances = (results.get("distances") or [[]])[0]
            out = []
            for i, _ in enumerate(documents):
                if i >= len(metadatas) or i >= len(distances):
                    break
                meta = metadatas[i] if isinstance(metadatas[i], dict) else {}
                score = round(1.0 - float(distances[i]), 3)
                if score < min_score:
                    continue
                out.append({
                    "user":       meta.get("user", ""),
                    "assistant":  meta.get("assistant", ""),
                    "session_id": meta.get("session_id", ""),
                    "timestamp":  meta.get("timestamp", ""),
                    "model_used": meta.get("model_used", ""),
                    "score":      score,
                })
            return out
        except Exception:
            return []

    def search_documents(
        self,
        query: str,
        n_results: int = 5,
        min_score: float = 0.3,
        path_prefix: Optional[str] = None,
        suffix: Optional[str] = None,
    ) -> List[Dict]:
        """Retourne les chunks documentaires les plus similaires à la requête."""
        if not self._available or self.document_count() == 0:
            return []
        embeddings = self._encode_texts([query])
        collection = self._doc_collection
        if not embeddings or collection is None:
            return []
        try:
            wanted_suffix = (suffix or "").strip().lower()
            if wanted_suffix and not wanted_suffix.startswith("."):
                wanted_suffix = "." + wanted_suffix
            fetch_n = min(max(n_results * 4, n_results), self.document_count())
            results: Any = collection.query(
                query_embeddings=[embeddings[0]],
                n_results=fetch_n,
            )
            documents = (results.get("documents") or [[]])[0]
            metadatas = (results.get("metadatas") or [[]])[0]
            distances = (results.get("distances") or [[]])[0]
            out = []
            for i, doc in enumerate(documents):
                if i >= len(metadatas) or i >= len(distances):
                    break
                meta = metadatas[i] if isinstance(metadatas[i], dict) else {}
                path = str(meta.get("path", ""))
                if path_prefix and not path.startswith(path_prefix):
                    continue
                if wanted_suffix and Path(path).suffix.lower() != wanted_suffix:
                    continue
                score = round(1.0 - float(distances[i]), 3)
                if score < min_score:
                    continue
                excerpt = " ".join(str(doc or "").split())[:400]
                out.append(
                    {
                        "path": path,
                        "title": str(meta.get("title", "")),
                        "source_id": str(meta.get("source_id", "")),
                        "chunk_index": int(meta.get("chunk_index", 0) or 0),
                        "chunk_count": int(meta.get("chunk_count", 0) or 0),
                        "timestamp": str(meta.get("timestamp", "")),
                        "score": score,
                        "excerpt": excerpt,
                    }
                )
                if len(out) >= n_results:
                    break
            return out
        except Exception:
            return []

    def search_as_context(self, query: str, n_results: int = 3) -> str:
        """Retourne les souvenirs pertinents formatés pour injection dans un prompt."""
        results = self.search(query, n_results=n_results)
        if not results:
            return ""
        lines = ["[SOUVENIRS PERTINENTS]"]
        for r in results:
            lines.append(f"  Oracle: {r['user']}")
            lines.append(f"  Orion:  {r['assistant'][:200]}")
            lines.append(f"  (score={r['score']}, {r['timestamp'][:10]})")
        return "\n".join(lines)

    def search_documents_as_context(self, query: str, n_results: int = 3) -> str:
        results = self.search_documents(query, n_results=n_results)
        if not results:
            return ""
        lines = ["[DOCUMENTS TECHNIQUES PERTINENTS]"]
        for r in results:
            lines.append(f"  Doc: {r['title'] or Path(r['path']).name}")
            lines.append(f"  Extrait: {r['excerpt'][:260]}")
            lines.append(f"  (score={r['score']}, chunk {r['chunk_index']}/{r['chunk_count']})")
        return "\n".join(lines)

    # ── Stats ─────────────────────────────────────────────────────────────────

    def stats(self) -> Dict:
        return {
            "available": self._available,
            "model":     self.MODEL_NAME if self._available else None,
            "documents": self.count(),
            "exchange_vectors": self.count(),
            "document_chunks": self.document_count(),
            "local_only": self._local_only,
            "db_path":   str(self._db_path),
        }
