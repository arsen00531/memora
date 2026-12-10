import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from memora.core import Library, InputError
from memora.worker import Worker


class FolderTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "Учебная папка"
        self.root.mkdir()
        self.file = self.root / "материал.txt"
        self.file.write_text("вечер", encoding="utf-8")
        self.lib = Library(self.root.parent / "index.sqlite")
        self.addCleanup(self.lib.db.close)
        self.worker = Worker(self.lib)
        self.bg = self.worker.background
        self.bg.encoder = lambda: None
        self.cmd = self.worker.dispatch
        self.cmd("connect", {"path": str(self.root)})

    def scan(self):
        for folder in self.lib.db.execute("SELECT * FROM folders").fetchall():
            self.bg.scan(self.lib, folder)

    def folders(self):
        return self.cmd("status", {})["folders"]

    def test_change_rename_remove(self):
        self.scan()
        key = self.lib.search("вечер")[0]["id"]
        self.file.write_text("рассвет", encoding="utf-8")
        self.scan()
        self.assertFalse(self.lib.search("вечер"))
        self.assertEqual(self.lib.search("рассвет")[0]["id"], key)
        renamed = self.file.rename(self.root / "переезд.txt")
        self.scan()
        self.assertEqual(self.lib.material(key)["path"], str(renamed.resolve()))
        renamed.unlink()
        self.scan()
        self.assertIsNone(self.lib.material(key))
        self.assertEqual(self.folders()[0]["count"], 0)

    def test_unavailable_and_interrupted_walk(self):
        self.scan()
        key = self.lib.search("вечер")[0]["id"]
        gone = self.root.rename(self.root.parent / "offline")
        self.scan()
        self.assertFalse(self.cmd("list", {}))
        self.assertFalse(self.lib.search("вечер"))
        self.assertEqual(self.folders()[0]["count"], 1)
        gone.rename(self.root)
        self.scan()
        self.assertEqual(self.lib.search("вечер")[0]["id"], key)
        with patch("memora.background.snapshot", side_effect=[{}, PermissionError()]):
            self.scan()
        self.assertEqual(self.folders()[0]["count"], 1)
        self.assertFalse(self.folders()[0]["online"])

    def test_shared_and_manual(self):
        nested = self.root / "внутри"
        nested.mkdir()
        self.lib.add_file(self.file)
        other = nested / "пример.txt"
        other.write_text("горы", encoding="utf-8")
        self.cmd("connect", {"path": str(nested)})
        self.scan()
        self.assertEqual(len(self.cmd("list", {})), 2)
        first, second = self.folders()
        self.cmd("disconnect", first)
        self.assertEqual(len(self.cmd("list", {})), 2)
        with self.assertRaises(InputError):
            self.lib.delete(self.lib.search("горы")[0]["id"])
        self.cmd("disconnect", second)
        self.assertEqual(len(self.cmd("list", {})), 1)
        self.assertTrue(self.lib.search("вечер"))
        self.assertTrue(other.is_file())

    def test_resume_and_failed_import(self):
        self.cmd("enqueue", {"paths": [str(self.file), str(self.root / "нет.txt")]})
        with Library(self.lib.path) as reopened:
            worker = Worker(reopened)
            worker.background.encoder = lambda: None
            self.assertEqual(worker.dispatch("status", {})["pending"], 2)
            worker.background.manual(reopened)
            self.assertTrue(reopened.search("вечер"))
            self.assertEqual(worker.dispatch("status", {})["errors"][0]["code"], "FileNotFoundError")

    def test_search_during_work_and_cancel(self):
        self.cmd("disconnect", self.folders()[0])
        self.lib.add_note("набросок")
        self.cmd("enqueue", {"paths":[str(self.file)]})
        started, release = threading.Event(), threading.Event()

        def slow_model():
            started.set()
            release.wait(5)
            return None

        self.bg.encoder = slow_model
        self.bg.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertTrue(self.cmd("search", {"query":"набросок","mode":"fts5"})["hits"])
            self.cmd("cancel", {})
            release.set()
            for _ in range(100):
                if not self.bg.current:
                    break
                time.sleep(.02)
            self.assertFalse(self.lib.search("вечер"))
            self.assertEqual(self.cmd("status", {})["pending"], 0)
        finally:
            release.set()
            self.bg.close()

