"""Acceptance QA test suite for Memora v0.6.0 (Markdown, DOCX, security, 1024x768 layout).

Uses exclusively temporary directories/databases and synthetic files.
Never touches %LOCALAPPDATA%/Memora/library.sqlite3 or benchmark/test.jsonl.
"""
import importlib.util
import json
import re
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from memora.content import InputError, extract
from memora.core import Library
from memora.models import ROOT as MODELS_ROOT
from memora.worker import Worker

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENGINE_CANDIDATES = [
    PROJECT_ROOT / "build" / "engine" / "engine.exe",
    PROJECT_ROOT / "src-tauri" / "target" / "release" / "engine" / "engine.exe",
]
ENGINE_EXE = next((p for p in ENGINE_CANDIDATES if p.is_file()), None)
SEMANTIC_DEPS = all(importlib.util.find_spec(m) for m in ("numpy", "onnxruntime", "tokenizers"))
HAS_REAL_MODEL = SEMANTIC_DEPS and (MODELS_ROOT / "small-int8" / "model.onnx").is_file()

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def make_docx(
    path: Path,
    body_xml: str,
    styles_xml: str | None = None,
    extra_files: dict[str, bytes | str] | None = None,
) -> Path:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{W_NS}"><w:body>{body_xml}</w:body></w:document>'
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
        if styles_xml is not None:
            full_styles = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:styles xmlns:w="{W_NS}">{styles_xml}</w:styles>'
            )
            zf.writestr("word/styles.xml", full_styles.encode("utf-8"))
        for name, content in (extra_files or {}).items():
            zf.writestr(name, content)
    return path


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

    def wait_model_ready(self, timeout: float = 45.0) -> str:
        deadline = time.monotonic() + timeout
        state = self.call("status")["result"].get("model")
        while state == "loading" and time.monotonic() < deadline:
            time.sleep(0.1)
            state = self.call("status")["result"].get("model")
        return state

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


class MarkdownDocxPositiveQATest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="memora_qa060_pos_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "qa060_pos.sqlite3"

    def test_md_positive_extensions_encodings_frontmatter_fences_headings_tables_snake_case(self):
        tricky = self.root / "Раздел (v0.6.0) & [MD]"
        tricky.mkdir(parents=True)

        # 1. .markdown with UTF-8 BOM, YAML frontmatter, ATX, Setext, fenced code with #, tables, snake_case
        md_bom = tricky / "Архитектура (тест №1) [UTF8-BOM].markdown"
        long_words = [f"сегмент{i}" for i in range(275)]
        md_bom.write_bytes(
            (
                "---\n"
                "title: Скрытый метазаголовок\n"
                "secret_meta: frontmatter_must_not_index\n"
                "...\n"
                "Преамбула с идентификатором `my_snake_case_id` и обычным another_snake_var.\n\n"
                "# Обзор системы\n"
                "## Индексация данных\n"
                "Обычный абзац с **жирным**, _курсивом_ и [ссылкой](https://example.invalid/doc).\n\n"
                "```python\n"
                "# Комментарий внутри бэктиков не заголовок\n"
                "def compute_graph_hash(node_id):\n"
                "    return node_id\n"
                "===\n"
                "---\n"
                "```\n\n"
                "~~~sh\n"
                "## Комментарий внутри тильд не заголовок\n"
                "echo tilde_code_marker\n"
                "~~~\n\n"
                "| Компонент | Формат | Статус |\n"
                "| --- | :---: | ---: |\n"
                "| Парсер | `DOCX` | Готов |\n"
                "| Поиск | **FTS5** | Активен |\n\n"
                "Заголовок Setext Уровня Один\n"
                "=====\n"
                "Подзаголовок Setext Два\n"
                "-----\n"
                + " ".join(long_words)
                + "\n\n"
                "# Итоговый раздел\n"
                "Короткий финал без смешивания с предыдущим разделом.\n"
            ).encode("utf-8-sig")
        )

        # 2. .md in plain UTF-8
        md_utf8 = tricky / "Заметка про UTF-8.md"
        md_utf8.write_text("# Протокол\nЧистый файл UTF-8 без метки BOM.\n", encoding="utf-8")

        # 3. .md in Windows-1251 (cp1251)
        md_cp1251 = tricky / "Отчёт (1251).md"
        md_cp1251.write_bytes(
            "# Кодировка Виндовс\nТекст в кириллице cp1251 про ёжика и векторный индекс.\n".encode("cp1251")
        )

        with Library(self.db) as lib:
            r_bom = lib.add_file(md_bom)
            r_utf8 = lib.add_file(md_utf8)
            r_cp = lib.add_file(md_cp1251)

            self.assertEqual((r_bom["kind"], r_bom["encoding"]), ("md", "utf-8-sig"))
            self.assertEqual((r_utf8["kind"], r_utf8["encoding"]), ("md", "utf-8-sig"))
            self.assertEqual((r_cp["kind"], r_cp["encoding"]), ("md", "cp1251"))

            # Frontmatter must not be indexed
            self.assertEqual(lib.search("frontmatter_must_not_index"), [])

            # Fenced code comments did NOT become sections, while code identifiers ARE indexed
            h_code1 = lib.search("compute_graph_hash")[0]
            self.assertEqual(h_code1["section"], "Обзор системы / Индексация данных")
            h_code2 = lib.search("tilde_code_marker")[0]
            self.assertEqual(h_code2["section"], "Обзор системы / Индексация данных")

            # snake_case preserved in preamble (section is None)
            h_snake = lib.search("another_snake_var")[0]
            self.assertIsNone(h_snake["section"])
            h_inline = lib.search("my_snake_case_id")[0]
            self.assertIsNone(h_inline["section"])

            # Table content indexed cleanly
            h_tbl = lib.search("Парсер DOCX")[0]
            self.assertEqual(h_tbl["section"], "Обзор системы / Индексация данных")

            # Setext headings stacked properly and >240-word section split with 40-word overlap,
            # never bleeding into next section
            rows = lib.db.execute(
                "SELECT section, body FROM fragments WHERE material_id=? AND section LIKE 'Заголовок Setext%' ORDER BY ordinal",
                (r_bom["id"],),
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(
                [r["section"] for r in rows],
                ["Заголовок Setext Уровня Один / Подзаголовок Setext Два"] * 2,
            )
            self.assertEqual(rows[0]["body"].split()[-40:], rows[1]["body"].split()[:40])

            h_final = lib.search("Короткий финал")[0]
            self.assertEqual(h_final["section"], "Итоговый раздел")

            # cp1251 + ё/е normalization works
            h_cp = lib.search("ежика")[0]
            self.assertEqual((h_cp["id"], h_cp["section"]), (r_cp["id"], "Кодировка Виндовс"))

    def test_docx_positive_ru_en_styles_outline_tables_and_revisions_excluded(self):
        tricky = self.root / "Документы Word (тест) & [DOCX]"
        tricky.mkdir(parents=True)
        docx_path = make_docx(
            tricky / "Спецификация (v0.6.0) [Тест].docx",
            body_xml="""
                <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Введение</w:t></w:r></w:p>
                <w:p>
                    <w:r><w:t>Первый абзац</w:t><w:br/><w:t>после переноса</w:t><w:tab/><w:t>табуляция.</w:t></w:r>
                    <w:del><w:r><w:delText>СЕКРЕТ_УДАЛЕНО_РЕЦЕНЗИЕЙ</w:delText></w:r></w:del>
                    <w:ins><w:r><w:t> Принятая правка.</w:t></w:r></w:ins>
                    <w:r><w:instrText>MERGEFIELD HiddenField</w:instrText></w:r>
                </w:p>
                <w:p><w:pPr><w:pStyle w:val="RusH2"/></w:pPr><w:r><w:t>Русский подраздел</w:t></w:r></w:p>
                <w:p><w:r><w:t>Текст до таблицы.</w:t></w:r></w:p>
                <w:tbl>
                    <w:tr>
                        <w:tc><w:p><w:r><w:t>Параметр</w:t></w:r></w:p></w:tc>
                        <w:tc><w:p><w:r><w:t>Значение</w:t></w:r></w:p></w:tc>
                    </w:tr>
                    <w:tr>
                        <w:tc><w:p><w:r><w:t>Движок</w:t></w:r></w:p></w:tc>
                        <w:tc><w:p><w:r><w:t>SQLite WAL и FTS5</w:t></w:r></w:p></w:tc>
                    </w:tr>
                </w:tbl>
                <w:p><w:r><w:t>Текст после таблицы.</w:t></w:r></w:p>
                <w:p><w:pPr><w:pStyle w:val="CustomOutlineH3"/></w:pPr><w:r><w:t>Пользовательский уровень</w:t></w:r></w:p>
                <w:p>
                    <w:pPr><w:outlineLvl w:val="9"/></w:pPr>
                    <w:r><w:t>Тело пользовательского раздела с outlineLvl девять.</w:t></w:r>
                </w:p>
            """,
            styles_xml="""
                <w:style w:type="paragraph" w:styleId="RusH2">
                    <w:name w:val="Заголовок 2"/>
                </w:style>
                <w:style w:type="paragraph" w:styleId="BaseOutline">
                    <w:name w:val="Base Outline"/>
                    <w:pPr><w:outlineLvl w:val="2"/></w:pPr>
                </w:style>
                <w:style w:type="paragraph" w:styleId="CustomOutlineH3">
                    <w:name w:val="Custom H3"/>
                    <w:basedOn w:val="BaseOutline"/>
                </w:style>
            """,
        )

        units, codec, empty = extract(docx_path)
        self.assertIsNone(codec)
        self.assertEqual(empty, [])
        self.assertEqual(
            [s for _, s, _ in units],
            [
                "Введение",
                "Введение / Русский подраздел",
                "Введение / Русский подраздел / Пользовательский уровень",
            ],
        )
        # Verify order paragraph -> table -> paragraph
        sec2 = units[1][2]
        self.assertLess(sec2.index("Текст до таблицы."), sec2.index("Параметр | Значение"))
        self.assertLess(sec2.index("SQLite WAL и FTS5"), sec2.index("Текст после таблицы."))
        # Verify w:del and w:instrText excluded, w:ins and w:br/w:tab included
        self.assertNotIn("СЕКРЕТ_УДАЛЕНО_РЕЦЕНЗИЕЙ", units[0][2])
        self.assertNotIn("HiddenField", units[0][2])
        self.assertIn("Принятая правка.", units[0][2])
        self.assertIn("Первый абзац\nпосле переноса\tтабуляция.", units[0][2])

        with Library(self.db) as lib:
            res = lib.add_file(docx_path)
            self.assertEqual(res["kind"], "docx")
            self.assertEqual(lib.search("СЕКРЕТ_УДАЛЕНО_РЕЦЕНЗИЕЙ"), [])
            self.assertEqual(lib.search("HiddenField"), [])
            h_tbl = lib.search("SQLite WAL")[0]
            self.assertEqual(h_tbl["section"], "Введение / Русский подраздел")
            h_custom = lib.search("outlineLvl девять")[0]
            self.assertEqual(h_custom["section"], "Введение / Русский подраздел / Пользовательский уровень")


@unittest.skipUnless(ENGINE_EXE is not None, "Packaged engine.exe not found")
class PackagedEngineNegativeSecurityQATest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="memora_qa060_sec_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "qa060_sec.sqlite3"

    def test_packaged_engine_negative_formats_and_encodings(self):
        # Unsupported formats (.doc, .docm, .rtf)
        old_doc = self.root / "legacy.doc"
        old_doc.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"old word 97-2003")
        docm = self.root / "macro.docm"
        docm.write_bytes(b"PK\x03\x04dummy")
        rtf = self.root / "note.rtf"
        rtf.write_text(r"{\rtf1\ansi Hello}", encoding="ascii")

        # Encrypted OLE2 DOCX
        enc_docx = self.root / "encrypted.docx"
        enc_docx.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 512)

        # Corrupted / truncated / non-ZIP / missing document.xml / bad XML DOCX
        not_zip = self.root / "not_zip.docx"
        not_zip.write_bytes(b"Plain text pretending to be docx")

        trunc_docx = self.root / "truncated.docx"
        good_tmp = make_docx(self.root / "tmp_good.docx", "<w:p><w:r><w:t>Hello</w:t></w:r></w:p>")
        raw_good = good_tmp.read_bytes()
        trunc_docx.write_bytes(raw_good[: len(raw_good) // 2])
        good_tmp.unlink()

        no_doc_xml = self.root / "no_document_xml.docx"
        with zipfile.ZipFile(no_doc_xml, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")

        bad_xml_docx = self.root / "bad_xml.docx"
        with zipfile.ZipFile(bad_xml_docx, "w") as zf:
            zf.writestr("word/document.xml", "<w:document><w:body><unclosed>")

        # Empty / image-only DOCX
        empty_docx = make_docx(self.root / "empty.docx", "<w:p><w:r><w:t>   \t  </w:t></w:r></w:p>")
        img_only_docx = make_docx(
            self.root / "images_only.docx",
            "<w:p><w:r><w:drawing/></w:r></w:p><w:p><w:del><w:r><w:delText>removed</w:delText></w:r></w:del></w:p>",
        )

        # Invalid encoding MD (UTF-16 LE/BE pure Cyrillic without ASCII/spaces, UTF-32, NUL, bad UTF-8 BOM)
        u16le_cyr = self.root / "cyr_utf16le.md"
        u16le_cyr.write_bytes("ЗаголовокКириллица".encode("utf-16"))
        u16be_cyr = self.root / "cyr_utf16be.md"
        u16be_cyr.write_bytes(b"\xfe\xff" + "ЗаголовокКириллица".encode("utf-16-be"))
        u32_md = self.root / "cyr_utf32.md"
        u32_md.write_bytes("Заголовок".encode("utf-32"))
        nul_md = self.root / "nul_byte.md"
        nul_md.write_bytes(b"# Title\ntext\x00tail")
        bad_bom_md = self.root / "bad_bom.md"
        bad_bom_md.write_bytes(b"\xef\xbb\xbf\xff\xfe")

        # Empty / whitespace / frontmatter-only / script-only MD
        empty_md = self.root / "empty.md"
        empty_md.write_bytes(b"")
        spaces_md = self.root / "spaces.md"
        spaces_md.write_text("   \r\n\t  \n", encoding="utf-8")
        fm_only_md = self.root / "frontmatter_only.md"
        fm_only_md.write_text("---\ntitle: Only YAML\n---\n\n", encoding="utf-8")
        script_only_md = self.root / "script_only.md"
        script_only_md.write_text("<script>alert(1)</script>\n<style>body{}</style>", encoding="utf-8")

        # Valid recovery MD to confirm engine stays healthy after error flood
        ok_md = self.root / "recovery.md"
        ok_md.write_text("# Живое ядро\nПосле ошибок ядро продолжает работу.\n", encoding="utf-8")

        cases = [
            (old_doc, "unsupported_format"),
            (docm, "unsupported_format"),
            (rtf, "unsupported_format"),
            (enc_docx, "encrypted_docx"),
            (not_zip, "invalid_docx"),
            (trunc_docx, "invalid_docx"),
            (no_doc_xml, "invalid_docx"),
            (bad_xml_docx, "invalid_docx"),
            (empty_docx, "empty_text"),
            (img_only_docx, "empty_text"),
            (u16le_cyr, "invalid_encoding"),
            (u16be_cyr, "invalid_encoding"),
            (u32_md, "invalid_encoding"),
            (nul_md, "invalid_encoding"),
            (bad_bom_md, "invalid_encoding"),
            (empty_md, "empty_text"),
            (spaces_md, "empty_text"),
            (fm_only_md, "empty_text"),
            (script_only_md, "empty_text"),
        ]

        with EngineClient(ENGINE_EXE, self.db) as eng:
            for path, expected_err in cases:
                with self.subTest(file=path.name):
                    resp = eng.call("import", path=str(path))
                    self.assertEqual(resp.get("error"), expected_err)

            # Also verify enqueue reports per-file errors without blocking valid file
            eng.call("enqueue", paths=[str(old_doc), str(enc_docx), str(ok_md)])
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                st = eng.call("status")["result"]
                if st["pending"] == 0 and len(eng.call("list")["result"]) == 1:
                    break
                time.sleep(0.15)
            st = eng.call("status")["result"]
            self.assertEqual(st["pending"], 0)
            err_map = {e["name"]: e["code"] for e in st["errors"]}
            self.assertEqual(err_map.get(old_doc.name), "unsupported_format")
            self.assertEqual(err_map.get(enc_docx.name), "encrypted_docx")
            hits = eng.call("search", query="продолжает работу", mode="fts5")["result"]["hits"]
            self.assertEqual(hits[0]["section"], "Живое ядро")
        self.assertEqual(eng.stderr_text, "")

    def test_packaged_engine_security_zip_bomb_and_xxe(self):
        # 1. Entry-count zip bomb (> 2000 entries)
        many_entries = self.root / "bomb_entries.docx"
        with zipfile.ZipFile(many_entries, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr(
                "word/document.xml",
                f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>ok</w:t></w:r></w:p></w:body></w:document>',
            )
            for i in range(2005):
                zf.writestr(f"e/{i}.bin", b"0")

        # 2. High compression ratio zip bomb (> 100 ratio on > 1 MiB)
        ratio_bomb = self.root / "bomb_ratio.docx"
        big_payload = (
            f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>'
            + ("B" * (2 * 1024 * 1024))
            + "</w:t></w:r></w:p></w:body></w:document>"
        ).encode("utf-8")
        with zipfile.ZipFile(ratio_bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", big_payload)

        # 3. Spoofed ZipInfo.file_size header (claims 100 bytes, actually decompresses to 2 MiB)
        spoofed_bomb = self.root / "bomb_spoofed.docx"
        raw = bytearray(ratio_bomb.read_bytes())
        patched = raw.replace(struct.pack("<I", len(big_payload)), struct.pack("<I", 100))
        spoofed_bomb.write_bytes(bytes(patched))

        # 4. Oversized document.xml > 32 MiB (33 MiB) compressed fast
        oversize_bomb = self.root / "bomb_33mib.docx"
        payload_33m = (
            f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>'
            + ("X" * (33 * 1024 * 1024))
            + "</w:t></w:r></w:p></w:body></w:document>"
        ).encode("utf-8")
        with zipfile.ZipFile(oversize_bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", payload_33m)

        # 5. XXE in word/document.xml (UTF-8 and UTF-16) and Billion Laughs
        xxe_doc = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<!DOCTYPE doc [<!ENTITY xxe SYSTEM "file:///C:/Windows/win.ini">]>'
            f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>'
        )
        xxe_utf8 = self.root / "xxe_utf8.docx"
        with zipfile.ZipFile(xxe_utf8, "w") as zf:
            zf.writestr("word/document.xml", xxe_doc.encode("utf-8"))

        xxe_utf16 = self.root / "xxe_utf16.docx"
        with zipfile.ZipFile(xxe_utf16, "w") as zf:
            zf.writestr("word/document.xml", xxe_doc.encode("utf-16"))

        billion_laughs = self.root / "billion_laughs.docx"
        lol_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<!DOCTYPE lolz ['
            '<!ENTITY lol "lol">'
            '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
            ']>'
            f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>&lol2;</w:t></w:r></w:p></w:body></w:document>'
        )
        with zipfile.ZipFile(billion_laughs, "w") as zf:
            zf.writestr("word/document.xml", lol_xml.encode("utf-8"))

        # 6. XXE hidden in word/styles.xml
        xxe_styles = self.root / "xxe_styles.docx"
        with zipfile.ZipFile(xxe_styles, "w") as zf:
            zf.writestr(
                "word/document.xml",
                f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>',
            )
            zf.writestr(
                "word/styles.xml",
                '<?xml version="1.0"?><!DOCTYPE s [<!ENTITY ext SYSTEM "http://127.0.0.1:9/xxe">]>'
                f'<w:styles xmlns:w="{W_NS}"/>',
            )

        attacks = [
            many_entries,
            ratio_bomb,
            spoofed_bomb,
            oversize_bomb,
            xxe_utf8,
            xxe_utf16,
            billion_laughs,
            xxe_styles,
        ]

        with EngineClient(ENGINE_EXE, self.db) as eng:
            for attack in attacks:
                with self.subTest(attack=attack.name):
                    t0 = time.monotonic()
                    resp = eng.call("import", path=str(attack))
                    elapsed = time.monotonic() - t0
                    self.assertEqual(resp.get("error"), "invalid_docx")
                    self.assertLess(elapsed, 10.0, f"Attack {attack.name} took too long: {elapsed:.2f}s")
            # Engine remains responsive with empty library
            self.assertEqual(eng.call("list")["result"], [])
            ok = eng.call("note", text="После security-проверок ядро отвечает штатно")
            self.assertIn("id", ok["result"])
        self.assertEqual(eng.stderr_text, "")


@unittest.skipUnless(HAS_REAL_MODEL and ENGINE_EXE is not None, "Real E5 model and engine.exe required")
class PackagedEngineE2EMigrationAndFoldersQATest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="memora_qa060_e2e_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_packaged_engine_search_related_material_and_source_missing_fallback(self):
        db = self.root / "e2e_v060.sqlite3"
        long_words = [f"токенописание{i}" for i in range(290)]
        long_body = " ".join(long_words[:170]) + "\n\n" + " ".join(long_words[170:])

        md_path = self.root / "Руководство (v0.6.0).md"
        md_path.write_text(
            "---\nauthor: qa\n---\n"
            "Преамбула локальной базы знаний.\n\n"
            "# Базы данных\n"
            "## Хранение в SQLite WAL\n"
            "Локальная реляционная база SQLite в режиме WAL обеспечивает параллельное чтение и поиск FTS5.\n\n"
            "## Подробное описание сегментов\n"
            f"{long_body}\n\n"
            "# Кулинария\n"
            "Тесто для ржаного хлеба замешивают на натуральной закваске и выпекают в духовке.\n",
            encoding="utf-8",
        )
        docx_path = make_docx(
            self.root / "Архитектура индекса.docx",
            """
            <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Поисковый движок</w:t></w:r></w:p>
            <w:p><w:r><w:t>Хранилище использует SQLite в режиме WAL, полнотекстовый индекс FTS5 и векторы E5.</w:t></w:r></w:p>
            <w:tbl>
                <w:tr>
                    <w:tc><w:p><w:r><w:t>Таблица</w:t></w:r></w:p></w:tc>
                    <w:tc><w:p><w:r><w:t>Роль</w:t></w:r></w:p></w:tc>
                </w:tr>
                <w:tr>
                    <w:tc><w:p><w:r><w:t>fragments</w:t></w:r></w:p></w:tc>
                    <w:tc><w:p><w:r><w:t>Текст и путь раздела</w:t></w:r></w:p></w:tc>
                </w:tr>
            </w:tbl>
            """,
        )

        with EngineClient(ENGINE_EXE, db) as eng:
            self.assertEqual(eng.wait_model_ready(), "ready")
            md_id = eng.call("import", path=str(md_path))["result"]["id"]
            docx_id = eng.call("import", path=str(docx_path))["result"]["id"]
            note_id = eng.call(
                "note",
                text="Заметка про SQLite WAL, полнотекстовый индекс FTS5 и локальную базу данных.",
            )["result"]["id"]

            # Search across all 3 modes returns accurate section
            sem_md = eng.call("search", query="Как испечь ржаной хлеб на закваске?", mode="semantic")["result"]
            self.assertEqual(sem_md["mode"], "semantic")
            self.assertEqual(sem_md["hits"][0]["id"], md_id)
            self.assertEqual(sem_md["hits"][0]["section"], "Кулинария")

            fts_docx = eng.call("search", query="fragments путь раздела", mode="fts5")["result"]
            self.assertEqual(fts_docx["hits"][0]["id"], docx_id)
            self.assertEqual(fts_docx["hits"][0]["section"], "Поисковый движок")

            hyb_docx = eng.call("search", query="полнотекстовый индекс FTS5 векторы E5", mode="hybrid")["result"]
            hit_docx = next(h for h in hyb_docx["hits"] if h["id"] == docx_id)
            self.assertEqual(hit_docx["section"], "Поисковый движок")

            fts_note = eng.call("search", query="Заметка про SQLite WAL", mode="fts5")["result"]
            hit_note = next(h for h in fts_note["hits"] if h["id"] == note_id)
            self.assertIsNone(hit_note["section"])

            # Wait for background analyze so related() has embeddings ready
            deadline = time.monotonic() + 30.0
            rel_md = None
            while time.monotonic() < deadline:
                r = eng.call("related", id=md_id)["result"]
                if r.get("warning") != "pending" and r.get("hits"):
                    rel_md = r
                    break
                time.sleep(0.2)
            self.assertIsNotNone(rel_md, "related() did not produce hits in time")
            docx_rel = next((h for h in rel_md["hits"] if h["id"] == docx_id), None)
            self.assertIsNotNone(docx_rel, f"Expected docx in related hits: {rel_md}")
            self.assertEqual(docx_rel["section"], "Поисковый движок")
            self.assertEqual(docx_rel["origin_section"], "Базы данных / Хранение в SQLite WAL")

            # source is rejected for md and docx
            self.assertEqual(eng.call("source", id=md_id).get("error"), "unsupported_format")
            self.assertEqual(eng.call("source", id=docx_id).get("error"), "unsupported_format")

            # material on live files
            mat_md = eng.call("material", id=md_id)["result"]
            self.assertNotIn("path", mat_md)
            self.assertFalse(mat_md["source_missing"])
            self.assertNotIn("author: qa", mat_md["note"])
            self.assertIn("Базы данных / Хранение в SQLite WAL", [s["section"] for s in mat_md["sections"]])

            mat_docx = eng.call("material", id=docx_id)["result"]
            self.assertNotIn("path", mat_docx)
            self.assertFalse(mat_docx["source_missing"])
            self.assertEqual(mat_docx["sections"][0]["section"], "Поисковый движок")
            self.assertEqual(
                [b["type"] for b in mat_docx["sections"][0]["blocks"]],
                ["p", "table"],
            )
            self.assertEqual(
                mat_docx["sections"][0]["blocks"][1]["rows"],
                [["Таблица", "Роль"], ["fragments", "Текст и путь раздела"]],
            )

            # Delete originals from disk -> material falls back cleanly to DB without crash or overlap dupes
            md_path.unlink()
            docx_path.unlink()

            fb_md = eng.call("material", id=md_id)["result"]
            self.assertTrue(fb_md["source_missing"])
            fb_by_sec = {s["section"]: s for s in fb_md["sections"]}
            self.assertIn("Базы данных / Подробное описание сегментов", fb_by_sec)
            self.assertNotIn("blocks", fb_by_sec["Базы данных / Подробное описание сегментов"])
            self.assertEqual(
                fb_by_sec["Базы данных / Подробное описание сегментов"]["body"].split(),
                long_words,
            )

            fb_docx = eng.call("material", id=docx_id)["result"]
            self.assertTrue(fb_docx["source_missing"])
            self.assertEqual(fb_docx["sections"][0]["section"], "Поисковый движок")
            self.assertNotIn("blocks", fb_docx["sections"][0])
            self.assertIn("fragments | Текст и путь раздела", fb_docx["sections"][0]["body"])
        self.assertEqual(eng.stderr_text, "")

        # Restart packaged engine.exe -> section and semantic search persist
        with EngineClient(ENGINE_EXE, db) as eng2:
            self.assertEqual(eng2.wait_model_ready(), "ready")
            sem2 = eng2.call("search", query="Как испечь ржаной хлеб на закваске?", mode="semantic")["result"]
            self.assertEqual((sem2["hits"][0]["id"], sem2["hits"][0]["section"]), (md_id, "Кулинария"))
            fb2 = eng2.call("material", id=docx_id)["result"]
            self.assertTrue(fb2["source_missing"])
        self.assertEqual(eng2.stderr_text, "")

    def test_packaged_engine_migration_v053_to_v060_and_restart(self):
        from memora.semantic import Encoder, Retrieval
        from memora.organization import analyze

        db = self.root / "legacy_v053.sqlite3"
        model = Encoder("small-int8")

        # 1. Build a populated DB and strip fragments.section to match exact v0.5.3 schema
        with Library(db) as lib:
            w = Worker(lib)
            w.encoder = model
            old_id = lib.add_note(
                "Программирование на Python, локальная база SQLite и алгоритмы индексации.",
                "Старая заметка v053",
            )["id"]
            ret = Retrieval(lib, model)
            self.assertEqual(ret.sync(), 1)
            w.dispatch("rename_category", {"id": "tech", "name": "Мои проекты"})
            list(analyze(lib, w.background))
            vec_before = lib.db.execute(
                "SELECT e.vector FROM embeddings e JOIN fragments f ON f.id=e.fragment_id WHERE f.material_id=?",
                (old_id,),
            ).fetchone()[0]

        # Rebuild fragments table strictly without 'section' column (v0.5.3 DDL)
        con = sqlite3.connect(db)
        con.execute("PRAGMA foreign_keys=OFF")
        con.executescript("""
            BEGIN;
            CREATE TABLE fragments_v053(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE CASCADE,
                ordinal INTEGER NOT NULL, page INTEGER, start INTEGER, stop INTEGER,
                body TEXT NOT NULL, UNIQUE(material_id, ordinal)
            );
            INSERT INTO fragments_v053(id,material_id,ordinal,page,start,stop,body)
                SELECT id,material_id,ordinal,page,start,stop,body FROM fragments;
            DROP TRIGGER IF EXISTS remove_lex;
            DROP TABLE fragments;
            ALTER TABLE fragments_v053 RENAME TO fragments;
            CREATE INDEX fragments_by_material ON fragments(material_id,id);
            CREATE TRIGGER remove_lex AFTER DELETE ON fragments BEGIN
                DELETE FROM lex WHERE rowid=old.id;
            END;
            COMMIT;
        """)
        cols_before = {r[1] for r in con.execute("PRAGMA table_info(fragments)").fetchall()}
        self.assertNotIn("section", cols_before)
        con.close()

        # 2. First start on packaged v0.6.0 engine.exe
        md_new = self.root / "new_v060.md"
        md_new.write_text("# Релиз ноль шесть\nПоддержка Markdown и разделов.\n", encoding="utf-8")

        with EngineClient(ENGINE_EXE, db) as eng1:
            self.assertEqual(eng1.wait_model_ready(), "ready")
            items = {i["id"]: i for i in eng1.call("list")["result"]}
            self.assertIn(old_id, items)
            self.assertEqual(items[old_id]["category"], "Мои проекты")

            for mode in ("fts5", "semantic", "hybrid"):
                res = eng1.call("search", query="локальная база SQLite Python", mode=mode)["result"]
                self.assertEqual(res["hits"][0]["id"], old_id)
                self.assertIsNone(res["hits"][0]["section"])

            new_id = eng1.call("import", path=str(md_new))["result"]["id"]
            res_new = eng1.call("search", query="Поддержка Markdown", mode="semantic")["result"]
            self.assertEqual((res_new["hits"][0]["id"], res_new["hits"][0]["section"]), (new_id, "Релиз ноль шесть"))
        self.assertEqual(eng1.stderr_text, "")

        # Verify section column added and old embedding vector was NOT reindexed
        con = sqlite3.connect(db)
        cols_after = {r[1] for r in con.execute("PRAGMA table_info(fragments)").fetchall()}
        self.assertIn("section", cols_after)
        vec_after = con.execute(
            "SELECT e.vector FROM embeddings e JOIN fragments f ON f.id=e.fragment_id WHERE f.material_id=?",
            (old_id,),
        ).fetchone()[0]
        self.assertEqual(vec_before, vec_after)
        con.close()

        # 3. Second start (restart) on packaged v0.6.0 engine.exe
        with EngineClient(ENGINE_EXE, db) as eng2:
            self.assertEqual(eng2.wait_model_ready(), "ready")
            items2 = {i["id"]: i for i in eng2.call("list")["result"]}
            self.assertEqual(items2[old_id]["category"], "Мои проекты")
            r_old = eng2.call("search", query="алгоритмы индексации Python", mode="semantic")["result"]
            self.assertEqual((r_old["hits"][0]["id"], r_old["hits"][0]["section"]), (old_id, None))
            r_md = eng2.call("search", query="Markdown разделов", mode="hybrid")["result"]
            self.assertEqual((r_md["hits"][0]["id"], r_md["hits"][0]["section"]), (new_id, "Релиз ноль шесть"))
        self.assertEqual(eng2.stderr_text, "")

    def test_packaged_engine_watched_folder_md_markdown_docx(self):
        db = self.root / "folder_v060.sqlite3"
        watched = self.root / "Папка (форматы v0.6.0)"
        watched.mkdir()

        f_md = watched / "guide.md"
        f_md.write_text("# Первая версия\nИсходный текст маркдаун файла.\n", encoding="utf-8")
        f_markdown = watched / "notes.markdown"
        f_markdown.write_text("# Заметки\nВторой файл с расширением markdown.\n", encoding="utf-8")
        f_docx = make_docx(
            watched / "spec.docx",
            '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Черновик</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>Первичное содержание документа Word.</w:t></w:r></w:p>',
        )
        f_doc = watched / "ignored.doc"
        f_doc.write_bytes(b"binary legacy doc")

        with EngineClient(ENGINE_EXE, db) as eng:
            self.assertEqual(eng.wait_model_ready(), "ready")
            connected = eng.call("connect", path=str(watched))["result"]
            self.assertTrue(connected)
            fid = eng.call("status")["result"]["folders"][0]["id"]

            # Wait for auto-indexing of all 3 supported files (.doc ignored)
            deadline = time.monotonic() + 30.0
            items = []
            while time.monotonic() < deadline:
                items = eng.call("list")["result"]
                if len(items) == 3:
                    break
                time.sleep(0.25)
            by_title = {i["title"]: i for i in items}
            self.assertEqual(set(by_title), {"guide", "notes", "spec"})
            self.assertEqual(by_title["guide"]["kind"], "md")
            self.assertEqual(by_title["notes"]["kind"], "md")
            self.assertEqual(by_title["spec"]["kind"], "docx")
            old_md_id = by_title["guide"]["id"]
            old_docx_id = by_title["spec"]["id"]

            # Modify .md and .docx and trigger rescan
            time.sleep(0.05)
            f_md.write_text("# Обновлённый раздел\nНовая редакция маркдауна с уникальным словом дирижабль.\n", encoding="utf-8")
            make_docx(
                f_docx,
                '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Финал</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>Обновлённый абзац со словом батискаф.</w:t></w:r></w:p>',
            )
            eng.call("rescan")

            deadline = time.monotonic() + 30.0
            md_ok = docx_ok = False
            while time.monotonic() < deadline and not (md_ok and docx_ok):
                h_md = eng.call("search", query="дирижабль", mode="fts5")["result"]["hits"]
                h_dx = eng.call("search", query="батискаф", mode="fts5")["result"]["hits"]
                md_ok = bool(h_md) and h_md[0]["id"] == old_md_id and h_md[0]["section"] == "Обновлённый раздел"
                docx_ok = bool(h_dx) and h_dx[0]["id"] == old_docx_id and h_dx[0]["section"] == "Финал"
                if not (md_ok and docx_ok):
                    time.sleep(0.25)
            self.assertTrue(md_ok, "Modified .md did not reindex with updated section and preserved ID")
            self.assertTrue(docx_ok, "Modified .docx did not reindex with updated section and preserved ID")

            # Disconnect folder -> index cleared, all originals remain untouched on disk
            eng.call("disconnect", id=fid)
            self.assertEqual(eng.call("list")["result"], [])
            self.assertEqual(eng.call("search", query="дирижабль", mode="fts5")["result"]["hits"], [])
            self.assertTrue(f_md.is_file())
            self.assertTrue(f_markdown.is_file())
            self.assertTrue(f_docx.is_file())
            self.assertTrue(f_doc.is_file())
        self.assertEqual(eng.stderr_text, "")


class PrivacyXSSAndLayoutV060QATest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="memora_qa060_priv_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    @unittest.skipUnless(HAS_REAL_MODEL, "Local E5 small-int8 model required")
    def test_audit_hook_zero_network_for_md_and_docx_with_real_e5(self):
        md_path = self.root / "xss_net.md"
        md_path.write_text(
            "# Безопасный Markdown\n"
            "Текст с внешним ресурсом ![картинка](http://example.invalid/pixel.png) "
            "и [ссылкой](https://example.invalid/page) "
            "и <script>fetch('http://example.invalid')</script> "
            "и <img src=\"http://example.invalid/x.png\" onerror=\"alert(1)\"> "
            "и [xss](javascript:alert(1)).\n",
            encoding="utf-8",
        )
        docx_path = make_docx(
            self.root / "net_test.docx",
            '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Внешняя ссылка</w:t></w:r></w:p>'
            '<w:p><w:hyperlink><w:r><w:t>Безопасный текст гиперссылки про локальный индекс SQLite</w:t></w:r></w:hyperlink></w:p>',
        )
        db_path = self.root / "audit_v060.sqlite3"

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

db_path, md_path, docx_path = map(Path, sys.argv[1:4])
with Library(db_path) as lib:
    w = Worker(lib)
    mid = w.dispatch("import", {"path": str(md_path)})["id"]
    did = w.dispatch("import", {"path": str(docx_path)})["id"]
    s1 = w.dispatch("search", {"query": "локальный индекс SQLite", "mode": "semantic"})
    s2 = w.dispatch("search", {"query": "Безопасный Markdown", "mode": "hybrid"})
    s3 = w.dispatch("search", {"query": "гиперссылки", "mode": "fts5"})
    m_md = w.dispatch("material", {"id": mid})
    m_dx = w.dispatch("material", {"id": did})
    analyzed = list(analyze(lib, w.background))
    rel = w.dispatch("related", {"id": mid})
    print(json.dumps({
        "blocked": blocked,
        "sem_mode": s1["mode"],
        "sem_section": s1["hits"][0]["section"],
        "hyb_section": s2["hits"][0]["section"],
        "fts_section": s3["hits"][0]["section"],
        "md_sections": len(m_md["sections"]),
        "dx_sections": len(m_dx["sections"]),
        "analyzed": len(analyzed),
        "rel_warning": rel.get("warning"),
    }, ensure_ascii=False))
"""
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", script, str(db_path), str(md_path), str(docx_path)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(data["blocked"], [])
        self.assertEqual(data["sem_mode"], "semantic")
        self.assertEqual(data["sem_section"], "Внешняя ссылка")
        self.assertEqual(data["hyb_section"], "Безопасный Markdown")
        self.assertEqual(data["fts_section"], "Внешняя ссылка")
        self.assertGreaterEqual(data["md_sections"], 1)
        self.assertGreaterEqual(data["dx_sections"], 1)
        self.assertEqual(data["analyzed"], 2)
        self.assertIsNone(data["rel_warning"])

    def test_static_xss_privacy_and_1024x768_layout_audit(self):
        # 1. DocumentView.tsx strict XSS audit (strip line comments to avoid matching doc comments)
        doc_view_raw = (PROJECT_ROOT / "ui" / "DocumentView.tsx").read_text(encoding="utf-8")
        doc_view_code = re.sub(r"//.*", "", doc_view_raw)
        for forbidden in (
            "dangerouslySetInnerHTML",
            "innerHTML",
            "outerHTML",
            "document.write",
            "<img",
            "<iframe",
            "<script",
            "<svg",
            "eval(",
            "href=",
        ):
            self.assertNotIn(forbidden, doc_view_code, f"Forbidden pattern '{forbidden}' in ui/DocumentView.tsx")
        self.assertIn("javascript|vbscript|data", doc_view_code)

        # 2. All ui/ files: 0 dangerouslySetInnerHTML, 0 innerHTML, 0 external URLs, 0 network APIs,
        # and <img only for local static logo in main.tsx / Quick.tsx
        url_re = re.compile(r"https?://[^\s\"'\)\]>\\,;]+")
        net_re = re.compile(
            r"fonts\.|googleapis|gstatic|cdnjs|unpkg|jsdelivr|analytics|telemetry|"
            r"\bfetch\s*\(|XMLHttpRequest|WebSocket|EventSource"
        )
        for path in [PROJECT_ROOT / "index.html", *(PROJECT_ROOT / "ui").rglob("*")]:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            code = re.sub(r"//.*", "", text)
            self.assertNotIn("dangerouslySetInnerHTML", text, f"Found dangerouslySetInnerHTML in {path}")
            self.assertNotIn("innerHTML", text, f"Found innerHTML in {path}")
            self.assertEqual(url_re.findall(text), [], f"Unexpected external URL in {path}")
            self.assertIsNone(net_re.search(text), f"Unexpected network API in {path}")
            img_tags = re.findall(r"<img\b[^>]*>", code)
            for tag in img_tags:
                self.assertIn("src={logo}", tag, f"Unexpected <img> tag in {path}: {tag}")

        # 3. Built dist/ audit: only allowlisted XML namespaces / React error URL / PDF.js parser examples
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
        self.assertTrue(dist_dir.is_dir(), "Built dist/ directory expected for v0.6.0 release audit")
        for path in dist_dir.rglob("*"):
            if not path.is_file() or path.suffix.lower() in (".woff2", ".png", ".ico", ".svg"):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for url in url_re.findall(text):
                self.assertTrue(
                    url.startswith(allowed_dist_prefixes),
                    f"Disallowed external URL in dist/{path.name}: {url}",
                )
        self.assertGreater(len(list((dist_dir / "assets").glob("inter-*.woff2"))), 0)

        # 4. tauri.conf.json: version 0.6.0, strict CSP, offlineInstaller, 1024x768 window dimensions
        tauri_conf = json.loads((PROJECT_ROOT / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
        self.assertEqual(tauri_conf["version"], "0.6.0")
        main_win = tauri_conf["app"]["windows"][0]
        self.assertEqual(main_win["width"], 1020)
        self.assertEqual(main_win["height"], 680)
        self.assertEqual(main_win["minWidth"], 760)
        self.assertEqual(main_win["minHeight"], 550)
        csp = tauri_conf["app"]["security"]["csp"]
        self.assertIn("default-src 'self'", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertIn("frame-src 'none'", csp)
        self.assertNotIn("https://", csp)
        self.assertEqual(tauri_conf["bundle"]["windows"]["webviewInstallMode"]["type"], "offlineInstaller")

        # 5. ui/style.css: compact sidebar media query for 1024x768 screens
        style_css = (PROJECT_ROOT / "ui" / "style.css").read_text(encoding="utf-8")
        media_match = re.search(r"@media\s*\(max-height:\s*720px\)\s*\{(.+)\}\s*$", style_css, re.DOTALL)
        self.assertIsNotNone(media_match, "Expected @media (max-height: 720px) in ui/style.css")
        media_body = media_match.group(1)
        for selector in ("aside", ".brand", "nav", ".bottom span"):
            self.assertIn(selector, media_body, f"Missing '{selector}' rule inside @media (max-height: 720px)")

        # 6. ui/api.ts and src-tauri/src/main.rs format registration checks
        api_ts = (PROJECT_ROOT / "ui" / "api.ts").read_text(encoding="utf-8")
        for token in ("invalid_docx", "encrypted_docx", "unsupported_format", 'md: "MD"', 'docx: "DOCX"'):
            self.assertIn(token, api_ts)
        main_rs = (PROJECT_ROOT / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
        self.assertIn('&["pdf", "docx", "md", "markdown", "txt"]', main_rs)

    @unittest.expectedFailure
    def test_document_view_long_h1_crumb_guard_bug04(self):
        """BUG-04 (P2): DocumentView.tsx slices section with lastIndexOf(' / ') without checking >= 0.

        When a top-level H1 exceeds 160 chars, format_section() truncates it to 160 chars with '…'
        (no ' / '), so sec.section !== sec.heading is True, lastIndexOf(' / ') is -1, and
        sec.section.slice(0, -1) duplicates the H1 text as a breadcrumb above the heading.
        """
        from memora.formats import parse_markdown

        long_h1 = "Очень длинный заголовок первого уровня " + "слово " * 30
        _, preview_sections, _ = parse_markdown(f"# {long_h1}\nТекст раздела.\n", InputError)
        sec = preview_sections[0]
        self.assertNotEqual(sec["section"], sec["heading"])
        self.assertEqual(sec["section"].rfind(" / "), -1)

        doc_view = (PROJECT_ROOT / "ui" / "DocumentView.tsx").read_text(encoding="utf-8")
        # Expect DocumentView.tsx NOT to call .slice(0, sec.section.lastIndexOf(" / ")) unconditionally
        self.assertNotIn('sec.section.slice(0, sec.section.lastIndexOf(" / "))', doc_view)


if __name__ == "__main__":
    unittest.main()
