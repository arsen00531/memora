import contextlib
import io
import json
import tempfile
import threading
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

    def test_quick_recent(self):
        for i in range(7):
            self.send("note", text=f"Заметка {i}")
        items = self.send("recent")["result"]
        self.assertEqual(len(items), 5)
        self.assertEqual(items, self.send("list")["result"][:5])

    def test_edit_preserves_identity_and_date(self):
        key = self.send("note", title="Черновик", text="Зимовка")["result"]["id"]
        before = self.lib.material(key)
        old = self.lib.search("Зимовка")[0]["fragment_id"]
        result = self.send("edit", id=key, title="План", text="Перелёт")
        self.assertEqual(result["result"]["id"], key)
        after = self.lib.material(key)
        self.assertEqual(after["created_at"], before["created_at"])
        self.assertEqual(after["note"], "Перелёт")
        self.assertIsNone(self.lib.fragment(old))
        self.assertEqual(self.lib.search("Зимовка"), [])
        self.assertEqual(self.lib.search("Черновик"), [])
        self.assertEqual(self.lib.search("Перелёт")[0]["id"], key)
        self.assertEqual(len(self.send("list")["result"]), 1)

    def test_bad_edit_preserves_data(self):
        key = self.lib.add_note("Доклад")["id"]
        self.assertEqual(self.send("edit", id=key, text=" ")["error"], "invalid_note")
        self.assertEqual(self.lib.material(key)["note"], "Доклад")
        path = self.root / "Источник.txt"
        path.write_text("Исходник", encoding="utf-8")
        file_id = self.lib.add_file(path)["id"]
        for invalid in [file_id, "missing", None]:
            self.assertEqual(self.send("edit", id=invalid, text="Правка")["error"], "note_missing")
        self.assertEqual(self.lib.search("Исходник")[0]["id"], file_id)
        self.assertEqual(len(self.send("list")["result"]), 2)

    def test_invalid_mode_with_missing_model(self):
        self.send("note", text="Тестовая заметка")
        with patch("memora.semantic.Encoder", side_effect=FileNotFoundError):
            for bad_mode in ("bogus", None, ""):
                resp = self.send("search", query="тест", mode=bad_mode)
                self.assertEqual(resp.get("error"), "invalid_mode")
                self.assertNotIn("result", resp)

    def test_status_model_states_and_nonblocking_warmup(self):
        initial = self.send("status")["result"]
        self.assertEqual(initial["model"], "idle")
        for key in ("folders", "pending", "total", "current", "errors", "revision", "scanning"):
            self.assertIn(key, initial)

        started = threading.Event()
        release = threading.Event()
        calls = []

        class FakeEncoder:
            dim = 2
            key = "fake"

        def slow_encoder(name):
            calls.append(name)
            started.set()
            release.wait(5)
            return FakeEncoder()

        with patch("memora.semantic.Encoder", side_effect=slow_encoder):
            thread = self.worker.warmup()
            self.assertIsNotNone(thread)
            self.assertTrue(started.wait(5))
            # While the model is loading, status and non-semantic operations must not block.
            self.assertEqual(self.send("status")["result"]["model"], "loading")
            note = self.send("note", text="Неблокирующая заметка")["result"]
            self.assertEqual(len(self.send("list")["result"]), 1)
            self.assertEqual(len(self.send("recent")["result"]), 1)
            hits = self.send("search", query="Неблокирующая", mode="fts5")["result"]["hits"]
            self.assertEqual(hits[0]["id"], note["id"])
            # Second warmup call while loading reuses the running thread.
            self.assertIs(self.worker.warmup(), thread)
            release.set()
            thread.join(timeout=5)

        self.assertEqual(self.send("status")["result"]["model"], "ready")
        self.assertEqual(calls, ["small-int8"])
        self.assertIsNone(self.worker.warmup())

    def test_warmup_unavailable_model_is_silent_and_recoverable(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with patch("memora.semantic.Encoder", side_effect=FileNotFoundError("missing")):
                t1 = self.worker.warmup()
                t1.join(timeout=5)
                self.assertEqual(self.send("status")["result"]["model"], "unavailable")
            with patch("memora.semantic.Encoder", side_effect=RuntimeError("corrupt")):
                t2 = self.worker.warmup()
                t2.join(timeout=5)
                self.assertEqual(self.send("status")["result"]["model"], "unavailable")
        self.assertEqual(buf.getvalue(), "")

        class FakeEncoder:
            dim = 2
            key = "fake"

        with patch("memora.semantic.Encoder", return_value=FakeEncoder()):
            t3 = self.worker.warmup()
            t3.join(timeout=5)
        self.assertEqual(self.send("status")["result"]["model"], "ready")
