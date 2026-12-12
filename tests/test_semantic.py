import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from benchmark.evaluate import populate
from memora.__main__ import search
from memora.core import Library, InputError
from memora.models import ROOT as MODELS

available = all(importlib.util.find_spec(m) for m in ("numpy", "onnxruntime", "tokenizers"))
if available:
    import numpy as np
    from memora.semantic import Encoder, ExactIndex, Retrieval, fuse


@unittest.skipUnless(available, "Install requirements-semantic.txt")
class SearchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "Индекс поиска.db"

    def test_index(self):
        index = ExactIndex(2)
        index.upsert([(3, [0, 1]), (2, [1, 0])])
        self.assertEqual(index.search([1, 0], 1), [(2, 1.0)])
        index.upsert([(3, [1, 0])])
        index.delete([2])
        self.assertEqual(index.search([1, 0]), [(3, 1.0)])
        self.assertEqual(fuse([3, 4], [1, 4])[0][0], 4)

    def test_multiple_windows_rank_once_before_limit(self):
        index = ExactIndex(2)
        index.rebuild([(8, [[1, 0], [1, 0]]), (2, [0, 1])])
        self.assertEqual(index.search([1, 0], 2), [(8, 1.0), (2, 0.0)])
        index.upsert([(3, [0, 1])])
        index.delete([2])
        self.assertEqual(index.search([1, 0], 2), [(8, 1.0), (3, 0.0)])

    @unittest.skipUnless((MODELS / "small-int8/model.onnx").is_file(), "No local model")
    def test_upgrade_restart_background_edit_and_delete_windows(self):
        from memora.worker import Worker
        from memora.organization import analyze
        model = Encoder("small-int8")
        text = "электромеханических преобразователей " * 100 + "опора редуктора"
        with Library(self.path) as lib:
            mid = lib.add_note(text)["id"]
            old = Retrieval(lib, model, window_search=False)
            self.assertEqual(old.sync(), 1)
            mean = lib.db.execute("SELECT vector FROM embeddings").fetchone()[0]
            worker = Worker(lib)
            worker.encoder = model
            worker.dispatch("rename_category", {"id": "tech", "name": "Проекты"})
            hit = worker.dispatch("search", {"query": "редуктор"})["hits"][0]
            self.assertEqual(hit["id"], mid)
            values = lib.db.execute("SELECT windows FROM search_window_cache").fetchone()[0]
            self.assertGreaterEqual(len(values), 2 * len(mean))
            self.assertEqual(mean, lib.db.execute("SELECT vector FROM embeddings").fetchone()[0])
            vector = model.encode(["редуктор"], query=True)[0]
            windows = np.frombuffer(values, "<f4").reshape(-1, model.dim)
            self.assertAlmostEqual(hit["score"], float((windows @ vector).max()), places=5)

        with Library(self.path) as lib:
            worker = Worker(lib)
            worker.encoder = model
            with patch("memora.semantic.encode_for_index", side_effect=AssertionError("re-encoded")):
                self.assertEqual(worker.dispatch("search", {"query": "редуктор"})["hits"][0]["id"], mid)
            self.assertEqual(lib.db.execute("SELECT custom FROM categories WHERE id='tech'").fetchone()[0],
                             "Проекты")
            lib.edit_note(mid, "замена детали")
            self.assertEqual(lib.db.execute("SELECT count(*) FROM search_window_cache").fetchone()[0], 0)
            list(analyze(lib, worker.background))
            self.assertEqual(lib.db.execute("SELECT windows FROM search_window_cache").fetchone()[0], None)
            path = self.path.with_suffix(".txt")
            path.write_text(text, encoding="utf-8")
            worker.dispatch("enqueue", {"paths": [str(path)]})
            worker.background.manual(lib)
            self.assertFalse(worker.background.errors)
            self.assertEqual(lib.db.execute(
                "SELECT count(*) FROM search_window_cache WHERE windows IS NOT NULL").fetchone()[0], 1)
            other = worker.dispatch("search", {"query": "опора редуктора"})["hits"][0]["id"]
            self.assertNotEqual(other, mid)
            lib.delete(other)
            self.assertEqual(lib.db.execute(
                "SELECT count(*) FROM search_window_cache WHERE windows IS NOT NULL").fetchone()[0], 0)
            self.assertEqual([r["id"] for r in worker.dispatch("search", {"query": "опора"})["hits"]], [mid])

    def test_edit_removes_old_vectors(self):
        class Fake:
            dim = 2
            key = "edit"

            def encode(self, texts, query=False):
                return np.array([[1, 0] if "луна" in t else [0, 1] for t in texts], dtype="<f4")

        with Library(self.path) as lib:
            key = lib.add_note("луна")["id"]
            search = Retrieval(lib, Fake())
            old = search.search("луна")[0]["fragment_id"]
            lib.edit_note(key, "река")
            self.assertEqual(lib.db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0], 0)
            new = search.search("река")[0]
            self.assertNotEqual(new["fragment_id"], old)
            self.assertEqual(new["excerpt"], "река")
            self.assertEqual(list(search.index.ids), [new["fragment_id"]])

    def test_fallback(self):
        with Library(self.path) as lib, patch("memora.semantic.ROOT", self.path.parent):
            key = lib.add_note("вулкан")["id"]
            result = search(lib, "вулкан", "hybrid", "small")
            self.assertEqual(result["mode"], "fts5")
            self.assertEqual(result["warning"], "model_unavailable")
            self.assertEqual(result["hits"][0]["id"], key)

    def test_update_delete_and_model_isolation(self):
        class Fake:
            dim = 2
            key = "a"

            def encode(self, texts, query=False):
                return np.array([[1, 0] if "луна" in t else [0, 1] for t in texts], dtype="<f4")

        file = self.path.with_suffix(".txt")
        file.write_text("луна", encoding="utf-8")
        with Library(self.path) as lib:
            key = lib.add_file(file)["id"]
            engine = Retrieval(lib, Fake())
            old = engine.search("луна")[0]["fragment_id"]
            other = Fake()
            other.key = "b"
            self.assertEqual(Retrieval(lib, other).sync(), 1)
            self.assertEqual(lib.db.execute("SELECT count(*) FROM embeddings").fetchone()[0], 2)
            file.write_text("солнце", encoding="utf-8")
            self.assertEqual(lib.add_file(file)["id"], key)
            self.assertEqual(lib.db.execute("SELECT count(*) FROM embeddings").fetchone()[0], 0)
            hit = engine.search("солнце", "hybrid")[0]
            self.assertNotEqual(hit["fragment_id"], old)
            self.assertEqual(hit["excerpt"], "солнце")
            self.assertEqual(engine.search("  "), [])
            with Library(self.path) as writer:
                writer.delete(key)
            self.assertEqual(engine.search("солнце"), [])
        with Library(self.path) as lib:
            self.assertEqual(Retrieval(lib, Fake()).search("луна"), [])
            self.assertEqual(lib.db.execute("SELECT count(*) FROM embeddings").fetchone()[0], 0)

    @unittest.skipUnless((MODELS / "small-int8/model.onnx").is_file(), "No local model")
    def test_real_model(self):
        encoder = Encoder("small-int8")
        with Library(self.path) as lib:
            ids = populate(lib)
            engine = Retrieval(lib, encoder)
            self.assertEqual(engine.sync(), 140)
            self.assertEqual(encoder.max_tokens, 50)
        with Library(self.path) as lib:
            engine = Retrieval(lib, encoder)
            self.assertEqual(engine.sync(), 0)
            hit = engine.search("Почему из анализа исключили изолированные вершины?")[0]
            self.assertEqual((ids[hit["id"]], hit["page"]), ("m015", 2))
            self.assertEqual(ids[engine.search("NetworkX", "hybrid")[0]["id"]], "m006")
            self.assertTrue(np.allclose(np.linalg.norm(engine.index.matrix, axis=1), 1))
        long = "набережная " * 400
        with self.assertRaisesRegex(InputError, "query_too_long"):
            encoder.encode([long], query=True)
        self.assertAlmostEqual(float(np.linalg.norm(encoder.encode([long])[0])), 1, places=5)

    @unittest.skipUnless((MODELS / "small/model.onnx").is_file(), "No FP32 model")
    def test_fp32_reference_pooling(self):
        encoder = Encoder("small")
        examples = ["вершины", "Одинокие узлы убрали из расчёта.", "Лампа у окна"]
        combined = encoder.encode(examples)
        for text, vector in zip(examples, combined):
            ids = np.array([encoder.tokenizer.encode("passage: " + text).ids], dtype=np.int64)
            data = dict(input_ids=ids, attention_mask=np.ones_like(ids), token_type_ids=np.zeros_like(ids))
            inputs = {x.name: data[x.name] for x in encoder.session.get_inputs()}
            raw = encoder.session.run(None, inputs)[0][0]
            mean = raw.mean(axis=0, dtype=np.float64)
            np.testing.assert_allclose(vector, mean / np.linalg.norm(mean), atol=1e-5)

    def test_argpartition_matches_stable_argsort_with_ties(self):
        rng = np.random.default_rng(7)
        n = 1200
        vecs = rng.standard_normal((n, 4)).astype("<f4")
        vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
        # Force many identical scores on the top-50 boundary to exercise tie handling.
        for i in range(40, 80):
            vecs[i] = np.array([1.0, 0.0, 0.0, 0.0], dtype="<f4")
        rows = [(i + 1, vecs[i].tobytes()) for i in range(n)]
        index = ExactIndex(4)
        index.load_ordered(n, n, rows)
        query = np.array([1.0, 0.0, 0.0, 0.0], dtype="<f4")
        got = index.search(query, 50)
        scores = index.matrix @ query
        order = np.argsort(-scores, kind="stable")[:50]
        expected = [(int(index.ids[i]), float(scores[i])) for i in order]
        self.assertEqual(got, expected)

    def test_iterative_candidate_expansion_returns_full_limit(self):
        class Fake:
            dim = 2
            key = "expand"

            def encode(self, texts, query=False):
                out = []
                for t in texts:
                    if "журнал" in t:
                        out.append([1.0, 0.0])
                    elif "заметка" in t:
                        out.append([0.8, 0.6])
                    else:
                        out.append([0.0, 1.0])
                return np.array(out, dtype="<f4")

        with Library(self.path) as lib:
            # One 70-page PDF-like material where all 70 fragments score 1.0
            pages = [(p, f"Страница {p} судовой журнал осадка") for p in range(1, 71)]
            pdf_id = lib._publish("Большой журнал", "pdf", pages, [])["id"]
            note_ids = [lib.add_note(f"Связанная заметка {i} про осадку")["id"] for i in range(5)]
            engine = Retrieval(lib, Fake())
            sem_hits = engine.search("судовой журнал", mode="semantic", limit=5)
            self.assertEqual(len(sem_hits), 5)
            self.assertEqual(sem_hits[0]["id"], pdf_id)
            self.assertEqual(len({h["id"] for h in sem_hits}), 5)
            self.assertTrue(all(h["id"] in note_ids for h in sem_hits[1:]))
            hyb_hits = engine.search("судовой журнал", mode="hybrid", limit=5)
            self.assertEqual(len(hyb_hits), 5)

    def test_migration_allows_concurrent_write_and_delete(self):
        import threading
        import time

        class Fake:
            dim = 2
            key = "mig"

            def encode(self, texts, query=False):
                return np.array([[1.0, 0.0] for _ in texts], dtype="<f4")

        with Library(self.path) as lib:
            mids = [lib.add_note(f"Старый материал {i}")["id"] for i in range(40)]
            old = Retrieval(lib, Fake(), window_search=False)
            self.assertEqual(old.sync(), 40)

        writer_result = {"ok": False, "error": None}
        deleted_mid = mids[-1]

        with Library(self.path) as lib:
            engine = Retrieval(lib, Fake(), window_search=True)
            orig_fill = engine._fill_windows

            fired = False

            def slow_fill(db, model):
                nonlocal fired
                if fired:
                    return orig_fill(db, model)
                fired = True
                # Trigger a concurrent write and delete during migration.
                def concurrent():
                    try:
                        with Library(self.path) as lib2:
                            lib2.add_note("Параллельная запись во время миграции")
                            lib2.delete(deleted_mid)
                        writer_result["ok"] = True
                    except Exception as exc:
                        writer_result["error"] = f"{type(exc).__name__}: {exc}"

                t = threading.Thread(target=concurrent)
                t.start()
                orig_fill(db, model)
                t.join(timeout=10)

            engine._fill_windows = slow_fill
            engine.sync()
            self.assertTrue(writer_result["ok"], writer_result["error"])
            # Next search sees the concurrent commit and excludes the deleted material.
            hits = engine.search("Старый", limit=100)
            self.assertNotIn(deleted_mid, [h["id"] for h in hits])
            self.assertEqual(len(hits), 40)  # 39 remaining + 1 concurrent note
