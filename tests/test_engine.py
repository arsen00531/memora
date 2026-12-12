import json
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pypdf import PdfReader, PdfWriter
from PIL import Image, ImageDraw
from reportlab.pdfgen.canvas import Canvas

from benchmark.evaluate import ROOT, populate, read
from memora.content import InputError, chunks
from memora.core import Library


class EngineTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "тестовая база.sqlite3"

    def test_exact_after_restart(self):
        with Library(self.db) as lib:
            ids = populate(lib)
        with Library(self.db) as lib:
            self.assertEqual(lib.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            for q in read(ROOT / "dev.jsonl"):
                if q["type"] != "exact":
                    continue
                with self.subTest(qid=q["qid"]):
                    hit = lib.search(q["query"])[0]
                    target = q["expected"][0]
                    self.assertEqual((ids[hit["id"]], hit["page"]), (target["id"], target["page"]))
                    self.assertIn(target["evidence"], " ".join(hit["excerpt"].split()))
                    self.assertEqual(lib.fragment(hit["fragment_id"])["body"], hit["excerpt"])

    def test_reimport_and_delete(self):
        path = self.root / "Мой файл.txt"
        path.write_text("карандаш", encoding="utf-8-sig")
        with Library(self.db) as lib:
            key = lib.add_file(path)["id"]
            old = lib.search("карандаш")[0]["fragment_id"]
            path.write_bytes("Перо ёжика".encode("cp1251"))
            self.assertEqual(lib.add_file(path)["id"], key)
            self.assertIsNone(lib.fragment(old))
            self.assertEqual(lib.search("карандаш"), [])
            self.assertEqual(lib.search("ежика")[0]["excerpt"], "Перо ёжика")
            self.assertEqual(Path(lib.material(key)["path"]), path.resolve())
            self.assertTrue(lib.delete(key))
            self.assertFalse(lib.delete(key))
        with Library(self.db) as lib:
            self.assertIsNone(lib.material(key))
            self.assertFalse(lib.search("перо"))
            for table in ("lex", "fragments", "materials"):
                self.assertEqual(lib.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(path.read_bytes(), "Перо ёжика".encode("cp1251"))

    def test_failed_publication_preserves_previous_index(self):
        path = self.root / "version.txt"
        path.write_text("старый", encoding="utf-8")
        with Library(self.db) as lib:
            key = lib.add_file(path)["id"]
            lib.db.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON fragments
                BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
            path.write_text("новый", encoding="utf-8")
            with self.assertRaises(sqlite3.IntegrityError):
                lib.add_file(path)
            self.assertEqual(lib.search("старый")[0]["id"], key)
            self.assertFalse(lib.search("новый"))

    def test_chunks(self):
        words = [f"слово{i}" for i in range(610)]
        text = "  " + " ".join(words[:185]) + "\r\n\r\n" + " ".join(words[185:])
        parts = list(chunks(text))
        self.assertEqual(len(parts[0][2].split()), 185)
        for start, stop, body in parts:
            self.assertEqual(body, text[start:stop])
            self.assertLessEqual(len(body.split()), 240)
        for a, b in zip(parts, parts[1:]):
            self.assertEqual(a[2].split()[-40:], b[2].split()[:40])
        with Library(self.db) as lib:
            key = lib.add_note(text, "Заголовок")["id"]
            self.assertEqual(lib.material(key)["note"], text)
            self.assertEqual(len(lib.search("слово177")), 1)
            self.assertEqual(lib.search("слово609")[0]["id"], key)

    def test_scan_and_mixed_pages(self):
        path = self.root / "Скан с пробелами.pdf"
        image = Image.new("RGB", (200, 200), "white")
        ImageDraw.Draw(image).text((20, 50), "Image only", fill="black")
        canvas = Canvas(str(path), pagesize=(200, 200))
        canvas.drawInlineImage(image, 0, 0)
        canvas.save()
        writer = PdfWriter()
        writer.add_page(PdfReader(path).pages[0])
        with Library(self.db) as lib:
            scan = lib.add_file(path)
            self.assertEqual((scan["status"], scan["fragments"]), ("needs_ocr", 0))
            self.assertFalse(lib.search("Скан"))
            source = next((ROOT / "materials").glob("m015 *.pdf"))
            page = PdfReader(source).pages[1]
            writer.add_page(page)
            writer.add_blank_page(width=200, height=200)
            writer.add_page(page)
            writer.write(path)
            mixed = lib.add_file(path)
            self.assertEqual(mixed["status"], "partial")
            self.assertEqual(mixed["empty_pages"], [1, 3])
            self.assertEqual([r["page"] for r in lib.candidates("одинокие")], [2, 4])
            self.assertEqual(len(list(lib.candidates("одинокие", 1))), 1)
            hit, = lib.search("одинокие")
            self.assertEqual((hit["page"], hit["other_pages"]), (2, [4]))
            self.assertEqual(hit["id"], scan["id"])

    def test_invalid_inputs(self):
        with Library(self.db) as lib:
            for name, data, error in [
                ("a.txt", b"  ", "empty_text"), ("b.txt", b"\0", "invalid_encoding"),
                ("c.pdf", b"", "invalid_pdf"), ("d.csv", b"a", "unsupported_format")
            ]:
                path = self.root / name
                path.write_bytes(data)
                with self.assertRaisesRegex(InputError, error):
                    lib.add_file(path)
            with self.assertRaisesRegex(InputError, "invalid_note"):
                lib.add_note(" ")
            with self.assertRaisesRegex(InputError, "query_too_long"):
                lib.search("а" * 4097)

    def test_utf16_and_utf32_bom_rejected(self):
        with Library(self.db) as lib:
            cases = [
                ("utf16_le_cyr.txt", "Привет".encode("utf-16")),
                ("utf16_be_cyr.txt", b"\xfe\xff" + "Привет".encode("utf-16-be")),
                ("utf32_le_cyr.txt", "Привет".encode("utf-32")),
                ("utf32_be_cyr.txt", b"\x00\x00\xfe\xff" + "Привет".encode("utf-32-be")),
            ]
            for name, payload in cases:
                path = self.root / name
                path.write_bytes(payload)
                with self.subTest(name=name):
                    with self.assertRaisesRegex(InputError, "invalid_encoding"):
                        lib.add_file(path)
            # Valid cp1251 still succeeds.
            ok = self.root / "valid_cp1251.txt"
            ok.write_bytes("Привет".encode("cp1251"))
            self.assertEqual(lib.add_file(ok)["encoding"], "cp1251")

    def test_query_syntax_and_normalization(self):
        with Library(self.db) as lib:
            lib.add_note("Ёлка графы XR-470", "Отчёт")
            lib.add_note("XR-888", "Второй")
            self.assertEqual(len(lib.search("XR-470")), 1)
            self.assertEqual(lib.search("граф"), [])
            self.assertEqual(lib.search("елка")[0]["title"], "Отчёт")
            self.assertEqual(lib.search('""" * - ()'), [])
            self.assertEqual(lib.search('NOT OR "елка" *')[0]["excerpt"], "Ёлка графы XR-470")

    def test_cli_separate_processes(self):
        def run(*args, text=""):
            proc = subprocess.run(
                [sys.executable, "-m", "memora", "--db", str(self.db), *args],
                input=text, capture_output=True, encoding="utf-8", check=True)
            self.assertEqual(proc.stderr, "")
            return json.loads(proc.stdout)
        key = run("note", text="Лунная станция")["id"]
        self.assertEqual(run("search", "--mode", "fts5", text="станция")["hits"][0]["id"], key)
        self.assertTrue(run("delete", key)["deleted"])
        self.assertFalse(run("search", "--mode", "fts5", text="станция")["hits"])
