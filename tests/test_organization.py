import tempfile
import unittest
from pathlib import Path

from memora.core import InputError, Library
from memora.organization import TOPICS, analyze, passages
from memora.worker import Worker
from tests.test_semantic import available


class Model:
    dim = len(TOPICS)
    key = "test-topics"

    def encode(self, texts, query=False):
        import numpy as np
        units = np.eye(self.dim, dtype="<f4")
        return np.stack([units[i // 3] if query else
                         units[0] if "server" in text else
                         units[1] if "study" in text else
                         np.ones(self.dim, dtype="<f4") / self.dim ** 0.5
                         for i, text in enumerate(texts)])


@unittest.skipUnless(available, "Install requirements-semantic.txt")
class OrganizationTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "library.db"
        self.lib = Library(self.path)
        self.addCleanup(self.lib.db.close)
        self.worker = Worker(self.lib)
        self.worker.encoder = Model()
        self.cmd = self.worker.dispatch

    def sync(self):
        return list(analyze(self.lib, self.worker.background))

    def test_rename_reindex_and_restart(self):
        key = self.lib.add_note("server")["id"]
        self.sync()
        self.cmd("rename_category", dict(id="tech", name="  Проекты  "))
        self.lib.edit_note(key, "server updated")
        self.assertIsNone(self.cmd("list", {})[0]["category"])
        self.assertEqual(self.sync(), [key])
        self.assertEqual(self.sync(), [])
        with Library(self.path) as lib:
            item = Worker(lib).dispatch("list", {})[0]
            self.assertEqual((item["category_id"], item["category"]), ("tech", "Проекты"))
        self.lib.edit_note(key, "study")
        self.sync()
        self.assertEqual(self.cmd("list", {})[0]["category_id"], "science")

    def test_uncertain_and_global_search(self):
        for text in ["server alpha", "study alpha", "alpha"]:
            self.lib.add_note(text)
        self.sync()
        self.assertIsNone(self.cmd("list", {})[0]["category_id"])
        self.assertEqual(len(self.cmd("search", dict(query="alpha", mode="fts5"))["hits"]), 3)
        for name in (" ", "Без категории", "Дизайн", "x" * 49):
            with self.assertRaises(InputError):
                self.cmd("rename_category", dict(id="tech", name=name))

    def test_best_pair_page_and_removal(self):
        mid = self.lib.add_note("server")["id"]
        other = self.lib._publish("PDF", "pdf", [(1, "study"), (2, "server one"),
                                  (3, "server two")], [], path="fake.pdf")["id"]
        self.lib.add_note("study")
        self.sync()
        hits = self.cmd("related", dict(id=mid))["hits"]
        self.assertEqual([(h["id"], h["page"], h["origin"], h["excerpt"]) for h in hits],
                         [(other, 2, "server", "server one")])
        self.lib.delete(other)
        self.assertFalse(self.cmd("related", dict(id=mid))["hits"])

    def test_obsolete_analysis_is_discarded(self):
        mid = self.lib.add_note("server")["id"]
        encode = self.worker.encoder.encode
        def replace(texts, query=False):
            if not query:
                self.lib.edit_note(mid, "study")
            return encode(texts, query)
        self.worker.encoder.encode = replace
        self.assertFalse(self.sync())
        self.assertIsNone(self.cmd("list", {})[0]["category"])

    def test_repeated_headers(self):
        rows = [(1, "1 / 2\nРейс\nПирс", None, 1), (2, "2 / 2\nРейс\nКасса", None, 2)]
        self.assertEqual(passages(rows), {1: "Пирс", 2: "Касса"})
