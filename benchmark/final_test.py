"""Frozen v0.5.1 final evaluation on benchmark/test.jsonl (one process per model)."""
import json
import platform
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import psutil
import pypdf

from benchmark.evaluate import ROOT, measure, populate, read
from benchmark.semantic import offline
from memora.core import Library
from memora.semantic import WINDOW_REVISION, Encoder, Retrieval


def morphology_check():
    """Separate check required by benchmark/README.md: елка vs Ёлка, граф vs графы."""
    with TemporaryDirectory() as tmp, Library(Path(tmp) / "morph.db") as lib:
        lib.add_note("Ёлка графы", "Проверка")
        fts = {q: bool(lib.search(q)) for q in ("Ёлка", "елка", "графы", "граф")}
    return fts


def run_fts5():
    queries = read(ROOT / "test.jsonl")
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "library.db"
        start = perf_counter()
        with Library(path) as lib:
            ids = populate(lib)
            count = lib.db.execute("SELECT count(*) FROM fragments").fetchone()[0]
        elapsed = perf_counter() - start
        with Library(path) as lib:
            result = measure(lib.search, queries, ids)
        return dict(
            split="test",
            python=sys.version.split()[0],
            platform=platform.platform(),
            sqlite=sqlite3.sqlite_version,
            pypdf=pypdf.__version__,
            materials=len(ids),
            fragments=count,
            import_seconds=round(elapsed, 3),
            db_bytes=path.stat().st_size,
            morphology=morphology_check(),
            **result,
        )


def run_e5(name):
    sys.addaudithook(offline)
    queries = read(ROOT / "test.jsonl")
    start = perf_counter()
    encoder = Encoder(name)
    report = dict(
        split="test",
        model=encoder.key,
        window_revision=WINDOW_REVISION,
        python=sys.version.split()[0],
        platform=platform.platform(),
        load_s=round(perf_counter() - start, 3),
    )
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "bench.db"
        with Library(path) as lib:
            ids = populate(lib)
            engine = Retrieval(lib, encoder)
            start = perf_counter()
            report["fragments"] = engine.sync()
            report["index_s"] = round(perf_counter() - start, 3)
            report["max_passage_tokens"] = encoder.max_tokens
        report["db_bytes"] = path.stat().st_size
        with Library(path) as lib:
            start = perf_counter()
            engine = Retrieval(lib, encoder)
            if engine.sync() != 0:
                raise RuntimeError("unexpected reindex")
            report["restore_ms"] = round((perf_counter() - start) * 1000, 3)
            for mode in ("semantic", "hybrid"):
                report[mode] = measure(lambda q: engine.search(q, mode), queries, ids)
    report["peak_mib"] = round(psutil.Process().memory_info().peak_wset / 2**20, 1)
    return report


if __name__ == "__main__":
    target = sys.argv[1]
    if target == "fts5":
        result = run_fts5()
        filename = ROOT / "fts5-test.json"
        filename.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result.pop("details")
        print("fts5:", result, flush=True)
    else:
        result = run_e5(target)
        filename = ROOT / f"e5-{target}-test.json"
        filename.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for mode in ("semantic", "hybrid"):
            result[mode].pop("details")
        print(f"{target}:", result, flush=True)
