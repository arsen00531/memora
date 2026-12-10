"""Evaluate the development queries only, against a fresh temporary library."""
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter

import pypdf

from memora.core import Library

ROOT = Path(__file__).resolve().parent


def read(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def populate(lib):
    ids = {}
    folder = ROOT / "materials"
    for note in read(folder / "notes.jsonl"):
        result = lib.add_note(note["text"], note["title"])
        ids[result["id"]] = note["id"]
    for path in sorted(folder.iterdir()):
        if path.suffix not in (".pdf", ".txt"):
            continue
        key, title = path.stem.split(" ", 1)
        result = lib.add_file(path, title)
        assert result["status"] == "ready", key
        ids[result["id"]] = key
    assert len(set(ids.values())) == len(ids) == 100
    return ids


def evaluate():
    queries = read(ROOT / "dev.jsonl")
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "library.db"
        start = perf_counter()
        with Library(path) as lib:
            ids = populate(lib)
            count = lib.db.execute("SELECT count(*) FROM fragments").fetchone()[0]
        elapsed = perf_counter() - start
        with Library(path) as lib:
            result = measure(lib.search, queries, ids)
        return dict(python=sys.version.split()[0], sqlite=sqlite3.sqlite_version,
                    pypdf=pypdf.__version__, materials=len(ids), fragments=count,
                    import_seconds=round(elapsed, 3), db_bytes=path.stat().st_size,
                    **result)


def measure(search, queries, ids):
    groups = defaultdict(list)
    pages, negatives, details = [], [], []
    for q in queries:
        hits = search(q["query"])
        ranked = [(ids[h["id"]], h["page"]) for h in hits]
        rank, page_ok = None, None
        if q["expected"]:
            expected = q["expected"][0]
            rank = next((i for i, (key, _) in enumerate(ranked, 1)
                         if key == expected["id"]), 0)
            groups[q["type"]].append(rank)
            groups["all"].append(rank)
            if expected["page"] is not None:
                page_ok = rank == 1 and ranked[0][1] == expected["page"]
                pages.append(page_ok)
        else:
            negatives.append(bool(hits))
        details.append(dict(qid=q["qid"], rank=rank, page_ok=page_ok, hits=ranked))
    timings = []
    for _ in range(5):
        for q in queries:
            start = perf_counter()
            search(q["query"])
            timings.append((perf_counter() - start) * 1000)
    metrics = {}
    for group, ranks in groups.items():
        metrics[group] = dict(n=len(ranks), hits=sum(map(bool, ranks)),
                              hit5=round(sum(map(bool, ranks))/len(ranks), 4),
                              mrr5=round(sum(1/r for r in ranks if r)/len(ranks), 4))
    return dict(median_ms=round(median(timings), 3),
                p95_ms=round(quantiles(timings, n=100, method="inclusive")[94], 3),
                metrics=metrics, pdf_top1=[sum(pages), len(pages)],
                negatives_with_hits=[sum(negatives), len(negatives)], details=details)


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2))
