"""CPU-only E5 inference and exact, versioned fragment retrieval."""
from collections import defaultdict

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from .content import InputError
from .models import ROOT, spec, valid

WINDOW_REVISION = "passage-512-overlap40-max-v1"


def store_windows(db, model, records):
    db.executemany("INSERT OR REPLACE INTO search_window_cache VALUES (?,?,?,?)",
                   ((model, fid, WINDOW_REVISION, blob) for fid, blob in records))


def encode_for_index(model, texts):
    blobs = [None] * len(texts)
    if isinstance(model, Encoder):
        means = model._encode(texts, False, blobs)
    else:
        means = model.encode(texts)
    return means, blobs


class Encoder:
    def __init__(self, name):
        revision, self.dim, graph, tokenizer = spec(name)
        self.key = f"e5-{name}:{revision}:mean-v1"
        folder = ROOT / name
        if not (valid(folder / "model.onnx", graph) and valid(folder / "tokenizer.json", tokenizer)):
            raise FileNotFoundError("missing_or_invalid_model")
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.no_padding()
        self.tokenizer.no_truncation()
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 4
        opts.inter_op_num_threads = 1
        opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.session = ort.InferenceSession(str(folder / "model.onnx"), opts,
                                            providers=["CPUExecutionProvider"])
        self.max_tokens = 0

    def encode(self, texts, query=False):
        return self._encode(texts, query, None)

    def _encode(self, texts, query, window_blobs):
        prefix = "query: " if query else "passage: "
        ids = [self.tokenizer.encode(prefix + text).ids for text in texts]
        width = max(map(len, ids))
        self.max_tokens = max(self.max_tokens, width)
        if width <= 512:
            return self._batch(ids)
        if query:
            raise InputError("query_too_long")
        # Preserve FTS fragment IDs. Pool all windows instead of dropping the tail.
        head = self.tokenizer.encode(prefix.rstrip()).ids[:-1]
        size = 512 - len(head) - 1
        vectors = []
        for i, row in enumerate(ids):
            if len(row) <= 512:
                vectors.append(self._batch([row])[0])
                continue
            body = row[len(head):-1]
            windows = []
            for start in range(0, len(body), size - 40):
                part = head + body[start:start+size] + row[-1:]
                windows.append(self._batch([part])[0])
                if start + size >= len(body):
                    break
            vector = np.mean(windows, axis=0)
            vectors.append(vector / np.linalg.norm(vector))
            if window_blobs is not None:
                window_blobs[i] = np.stack(windows).tobytes()
        return np.stack(vectors)

    def _batch(self, ids):
        width = max(map(len, ids))
        tokens = np.full((len(ids), width), 1, dtype=np.int64)
        mask = np.zeros_like(tokens)
        for i, row in enumerate(ids):
            tokens[i, :len(row)] = row
            mask[i, :len(row)] = 1
        data = dict(input_ids=tokens, attention_mask=mask, token_type_ids=np.zeros_like(tokens))
        inputs = {x.name: data[x.name] for x in self.session.get_inputs()}
        hidden = self.session.run(["last_hidden_state"], inputs)[0]
        hidden[mask == 0] = 0
        pooled = hidden.sum(axis=1) / mask.sum(axis=1, keepdims=True, dtype=np.float32)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        if not np.all(np.isfinite(norms) & (norms > 0)):
            raise InputError("invalid_embedding")
        return (pooled / norms).astype("<f4")


class ExactIndex:
    def __init__(self, dim):
        self.dim = dim
        self.rebuild([])

    def rebuild(self, entries):
        items = dict(entries)
        self.ids = np.array(sorted(items), dtype=np.int64)
        blocks = [np.asarray(items[k], dtype="<f4").reshape(-1, self.dim) for k in self.ids]
        self.matrix = np.concatenate(blocks) if blocks else np.empty((0, self.dim), dtype="<f4")
        self.starts = None
        if len(self.matrix) != len(self.ids):
            self.starts = np.cumsum([0] + [len(b) for b in blocks[:-1]], dtype=np.int64)

    def entries(self):
        if self.starts is None:
            return zip(self.ids, self.matrix)
        return zip(self.ids, np.split(self.matrix, self.starts[1:]))

    def upsert(self, entries):
        items = dict(self.entries())
        items.update(entries)
        self.rebuild(items.items())

    def delete(self, fragment_ids):
        remove = set(fragment_ids)
        self.rebuild((k, v) for k, v in self.entries() if k not in remove)

    def search(self, query, limit=50):
        scores = self.matrix @ np.asarray(query, dtype=np.float32)
        if self.starts is not None:
            scores = np.maximum.reduceat(scores, self.starts)
        order = np.argsort(-scores, kind="stable")[:limit]
        return [(int(self.ids[i]), float(scores[i])) for i in order]


def fuse(semantic, lexical):
    scores = defaultdict(float)
    for ranking in (semantic, lexical):
        for rank, fid in enumerate(ranking, 1):
            scores[fid] += 1 / (60 + rank)
    return sorted(scores.items(), key=lambda item: -item[1])


class Retrieval:
    def __init__(self, library, encoder, *, window_search=True):
        self.lib, self.encoder = library, encoder
        self.index = ExactIndex(encoder.dim)
        self.window_search = window_search
        self.version = None
        library.db.execute("""
            CREATE TABLE IF NOT EXISTS embeddings(
                model TEXT, fragment_id INTEGER REFERENCES fragments(id) ON DELETE CASCADE,
                dim INTEGER NOT NULL, vector BLOB NOT NULL CHECK(length(vector)=4*dim),
                PRIMARY KEY(model,fragment_id))
        """)
        library.db.execute("CREATE INDEX IF NOT EXISTS embedding_fragment ON embeddings(fragment_id)")
        if window_search:
            library.db.execute("""CREATE TABLE IF NOT EXISTS search_window_cache(
                model TEXT, fragment_id INTEGER, revision TEXT, windows BLOB,
                PRIMARY KEY(model,fragment_id,revision),
                FOREIGN KEY(model,fragment_id) REFERENCES embeddings(model,fragment_id) ON DELETE CASCADE
            ) WITHOUT ROWID""")

    def stamp(self):
        db = self.lib.db
        return db.total_changes, db.execute("PRAGMA data_version").fetchone()[0]

    def sync(self):
        if self.version == self.stamp():
            return 0
        model, dim = self.encoder.key, self.encoder.dim
        db = self.lib.db
        count = 0
        with db:
            db.execute("BEGIN IMMEDIATE")
            missing = db.execute("""
                SELECT f.id,f.body FROM fragments f
                LEFT JOIN embeddings e ON e.fragment_id=f.id AND e.model=?
                WHERE e.fragment_id IS NULL ORDER BY f.id
            """, (model,))
            while batch := missing.fetchmany(8):
                texts = [r["body"] for r in batch]
                if self.window_search:
                    vectors, blobs = encode_for_index(self.encoder, texts)
                else:
                    vectors = self.encoder.encode(texts)
                db.executemany("INSERT INTO embeddings VALUES (?,?,?,?)", [
                    (model, row["id"], dim, vec.tobytes()) for row, vec in zip(batch, vectors)
                ])
                if self.window_search:
                    store_windows(db, model, ((r["id"], blob) for r, blob in zip(batch, blobs)))
                count += len(batch)
            if self.window_search:
                self._load_windows(db, model, dim)
            else:
                rows = db.execute("""SELECT fragment_id,vector FROM embeddings e
                              JOIN fragments f ON f.id=e.fragment_id
                              JOIN available a ON a.id=f.material_id WHERE model=? AND dim=?""",
                                  (model, dim))
                self.index.rebuild((key, np.frombuffer(blob, "<f4")) for key, blob in rows)
            stamp = self.stamp()
        self.version = stamp
        return count

    def _load_windows(self, db, model, dim):
        # A NULL blob marks a checked single-window fragment. Older libraries
        # have no cache row; only their multi-window passages need inference.
        old = db.execute("""SELECT f.id,f.body FROM available a JOIN fragments f ON f.material_id=a.id
            JOIN embeddings e ON e.fragment_id=f.id AND e.model=?
            LEFT JOIN search_window_cache w ON w.fragment_id=f.id AND w.model=e.model AND w.revision=?
            WHERE w.fragment_id IS NULL ORDER BY f.id""", (model, WINDOW_REVISION))
        while batch := old.fetchmany(8):
            records = []
            for fid, body in batch:
                blob = None
                if isinstance(self.encoder, Encoder) and len(self.encoder.tokenizer.encode("passage: "+body).ids) > 512:
                    _, blobs = encode_for_index(self.encoder, [body])
                    blob = blobs[0]
                records.append((fid, blob))
            store_windows(db, model, records)
        rows = db.execute("""SELECT f.id,coalesce(w.windows,e.vector) FROM available a
            JOIN fragments f ON f.material_id=a.id JOIN embeddings e ON e.fragment_id=f.id
            JOIN search_window_cache w ON w.model=e.model AND w.fragment_id=f.id AND w.revision=?
            WHERE e.model=? AND e.dim=? ORDER BY f.id""", (WINDOW_REVISION, model, dim))
        self.index.rebuild((fid, np.frombuffer(blob, "<f4")) for fid, blob in rows)

    def search(self, query, mode="semantic", limit=5):
        if not 1 <= limit <= 100:
            raise InputError("invalid_limit")
        if mode not in ("semantic", "hybrid"):
            raise InputError("invalid_mode")
        query = query.strip()
        if not query:
            return []
        if len(query) > 4096:
            raise InputError("query_too_long")
        self.sync()
        if not len(self.index.ids):
            return []
        vector = self.encoder.encode([query], query=True)[0]
        ranked = self.index.search(vector, max(50, limit))
        if mode == "hybrid":
            ranked = fuse([fid for fid, _ in ranked],
                          [r["fragment_id"] for r in self.lib.candidates(query, max(50, limit))])
        keys = [fid for fid, _ in ranked]
        rows = self.lib.db.execute(f"""
            SELECT m.id,m.title,m.kind,m.status,f.id AS fragment_id,f.page,f.body AS excerpt
            FROM fragments f JOIN available m ON m.id=f.material_id
            WHERE f.id IN ({','.join('?' for _ in keys)})
        """, keys)
        by_id = {r["fragment_id"]: dict(r) for r in rows}
        return self.lib.group((dict(by_id[k], score=s) for k, s in ranked if k in by_id), limit)
