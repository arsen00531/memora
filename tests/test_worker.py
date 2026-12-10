import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from memora.core import Library
from memora.worker import Worker


class WorkerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.lib = Library(self.root / "Тест окна.sqlite")
        self.addCleanup(self.lib.db.close)
        self.worker = Worker(self.lib)

    def send(self, op, **args):
        line = json.dumps(dict(id=7, v=1, op=op, args=args))
        response = json.loads(self.worker.reply(line))
        self.assertEqual((response["v"], response["id"]), (1, 7))
        return response

    def test_roundtrip(self):
        self.assertEqual(self.send("note", text=" ")["error"], "invalid_note")
        note = self.send("note", text="Тест\nВторая строка")["result"]
        path = self.root / "Новый файл.txt"
        path.write_text("Первый материал", encoding="utf-8")
        item = self.send("import", path=str(path))["result"]
        self.assertEqual(self.send("list")["result"][0]["id"], item["id"])
        detail = self.send("material", id=item["id"])["result"]
        self.assertNotIn("path", detail)
        self.assertEqual(detail["note"], "Первый материал")
        self.assertTrue(self.send("delete", id=item["id"])["result"])
        self.assertTrue(path.exists())
        self.assertEqual(self.send("list")["result"][0]["id"], note["id"])

    def test_missing_model(self):
        self.send("note", text="Запасной режим")
        with patch("memora.semantic.Encoder", side_effect=FileNotFoundError):
            data = self.send("search", query="запасной")["result"]
        self.assertEqual(data["mode"], "fts5")
        self.assertEqual(data["warning"], "model_unavailable")
        self.assertEqual(len(data["hits"]), 1)

    def test_version(self):
        result = json.loads(self.worker.reply('{"id":2,"v":4}'))
        self.assertEqual(result, dict(v=1, id=2, error="invalid_version"))
