import json
import sqlite3
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

from memora.content import (
    EXTENSION_KIND,
    SUPPORTED_EXTENSIONS,
    InputError,
    chunks,
    detect_kind,
    embedding_text,
    extract,
    format_section,
)
from memora.core import Library
from memora.models import ROOT as MODELS
from memora.organization import TOPICS, analyze, related
from memora.worker import Worker
from tests.test_semantic import available

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def make_docx(path: Path, body_xml: str, styles_xml: str | None = None, extra_files: dict | None = None):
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


class MarkdownAndRegistryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "formats.sqlite3"

    def test_extension_registry_and_rejected_formats(self):
        self.assertEqual(
            EXTENSION_KIND,
            {".txt": "txt", ".pdf": "pdf", ".md": "md", ".markdown": "md", ".docx": "docx"},
        )
        self.assertEqual(SUPPORTED_EXTENSIONS, frozenset(EXTENSION_KIND))
        self.assertEqual(detect_kind(Path("readme.MD")), "md")
        self.assertEqual(detect_kind(Path("notes.MARKDOWN")), "md")
        self.assertEqual(detect_kind(Path("report.DOCX")), "docx")
        self.assertEqual(embedding_text("тело", None), "тело")
        self.assertEqual(embedding_text("тело", ""), "тело")
        self.assertEqual(embedding_text("тело", "Глава 1"), "Глава 1\nтело")

        with Library(self.db) as lib:
            for ext in (".doc", ".docm", ".dotx", ".rtf", ".odt", ".mdx", ".html"):
                p = self.root / f"bad{ext}"
                p.write_bytes(b"dummy content")
                with self.subTest(ext=ext):
                    with self.assertRaisesRegex(InputError, "unsupported_format"):
                        lib.add_file(p)

    def test_markdown_structure_headings_code_tables_and_inline_cleaning(self):
        md_path = self.root / "Заметки (версия 2).markdown"
        md_text = """---
title: Архитектура Memora
tags: [v0.6.0, local]
---
Вводная преамбула с `snake_case_id` и **жирным** текстом, а также _курсивом_ и ~~зачёркнутым~~.

<script>alert("xss")</script>
<style>.x { color: red; }</style>
Безопасный <img src=x onerror=alert(1)> и <svg onload=alert(1)> текст.

# Глава 1 ###
## Подраздел 1.1
Ссылка на [документацию](https://example.com) и [справку][ref1], картинка ![Схема поиска](http://example.com/1.png).

[ref1]: https://example.org/ref

- Первый пункт списка
- [x] Выполненная задача
1. Нумерованный элемент

> Цитата с __подчёркиванием__ и *звёздочками*

```python
# Комментарий внутри code block не является заголовком
def fetch_data():
    return "ok"
===
---
```

~~~bash
## Ещё один не-заголовок
echo snake_case_var
~~~

| Поле | Тип | Описание |
| --- | :---: | ---: |
| `id` | **TEXT** | Первичный ключ |
| `section` | TEXT | Путь раздела |

---

Setext Заголовок
===

Подзаголовок Setext
---
Текст под Setext.

## Пустой родитель
### Вложенный лист
Текст вложенного листа.

### Пустой лист
# Финальная глава
Итоговый текст.
"""
        md_path.write_text(md_text, encoding="utf-8-sig")

        units, codec, empty = extract(md_path)
        self.assertEqual(codec, "utf-8-sig")
        self.assertEqual(empty, [])

        by_sec = {sec: body for _, sec, body in units}
        # Preamble
        self.assertIn(None, by_sec)
        self.assertIn("snake_case_id", by_sec[None])
        self.assertIn("жирным", by_sec[None])
        self.assertIn("курсивом", by_sec[None])
        self.assertIn("зачёркнутым", by_sec[None])
        self.assertNotIn("alert", by_sec[None])
        self.assertNotIn("<script", by_sec[None])
        self.assertNotIn("<img", by_sec[None])
        self.assertNotIn("<svg", by_sec[None])
        self.assertNotIn("Arch", by_sec[None])
        self.assertNotIn("tags:", by_sec[None])

        # Empty parent "# Глава 1" immediately followed by "## Подраздел 1.1" must not emit a unit
        self.assertNotIn("Глава 1", by_sec)
        self.assertIn("Глава 1 / Подраздел 1.1", by_sec)
        sec11 = by_sec["Глава 1 / Подраздел 1.1"]
        self.assertIn("Ссылка на документацию и справку, картинка Схема поиска.", sec11)
        self.assertNotIn("https://example.com", sec11)
        self.assertNotIn("[ref1]:", sec11)
        self.assertIn("Первый пункт списка\nВыполненная задача\nНумерованный элемент", sec11)
        self.assertIn("Цитата с подчёркиванием и звёздочками", sec11)
        self.assertIn("# Комментарий внутри code block не является заголовком", sec11)
        self.assertIn("def fetch_data():", sec11)
        self.assertIn("echo snake_case_var", sec11)
        self.assertNotIn("```", sec11)
        self.assertNotIn("~~~", sec11)
        self.assertIn("Поле | Тип | Описание\nid | TEXT | Первичный ключ\nsection | TEXT | Путь раздела", sec11)
        self.assertNotIn(":---:", sec11)

        # Setext headings
        self.assertNotIn("Setext Заголовок", by_sec)
        self.assertEqual(by_sec["Setext Заголовок / Подзаголовок Setext"], "Текст под Setext.")

        # Nested empty parent vs leaf empty heading
        self.assertNotIn("Setext Заголовок / Пустой родитель", by_sec)
        self.assertEqual(
            by_sec["Setext Заголовок / Пустой родитель / Вложенный лист"],
            "Текст вложенного листа.",
        )
        self.assertEqual(
            by_sec["Setext Заголовок / Пустой родитель / Пустой лист"],
            "Пустой лист",
        )
        self.assertEqual(by_sec["Финальная глава"], "Итоговый текст.")

        # Import into Library and verify kind normalization (.markdown -> "md") and FTS5 search
        with Library(self.db) as lib:
            res = lib.add_file(md_path)
            self.assertEqual(res["kind"], "md")
            self.assertEqual(res["status"], "ready")
            self.assertEqual(res["encoding"], "utf-8-sig")
            # Search by heading text
            hits = lib.search("Подзаголовок Setext")
            self.assertEqual(hits[0]["kind"], "md")
            self.assertEqual(hits[0]["section"], "Setext Заголовок / Подзаголовок Setext")
            # Search by code identifier inside fenced block
            hits_code = lib.search("fetch_data")
            self.assertEqual(hits_code[0]["section"], "Глава 1 / Подраздел 1.1")
            # Search by table content
            hits_tbl = lib.search("Первичный ключ")
            self.assertEqual(hits_tbl[0]["section"], "Глава 1 / Подраздел 1.1")
            # Frontmatter should not be indexed
            self.assertEqual(lib.search("v0.6.0"), [])

    def test_markdown_encodings_empty_and_section_truncation(self):
        # cp1251
        cp_path = self.root / "cp1251.md"
        cp_path.write_bytes("# Раздел\nКириллица в 1251.".encode("cp1251"))
        units, codec, _ = extract(cp_path)
        self.assertEqual(codec, "cp1251")
        self.assertEqual(units, [(None, "Раздел", "Кириллица в 1251.")])

        # UTF-16/UTF-32 BOM, NUL, bad UTF-8 BOM, empty, frontmatter-only
        bad_cases = [
            ("u16le.md", "Привет".encode("utf-16"), "invalid_encoding"),
            ("u16be.md", b"\xfe\xff" + "Привет".encode("utf-16-be"), "invalid_encoding"),
            ("u32le.md", "Привет".encode("utf-32"), "invalid_encoding"),
            ("u32be.md", b"\x00\x00\xfe\xff" + "Привет".encode("utf-32-be"), "invalid_encoding"),
            ("nul.md", b"# A\nhello\x00world", "invalid_encoding"),
            ("bad_bom.md", b"\xef\xbb\xbf\xff\xfe", "invalid_encoding"),
            ("empty.md", b"   \n\t\n  ", "empty_text"),
            ("fm_only.md", b"---\ntitle: only\n---\n\n", "empty_text"),
        ]
        for name, payload, code in bad_cases:
            p = self.root / name
            p.write_bytes(payload)
            with self.subTest(name=name):
                with self.assertRaisesRegex(InputError, code):
                    extract(p)

        # Unsupported explicit encoding
        with self.assertRaisesRegex(InputError, "unsupported_encoding"):
            extract(cp_path, encoding="latin-1")

        # Horizontal rule --- without key: is NOT frontmatter, and --- after blank line is NOT Setext
        hr_md = self.root / "hr.md"
        hr_md.write_text("---\nПросто абзац\n\n---\n", encoding="utf-8")
        units, _, _ = extract(hr_md)
        self.assertEqual(units, [(None, None, "Просто абзац")])

        # --- right after list item or blockquote is NOT Setext
        non_setext = self.root / "non_setext.md"
        non_setext.write_text("- пункт списка\n---\n> цитата\n---\n", encoding="utf-8")
        units_ns, _, _ = extract(non_setext)
        self.assertEqual(units_ns, [(None, None, "пункт списка\n\nцитата")])

        # Section stack truncation > 160 chars keeps deepest titles with "… / "
        stack = [(1, "Глава " + "А" * 70), (2, "Раздел " + "Б" * 70), (3, "Подраздел " + "В" * 40)]
        sec = format_section(stack)
        self.assertLessEqual(len(sec), 160)
        self.assertTrue(sec.startswith("… / "))
        self.assertTrue(sec.endswith("Подраздел " + "В" * 40))

    def test_section_boundary_and_long_section_chunking(self):
        words = [f"слово{i}" for i in range(300)]
        md_path = self.root / "long.md"
        md_path.write_text(
            f"# Первый\n{' '.join(words)}\n\n# Второй\nКороткий второй раздел.\n",
            encoding="utf-8",
        )
        with Library(self.db) as lib:
            res = lib.add_file(md_path)
            rows = lib.db.execute(
                "SELECT ordinal, section, start, stop, body FROM fragments WHERE material_id=? ORDER BY ordinal",
                (res["id"],),
            ).fetchall()
            self.assertEqual(len(rows), 3)
            self.assertEqual([r["section"] for r in rows], ["Первый", "Первый", "Второй"])
            # 40-word overlap inside "Первый", no bleed into "Второй"
            self.assertEqual(rows[0]["body"].split()[-40:], rows[1]["body"].split()[:40])
            self.assertEqual(rows[2]["body"], "Короткий второй раздел.")


class DocxParserAndSecurityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "docx.sqlite3"

    def test_docx_styles_tables_sdt_br_tab_and_revisions(self):
        styles_xml = """
        <w:style w:type="paragraph" w:styleId="CustomH1">
            <w:name w:val="Custom Heading"/>
            <w:pPr><w:outlineLvl w:val="0"/></w:pPr>
        </w:style>
        <w:style w:type="paragraph" w:styleId="ChildOfCustom">
            <w:name w:val="Derived Heading"/>
            <w:basedOn w:val="CustomH1"/>
        </w:style>
        <w:style w:type="paragraph" w:styleId="RusH2">
            <w:name w:val="Заголовок 2"/>
        </w:style>
        <w:style w:type="paragraph" w:styleId="CycleA">
            <w:basedOn w:val="CycleB"/>
        </w:style>
        <w:style w:type="paragraph" w:styleId="CycleB">
            <w:basedOn w:val="CycleA"/>
        </w:style>
        """
        body_xml = """
        <w:p><w:r><w:t>Преамбула документа.</w:t></w:r></w:p>
        <w:p>
            <w:pPr><w:pStyle w:val="ChildOfCustom"/></w:pPr>
            <w:r><w:t>Архитектура</w:t></w:r>
        </w:p>
        <w:p>
            <w:pPr><w:pStyle w:val="RusH2"/></w:pPr>
            <w:r><w:t>Хранилище</w:t></w:r>
        </w:p>
        <w:p>
            <w:r><w:t>Первая строка</w:t><w:br/><w:t>Вторая</w:t><w:tab/><w:t>колонка</w:t></w:r>
            <w:del><w:r><w:delText>УДАЛЕННЫЙ_ТЕКСТ</w:delText></w:r></w:del>
            <w:ins><w:r><w:t> добавлено</w:t></w:r></w:ins>
            <w:r><w:instrText>HYPERLINK "http://bad"</w:instrText></w:r>
            <w:hyperlink><w:r><w:t> ссылка</w:t></w:r></w:hyperlink>
        </w:p>
        <w:tbl>
            <w:tr>
                <w:tc><w:p><w:r><w:t>Модуль</w:t></w:r></w:p></w:tc>
                <w:tc><w:p><w:r><w:t>Назначение</w:t></w:r></w:p></w:tc>
            </w:tr>
            <w:tr>
                <w:tc><w:p><w:r><w:t>core.py</w:t></w:r></w:p></w:tc>
                <w:tc>
                    <w:p><w:r><w:t>SQLite</w:t></w:r></w:p>
                    <w:p><w:r><w:t>и FTS5</w:t></w:r></w:p>
                </w:tc>
            </w:tr>
        </w:tbl>
        <w:sdt>
            <w:sdtContent>
                <w:p><w:r><w:t>Абзац внутри content control.</w:t></w:r></w:p>
            </w:sdtContent>
        </w:sdt>
        <w:p>
            <w:pPr><w:pStyle w:val="CycleA"/><w:outlineLvl w:val="9"/></w:pPr>
            <w:r><w:t>Обычный абзац с циклом стилей.</w:t></w:r>
        </w:p>
        <w:p>
            <w:pPr><w:pStyle w:val="Heading1"/></w:pPr>
            <w:r><w:t>Итоги</w:t></w:r>
        </w:p>
        <w:p><w:r><w:t>Конец отчёта.</w:t></w:r></w:p>
        """
        docx_path = make_docx(self.root / "Отчёт (финал).docx", body_xml, styles_xml)

        units, codec, empty = extract(docx_path)
        self.assertIsNone(codec)
        self.assertEqual(empty, [])
        self.assertEqual([s for _, s, _ in units], [None, "Архитектура / Хранилище", "Итоги"])

        mid_body = units[1][2]
        self.assertIn("Первая строка\nВторая\tколонка добавлено ссылка", mid_body)
        self.assertNotIn("УДАЛЕННЫЙ_ТЕКСТ", mid_body)
        self.assertNotIn("HYPERLINK", mid_body)
        # Order preserved: paragraph -> table -> sdt -> normal paragraph
        pos_p1 = mid_body.index("Первая строка")
        pos_tbl = mid_body.index("Модуль | Назначение\ncore.py | SQLite и FTS5")
        pos_sdt = mid_body.index("Абзац внутри content control.")
        pos_cyc = mid_body.index("Обычный абзац с циклом стилей.")
        self.assertTrue(pos_p1 < pos_tbl < pos_sdt < pos_cyc)

        with Library(self.db) as lib:
            res = lib.add_file(docx_path)
            self.assertEqual(res["kind"], "docx")
            self.assertEqual(res["status"], "ready")
            self.assertEqual(lib.search("УДАЛЕННЫЙ_ТЕКСТ"), [])
            hit = lib.search("FTS5")[0]
            self.assertEqual(hit["section"], "Архитектура / Хранилище")
            self.assertEqual(hit["kind"], "docx")
            # Search by Russian heading name
            hit_h = lib.search("Хранилище")[0]
            self.assertEqual(hit_h["section"], "Архитектура / Хранилище")

    def test_docx_empty_and_images_only_rejected(self):
        empty_docx = make_docx(self.root / "empty.docx", "<w:p><w:r><w:t>   </w:t></w:r></w:p>")
        img_only = make_docx(
            self.root / "images.docx",
            "<w:p><w:r><w:drawing/></w:r></w:p><w:p><w:del><w:r><w:delText>gone</w:delText></w:r></w:del></w:p>",
        )
        for p in (empty_docx, img_only):
            with self.subTest(path=p.name):
                with self.assertRaisesRegex(InputError, "empty_text"):
                    extract(p)

    def test_docx_encrypted_ole2_and_corrupted(self):
        enc = self.root / "secret.docx"
        enc.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 512)
        with self.assertRaisesRegex(InputError, "encrypted_docx"):
            extract(enc)

        not_zip = self.root / "plain.docx"
        not_zip.write_bytes(b"Not a zip file at all")
        with self.assertRaisesRegex(InputError, "invalid_docx"):
            extract(not_zip)

        truncated = self.root / "trunc.docx"
        truncated.write_bytes(b"PK\x03\x04\x14\x00\x00\x00corrupt")
        with self.assertRaisesRegex(InputError, "invalid_docx"):
            extract(truncated)

        no_doc = self.root / "nodoc.docx"
        with zipfile.ZipFile(no_doc, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
        with self.assertRaisesRegex(InputError, "invalid_docx"):
            extract(no_doc)

        bad_xml = self.root / "badxml.docx"
        with zipfile.ZipFile(bad_xml, "w") as zf:
            zf.writestr("word/document.xml", "<w:document><unclosed>")
        with self.assertRaisesRegex(InputError, "invalid_docx"):
            extract(bad_xml)

    def test_docx_security_zip_bomb_and_xxe(self):
        # 1. Too many entries (> 2000)
        many = self.root / "many_entries.docx"
        with zipfile.ZipFile(many, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("word/document.xml", f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>ok</w:t></w:r></w:p></w:body></w:document>')
            for i in range(2005):
                zf.writestr(f"extra/{i}.txt", b"x")
        with self.assertRaisesRegex(InputError, "invalid_docx"):
            extract(many)

        # 2. High compression ratio (> 100 on > 1 MiB)
        bomb_ratio = self.root / "bomb_ratio.docx"
        payload = (
            f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>'
            + ("A" * (2 * 1024 * 1024))
            + "</w:t></w:r></w:p></w:body></w:document>"
        ).encode("utf-8")
        with zipfile.ZipFile(bomb_ratio, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", payload)
        with self.assertRaisesRegex(InputError, "invalid_docx"):
            extract(bomb_ratio)

        # 3. Spoofed ZipInfo.file_size (header claims 100 bytes, stream decompresses to > 1 MiB with huge ratio)
        spoofed = self.root / "spoofed_size.docx"
        raw = bytearray(bomb_ratio.read_bytes())
        # Patch uncompressed size in both Local File Header (offset 22) and Central Directory Header
        uncomp_bytes = struct.pack("<I", len(payload))
        fake_bytes = struct.pack("<I", 100)
        patched = raw.replace(uncomp_bytes, fake_bytes)
        spoofed.write_bytes(bytes(patched))
        with self.assertRaisesRegex(InputError, "invalid_docx"):
            extract(spoofed)

        # 4. XXE / Billion Laughs in UTF-8 and UTF-16
        xxe_utf8 = self.root / "xxe_utf8.docx"
        xxe_body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>'
        )
        with zipfile.ZipFile(xxe_utf8, "w") as zf:
            zf.writestr("word/document.xml", xxe_body.encode("utf-8"))
        with self.assertRaisesRegex(InputError, "invalid_docx"):
            extract(xxe_utf8)

        xxe_utf16 = self.root / "xxe_utf16.docx"
        with zipfile.ZipFile(xxe_utf16, "w") as zf:
            zf.writestr("word/document.xml", xxe_body.encode("utf-16"))
        with self.assertRaisesRegex(InputError, "invalid_docx"):
            extract(xxe_utf16)


class MigrationWorkerFoldersAndSearchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "library.sqlite3"

    def test_migration_v053_to_v060_without_reindexing(self):
        # Create a genuine v0.5.3 schema without fragments.section
        conn = sqlite3.connect(self.db)
        conn.executescript("""
            CREATE TABLE materials(
                id TEXT PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL,
                path TEXT, path_key TEXT UNIQUE, note TEXT, encoding TEXT, status TEXT NOT NULL,
                empty_pages TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE fragments(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE CASCADE,
                ordinal INTEGER NOT NULL, page INTEGER, start INTEGER, stop INTEGER,
                body TEXT NOT NULL, UNIQUE(material_id, ordinal)
            );
            CREATE VIRTUAL TABLE lex USING fts5(title, body, tokenize='unicode61');
            INSERT INTO materials(id,title,kind,note,status,empty_pages)
                VALUES ('old1','Старая заметка','note','Текст старой версии','ready','[]');
            INSERT INTO fragments(id,material_id,ordinal,page,start,stop,body)
                VALUES (42,'old1',0,NULL,0,19,'Текст старой версии');
            INSERT INTO lex(rowid,title,body) VALUES (42,'старая заметка','текст старой версии');
        """)
        conn.commit()
        conn.close()

        with Library(self.db) as lib:
            cols = {r["name"] for r in lib.db.execute("PRAGMA table_info(fragments)")}
            self.assertIn("section", cols)
            # Existing fragment untouched, section is None
            frag = lib.fragment(42)
            self.assertEqual(frag["body"], "Текст старой версии")
            self.assertIsNone(frag["section"])
            hit = lib.search("старой версии")[0]
            self.assertEqual(hit["id"], "old1")
            self.assertIsNone(hit["section"])
            # New MD file works alongside migrated rows
            md = self.root / "new.md"
            md.write_text("# Новая глава\nКонтент версии ноль шесть.", encoding="utf-8")
            lib.add_file(md)
            hit_new = lib.search("ноль шесть")[0]
            self.assertEqual(hit_new["section"], "Новая глава")

    def test_worker_material_preview_and_source_missing_dedup(self):
        # Build a long MD file (> 240 words in one section so chunks() creates overlapping fragments)
        words = [f"термин{i}" for i in range(320)]
        sec1_text = " ".join(words[:180]) + "\n\n" + " ".join(words[180:])
        md_path = self.root / "guide.md"
        md_path.write_text(
            f"---\nauthor: test\n---\nПреамбула.\n\n# Глава\n## Детали\n{sec1_text}\n\n# Конец\nФинал.\n",
            encoding="utf-8",
        )
        docx_path = make_docx(
            self.root / "spec.docx",
            """
            <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Таблица</w:t></w:r></w:p>
            <w:p><w:r><w:t>Описание таблицы.</w:t></w:r></w:p>
            <w:tbl>
                <w:tr><w:tc><w:p><w:r><w:t>Ключ</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>Значение</w:t></w:r></w:p></w:tc></w:tr>
                <w:tr><w:tc><w:p><w:r><w:t>A</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>1</w:t></w:r></w:p></w:tc></w:tr>
            </w:tbl>
            """,
        )

        with Library(self.db) as lib:
            worker = Worker(lib)
            md_id = worker.dispatch("import", {"path": str(md_path)})["id"]
            docx_id = worker.dispatch("import", {"path": str(docx_path)})["id"]

            # source is only allowed for PDF
            for mid in (md_id, docx_id):
                with self.assertRaisesRegex(InputError, "unsupported_format"):
                    worker.dispatch("source", {"id": mid})

            # Live preview for MD
            md_mat = worker.dispatch("material", {"id": md_id})
            self.assertNotIn("path", md_mat)
            self.assertFalse(md_mat["source_missing"])
            self.assertIn("note", md_mat)
            self.assertNotIn("author: test", md_mat["note"])
            self.assertEqual([s["section"] for s in md_mat["sections"]], [None, "Глава", "Глава / Детали", "Конец"])
            self.assertNotIn("blocks", md_mat["sections"][0])
            self.assertEqual(md_mat["sections"][2]["heading"], "Детали")
            self.assertEqual(md_mat["sections"][2]["level"], 2)

            # Live preview for DOCX
            docx_mat = worker.dispatch("material", {"id": docx_id})
            self.assertNotIn("path", docx_mat)
            self.assertFalse(docx_mat["source_missing"])
            self.assertEqual(len(docx_mat["sections"]), 1)
            sec = docx_mat["sections"][0]
            self.assertEqual((sec["section"], sec["heading"], sec["level"]), ("Таблица", "Таблица", 1))
            self.assertEqual(
                sec["blocks"],
                [
                    {"type": "p", "text": "Описание таблицы."},
                    {"type": "table", "rows": [["Ключ", "Значение"], ["A", "1"]]},
                ],
            )

            # Delete originals and verify DB fallback with exact overlap deduplication
            md_path.unlink()
            docx_path.unlink()

            md_fallback = worker.dispatch("material", {"id": md_id})
            self.assertTrue(md_fallback["source_missing"])
            fb_sections = {s["section"]: s for s in md_fallback["sections"]}
            self.assertNotIn("blocks", fb_sections["Глава / Детали"])
            reconstructed = fb_sections["Глава / Детали"]["body"]
            # Must contain every word exactly once — no 40-word overlap duplication!
            self.assertEqual(reconstructed.split(), words)

            docx_fallback = worker.dispatch("material", {"id": docx_id})
            self.assertTrue(docx_fallback["source_missing"])
            self.assertNotIn("blocks", docx_fallback["sections"][0])
            self.assertIn("Ключ | Значение", docx_fallback["sections"][0]["body"])

    def test_folder_monitoring_with_md_markdown_docx_and_ignore_doc(self):
        watched = self.root / "Папка форматов"
        watched.mkdir()
        f_md = watched / "a.md"
        f_md.write_text("# Заголовок\nПервый маркдаун.", encoding="utf-8")
        f_markdown = watched / "b.markdown"
        f_markdown.write_text("# Второй\nРасширение markdown.", encoding="utf-8")
        f_docx = make_docx(
            watched / "c.docx",
            '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Док</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>Текст ворда.</w:t></w:r></w:p>',
        )
        f_doc = watched / "legacy.doc"
        f_doc.write_bytes(b"old binary doc")

        with Library(self.db) as lib:
            worker = Worker(lib)
            bg = worker.background
            bg.encoder = lambda: None
            worker.dispatch("connect", {"path": str(watched)})

            def scan():
                for folder in lib.db.execute("SELECT * FROM folders").fetchall():
                    bg.scan(lib, folder)

            scan()
            items = {i["title"]: i for i in worker.dispatch("list", {})}
            self.assertEqual(set(items), {"a", "b", "c"})
            self.assertEqual(items["a"]["kind"], "md")
            self.assertEqual(items["b"]["kind"], "md")
            self.assertEqual(items["c"]["kind"], "docx")

            # Rename preserves ID
            old_id = items["a"]["id"]
            renamed = f_md.rename(watched / "a_renamed.md")
            scan()
            self.assertEqual(lib.search("маркдаун")[0]["id"], old_id)

            # Update content
            renamed.write_text("# Обновлённый\nСвежий текст.", encoding="utf-8")
            scan()
            hit = lib.search("Свежий")[0]
            self.assertEqual((hit["id"], hit["section"]), (old_id, "Обновлённый"))

            # Delete file removes from index
            f_docx.unlink()
            scan()
            self.assertEqual(lib.search("ворда"), [])

            # Disconnect leaves remaining originals intact
            folder_id = worker.dispatch("status", {})["folders"][0]["id"]
            worker.dispatch("disconnect", {"id": folder_id})
            self.assertTrue(renamed.is_file())
            self.assertTrue(f_markdown.is_file())

    @unittest.skipUnless(available, "Install requirements-semantic.txt")
    def test_organization_and_related_sections(self):
        import numpy as np

        class SectionAwareModel:
            dim = len(TOPICS)
            key = "test-sec"

            def encode(self, texts, query=False):
                units = np.eye(self.dim, dtype="<f4")
                out = []
                for i, text in enumerate(texts):
                    if query:
                        out.append(units[i // 3])
                    elif "SQLite" in text or "Базы данных" in text:
                        out.append(units[0])
                    else:
                        out.append(units[1])
                return np.stack(out)

        md_path = self.root / "db.md"
        md_path.write_text("# Базы данных\nЛокальное хранилище и индексы.", encoding="utf-8")
        docx_path = make_docx(
            self.root / "arch.docx",
            '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Движок</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>Использование SQLite для поиска.</w:t></w:r></w:p>',
        )
        with Library(self.db) as lib:
            worker = Worker(lib)
            worker.encoder = SectionAwareModel()
            md_id = lib.add_file(md_path)["id"]
            docx_id = lib.add_file(docx_path)["id"]
            list(analyze(lib, worker.background))
            # Heading "Базы данных" was passed into embedding_text -> classified as tech and matched related
            rel = worker.dispatch("related", {"id": md_id})["hits"]
            self.assertEqual(len(rel), 1)
            self.assertEqual(rel[0]["id"], docx_id)
            self.assertEqual(rel[0]["section"], "Движок")
            self.assertEqual(rel[0]["origin_section"], "Базы данных")

    @unittest.skipUnless(available and (MODELS / "small-int8/model.onnx").is_file(), "No local E5 model")
    def test_real_e5_semantic_hybrid_and_restart_for_md_and_docx(self):
        from memora.semantic import Encoder, Retrieval

        md_path = self.root / "guide.md"
        md_path.write_text(
            "# Резервное копирование\nЕжедневные снимки базы хранятся на внешнем накопителе.\n\n"
            "# Кулинария\nТесто для хлеба замешивают на ржаной закваске.\n",
            encoding="utf-8",
        )
        docx_path = make_docx(
            self.root / "network.docx",
            '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Сетевая диагностика</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>Проверка задержки пакетов и маршрутизации трафика.</w:t></w:r></w:p>',
        )
        encoder = Encoder("small-int8")
        with Library(self.db) as lib:
            md_id = lib.add_file(md_path)["id"]
            docx_id = lib.add_file(docx_path)["id"]
            ret = Retrieval(lib, encoder)
            self.assertEqual(ret.sync(), 3)
            sem_md = ret.search("Как печь ржаной хлеб?", mode="semantic")[0]
            self.assertEqual((sem_md["id"], sem_md["kind"], sem_md["section"]), (md_id, "md", "Кулинария"))
            hyb_docx = ret.search("маршрутизация пакетов в сети", mode="hybrid")[0]
            self.assertEqual(
                (hyb_docx["id"], hyb_docx["kind"], hyb_docx["section"]),
                (docx_id, "docx", "Сетевая диагностика"),
            )

        # Restart DB: no re-encoding, section preserved
        with Library(self.db) as lib:
            ret = Retrieval(lib, encoder)
            self.assertEqual(ret.sync(), 0)
            sem_md = ret.search("Как печь ржаной хлеб?", mode="semantic")[0]
            self.assertEqual((sem_md["id"], sem_md["section"]), (md_id, "Кулинария"))


if __name__ == "__main__":
    unittest.main()
