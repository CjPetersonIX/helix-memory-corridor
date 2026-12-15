"""Optional semantic retrieval using immutable, corpus-specific generations.

A generation is activated only after every document has been indexed. Rebuilds
retain the active and previous verified generations per corpus scope. Optional
model/storage packages are imported only when semantic work needs them.
"""

import hashlib
import json
import logging
import os
import re

from ._io import atomic_write_json, file_lock
from .bm25_index import corpus_fingerprint, corpus_scope, normalize_documents
from .collector import collect_documents
from .fusion import RetrievalResult

INDEX_DIR = os.path.expanduser("~/.helix-memory")
CHROMA_DIR = os.path.join(INDEX_DIR, "chroma")
MODEL_NAME = "all-MiniLM-L6-v2"
_LOG = logging.getLogger(__name__)
_GENERATION = re.compile(r"[0-9a-f]{64}")


def _scope_id(scope, *, visibility_view=False):
    if visibility_view:
        scope = {"scope": scope, "purpose": "visibility-view"}
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()[:24]


def _collection_name(generation, category):
    suffix = hashlib.sha256(category.encode()).hexdigest()[:12]
    return f"hmc-{generation[:24]}-{suffix}"


def _is_generation(value):
    return isinstance(value, str) and _GENERATION.fullmatch(value) is not None


class SemanticIndex:
    def __init__(self, model_name=MODEL_NAME, index_dir=None, *, visibility_view=False):
        self.model_name = model_name
        self._visibility_view = visibility_view
        self.index_dir = os.fspath(index_dir or INDEX_DIR)
        self._model = None
        self._client = None
        self._client_path = None
        self._collections = {}
        self._documents = []
        self._by_id = {}
        self._source_options = None
        self._built = False
        self.scope = None
        self.fingerprint = None
        self.generation = None
        self.diagnostics = []
        self.retention_deleted = []

    def _get_model(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(self.model_name)
        return self._model

    def _get_client(self):
        scope_id = _scope_id(self.scope, visibility_view=self._visibility_view)
        path = os.path.join(self.index_dir, "chroma", scope_id)
        if self._client is None or (self._client_path is not None and self._client_path != path):
            import chromadb
            from chromadb.config import Settings

            os.makedirs(path, exist_ok=True)
            self._client = chromadb.PersistentClient(
                path=path, settings=Settings(anonymized_telemetry=False))
        self._client_path = path
        return self._client

    def _get_collection(self, category):
        """Return only a collection belonging to the current verified generation."""
        if not self.generation:
            raise RuntimeError("No verified semantic generation; call build() first")
        if category not in self._collections:
            self._collections[category] = self._get_client().get_or_create_collection(
                name=_collection_name(self.generation, category),
                metadata={"hnsw:space": "cosine", "generation": self.generation,
                          "category": category, "model": self.model_name},
            )
        return self._collections[category]

    def _rebind_collection(self, category):
        # A content hash can reappear after pruning. Resolve the current Chroma
        # collection ID under the same scope lock used by activation and GC.
        name = _collection_name(self.generation, category)
        self._collections.pop(category, None)
        try:
            collection = self._get_client().get_collection(name=name)
        except KeyError:
            return None
        except Exception as error:
            from chromadb import errors

            missing = tuple(kind for label in ("NotFoundError", "InvalidCollectionException")
                            if isinstance((kind := getattr(errors, label, None)), type))
            if isinstance(error, missing):
                return None
            raise
        expected = {"generation": self.generation, "category": category, "model": self.model_name}
        metadata = getattr(collection, "metadata", None)
        if not isinstance(metadata, dict) or any(metadata.get(k) != v for k, v in expected.items()):
            raise RuntimeError(f"Semantic collection metadata does not match activation: {name}")
        self._collections[category] = collection
        return collection

    def _read_activation(self, path, scope):
        try:
            with open(path, encoding="utf-8") as record:
                data = json.load(record)
        except FileNotFoundError:
            return None
        except (ValueError, OSError) as error:
            _LOG.warning("Cannot read semantic activation %s: %s", path, error)
            return None
        if (isinstance(data, dict) and data.get("version") == 2
                and data.get("scope") == scope and _is_generation(data.get("generation"))
                and isinstance(data.get("model"), str) and _is_generation(data.get("fingerprint"))
                and data["generation"] == hashlib.sha256(
                    f'{data["model"]}:{data["fingerprint"]}'.encode()).hexdigest()
                and isinstance(data.get("categories"), list)
                and isinstance(data.get("document_ids"), list)):
            return data
        _LOG.warning("Ignoring invalid semantic activation %s", path)
        return None

    def _prune_generations(self, active, previous):
        # Without a verified predecessor, leave old collections untouched.
        if previous is None or previous == active:
            return
        try:
            client = self._get_client()
            collections = client.list_collections()
        except Exception as error:
            _LOG.warning("Semantic retention could not list collections: %s", error)
            return
        for item in collections:
            name = item if isinstance(item, str) else getattr(item, "name", None)
            if not isinstance(name, str) or not name.startswith("hmc-"):
                continue
            try:
                # Chroma 0.6.x returns names instead of collection objects.
                collection = client.get_collection(name) if isinstance(item, str) else item
                metadata = getattr(collection, "metadata", None)
                if not isinstance(metadata, dict):
                    continue
                generation = metadata.get("generation")
                category = metadata.get("category")
                if (not _is_generation(generation) or generation in (active, previous)
                        or not isinstance(category, str)
                        or name != _collection_name(generation, category)):
                    continue
                client.delete_collection(name=name)
                self.retention_deleted.append({"name": name, "generation": generation})
                _LOG.info("Deleted retired semantic collection %s (generation %s)", name, generation)
            except Exception as error:
                _LOG.warning("Semantic retention could not prune %s: %s", name, error)

    def build(self, divisions=None, batch_size=32, *, categories=None,
              documents=None, memory_dir=None, recursive=True, category=None, division=None):
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        scope = corpus_scope(memory_dir, categories, recursive, divisions=divisions,
                             category=category, division=division)
        source_options = scope if documents is None or memory_dir is not None else None
        docs = normalize_documents(documents if documents is not None else collect_documents(**scope))
        fingerprint = corpus_fingerprint(docs, scope)
        generation = hashlib.sha256(f"{self.model_name}:{fingerprint}".encode()).hexdigest()
        scope_id = _scope_id(scope, visibility_view=self._visibility_view)
        activation = os.path.join(self.index_dir, f"semantic-{scope_id}.json")
        # Serialize cooperating builders from reading the predecessor through GC.
        with file_lock(activation + ".lock", timeout=120):
            self.retention_deleted = []
            old = self._read_activation(activation, scope)
            if (self._built and generation == self.generation and old is not None
                    and old["generation"] == generation):
                cached_categories = sorted({doc["category"] for doc in self._documents})
                if all(self._rebind_collection(cat) is not None for cat in cached_categories):
                    self._source_options = source_options
                    return self
            previous = None
            if old is not None:
                # A repeated activation must not replace its rollback generation
                # with itself. Persist the predecessor across process restarts.
                candidate = (old.get("previous_generation") if old["generation"] == generation
                             else old["generation"])
                if _is_generation(candidate) and candidate != generation:
                    previous = candidate
            self._built = False
            self.scope = scope
            self.fingerprint = fingerprint
            self.generation = generation
            self._collections = {}
            self._documents = docs
            self._by_id = {d["id"]: d for d in docs}
            self._source_options = source_options
            by_category = {}
            for doc in docs:
                by_category.setdefault(doc["category"], []).append(doc)
            if docs:
                model = self._get_model()
                for cat, group in by_category.items():
                    collection = self._get_collection(cat)
                    for start in range(0, len(group), batch_size):
                        batch = group[start:start + batch_size]
                        texts = [d["text"] for d in batch]
                        embeddings = model.encode(texts, show_progress_bar=False)
                        vectors = [e.tolist() if hasattr(e, "tolist") else list(e) for e in embeddings]
                        collection.upsert(
                            ids=[d["id"] for d in batch], embeddings=vectors, documents=texts,
                            metadatas=[{"category": cat, "division": cat, "generation": generation}
                                       for _ in batch],
                        )
            # Only a fully upserted generation may become active or prune.
            atomic_write_json(activation,
                              {"version": 2, "model": self.model_name, "scope": scope,
                               "fingerprint": fingerprint, "generation": generation,
                               "previous_generation": previous,
                               "categories": sorted(by_category), "document_ids": sorted(self._by_id)})
            if docs or os.path.isdir(os.path.join(self.index_dir, "chroma", scope_id)):
                self._prune_generations(generation, previous)
        self._built = True
        return self

    def search(self, query, top_n=20, division=None, category=None, *, refresh_sources=True):
        """Search current sources, or a caller's explicitly frozen transaction.

        ``refresh_sources=False`` is for recall's already-collected source
        snapshot. It keeps all arms on one corpus generation during fusion.
        """
        if division is not None and category is not None and division != category:
            raise ValueError("division and category specify conflicting filters")
        selected = category if category is not None else division
        if top_n <= 0 or not query.strip():
            return []
        self.diagnostics.clear()
        if not self._built:
            self.build()
        elif refresh_sources and self._source_options is not None:
            current = collect_documents(**self._source_options)
            if corpus_fingerprint(current, self.scope) != self.fingerprint:
                self.build(documents=current, **self._source_options)
        if not self._documents:
            return []
        activation = os.path.join(self.index_dir, f"semantic-{_scope_id(self.scope, visibility_view=self._visibility_view)}.json")
        with file_lock(activation + ".lock", timeout=120):
            record = self._read_activation(activation, self.scope)
            if record and self.generation not in (record["generation"],
                                                  record.get("previous_generation")):
                self.diagnostics.append("Semantic snapshot retired; rebuild to query it")
                return []
            return self._query_generation(query, top_n, selected)

    def _query_generation(self, query, top_n, selected):
        model = self._get_model()
        vector = model.encode([query], show_progress_bar=False)[0]
        q_emb = vector.tolist() if hasattr(vector, "tolist") else list(vector)
        available = sorted({d["category"] for d in self._documents})
        categories = [selected] if selected in available else ([] if selected is not None else available)
        out = []
        for cat in categories:
            collection = self._rebind_collection(cat)
            if collection is None:
                # Never auto-create a missing collection during retrieval.
                self.diagnostics.append(f"Missing active semantic collection: {cat}")
                continue
            count = sum(d["category"] == cat for d in self._documents)
            result = collection.query(query_embeddings=[q_emb], n_results=min(top_n, count),
                                      include=["distances"])
            ids = result.get("ids", [[]])[0]
            distances = result.get("distances", [[]])[0]
            for doc_id, distance in zip(ids, distances):
                doc = self._by_id.get(doc_id)
                if doc is None or doc["category"] != cat:
                    self.diagnostics.append(f"Ignored document outside active semantic generation: {doc_id}")
                    continue
                out.append(RetrievalResult(
                    id=doc_id, text=doc["text"], score=max(0., 1. - float(distance)), source="semantic",
                    metadata={k: v for k, v in doc.items() if k not in {"id", "text"}},
                ))
        out.sort(key=lambda r: (-r.score, r.id))
        return out[:top_n]
