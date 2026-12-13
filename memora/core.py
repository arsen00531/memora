import json
import os
import sqlite3
from pathlib import Path
from uuid import uuid4

from .content import InputError, chunks, detect_kind, extract, match_expression, normalize

SCHEMA = """
CREATE TABLE IF NOT EXISTS materials(
    id TEXT PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL,
    path TEXT, path_key TEXT UNIQUE, note TEXT, encoding TEXT, status TEXT NOT NULL,
    empty_pages TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS fragments(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL, page INTEGER, section TEXT, start INTEGER, stop INTEGER,
    body TEXT NOT NULL, UNIQUE(material_id, ordinal)
);
CREATE VIRTUAL TABLE IF NOT EXISTS lex USING fts5(title, body, tokenize='unicode61');
CREATE INDEX IF NOT EXISTS fragments_by_material ON fragments(material_id,id);
CREATE TRIGGER IF NOT EXISTS remove_lex AFTER DELETE ON fragments BEGIN
    DELETE FROM lex WHERE rowid=old.id;
END;
CREATE TABLE IF NOT EXISTS folders(
    id TEXT PRIMARY KEY, path TEXT NOT NULL, path_key TEXT UNIQUE, identity TEXT,
    online INTEGER DEFAULT 0, issue TEXT, scanned TEXT
);
CREATE TABLE IF NOT EXISTS folder_files(
    folder TEXT REFERENCES folders(id) ON DELETE CASCADE,
    material TEXT REFERENCES materials(id) ON DELETE CASCADE,
    stamp TEXT NOT NULL, PRIMARY KEY(folder,material)
);
CREATE INDEX IF NOT EXISTS by_material ON folder_files(material);
CREATE TABLE IF NOT EXISTS managed(
    material TEXT PRIMARY KEY REFERENCES materials(id) ON DELETE CASCADE
);
CREATE VIEW IF NOT EXISTS available AS
    SELECT m.* FROM materials m WHERE NOT EXISTS(
        SELECT 1 FROM managed WHERE material=m.id
    ) OR EXISTS(
        SELECT 1 FROM folder_files l JOIN folders s ON s.id=l.folder
        WHERE l.material=m.id AND s.online=1
    );
CREATE TABLE IF NOT EXISTS categories(
    id TEXT PRIMARY KEY, original TEXT NOT NULL, custom TEXT
);
CREATE TABLE IF NOT EXISTS assignments(
    material TEXT PRIMARY KEY REFERENCES materials(id) ON DELETE CASCADE,
    fragment INTEGER NOT NULL REFERENCES fragments(id) ON DELETE CASCADE,
    category TEXT REFERENCES categories(id), confidence REAL NOT NULL, revision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS import_queue(
    id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL
);
"""


def default_db():
    root = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share"))
    return root / "Memora" / "library.sqlite3"


class Library:
    def __init__(self, path=None):
        path = Path(path or default_db())
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(fragments)")}
        if "section" not in cols:
            self.db.execute("ALTER TABLE fragments ADD COLUMN section TEXT")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def add_note(self, text, title=None):
        return self._save_note(text, title, None)

    def edit_note(self, material_id, text, title=None):
        if not isinstance(material_id, str) or not material_id:
            raise InputError("note_missing")
        return self._save_note(text, title, material_id)

    def _save_note(self, text, title, edit_id):
        if not text.strip() or "\0" in text:
            raise InputError("invalid_note")
        title = (title or "").strip() or text.strip().splitlines()[0][:80]
        return self._publish(title, "note", [(None, text)], [], note=text, edit_id=edit_id)

    def add_file(self, path, title=None, encoding=None):
        path = Path(path).resolve(strict=True)
        kind = detect_kind(path)
        pages, codec, empty = extract(path, encoding)
        return self._publish((title or "").strip() or path.stem, kind,
                             pages, empty, path=str(path), encoding=codec)

    def _publish(self, title, kind, pages, empty, path=None, encoding=None, note=None,
                 edit_id=None, source=None, vectors=None, job=None, guard=None, moved=None):
        status = "needs_ocr" if len(empty) == len(pages) else "partial" if empty else "ready"
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            if guard:
                guard()
            if job is not None and not db.execute(
                    "DELETE FROM import_queue WHERE id=?", (job,)).rowcount:
                raise InputError("cancelled")
            if source and not db.execute("SELECT 1 FROM folders WHERE id=?", (source[0],)).fetchone():
                raise InputError("cancelled")
            path_key = os.path.normcase(path) if path else None
            if edit_id is not None:
                row = db.execute("SELECT id FROM materials WHERE id=? AND kind='note'",
                                 (edit_id,)).fetchone()
                if not row:
                    raise InputError("note_missing")
            else:
                row = db.execute("SELECT id FROM materials WHERE path_key=?", (path_key,)).fetchone()
                if not row and source and moved:
                    row = db.execute("""SELECT m.id FROM materials m JOIN managed a ON a.material=m.id
                        JOIN folder_files l ON l.material=m.id
                        WHERE m.id=? AND l.folder=? AND l.stamp=? AND
                        (SELECT COUNT(*) FROM folder_files WHERE material=m.id)=1""",
                        (moved, *source)).fetchone()
            key = row["id"] if row else uuid4().hex
            db.execute("""
                INSERT INTO materials(id,title,kind,path,path_key,note,encoding,status,empty_pages)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET title=excluded.title, note=excluded.note, encoding=excluded.encoding,
                    status=excluded.status, empty_pages=excluded.empty_pages,
                    path=excluded.path,path_key=excluded.path_key,kind=excluded.kind
            """, (key, title, kind, path, path_key, note, encoding, status, json.dumps(empty)))
            if source:
                if not row:
                    db.execute("INSERT INTO managed VALUES (?)", (key,))
                db.execute("INSERT OR REPLACE INTO folder_files VALUES (?,?,?)",
                           (source[0], key, source[1]))
            elif path:
                db.execute("DELETE FROM managed WHERE material=?", (key,))
            db.execute("DELETE FROM fragments WHERE material_id=?", (key,))
            ordinal = 0
            for unit in pages:
                if len(unit) == 2:
                    page, text = unit
                    section = None
                else:
                    page, section, text = unit
                lex_title = normalize(f"{title} {section}" if section else title)
                for start, stop, body in chunks(text):
                    fid = db.execute("""
                        INSERT INTO fragments(material_id,ordinal,page,section,start,stop,body)
                        VALUES (?,?,?,?,?,?,?)
                    """, (key, ordinal, page, section, start, stop, body)).lastrowid
                    db.execute("INSERT INTO lex(rowid,title,body) VALUES(?,?,?)",
                               (fid, lex_title, normalize(body)))
                    if vectors:
                        from .semantic import store_windows
                        model, dim, values, windows = vectors
                        db.execute("INSERT INTO embeddings VALUES (?,?,?,?)",
                                   (model, fid, dim, values[ordinal]))
                        store_windows(db, model, [(fid, windows[ordinal])])
                    ordinal += 1
        return dict(id=key, title=title, kind=kind, status=status, fragments=ordinal,
                    empty_pages=empty, encoding=encoding)

    def delete(self, material_id):
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM folder_files WHERE material=?", (material_id,)).fetchone():
                raise InputError("folder_managed")
            return db.execute("DELETE FROM materials WHERE id=?", (material_id,)).rowcount == 1

    def fragment(self, fragment_id):
        row = self.db.execute("SELECT * FROM fragments WHERE id=?", (fragment_id,)).fetchone()
        return dict(row) if row else None

    def material(self, material_id):
        row = self.db.execute("""
            SELECT id,title,kind,path,note,encoding,status,empty_pages,created_at
            FROM available WHERE id=?
        """, (material_id,)).fetchone()
        return dict(row, empty_pages=json.loads(row["empty_pages"])) if row else None

    def candidates(self, query, limit=50):
        """Rank fragments before grouping. None streams all lexical matches."""
        expression = match_expression(query)
        if not expression:
            return
        if limit is not None and limit < 1:
            raise InputError("invalid_limit")
        yield from self.db.execute("""
            SELECT m.id, m.title, m.kind, m.status, f.id AS fragment_id,
                   f.page, f.section, f.body AS excerpt, lex.rank AS score
            FROM lex JOIN fragments f ON f.id=lex.rowid
                     JOIN available m ON m.id=f.material_id
            WHERE lex MATCH ? AND rank MATCH 'bm25(2.0,1.0)'
            ORDER BY lex.rank, f.id LIMIT ?
        """, (expression, -1 if limit is None else limit))

    def search(self, query, limit=5):
        return self.group(self.candidates(query, limit=None), limit)

    @staticmethod
    def group(rows, limit):
        if not 1 <= limit <= 100:
            raise InputError("invalid_limit")
        results = {}
        for row in rows:
            key = row["id"]
            if key not in results:
                if len(results) >= limit:
                    continue
                results[key] = dict(row, other_pages=[])
            hit = results[key]
            if row["page"] and row["page"] != hit["page"] and row["page"] not in hit["other_pages"]:
                hit["other_pages"].append(row["page"])
        return list(results.values())
