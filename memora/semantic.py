"""CPU-only E5 inference and exact, versioned fragment retrieval."""
from collections import defaultdict

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from .content import InputError, embedding_text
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
        self._shrink_options = ort.RunOptions()
        self._shrink_options.add_run_config_entry("memory.enable_memory_arena_shrinkage", "cpu:0")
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
        run_opts = self._shrink_options if (len(ids) > 1 or width > 64) else None
        hidden = self.session.run(["last_hidden_state"], inputs, run_opts)[0]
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

    def load_ordered(self, n_ids, n_vecs, rows):
        """Stream pre-ordered (fragment_id, blob) rows directly into preallocated arrays."""
        self.ids = np.empty(0, dtype=np.int64)
        self.matrix = np.empty((0, self.dim), dtype="<f4")
        self.starts = None
        if n_ids <= 0 or n_vecs <= 0:
            return
        ids = np.empty(n_ids, dtype=np.int64)
        matrix = np.empty((n_vecs, self.dim), dtype="<f4")
        starts = np.empty(n_ids, dtype=np.int64) if n_vecs != n_ids else None
        pos = 0
        idx = 0
        for fid, blob in rows:
            vec = np.frombuffer(blob, "<f4").reshape(-1, self.dim)
            step = len(vec)
            ids[idx] = fid
            if starts is not None:
                starts[idx] = pos
            matrix[pos:pos + step] = vec
            pos += step
            idx += 1
        self.ids = ids[:idx]
        self.matrix = matrix[:pos]
        self.starts = starts[:idx] if (starts is not None and pos != idx) else None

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
        n = len(self.ids)
        if not n or limit <= 0:
            return []
        scores = self.matrix @ np.asarray(query, dtype=np.float32)
        if self.starts is not None:
            scores = np.maximum.reduceat(scores, self.starts)
        k = min(limit, n)
        if k >= n or n <= 512:
            order = np.argsort(-scores, kind="stable")[:k]
        else:
            part = np.argpartition(-scores, k - 1)[:k]
            cutoff = scores[part].min()
            if int(np.count_nonzero(scores >= cutoff)) > k:
                cand = np.flatnonzero(scores >= cutoff)
                order = cand[np.lexsort((cand, -scores[cand]))][:k]
            else:
                order = part[np.lexsort((part, -scores[part]))]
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
        self.version = None
        for attempt in range(4):
            last_id = 0
            while True:
                batch = db.execute("""
                    SELECT f.id,f.body,f.section FROM fragments f
                    LEFT JOIN embeddings e ON e.fragment_id=f.id AND e.model=?
                    WHERE e.fragment_id IS NULL AND f.id > ? ORDER BY f.id LIMIT 8
                """, (model, last_id)).fetchall()
                if not batch:
                    break
                last_id = batch[-1]["id"]
                texts = [embedding_text(r["body"], r["section"]) for r in batch]
                if self.window_search:
                    vectors, blobs = encode_for_index(self.encoder, texts)
                else:
                    vectors = self.encoder.encode(texts)
                    blobs = [None] * len(batch)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    for row, vec, blob in zip(batch, vectors, blobs):
                        if not db.execute("SELECT 1 FROM fragments WHERE id=?", (row["id"],)).fetchone():
                            continue
                        cur = db.execute(
                            "INSERT OR IGNORE INTO embeddings VALUES (?,?,?,?)",
                            (model, row["id"], dim, vec.tobytes()),
                        )
                        if cur.rowcount:
                            count += 1
                        if self.window_search:
                            db.execute(
                                "INSERT OR REPLACE INTO search_window_cache(model,fragment_id,revision,windows) "
                                "SELECT ?,?,?,? WHERE EXISTS(SELECT 1 FROM embeddings WHERE model=? AND fragment_id=?)",
                                (model, row["id"], WINDOW_REVISION, blob, model, row["id"]),
                            )
            if self.window_search:
                self._fill_windows(db, model)
            db.execute("BEGIN")
            try:
                has_missing = db.execute("""
                    SELECT 1 FROM fragments f
                    LEFT JOIN embeddings e ON e.fragment_id=f.id AND e.model=?
                    WHERE e.fragment_id IS NULL LIMIT 1
                """, (model,)).fetchone() is not None
                if has_missing and attempt < 3:
                    continue
                stamp = None if has_missing else self.stamp()
                if self.window_search:
                    n_ids, total_bytes = db.execute("""
                        SELECT COUNT(*), COALESCE(SUM(length(coalesce(w.windows,e.vector))), 0)
                        FROM available a
                        JOIN fragments f ON f.material_id=a.id
                        JOIN embeddings e ON e.fragment_id=f.id
                        JOIN search_window_cache w ON w.model=e.model AND w.fragment_id=f.id AND w.revision=?
                        WHERE e.model=? AND e.dim=?
                    """, (WINDOW_REVISION, model, dim)).fetchone()
                    rows = db.execute("""
                        SELECT f.id,coalesce(w.windows,e.vector) FROM available a
                        JOIN fragments f ON f.material_id=a.id
                        JOIN embeddings e ON e.fragment_id=f.id
                        JOIN search_window_cache w ON w.model=e.model AND w.fragment_id=f.id AND w.revision=?
                        WHERE e.model=? AND e.dim=? ORDER BY f.id
                    """, (WINDOW_REVISION, model, dim))
                else:
                    n_ids, total_bytes = db.execute("""
                        SELECT COUNT(*), COALESCE(SUM(length(e.vector)), 0)
                        FROM embeddings e
                        JOIN fragments f ON f.id=e.fragment_id
                        JOIN available a ON a.id=f.material_id
                        WHERE e.model=? AND e.dim=?
                    """, (model, dim)).fetchone()
                    rows = db.execute("""
                        SELECT f.id,e.vector FROM embeddings e
                        JOIN fragments f ON f.id=e.fragment_id
                        JOIN available a ON a.id=f.material_id
                        WHERE e.model=? AND e.dim=? ORDER BY f.id
                    """, (model, dim))
                self.index.load_ordered(n_ids, total_bytes // (4 * dim), rows)
                self.version = stamp
                break
            finally:
                db.execute("COMMIT")
        return count

    def _fill_windows(self, db, model):
        # A NULL blob marks a checked single-window fragment. Older libraries
        # have no cache row; only their multi-window passages need inference.
        # Tokenization and ONNX inference run outside BEGIN IMMEDIATE so concurrent
        # writers are never blocked for long periods.
        last_id = 0
        while True:
            batch = db.execute("""
                SELECT f.id,f.body,f.section FROM available a JOIN fragments f ON f.material_id=a.id
                JOIN embeddings e ON e.fragment_id=f.id AND e.model=?
                LEFT JOIN search_window_cache w ON w.fragment_id=f.id AND w.model=e.model AND w.revision=?
                WHERE w.fragment_id IS NULL AND f.id > ? ORDER BY f.id LIMIT 32
            """, (model, WINDOW_REVISION, last_id)).fetchall()
            if not batch:
                break
            last_id = batch[-1]["id"]
            records = []
            for fid, body, section in batch:
                text = embedding_text(body, section)
                blob = None
                if isinstance(self.encoder, Encoder) and len(self.encoder.tokenizer.encode("passage: " + text).ids) > 512:
                    _, blobs = encode_for_index(self.encoder, [text])
                    blob = blobs[0]
                records.append((fid, blob))
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.executemany(
                    "INSERT OR REPLACE INTO search_window_cache(model,fragment_id,revision,windows) "
                    "SELECT ?,?,?,? WHERE EXISTS(SELECT 1 FROM embeddings WHERE model=? AND fragment_id=?)",
                    ((model, fid, WINDOW_REVISION, blob, model, fid) for fid, blob in records),
                )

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
        total = len(self.index.ids)
        cand_limit = min(total, max(50, limit))
        while True:
            ranked = self.index.search(vector, cand_limit)
            if mode == "hybrid":
                ranked = fuse([fid for fid, _ in ranked],
                              [r["fragment_id"] for r in self.lib.candidates(query, cand_limit)])
            keys = [fid for fid, _ in ranked]
            if not keys:
                return []
            by_id = {}
            for start in range(0, len(keys), 900):
                chunk = keys[start:start + 900]
                rows = self.lib.db.execute(f"""
                    SELECT m.id,m.title,m.kind,m.status,f.id AS fragment_id,f.page,f.section,f.body AS excerpt
                    FROM fragments f JOIN available m ON m.id=f.material_id
                    WHERE f.id IN ({','.join('?' for _ in chunk)})
                """, chunk)
                for r in rows:
                    by_id[r["fragment_id"]] = dict(r)
            hits = self.lib.group((dict(by_id[k], score=s) for k, s in ranked if k in by_id), limit)
            if len(hits) >= limit or cand_limit >= total:
                return hits
            cand_limit = min(total, cand_limit * 4)
