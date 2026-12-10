import argparse
import json
import logging
import sqlite3
import sys
from pathlib import Path

from .core import InputError, Library


def search(lib, query, mode, model):
    if mode == "fts5":
        return {"mode": mode, "hits": lib.search(query)}
    try:
        from .semantic import Encoder, Retrieval
        encoder = Encoder(model)
    except (ImportError, OSError):
        return {"mode": "fts5", "warning": "model_unavailable", "hits": lib.search(query)}
    hits = Retrieval(lib, encoder).search(query, mode)
    return {"mode": mode, "model": model, "hits": hits}


def main():
    parser = argparse.ArgumentParser(prog="python -m memora")
    parser.add_argument("--db", type=Path)
    commands = parser.add_subparsers(dest="op", required=True)
    note = commands.add_parser("note")
    note.add_argument("--title")
    add = commands.add_parser("import")
    add.add_argument("path", type=Path)
    add.add_argument("--encoding", choices=["utf-8-sig", "cp1251"])
    find = commands.add_parser("search")
    find.add_argument("--mode", choices=["fts5", "semantic", "hybrid"], default="semantic")
    find.add_argument("--model", choices=["small", "base", "small-int8", "base-int8"],
                      default="small-int8")
    commands.add_parser("delete").add_argument("id")
    commands.add_parser("fragment").add_argument("id", type=int)
    commands.add_parser("material").add_argument("id")
    args = parser.parse_args()
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    sys.stdin.reconfigure(encoding="utf-8-sig")
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        with Library(args.db) as lib:
            match args.op:
                case "note":
                    result = lib.add_note(sys.stdin.read(), args.title)
                case "import":
                    result = lib.add_file(args.path, encoding=args.encoding)
                case "search":
                    result = search(lib, sys.stdin.read(), args.mode, args.model)
                case "delete":
                    result = {"deleted": lib.delete(args.id)}
                case "fragment":
                    result = lib.fragment(args.id)
                case "material":
                    result = lib.material(args.id)
    except (InputError, OSError, sqlite3.Error) as exc:
        code = str(exc) if isinstance(exc, InputError) else type(exc).__name__
        print(json.dumps({"error": code}))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
