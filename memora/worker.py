"""One local library and one lazily loaded model per desktop process."""
import argparse
import json
import logging
import sys
from pathlib import Path

from .core import Library, InputError


class Worker:
    def __init__(self, library):
        self.lib = library
        self.retrieval = None

    def dispatch(self, op, args):
        if op == "list":
            return [dict(row) for row in self.lib.db.execute("""
                SELECT id,title,kind,status,created_at,
                  (SELECT substr(body,1,160) FROM fragments
                   WHERE material_id=materials.id ORDER BY ordinal LIMIT 1) AS excerpt
                FROM materials ORDER BY created_at DESC,rowid DESC
            """)]
        if op == "import":
            return self.lib.add_file(args["path"])
        if op == "note":
            return self.lib.add_note(args["text"], args.get("title"))
        if op == "edit":
            return self.lib.edit_note(args["id"], args["text"], args.get("title"))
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
                    try:
                        from .semantic import Encoder, Retrieval
                        self.retrieval = Retrieval(self.lib, Encoder("small-int8"))
                    except (ImportError, OSError):
                        return dict(mode="fts5", warning="model_unavailable",
                                    hits=self.lib.search(query))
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
        for line in sys.stdin:
            print(worker.reply(line), flush=True)
