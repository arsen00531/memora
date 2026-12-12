"""Acceptance QA test suite for Memora v0.5.2 / v0.5.3.

Uses exclusively temporary directories/databases and synthetic files.
Never touches %LOCALAPPDATA%/Memora/library.sqlite3 or benchmark/test.jsonl.
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
from pypdf import PdfWriter
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from memora.content import InputError, extract
from memora.core import Library
from memora.models import ROOT as MODELS_ROOT
from memora.organization import analyze
from memora.worker import Worker

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENGINE_CANDIDATES = [
    PROJECT_ROOT / "build" / "engine" / "engine.exe",
    PROJECT_ROOT / "src-tauri" / "target" / "release" / "engine" / "engine.exe",
]
ENGINE_EXE = next((p for p in ENGINE_CANDIDATES if p.is_file()), None)
SEMANTIC_DEPS = all(importlib.util.find_spec(m) for m in ("numpy", "onnxruntime", "tokenizers"))
HAS_REAL_MODEL = SEMANTIC_DEPS and (MODELS_ROOT / "small-int8" / "model.onnx").is_file()

_FONT_READY = False


def _ensure_cyrillic_font():
    global _FONT_READY
    if _FONT_READY:
        return "QaArial"
    font_path = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf"
    if font_path.is_file():
        pdfmetrics.registerFont(TTFont("QaArial", str(font_path)))
        _FONT_READY = True
        return "QaArial"
    return "Helvetica"


def make_text_pdf(path: Path, pages_text: list[str]):
    font = _ensure_cyrillic_font()
    canvas = Canvas(str(path), pagesize=(595, 842))
    for text in pages_text:
        canvas.setFont(font, 11)
        y = 780
        for line in text.splitlines():
            canvas.drawString(50, y, line)
            y -= 16
        canvas.showPage()
    canvas.save()
    return path


def make_scan_pdf(path: Path):
    image = Image.new("RGB", (240, 120), "white")
    ImageDraw.Draw(image).text((20, 45), "Scanned image only", fill="black")
    canvas = Canvas(str(path), pagesize=(240, 120))
    canvas.drawInlineImage(image, 0, 0)
    canvas.save()
    return path


def make_sandbox_engine(target_dir: Path, model_mode: str) -> Path:
    """Create a lightweight temporary copy of build/engine with missing or corrupted weights."""
    assert ENGINE_EXE is not None
    src_engine = ENGINE_EXE.parent
    src_internal = src_engine / "_internal"
    target_dir.mkdir(parents=True, exist_ok=True)
    os.link(ENGINE_EXE, target_dir / "engine.exe")
    dst_internal = target_dir / "_internal"
    dst_internal.mkdir()
    for item in src_internal.iterdir():
        if item.name == "models":
            continue
        dst = dst_internal / item.name
        if item.is_dir():
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(dst), str(item)],
                check=True,
                capture_output=True,
            )
        else:
            os.link(item, dst)
    if model_mode == "corrupt":
        model_dir = dst_internal / "models" / "small-int8"
        model_dir.mkdir(parents=True)
        (model_dir / "model.onnx").write_bytes(b"CORRUPTED_ONNX_PAYLOAD_052")
        os.link(
            src_internal / "models" / "small-int8" / "tokenizer.json",
            model_dir / "tokenizer.json",
        )
    return target_dir / "engine.exe"


class EngineClient:
    """Context manager for talking JSON Lines v1 to packaged engine.exe."""

    def __init__(self, exe: Path, db: Path):
        self.exe = exe
        self.db = db
        self.proc = None
        self.seq = 0
        self.stderr_text = ""

    def __enter__(self):
        self.proc = subprocess.Popen(
            [str(self.exe), "--db", str(self.db)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )
        return self

    def send_raw(self, raw_line: str) -> dict:
        self.proc.stdin.write(raw_line + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        assert line, "engine.exe closed stdout unexpectedly"
        return json.loads(line)

    def call(self, op: str, **args) -> dict:
        self.seq += 1
        return self.send_raw(json.dumps({"v": 1, "id": self.seq, "op": op, "args": args}))

    def __exit__(self, *_):
        if self.proc is not None:
            try:
                if self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.close()
                if self.proc.stderr and not self.proc.stderr.closed:
                    self.stderr_text = self.proc.stderr.read()
                self.proc.wait(timeout=15)
            finally:
                if self.proc.poll() is None:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
                for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                    if stream and not stream.closed:
                        stream.close()


class FormatAndPathQATest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="memora_qa_fmt_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "qa.sqlite3"

    def test_corrupted_truncated_and_zero_page_pdf(self):
        valid_pdf = make_text_pdf(
            self.root / "good.pdf",
            ["Страница один о графах", "Страница два про одинокие узлы"],
        )
        raw = valid_pdf.read_bytes()

        # Truncated at 10%, 50%, 90%
        for frac in (0.1, 0.5, 0.9):
            p = self.root / f"trunc_{int(frac * 100)}.pdf"
            p.write_bytes(raw[: int(len(raw) * frac)])
            with self.assertRaisesRegex(InputError, "invalid_pdf"):
                extract(p)

        # Broken header / garbage PDF
        broken = self.root / "broken.pdf"
        broken.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog")
        with self.assertRaisesRegex(InputError, "invalid_pdf"):
            extract(broken)

        # Corrupted all stream payloads
        corrupted = bytearray(raw)
        cursor = 0
        while True:
            idx = corrupted.find(b"stream", cursor)
            if idx == -1:
                break
            for i in range(idx + 8, min(idx + 24, len(corrupted))):
                corrupted[i] ^= 0xFF
            cursor = idx + 24
        bad_streams = self.root / "bad_streams.pdf"
        bad_streams.write_bytes(bytes(corrupted))
        with self.assertRaisesRegex(InputError, "invalid_pdf"):
            extract(bad_streams)

        # Zero-page PDF
        zero_pdf = self.root / "zero.pdf"
        with zero_pdf.open("wb") as handle:
            PdfWriter().write(handle)
        with self.assertRaisesRegex(InputError, "invalid_pdf"):
            extract(zero_pdf)

        # In a watched folder: broken PDF reports an issue, good files still index,
        # and corrupting a previously valid PDF preserves its previous indexed version.
        watch = self.root / "watch_pdf"
        watch.mkdir()
        keep_txt = watch / "keep.txt"
        keep_txt.write_text("Устойчивый текстовый документ", encoding="utf-8")
        target_pdf = watch / "report.pdf"
        make_text_pdf(target_pdf, ["Исходная редакция отчёта про телеметрию"])
        bad_in_dir = watch / "corrupt.pdf"
        bad_in_dir.write_bytes(b"%PDF-1.4\nbroken")

        with Library(self.db) as lib:
            worker = Worker(lib)
            worker.background.encoder = lambda: None
            worker.dispatch("connect", {"path": str(watch)})
            row = lib.db.execute("SELECT * FROM folders").fetchone()
            worker.background.scan(lib, row)
            self.assertEqual(len(worker.dispatch("list", {})), 2)
            folder_state = worker.dispatch("status", {})["folders"][0]
            self.assertEqual(folder_state["online"], 1)
            self.assertIn("corrupt.pdf", folder_state["issue"])

            # Corrupt previously valid report.pdf -> old indexed version must remain searchable
            target_pdf.write_bytes(b"%PDF-1.7\ntruncated_bad_bytes")
            worker.background.scan(lib, lib.db.execute("SELECT * FROM folders").fetchone())
            hits = lib.search("телеметрию")
            self.assertEqual(len(hits), 1)
            folder_state = worker.dispatch("status", {})["folders"][0]
            self.assertIn("report.pdf", folder_state["issue"])

    def test_encrypted_pdf_user_and_owner_passwords(self):
        user_enc = self.root / "user_encrypted.pdf"
        w1 = PdfWriter()
        w1.add_blank_page(200, 200)
        w1.encrypt("secret123")
        with user_enc.open("wb") as handle:
            w1.write(handle)

        owner_enc = self.root / "owner_encrypted.pdf"
        w2 = PdfWriter()
        w2.add_blank_page(200, 200)
        w2.encrypt("", "owner456")
        with owner_enc.open("wb") as handle:
            w2.write(handle)

        for path in (user_enc, owner_enc):
            with self.assertRaisesRegex(InputError, "encrypted_pdf"):
                extract(path)

        # In manual queue, encrypted PDF must fail with encrypted_pdf without blocking the next file
        ok_txt = self.root / "after_encrypted.txt"
        ok_txt.write_text("Файл после защищённого документа", encoding="utf-8")
        with Library(self.db) as lib:
            worker = Worker(lib)
            worker.background.encoder = lambda: None
            worker.dispatch("enqueue", {"paths": [str(user_enc), str(ok_txt)]})
            worker.background.manual(lib)
            st = worker.dispatch("status", {})
            self.assertEqual(st["pending"], 0)
            self.assertEqual(st["errors"], [{"name": user_enc.name, "code": "encrypted_pdf"}])
            self.assertEqual(len(lib.search("защищённого")), 1)

    @unittest.skipUnless(HAS_REAL_MODEL, "Local E5 small-int8 model required")
    def test_scan_pdf_without_text_layer_and_via_background(self):
        scan_path = make_scan_pdf(self.root / "Скан страницы.pdf")
        with Library(self.db) as lib:
            res = lib.add_file(scan_path)
            self.assertEqual(res["status"], "needs_ocr")
            self.assertEqual(res["fragments"], 0)
            self.assertEqual(res["empty_pages"], [1])

        # Also verify Background.manual with real E5 model handles 0-fragment scan PDF cleanly
        db2 = self.root / "bg_scan.sqlite3"
        with Library(db2) as lib:
            worker = Worker(lib)
            worker.dispatch("enqueue", {"paths": [str(scan_path)]})
            worker.background.manual(lib)
            self.assertEqual(worker.background.errors, [])
            items = worker.dispatch("list", {})
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["status"], "needs_ocr")

    def test_txt_empty_and_encodings(self):
        # Empty / whitespace / BOM+whitespace
        for name, payload in [
            ("zero.txt", b""),
            ("spaces.txt", b"   \r\n\t  "),
            ("bom_spaces.txt", b"\xef\xbb\xbf  \n"),
        ]:
            p = self.root / name
            p.write_bytes(payload)
            with self.assertRaisesRegex(InputError, "empty_text"):
                extract(p)

        # Invalid encodings
        for name, payload in [
            ("bad_cp1251.txt", b"\x98\xff"),
            ("bad_utf8_bom.txt", b"\xef\xbb\xbf\xff\xfe"),
            ("utf16_with_space.txt", "Привет мир".encode("utf-16")),
        ]:
            p = self.root / name
            p.write_bytes(payload)
            with self.assertRaisesRegex(InputError, "invalid_encoding"):
                extract(p)

        # Valid UTF-8, UTF-8 BOM, Windows-1251
        samples = [
            ("utf8.txt", "Кодировка юникод без метки порядка байтов", "utf-8", "utf-8-sig"),
            ("utf8_bom.txt", "Кодировка юникод с меткой порядка байтов", "utf-8-sig", "utf-8-sig"),
            ("cp1251.txt", "Кириллица в кодировке Виндовс 1251 ёжик", "cp1251", "cp1251"),
        ]
        with Library(self.db) as lib:
            worker = Worker(lib)
            for name, text, write_enc, expected_codec in samples:
                p = self.root / name
                p.write_bytes(text.encode(write_enc))
                added = worker.dispatch("import", {"path": str(p)})
                self.assertEqual(added["encoding"], expected_codec)
                detail = worker.dispatch("material", {"id": added["id"]})
                self.assertEqual(detail["note"], text)
                self.assertNotIn("\ufeff", detail["note"])
            self.assertEqual(len(lib.search("ежик")), 1)
            self.assertEqual(len(lib.search("порядка")), 2)

    def test_utf16_cyrillic_without_null_bytes_bug02(self):
        p = self.root / "utf16_cyr_only.txt"
        p.write_bytes("Привет".encode("utf-16"))
        with self.assertRaisesRegex(InputError, "invalid_encoding"):
            extract(p)

    def test_cyrillic_spaces_and_special_chars_paths(self):
        tricky_dir = self.root / "Каталог (тест №1) & [v0.5.2] + #хеш %20 !@$^~; 'ё'"
        tricky_dir.mkdir(parents=True)
        txt_path = tricky_dir / "Заметка — 100% & (проверка) [1].txt"
        txt_path.write_text("Уникальный ключ маршрутизации трафика", encoding="utf-8")
        pdf_path = make_text_pdf(
            tricky_dir / "Отчёт — тест №2 (2026) & [PDF].pdf",
            ["Первая страница документа", "Вторая страница про квантовый компас"],
        )
        tricky_db = tricky_dir / "база (тест) & #1.sqlite3"

        with Library(tricky_db) as lib:
            worker = Worker(lib)
            t_res = worker.dispatch("import", {"path": str(txt_path)})
            p_res = worker.dispatch("import", {"path": str(pdf_path)})
            self.assertEqual(worker.dispatch("material", {"id": t_res["id"]})["note"],
                             "Уникальный ключ маршрутизации трафика")
            self.assertEqual(Path(worker.dispatch("source", {"id": p_res["id"]})), pdf_path.resolve())
            hit = lib.search("квантовый компас")[0]
            self.assertEqual((hit["id"], hit["page"]), (p_res["id"], 2))

        if ENGINE_EXE is not None:
            with EngineClient(ENGINE_EXE, tricky_db) as eng:
                lst = eng.call("list")
                self.assertEqual(len(lst["result"]), 2)
                s = eng.call("search", query="квантовый компас", mode="fts5")
                self.assertEqual(s["result"]["hits"][0]["page"], 2)


class FolderAndResilienceQATest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="memora_qa_fld_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "folders.sqlite3"

    def test_shared_file_two_folders_disconnect_and_partial_offline(self):
        parent = self.root / "Родитель"
        child = parent / "Вложенная"
        locked_sibling = parent / "Закрытая"
        child.mkdir(parents=True)
        locked_sibling.mkdir(parents=True)

        parent_only = parent / "только_родитель.txt"
        parent_only.write_text("Уникальный родительский текст", encoding="utf-8")
        shared = child / "общий_файл.txt"
        shared.write_text("Общий документ из двух источников", encoding="utf-8")
        (locked_sibling / "inner.txt").write_text("Внутри закрытой", encoding="utf-8")

        with Library(self.db) as lib:
            w = Worker(lib)
            w.background.encoder = lambda: None
            w.dispatch("connect", {"path": str(parent)})
            w.dispatch("connect", {"path": str(child)})
            for row in lib.db.execute("SELECT * FROM folders").fetchall():
                w.background.scan(lib, row)

            self.assertEqual(len(w.dispatch("list", {})), 3)
            shared_id = lib.search("Общий документ")[0]["id"]
            links = lib.db.execute(
                "SELECT COUNT(*) FROM folder_files WHERE material=?", (shared_id,)
            ).fetchone()[0]
            self.assertEqual(links, 2)

            # Simulate PermissionError in locked_sibling -> parent goes offline,
            # child stays online, so shared remains visible while parent_only is hidden.
            real_scandir = os.scandir

            def fail_sibling(path):
                if Path(path).resolve() == locked_sibling:
                    raise PermissionError("Access denied")
                return real_scandir(path)

            with patch("os.scandir", side_effect=fail_sibling):
                for row in lib.db.execute("SELECT * FROM folders").fetchall():
                    w.background.scan(lib, row)

            self.assertEqual(len(lib.search("Общий документ")), 1)
            self.assertEqual(lib.search("родительский"), [])

            # Restore access and disconnect parent -> shared stays bound to child!
            for row in lib.db.execute("SELECT * FROM folders").fetchall():
                w.background.scan(lib, row)
            folders = {f["path"]: f["id"] for f in w.dispatch("status", {})["folders"]}
            w.dispatch("disconnect", {"id": folders[str(parent)]})

            self.assertEqual(lib.search("родительский"), [])
            self.assertEqual(lib.search("Общий документ")[0]["id"], shared_id)
            with self.assertRaisesRegex(InputError, "folder_managed"):
                lib.delete(shared_id)

            # Disconnecting child removes shared from index while preserving the file on disk
            w.dispatch("disconnect", {"id": folders[str(child)]})
            self.assertEqual(w.dispatch("list", {}), [])
            self.assertTrue(shared.is_file())
            self.assertTrue(parent_only.is_file())

    def test_inaccessible_nested_folder_preserves_index_and_recovers(self):
        watch = self.root / "Документы"
        sub = watch / "Скрытый_подкаталог"
        sub.mkdir(parents=True)
        (watch / "top.txt").write_text("Верхний уровень", encoding="utf-8")
        (sub / "deep.txt").write_text("Вложенный уровень", encoding="utf-8")

        with Library(self.db) as lib:
            w = Worker(lib)
            w.background.encoder = lambda: None
            w.dispatch("connect", {"path": str(watch)})
            w.background.scan(lib, lib.db.execute("SELECT * FROM folders").fetchone())
            top_id = lib.search("Верхний")[0]["id"]
            deep_id = lib.search("Вложенный")[0]["id"]

            real_scandir = os.scandir

            def deny_sub(path):
                if Path(path).resolve() == sub:
                    raise PermissionError("denied")
                return real_scandir(path)

            with patch("os.scandir", side_effect=deny_sub):
                w.background.scan(lib, lib.db.execute("SELECT * FROM folders").fetchone())

            st = w.dispatch("status", {})["folders"][0]
            self.assertEqual((st["online"], st["issue"], st["count"]), (0, "offline", 2))
            self.assertEqual(w.dispatch("list", {}), [])

            # Recovery restores exact same IDs
            w.background.scan(lib, lib.db.execute("SELECT * FROM folders").fetchone())
            st = w.dispatch("status", {})["folders"][0]
            self.assertEqual((st["online"], st["issue"], st["count"]), (1, None, 2))
            self.assertEqual(lib.search("Верхний")[0]["id"], top_id)
            self.assertEqual(lib.search("Вложенный")[0]["id"], deep_id)

    def test_mass_disappearance_protection_and_triple_confirmation(self):
        import memora.background as bg_mod

        watch = self.root / "Массовый_тест"
        watch.mkdir()
        for i in range(6):
            (watch / f"file_{i}.txt").write_text(f"Материал номер {i} тест", encoding="utf-8")

        with Library(self.db) as lib:
            w = Worker(lib)
            w.background.encoder = lambda: None
            w.dispatch("connect", {"path": str(watch)})
            row = lib.db.execute("SELECT * FROM folders").fetchone()
            w.background.scan(lib, row)
            self.assertEqual(len(w.dispatch("list", {})), 6)

            orig_snap = bg_mod.snapshot
            real_snap = orig_snap(watch, row["identity"], w.background.check)

            # (a) Unstable mass disappearance (1st empty, 2nd non-empty) -> protected, 0 deleted
            with patch("memora.background.snapshot", side_effect=[{}, real_snap]):
                w.background.scan(lib, lib.db.execute("SELECT * FROM folders").fetchone())
            st = w.dispatch("status", {})["folders"][0]
            self.assertEqual((st["online"], st["issue"], st["count"]), (0, "offline", 6))

            # (b) Error on 3rd verification walk -> protected, 0 deleted
            with patch("memora.background.snapshot", side_effect=[{}, {}, OSError("disk lost")]):
                w.background.scan(lib, lib.db.execute("SELECT * FROM folders").fetchone())
            st = w.dispatch("status", {})["folders"][0]
            self.assertEqual((st["online"], st["issue"], st["count"]), (0, "offline", 6))

            # Bring back online
            w.background.scan(lib, lib.db.execute("SELECT * FROM folders").fetchone())
            self.assertEqual(len(w.dispatch("list", {})), 6)

            # (c) Root directory replaced with a new empty directory at same path (different st_ino)
            backup = self.root / "backup_watch"
            watch.rename(backup)
            watch.mkdir()
            try:
                w.background.scan(lib, lib.db.execute("SELECT * FROM folders").fetchone())
                st = w.dispatch("status", {})["folders"][0]
                self.assertEqual((st["online"], st["issue"], st["count"]), (0, "offline", 6))
            finally:
                watch.rmdir()
                backup.rename(watch)

            # Bring back online
            w.background.scan(lib, lib.db.execute("SELECT * FROM folders").fetchone())
            self.assertEqual(len(w.dispatch("list", {})), 6)

            # (d) Genuine deletion of all 6 files in the SAME root -> confirmed by 3 full walks
            calls = []

            def counting_snap(r, exp, chk):
                res = orig_snap(r, exp, chk)
                calls.append(len(res))
                return res

            for f in list(watch.glob("*.txt")):
                f.unlink()
            with patch("memora.background.snapshot", side_effect=counting_snap):
                w.background.scan(lib, lib.db.execute("SELECT * FROM folders").fetchone())
            self.assertEqual(calls, [0, 0, 0])
            self.assertEqual(w.dispatch("list", {}), [])
            self.assertEqual(w.dispatch("status", {})["folders"][0]["count"], 0)

    def test_directory_junction_is_skipped(self):
        watch = self.root / "watched_root"
        external = self.root / "external_secret"
        watch.mkdir()
        external.mkdir()
        (watch / "local.txt").write_text("Локальный файл", encoding="utf-8")
        (external / "outside.txt").write_text("Внешний секретный файл", encoding="utf-8")
        junction = watch / "link_outside"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(external)],
                       check=True, capture_output=True)
        self.addCleanup(lambda: junction.rmdir() if junction.exists() else None)

        with Library(self.db) as lib:
            w = Worker(lib)
            w.background.encoder = lambda: None
            w.dispatch("connect", {"path": str(watch)})
            w.background.scan(lib, lib.db.execute("SELECT * FROM folders").fetchone())
            items = w.dispatch("list", {})
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["title"], "local")
            self.assertEqual(lib.search("секретный"), [])

    @unittest.skipUnless(ENGINE_EXE is not None, "Packaged engine.exe not found")
    def test_abrupt_kill_resumes_import_queue_in_packaged_engine(self):
        files = []
        for i in range(12):
            p = self.root / f"queued_{i:02d}.txt"
            p.write_text(f"Элемент очереди {i} про векторный поиск " * 15, encoding="utf-8")
            files.append(str(p))

        db = self.root / "kill_resume.sqlite3"
        with subprocess.Popen(
            [str(ENGINE_EXE), "--db", str(db)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        ) as proc:
            proc.stdin.write(json.dumps({"v": 1, "id": 1, "op": "enqueue", "args": {"paths": files}}) + "\n")
            proc.stdin.flush()
            ack = json.loads(proc.stdout.readline())
            self.assertTrue(ack["result"])
            time.sleep(0.15)
            proc.kill()
            proc.wait(timeout=10)

        # Reopen with a new packaged engine.exe and verify full recovery
        with EngineClient(ENGINE_EXE, db) as eng:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                st = eng.call("status")["result"]
                lst = eng.call("list")["result"]
                if st["pending"] == 0 and len(lst) == 12:
                    break
                time.sleep(0.25)
            st = eng.call("status")["result"]
            lst = eng.call("list")["result"]
            self.assertEqual(st["pending"], 0)
            self.assertEqual(st["errors"], [])
            self.assertEqual(len(lst), 12)
        self.assertEqual(eng.stderr_text, "")

    @unittest.skipUnless(HAS_REAL_MODEL, "Local E5 small-int8 model required")
    def test_delete_material_during_background_analyze(self):
        with Library(self.db) as lib:
            w = Worker(lib)
            mid_del = w.dispatch(
                "note",
                {"text": "Программирование на Python, SQL, базы данных и алгоритмы поиска"},
            )["id"]
            mid_keep = w.dispatch(
                "note",
                {"text": "Домашний рецепт выпечки хлеба, тесто, мука и пшеничная закваска"},
            )["id"]
            enc = w.get_encoder()
            orig_encode = enc._encode
            state = {"deleted": False}

            def delete_mid_flight(texts, query, window_blobs):
                result = orig_encode(texts, query, window_blobs)
                if not query and not state["deleted"] and any("алгоритмы" in t for t in texts):
                    state["deleted"] = True
                    with Library(lib.path) as other:
                        self.assertTrue(other.delete(mid_del))
                return result

            enc._encode = delete_mid_flight
            analyzed = list(analyze(lib, w.background))
            self.assertTrue(state["deleted"])
            self.assertNotIn(mid_del, analyzed)
            self.assertIn(mid_keep, analyzed)
            self.assertIsNone(lib.material(mid_del))
            self.assertEqual(
                lib.db.execute("SELECT COUNT(*) FROM assignments WHERE material=?", (mid_del,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                lib.db.execute("SELECT category FROM assignments WHERE material=?", (mid_keep,)).fetchone()[0],
                "food",
            )


class MigrationV050ToV052QATest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="memora_qa_mig_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "legacy_v050.sqlite3"

    @unittest.skipUnless(HAS_REAL_MODEL and ENGINE_EXE is not None, "Real model and engine.exe required")
    def test_migration_v050_schema_to_v052_packaged_engine_and_restart(self):
        from memora.semantic import Encoder, Retrieval, WINDOW_REVISION

        model = Encoder("small-int8")
        long_text = (
            "электромеханических преобразователей " * 100
            + "Аварийная остановка турбины требует проверки подшипника редуктора."
        )
        short_text = "Программирование на Python, базы данных SQLite и компьютерные сети."

        # Build a genuine v0.5.0 database: NO search_window_cache table, existing embeddings,
        # renamed category 'tech' -> 'Мои проекты', and existing assignment.
        with Library(self.db) as lib:
            w = Worker(lib)
            w.encoder = model
            long_id = lib.add_note(long_text, "Длинный регламент")["id"]
            short_id = lib.add_note(short_text, "Заметка о Python")["id"]
            old_ret = Retrieval(lib, model, window_search=False)
            self.assertEqual(old_ret.sync(), 2)
            w.dispatch("rename_category", {"id": "tech", "name": "Мои проекты"})
            list(analyze(lib, w.background))
            # Strictly remove search_window_cache to simulate pre-0.5.1 (v0.5.0) DB
            lib.db.execute("DROP TABLE IF EXISTS search_window_cache")
            lib.db.commit()
            mean_before = lib.db.execute(
                "SELECT e.vector FROM embeddings e JOIN fragments f ON f.id=e.fragment_id "
                "WHERE f.material_id=? AND e.model=?",
                (long_id, model.key),
            ).fetchone()[0]

        # Verify table truly absent before v0.5.2 starts
        con = sqlite3.connect(self.db)
        self.assertIsNone(
            con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='search_window_cache'"
            ).fetchone()
        )
        con.close()

        # First start on packaged v0.5.2 engine.exe
        with EngineClient(ENGINE_EXE, self.db) as eng1:
            items1 = eng1.call("list")["result"]
            self.assertEqual({i["id"] for i in items1}, {long_id, short_id})
            by_id = {i["id"]: i for i in items1}
            self.assertEqual(by_id[short_id]["category_id"], "tech")
            self.assertEqual(by_id[short_id]["category"], "Мои проекты")

            search1 = eng1.call("search", query="подшипник редуктора", mode="semantic")["result"]
            self.assertEqual(search1["mode"], "semantic")
            self.assertEqual(search1["hits"][0]["id"], long_id)
        self.assertEqual(eng1.stderr_text, "")

        # Verify search_window_cache was created and populated cleanly without altering mean vector
        con = sqlite3.connect(self.db)
        rows = con.execute(
            "SELECT f.material_id, w.revision, w.windows FROM search_window_cache w "
            "JOIN fragments f ON f.id=w.fragment_id"
        ).fetchall()
        cache_by_mid = {mid: (rev, blob) for mid, rev, blob in rows}
        self.assertEqual(cache_by_mid[long_id][0], WINDOW_REVISION)
        self.assertIsNotNone(cache_by_mid[long_id][1])
        self.assertGreaterEqual(len(cache_by_mid[long_id][1]), 2 * len(mean_before))
        self.assertEqual(cache_by_mid[short_id][0], WINDOW_REVISION)
        self.assertIsNone(cache_by_mid[short_id][1])
        mean_after = con.execute(
            "SELECT e.vector FROM embeddings e JOIN fragments f ON f.id=e.fragment_id "
            "WHERE f.material_id=? AND e.model=?",
            (long_id, model.key),
        ).fetchone()[0]
        self.assertEqual(mean_before, mean_after)
        con.close()

        # Second start (restart) on packaged v0.5.2 engine.exe
        with EngineClient(ENGINE_EXE, self.db) as eng2:
            items2 = eng2.call("list")["result"]
            by_id2 = {i["id"]: i for i in items2}
            self.assertEqual(by_id2[short_id]["category"], "Мои проекты")
            search2 = eng2.call("search", query="подшипник редуктора", mode="semantic")["result"]
            self.assertEqual(search2["hits"][0]["id"], long_id)
            search_hyb = eng2.call("search", query="подшипник редуктора", mode="hybrid")["result"]
            self.assertEqual(search_hyb["hits"][0]["id"], long_id)
        self.assertEqual(eng2.stderr_text, "")


class ProtocolAndFallbackQATest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="memora_qa_proto_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "proto.sqlite3"

    @unittest.skipUnless(HAS_REAL_MODEL and ENGINE_EXE is not None, "Real model and engine.exe required")
    def test_worker_and_packaged_engine_edge_inputs(self):
        q_gt_4096 = "а" * 4097
        q_gt_512_tok = "набережная " * 300  # 3300 chars (<=4096), >512 E5 tokens
        q_130_words = " ".join(f"w{i}" for i in range(130))  # ~539 chars, <=512 tokens, >128 FTS terms

        self.assertLessEqual(len(q_gt_512_tok), 4096)
        self.assertLessEqual(len(q_130_words), 4096)

        with EngineClient(ENGINE_EXE, self.db) as eng:
            n = eng.call("note", text="Синтетический материал о графах и узлах")
            nid = n["result"]["id"]

            # Empty and whitespace queries across all modes
            for mode in ("semantic", "hybrid", "fts5"):
                for empty_q in ("", "   "):
                    r = eng.call("search", query=empty_q, mode=mode)
                    self.assertEqual(r["result"], {"mode": mode, "hits": []})

            # >4096 chars
            for mode in ("semantic", "hybrid", "fts5"):
                self.assertEqual(eng.call("search", query=q_gt_4096, mode=mode)["error"], "query_too_long")

            # <=4096 chars, >512 tokens
            self.assertEqual(eng.call("search", query=q_gt_512_tok, mode="semantic")["error"], "query_too_long")
            self.assertEqual(eng.call("search", query=q_gt_512_tok, mode="hybrid")["error"], "query_too_long")

            # <=4096 chars, >128 unique words
            self.assertEqual(eng.call("search", query=q_130_words, mode="fts5")["error"], "query_too_long")
            self.assertEqual(eng.call("search", query=q_130_words, mode="hybrid")["error"], "query_too_long")
            self.assertIn("hits", eng.call("search", query=q_130_words, mode="semantic")["result"])

            # Malformed JSON, empty line, non-object JSON, bad version, unknown op, invalid mode
            self.assertEqual(eng.send_raw("{broken json")["error"], "JSONDecodeError")
            self.assertEqual(eng.send_raw("")["error"], "JSONDecodeError")
            self.assertEqual(eng.send_raw("[]")["error"], "TypeError")
            self.assertEqual(eng.send_raw(json.dumps({"v": 2, "id": 99, "op": "list", "args": {}}))["error"],
                             "invalid_version")
            self.assertEqual(eng.call("no_such_op")["error"], "invalid_operation")
            self.assertEqual(eng.call("search", query="граф", mode="invalid_mode")["error"], "invalid_mode")

            # Nonexistent ID across commands
            self.assertEqual(eng.call("material", id="missing-001")["error"], "FileNotFoundError")
            self.assertEqual(eng.call("source", id="missing-001")["error"], "FileNotFoundError")
            self.assertFalse(eng.call("delete", id="missing-001")["result"])
            self.assertEqual(eng.call("related", id="missing-001")["result"], {"hits": [], "warning": None})
            self.assertEqual(eng.call("edit", id="missing-001", text="новый")["error"], "note_missing")

            # Worker stays alive and healthy after all edge/error inputs
            after = eng.call("search", query="графах", mode="fts5")
            self.assertEqual(after["result"]["hits"][0]["id"], nid)
        self.assertEqual(eng.stderr_text, "")

    def test_invalid_mode_with_missing_model_bug01(self):
        with Library(self.db) as lib:
            worker = Worker(lib)
            worker.dispatch("note", {"text": "Тестовая заметка"})
            with patch("memora.semantic.Encoder", side_effect=FileNotFoundError("missing")):
                resp = json.loads(
                    worker.reply(
                        json.dumps({"v": 1, "id": 1, "op": "search", "args": {"query": "тест", "mode": "bogus"}})
                    )
                )
            self.assertEqual(resp.get("error"), "invalid_mode")

    def test_ui_error_message_for_query_too_long_bug03(self):
        api_ts = (PROJECT_ROOT / "ui" / "api.ts").read_text(encoding="utf-8")
        match = re.search(r'query_too_long:\s*"([^"]+)"', api_ts)
        self.assertIsNotNone(match)
        self.assertNotIn("4096 символов", match.group(1))

    @unittest.skipUnless(HAS_REAL_MODEL and ENGINE_EXE is not None, "Real model and engine.exe required")
    def test_packaged_engine_nonblocking_warmup_v053(self):
        db = self.root / "warmup_v053.sqlite3"
        with EngineClient(ENGINE_EXE, db) as eng:
            # Non-semantic commands must respond immediately without waiting for model warmup
            t0 = time.monotonic()
            st0 = eng.call("status")["result"]
            self.assertIn(st0.get("model"), ("loading", "ready"))
            note = eng.call("note", text="Синтетическая заметка про графы NetworkX и быстрый прогрев")["result"]
            nid = note["id"]
            fts = eng.call("search", query="NetworkX", mode="fts5")["result"]
            immediate_elapsed = time.monotonic() - t0
            self.assertEqual(fts["mode"], "fts5")
            self.assertEqual(fts["hits"][0]["id"], nid)
            # Immediate operations must stay fast even if warmup is running in background
            self.assertLess(immediate_elapsed, 5.0)

            # Wait for background warmup to reach "ready"
            deadline = time.monotonic() + 45.0
            model_state = st0.get("model")
            while model_state != "ready" and time.monotonic() < deadline:
                time.sleep(0.1)
                model_state = eng.call("status")["result"].get("model")
            self.assertEqual(model_state, "ready")

            # Semantic search works cleanly once warmed up
            sem = eng.call("search", query="библиотека для графов", mode="semantic")["result"]
            self.assertEqual(sem["mode"], "semantic")
            self.assertNotIn("warning", sem)
            self.assertEqual(sem["hits"][0]["id"], nid)
        self.assertEqual(eng.stderr_text, "")

    @unittest.skipUnless(ENGINE_EXE is not None, "Packaged engine.exe not found")
    def test_packaged_engine_missing_and_corrupted_model_fallback(self):
        for model_mode in ("missing", "corrupt"):
            with self.subTest(model_mode=model_mode):
                sandbox = self.root / f"sandbox_{model_mode}"
                exe = make_sandbox_engine(sandbox, model_mode)
                db = self.root / f"fallback_{model_mode}.sqlite3"
                with EngineClient(exe, db) as eng:
                    nid = eng.call("note", text="Редкий термин квазикристалл для отката")["result"]["id"]

                    # Wait for background warmup attempt to settle into "unavailable"
                    deadline = time.monotonic() + 15.0
                    st = eng.call("status")["result"]
                    while st.get("model") == "loading" and time.monotonic() < deadline:
                        time.sleep(0.05)
                        st = eng.call("status")["result"]
                    self.assertEqual(st.get("model"), "unavailable")

                    # End-to-end BUG-01 verification on packaged engine.exe: invalid mode must fail
                    for bad_mode in ("bogus", None):
                        bad_resp = eng.call("search", query="квазикристалл", mode=bad_mode)
                        self.assertEqual(bad_resp.get("error"), "invalid_mode")

                    # Valid semantic/hybrid modes fall back cleanly to FTS5 with warning
                    for mode in ("semantic", "hybrid"):
                        r = eng.call("search", query="квазикристалл", mode=mode)["result"]
                        self.assertEqual(r["mode"], "fts5")
                        self.assertEqual(r["warning"], "model_unavailable")
                        self.assertEqual(r["hits"][0]["id"], nid)

                    rel = eng.call("related", id=nid)["result"]
                    self.assertEqual(rel, {"hits": [], "warning": "model_unavailable"})
                    self.assertEqual(eng.call("status")["result"].get("model"), "unavailable")
                self.assertEqual(eng.stderr_text, "")


class PrivacyAndOfflineQATest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="memora_qa_priv_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    @unittest.skipUnless(HAS_REAL_MODEL, "Local E5 small-int8 model required")
    def test_audit_hook_blocks_network_during_import_search_and_analyze(self):
        # Run in an isolated Python subprocess so sys.addaudithook covers module imports as well.
        pdf_path = make_text_pdf(
            self.root / "audit_doc.pdf",
            ["Страница первая про базы данных", "Страница вторая про локальный индекс"],
        )
        txt_path = self.root / "audit_note.txt"
        txt_path.write_text("Локальный поиск по смыслу на Python и SQLite.", encoding="utf-8")
        db_path = self.root / "audit.sqlite3"

        script = r"""
import json, sys
from pathlib import Path

blocked = []
FORBIDDEN_EXACT = {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex", "urllib.Request"}
FORBIDDEN_PREFIX = ("http.", "urllib.", "ftplib.", "smtplib.", "ssl.")

def hook(event, args):
    if event in FORBIDDEN_EXACT or event.startswith(FORBIDDEN_PREFIX):
        blocked.append((event, repr(args)))
        raise RuntimeError(f"Forbidden network audit event: {event}")

sys.addaudithook(hook)

from memora.core import Library
from memora.worker import Worker
from memora.organization import analyze

db_path, txt_path, pdf_path = map(Path, sys.argv[1:4])
with Library(db_path) as lib:
    w = Worker(lib)
    w.dispatch("import", {"path": str(txt_path)})
    w.dispatch("import", {"path": str(pdf_path)})
    nid = w.dispatch("note", {"text": "Программирование, алгоритмы и структуры данных."})["id"]
    s1 = w.dispatch("search", {"query": "локальный поиск SQLite", "mode": "semantic"})
    s2 = w.dispatch("search", {"query": "локальный индекс", "mode": "hybrid"})
    s3 = w.dispatch("search", {"query": "индекс", "mode": "fts5"})
    analyzed = list(analyze(lib, w.background))
    rel = w.dispatch("related", {"id": nid})
    print(json.dumps({
        "blocked": blocked,
        "sem_mode": s1["mode"],
        "sem_hits": len(s1["hits"]),
        "hyb_hits": len(s2["hits"]),
        "fts_hits": len(s3["hits"]),
        "analyzed": len(analyzed),
        "rel_warning": rel.get("warning"),
    }))
"""
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", script, str(db_path), str(txt_path), str(pdf_path)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(data["blocked"], [])
        self.assertEqual(data["sem_mode"], "semantic")
        self.assertGreaterEqual(data["sem_hits"], 1)
        self.assertGreaterEqual(data["hyb_hits"], 1)
        self.assertGreaterEqual(data["fts_hits"], 1)
        self.assertEqual(data["analyzed"], 3)

    @unittest.skipUnless(HAS_REAL_MODEL, "Local E5 small-int8 model required")
    def test_no_secret_leak_in_stderr_worker_and_packaged_engine(self):
        secret_note = "MEMORA_SECRET_NOTE_TOKEN_918273"
        secret_query = "MEMORA_SECRET_QUERY_TOKEN_645321"

        # 1. In-process Worker stderr check (including error paths)
        db1 = self.root / "priv_worker.sqlite3"
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf), Library(db1) as lib:
            w = Worker(lib)
            w.reply(json.dumps({"v": 1, "id": 1, "op": "note", "args": {"text": f"{secret_note} текст"}}))
            w.reply(json.dumps({"v": 1, "id": 2, "op": "search", "args": {"query": f"{secret_query} текст"}}))
            w.reply(json.dumps({"v": 1, "id": 3, "op": "search", "args": {"query": secret_query * 200}}))
            w.reply(f'{{"broken": "{secret_query}"')
            list(analyze(lib, w.background))
        err_text = stderr_buf.getvalue()
        self.assertNotIn(secret_note, err_text)
        self.assertNotIn(secret_query, err_text)

        # 2. Packaged engine.exe stderr check
        if ENGINE_EXE is not None:
            db2 = self.root / "priv_engine.sqlite3"
            with EngineClient(ENGINE_EXE, db2) as eng:
                eng.call("note", text=f"{secret_note} алгоритмы Python")
                eng.call("search", query=f"{secret_query} Python", mode="semantic")
                eng.call("search", query=secret_query * 200, mode="semantic")
                eng.send_raw(f'{{"broken": "{secret_query}"')
            self.assertEqual(eng.stderr_text, "")
            self.assertNotIn(secret_note, eng.stderr_text)
            self.assertNotIn(secret_query, eng.stderr_text)

    def test_static_audit_ui_dist_and_tauri_security(self):
        url_re = re.compile(r"https?://[^\s\"'\)\]>\\,;]+")
        net_re = re.compile(
            r"fonts\.|googleapis|gstatic|cdnjs|unpkg|jsdelivr|analytics|telemetry|"
            r"\bfetch\s*\(|XMLHttpRequest|WebSocket|EventSource"
        )

        # 1. Source UI files and index.html must contain zero external URLs or network APIs
        for path in [PROJECT_ROOT / "index.html", *(PROJECT_ROOT / "ui").rglob("*")]:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            self.assertEqual(url_re.findall(text), [], f"Unexpected URL in {path}")
            self.assertIsNone(net_re.search(text), f"Unexpected network reference in {path}")

        # logo.svg may only contain the W3C SVG XML namespace
        logo_urls = url_re.findall((PROJECT_ROOT / "logo.svg").read_text(encoding="utf-8"))
        self.assertEqual(logo_urls, ["http://www.w3.org/2000/svg"])

        # 2. Built dist/ (if present) must only contain XML namespaces, React error text, or PDF.js parser examples
        allowed_dist_prefixes = (
            "http://www.w3.org/",
            "http://ns.adobe.com/",
            "http://www.xfa.org/",
            "http://www.apache.org/licenses/",
            "https://react.dev/errors/",
            "http://${",
            "http://example.com",
            "https://foo.bar",
        )
        dist_dir = PROJECT_ROOT / "dist"
        if dist_dir.is_dir():
            for path in dist_dir.rglob("*"):
                if not path.is_file() or path.suffix.lower() in (".woff2", ".png", ".ico", ".svg"):
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
                for url in url_re.findall(text):
                    self.assertTrue(
                        url.startswith(allowed_dist_prefixes),
                        f"Disallowed external URL in built asset {path.name}: {url}",
                    )
            fonts = list((dist_dir / "assets").glob("inter-*.woff2"))
            self.assertGreater(len(fonts), 0, "Expected local bundled Inter woff2 fonts in dist/assets")

        # 3. Tauri CSP and capabilities audit
        tauri_conf = json.loads((PROJECT_ROOT / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
        csp = tauri_conf["app"]["security"]["csp"]
        self.assertIn("default-src 'self'", csp)
        self.assertNotIn("https://", csp)
        self.assertEqual(tauri_conf["bundle"]["windows"]["webviewInstallMode"]["type"], "offlineInstaller")

        cap = json.loads(
            (PROJECT_ROOT / "src-tauri" / "capabilities" / "main.json").read_text(encoding="utf-8")
        )
        for perm in cap["permissions"]:
            self.assertTrue(perm.startswith("core:event:allow-"), f"Unexpected capability permission: {perm}")


if __name__ == "__main__":
    unittest.main()
