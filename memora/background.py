"""Persistent manual imports and conservative polling of explicitly selected roots."""
import os
import threading
from pathlib import Path
from uuid import uuid4

from .content import InputError, SUPPORTED_EXTENSIONS, chunks, detect_kind, embedding_text, extract
from .core import Library


def identity(path):
    stat = path.stat()
    return f"{stat.st_dev}:{stat.st_ino}"


def stamp(path):
    stat = path.stat()
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"


def snapshot(root, expected, check):
    """A failed or partial walk must never be treated as an empty directory."""
    if identity(root) != expected:
        raise OSError("root_changed")
    files = {}
    pending = [root]
    while pending:
        check()
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                check()
                path = Path(entry.path)
                if entry.is_symlink() or path.is_junction():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif path.suffix.lower() in SUPPORTED_EXTENSIONS and entry.is_file(follow_symlinks=False):
                    files[os.path.normcase(str(path))] = (path, stamp(path))
    if identity(root) != expected:
        raise OSError("root_changed")
    return files


def unlink(db, folder, keys):
    for key in keys:
        db.execute("DELETE FROM folder_files WHERE folder=? AND material=?", (folder, key))
        db.execute("""DELETE FROM materials WHERE id=? AND id IN (SELECT material FROM managed)
                      AND NOT EXISTS(SELECT 1 FROM folder_files WHERE material=?)""", (key, key))


class Background:
    def __init__(self, library, encoder):
        self.lib = library
        self.encoder = encoder
        self.prototypes = None
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.current = None
        self.errors = []
        self.revision = 0
        self.total = 0
        self.scanning = False
        self.thread = threading.Thread(target=self.loop, daemon=True)
        with library.db as db:
            db.execute("UPDATE folders SET online=0 WHERE online=1")
            self.total = db.execute("SELECT COUNT(*) FROM import_queue").fetchone()[0]

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        self.thread.join(timeout=3)

    def check(self):
        if self.stop.is_set():
            raise InputError("cancelled")

    def command(self, op, args):
        db = self.lib.db
        if op == "status":
            folders = [dict(r) for r in db.execute("""
                SELECT s.id,s.path,s.online,s.issue,s.scanned,
                (SELECT COUNT(*) FROM folder_files WHERE folder=s.id) AS count
                FROM folders s ORDER BY s.rowid""")]
            pending = db.execute("SELECT COUNT(*) FROM import_queue").fetchone()[0]
            return dict(folders=folders, pending=pending, total=self.total,
                        current=self.current, errors=self.errors[:], revision=self.revision,
                        scanning=self.scanning)
        if op == "enqueue":
            paths = args["paths"]
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM import_queue").fetchone():
                    self.total = 0
                db.executemany("INSERT INTO import_queue(path) VALUES(?)", [(p,) for p in paths])
                self.total += len(paths)
            self.wake.set()
        elif op == "cancel":
            with db:
                db.execute("DELETE FROM import_queue")
            self.total = 0
            self.current = None
        elif op == "dismiss":
            self.errors = []
        elif op == "connect":
            root = Path(args["path"]).resolve(strict=True)
            if not root.is_dir() or root.parent == root:
                raise InputError("invalid_folder")
            with db:
                db.execute("""INSERT OR IGNORE INTO folders(id,path,path_key,identity)
                              VALUES(?,?,?,?)""",
                           (uuid4().hex, str(root), os.path.normcase(str(root)), identity(root)))
            self.wake.set()
        elif op == "disconnect":
            folder = args["id"]
            with db:
                db.execute("BEGIN IMMEDIATE")
                keys = [r[0] for r in db.execute(
                    "SELECT material FROM folder_files WHERE folder=?", (folder,))]
                unlink(db, folder, keys)
                db.execute("DELETE FROM folders WHERE id=?", (folder,))
            self.revision += 1
        elif op == "rescan":
            self.wake.set()
        else:
            raise InputError("invalid_operation")
        return True

    def prepare(self, lib, path, check, source=None, job=None, moved=None):
        check()
        before = stamp(path)
        if source and before != source[1]:
            raise OSError("changing")
        kind = detect_kind(path)
        pages, codec, empty = extract(path)
        check()
        model = self.encoder()
        vectors = None
        if model:
            from .semantic import Retrieval, encode_for_index
            Retrieval(lib, model)  # Ensure the vector table exists before publication.
            bodies = [
                embedding_text(body, section)
                for _, section, text in pages
                for _, _, body in chunks(text)
            ]
            values = []
            windows = []
            for start in range(0, len(bodies), 8):
                check()
                means, blobs = encode_for_index(model, bodies[start:start+8])
                values.extend(v.tobytes() for v in means)
                windows.extend(blobs)
            vectors = model.key, model.dim, values, windows
        check()
        if before != stamp(path):
            raise OSError("changing")
        return_value = lib._publish(path.stem, kind, pages, empty,
                     path=str(path), encoding=codec, source=source, job=job,
                     vectors=vectors, guard=check, moved=moved)
        self.revision += 1
        return return_value["id"]

    def manual(self, lib):
        db = lib.db
        while row := db.execute("SELECT * FROM import_queue ORDER BY id LIMIT 1").fetchone():
            self.check()
            path = Path(row["path"])
            job = row["id"]
            self.current = path.name

            def active():
                self.check()
                if not db.execute("SELECT 1 FROM import_queue WHERE id=?", (job,)).fetchone():
                    raise InputError("cancelled")
            try:
                self.prepare(lib, path.resolve(strict=True), active, job=job)
            except Exception as exc:
                if self.stop.is_set():
                    return
                with db:
                    if db.execute("DELETE FROM import_queue WHERE id=?", (job,)).rowcount:
                        code = str(exc) if isinstance(exc, InputError) else type(exc).__name__
                        self.errors = (self.errors + [dict(name=path.name, code=code)])[-30:]
            finally:
                self.current = None

    def scan(self, lib, folder):
        db = lib.db
        fid, root = folder["id"], Path(folder["path"])

        def active():
            self.check()
            if not db.execute("SELECT 1 FROM folders WHERE id=?", (fid,)).fetchone():
                raise InputError("cancelled")

        def walk():
            return snapshot(root, folder["identity"], self.check)

        def state(online, issue):
            with db:
                changed = db.execute("""UPDATE folders SET online=?,issue=?,scanned=CURRENT_TIMESTAMP
                    WHERE id=? AND (online!=? OR issue IS NOT ? OR scanned IS NULL)""",
                                     (online, issue, fid, online, issue)).rowcount
            if changed:
                self.revision += 1

        try:
            active()
            current = walk()
            old = {r["path_key"]: r for r in db.execute("""
                SELECT m.id,m.path_key,l.stamp FROM folder_files l
                JOIN materials m ON m.id=l.material WHERE folder=?""", (fid,))}
            changed = [(key, path, sig) for key, (path, sig) in current.items()
                       if key not in old or old[key]["stamp"] != sig]
            missing = old.keys() - current.keys()
            if changed or missing:
                if self.stop.wait(0.45):
                    return
                confirmed = walk()
                if missing and confirmed != current:
                    raise OSError("unstable")
            if not old and not folder["online"]:
                # Publish each finished document during a first import of a large root.
                state(1, None)
            failures = []
            previous = {}
            for key in missing:
                previous.setdefault(old[key]["stamp"], []).append(key)
            for number, (key, path, sig) in enumerate(changed, 1):
                active()
                self.manual(lib)
                if confirmed.get(key) != (path, sig):
                    continue
                self.current = f"{number}/{len(changed)} · {path.name}"
                try:
                    matches = previous.get(sig, [])
                    move = matches[0] if len(matches) == 1 and matches[0] in missing else None
                    moved = old[move]["id"] if move else None
                    new_id = self.prepare(lib, path, active, source=(fid, sig), moved=moved)
                    if move and new_id == moved:
                        missing.remove(move)
                except InputError as exc:
                    if str(exc) == "cancelled":
                        return
                    failures.append(path.name)
                except FileNotFoundError:
                    # The next complete scan will resolve a rename during extraction.
                    return
                finally:
                    self.current = None
            if missing:
                active()
                if walk() != current:
                    raise OSError("unstable")
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    unlink(db, fid, [old[k]["id"] for k in missing])
                self.revision += 1
            state(1, " · ".join(failures[:3]) or None)
        except OSError:
            state(0, "offline")
        except InputError as exc:
            if str(exc) != "cancelled":
                raise

    def loop(self):
        with Library(self.lib.path) as lib:
            while not self.stop.is_set():
                self.wake.clear()
                try:
                    self.manual(lib)
                    for folder in lib.db.execute("SELECT * FROM folders").fetchall():
                        self.scanning = True
                        self.scan(lib, folder)
                    self.scanning = False
                    from .organization import analyze
                    for _ in analyze(lib, self):
                        self.revision += 1
                        if self.wake.is_set():
                            break
                except Exception as exc:
                    if not self.stop.is_set():
                        self.errors = [dict(name="Memora", code=type(exc).__name__)]
                finally:
                    self.scanning = False
                    self.current = None
                self.wake.wait(8)
