"""Run one model per process, with Python network connections forbidden."""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import psutil

from benchmark.evaluate import ROOT, measure, populate, read
from memora.core import Library
from memora.semantic import Encoder, Retrieval


def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise RuntimeError("network disabled")


def run(name):
    sys.addaudithook(offline)
    queries = read(ROOT / "dev.jsonl")
    start = perf_counter()
    encoder = Encoder(name)
    report = dict(model=encoder.key, load_s=round(perf_counter()-start, 3))
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "bench.db"
        with Library(path) as lib:
            ids = populate(lib)
            engine = Retrieval(lib, encoder)
            start = perf_counter()
            report["fragments"] = engine.sync()
            report["index_s"] = round(perf_counter()-start, 3)
            report["max_passage_tokens"] = encoder.max_tokens
        report["db_bytes"] = path.stat().st_size
        with Library(path) as lib:
            start = perf_counter()
            engine = Retrieval(lib, encoder)
            if engine.sync() != 0:
                raise RuntimeError("unexpected reindex")
            report["restore_ms"] = round((perf_counter()-start)*1000, 3)
            for mode in ("semantic", "hybrid"):
                report[mode] = measure(lambda q: engine.search(q, mode), queries, ids)
    report["peak_mib"] = round(psutil.Process().memory_info().peak_wset/2**20, 1)
    return report


if __name__ == "__main__":
    result = run(sys.argv[1])
    filename = ROOT / f"e5-{sys.argv[1]}-dev.json"
    filename.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    for mode in ("semantic", "hybrid"):
        result[mode].pop("details")
    print(result, flush=True)
