"""One local library and one lazily loaded model per desktop process."""
import argparse
import json
import logging
import sys
import threading
from pathlib import Path

from .core import Library, InputError
from .background import Background
from .organization import initialize, rename


class Worker:
    def __init__(self, library):
        self.lib = library
        initialize(library.db)
        self.retrieval = None
        self.encoder = None
        self.lock = threading.Lock()
        self.background = Background(library, self.get_encoder)

    def get_encoder(self):
        with self.lock:
            if self.encoder is None:
                try:
                    from .semantic import Encoder
                    self.encoder = Encoder("small-int8")
                except (ImportError, OSError):
                    return None
            return self.encoder

    def dispatch(self, op, args):
        if op in ("status", "connect", "disconnect", "rescan", "enqueue", "cancel", "dismiss"):
            return self.background.command(op, args)
        if op == "rename_category":
            return rename(self.lib.db, args["id"], args["name"])
        if op == "related":
            model = self.get_encoder()
            if not model:
                return dict(hits=[], warning="model_unavailable")
            from .organization import related
            return related(self.lib, model, args["id"])
        if op in ("list", "recent"):
            return [dict(row) for row in self.lib.db.execute("""
                SELECT a.id,title,kind,status,created_at,
                  x.category AS category_id, COALESCE(c.custom,c.original) AS category,
                  x.confidence AS confidence,
                  EXISTS(SELECT 1 FROM folder_files WHERE material=a.id) AS linked,
                  (SELECT MIN(id) FROM fragments WHERE material_id=a.id) AS version,
                  (SELECT substr(body,1,160) FROM fragments
                   WHERE material_id=a.id ORDER BY ordinal LIMIT 1) AS excerpt
                FROM available a LEFT JOIN assignments x ON x.material=a.id
                LEFT JOIN categories c ON c.id=x.category ORDER BY created_at DESC,
                (SELECT rowid FROM materials WHERE id=a.id) DESC LIMIT ?
            """, (5 if op == "recent" else -1,))]
        if op == "import":
            result = self.lib.add_file(args["path"])
            self.background.wake.set()
            return result
        if op == "note":
            result = self.lib.add_note(args["text"], args.get("title"))
            self.background.wake.set()
            return result
        if op == "edit":
            result = self.lib.edit_note(args["id"], args["text"], args.get("title"))
            self.background.wake.set()
            return result
        if op == "delete":
            return self.lib.delete(args["id"])
        if op in ("material", "source"):
            item = self.lib.material(args["id"])
            if not item:
                raise FileNotFoundError()
            if op == "source":
                if item["kind"] != "pdf":
                    raise InputError("unsupported_format")
                return item["path"]
            path = item.pop("path")
            if item["kind"] == "txt":
                item["note"] = Path(path).read_text(encoding=item["encoding"])
            return item
        if op == "search":
            query = args["query"]
            mode = args.get("mode", "semantic")
            if mode != "fts5":
                if self.retrieval is None:
                    encoder = self.get_encoder()
                    if not encoder:
                        return dict(mode="fts5", warning="model_unavailable",
                                    hits=self.lib.search(query))
                    from .semantic import Retrieval
                    self.retrieval = Retrieval(self.lib, encoder)
                return dict(mode=mode, hits=self.retrieval.search(query, mode))
            return dict(mode=mode, hits=self.lib.search(query))
        raise InputError("invalid_operation")

    def reply(self, line):
        response = {"v": 1, "id": None}
        try:
            request = json.loads(line)
            response["id"] = request["id"]
            if request["v"] != 1:
                raise InputError("invalid_version")
            response["result"] = self.dispatch(request["op"], request["args"])
        except InputError as exc:
            response["error"] = str(exc)
        except Exception as exc:
            response["error"] = type(exc).__name__
        return json.dumps(response, ensure_ascii=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path)
    options = parser.parse_args()
    logging.disable(logging.CRITICAL)
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    with Library(options.db) as library:
        worker = Worker(library)
        worker.background.start()
        try:
            for line in sys.stdin:
                print(worker.reply(line), flush=True)
        finally:
            worker.background.close()
