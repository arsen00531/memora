"""Transfer check with competing sources and measured SQLite and ranking costs."""
import json
import platform
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from benchmark.evaluate import ROOT, populate
from benchmark.semantic import offline
from benchmark.window_positions import dev_metrics, max_search, window_matrix
from memora.core import Library
from memora.semantic import Retrieval
from memora.worker import Worker


def fixtures(lib, ids):
    data = json.loads((ROOT/"window-transfer-cases.json").read_text(encoding="utf-8"))
    cases = []
    for i, group in enumerate(data["groups"]):
        for j, (title, fact, query) in enumerate(group["cases"]):
            # Rotate procedural paragraphs, interleave the technical appendix,
            # and put the answer at a different sentence boundary for each sibling.
            shift = (i+j) % len(data["context"])
            context = data["context"][shift:] + data["context"][:shift]
            appendix = data["appendix"][j:] + data["appendix"][:j]
            body = [group["background"]]
            for paragraph, technical in zip(context, appendix):
                body.extend([technical, paragraph])
            body.extend(context[len(appendix):])
            body.insert([1, 4, 7][(j+i) % 3], fact)
            mid = lib.add_note(" ".join(body), title)["id"]
            key = f"group{i+1}-{j+1}"
            ids[mid] = key
            cases.append(dict(id=key, mid=mid, group=i, query=query, fact=fact))
    return cases


def db_cost(lib, path, fids, vectors, starts):
    # Keep mean embeddings for classification/recommendations. Store only long
    # fragment windows in an additional table in a private copy of the real DB.
    with closing(sqlite3.connect(path)) as copy:
        lib.db.backup(copy)
        logical_size = lambda: (copy.execute("PRAGMA page_size").fetchone()[0] *
                                copy.execute("PRAGMA page_count").fetchone()[0])
        before = logical_size()
        start = perf_counter()
        copy.execute("""CREATE TABLE search_windows(fragment INTEGER, ordinal INTEGER,
                     vector BLOB NOT NULL, PRIMARY KEY(fragment,ordinal)) WITHOUT ROWID""")
        for fid, lo, hi in zip(fids, starts, [*starts[1:], len(vectors)]):
            if hi-lo > 1:
                copy.executemany("INSERT INTO search_windows VALUES(?,?,?)",
                                 [(int(fid), j, vec.tobytes()) for j, vec in enumerate(vectors[lo:hi])])
        copy.commit()
        seconds = perf_counter()-start
        rows, payload = copy.execute("SELECT COUNT(*),SUM(length(vector)) FROM search_windows").fetchone()
        return dict(before_bytes=before, after_bytes=logical_size(), rows=rows,
                    payload_bytes=payload, write_s=round(seconds, 4))


def quality(worker, ids, cases):
    results = []
    for case in cases:
        hits = worker.dispatch("search", {"query": case["query"]})["hits"]
        keys = [ids[h["id"]] for h in hits]
        rank = keys.index(case["id"])+1 if case["id"] in keys else 0
        supported = bool(rank and case["fact"] in hits[rank-1]["excerpt"])
        siblings = {c["id"] for c in cases if c["group"] == case["group"] and c != case}
        results.append(dict(id=case["id"], hits=keys, rank=rank, supported=supported,
                            sibling_first=keys[0] in siblings))
    return dict(hit5=sum(bool(r["rank"]) for r in results), supported5=sum(r["supported"] for r in results),
                supported1=sum(r["rank"] == 1 and r["supported"] for r in results),
                sibling_first=sum(r["sibling_first"] for r in results), results=results)


def latency(samples):
    return dict(n=len(samples), median_ms=round(median(samples), 4),
                p95_ms=round(quantiles(samples, n=100, method="inclusive")[94], 4))


def evaluate(integrated=False):
    sys.addaudithook(offline)
    with TemporaryDirectory() as tmp, Library(Path(tmp)/"transfer.db") as lib:
        ids = populate(lib)
        cases = fixtures(lib, ids)
        worker = Worker(lib)
        worker.retrieval = Retrieval(lib, worker.get_encoder(), window_search=False)
        worker.dispatch("search", {"query": "проверка"})
        if integrated:
            baseline = quality(worker, ids, cases)
            before = lib.db.execute("PRAGMA page_count").fetchone()[0]
            worker.retrieval = None
            start = perf_counter()
            worker.dispatch("search", {"query": "проверка"})
            upgrade_s = perf_counter()-start
            result = quality(worker, ids, cases)
            dev = dev_metrics(worker, ids)
            historical = json.loads((ROOT/"window-transfer-v1.json").read_text(encoding="utf-8"))
            if baseline["results"] != historical["mean"]["results"]:
                raise RuntimeError("Mean-index baseline changed")
            if result["results"] != historical["maximum"]["results"] or dev != historical["maximum"]["dev"]:
                raise RuntimeError("Integrated index differs from window reference")
            after = lib.db.execute("PRAGMA page_count").fetchone()[0]
            page_size = lib.db.execute("PRAGMA page_size").fetchone()[0]
            checked, long_rows = lib.db.execute(
                "SELECT count(*),count(windows) FROM search_window_cache").fetchone()
            return dict(model=worker.encoder.key, documents=len(ids), fragments=checked,
                        long_fragments=long_rows, db_before_bytes=before*page_size,
                        db_after_bytes=after*page_size, first_search_upgrade_s=round(upgrade_s, 3),
                        quality=result, dev=dev)
        index = worker.retrieval.index
        start = perf_counter()
        matrix, starts, offsets = window_matrix(worker)
        build_s = perf_counter()-start
        fact_windows = {}
        for c in cases:
            matches = [fid for fid, body in lib.db.execute(
                "SELECT id,body FROM fragments WHERE material_id=?", (c["mid"],)) if c["fact"] in body]
            if not matches:
                raise ValueError(f"Missing evidence for {c['id']}")
            fact_windows[c["id"]] = [fid in offsets for fid in matches]
        if not any(any(v) for v in fact_windows.values()):
            raise RuntimeError("No fact in a multi-window fragment")
        methods = {"mean": index.search, "maximum": max_search(index.ids, matrix, starts)}
        report = dict(model=worker.encoder.key, python=platform.python_version(), platform=platform.platform(),
                      documents=len(ids), fragments=len(index.ids), long_fragments=len(offsets),
                      fact_in_long_fragments=fact_windows, vectors=len(matrix),
                      mean_array_bytes=index.matrix.nbytes+index.ids.nbytes,
                      maximum_array_bytes=matrix.nbytes+starts.nbytes+index.ids.nbytes,
                      prototype_build_s=round(build_s, 3),
                      db=db_cost(lib, Path(tmp)/"size.db", index.ids, matrix, starts))
        for name, search in methods.items():
            with patch.object(index, "search", search):
                report[name] = quality(worker, ids, cases)
                report[name]["dev"] = dev_metrics(worker, ids)
        queries = [c["query"] for c in cases]
        vectors = [worker.encoder.encode([q], query=True)[0] for q in queries]
        samples = {k: {"total": [], "rank": []} for k in methods}
        for repeat in range(6):
            order = list(methods) if repeat % 2 == 0 else list(reversed(methods))
            for name in order:
                with patch.object(index, "search", methods[name]):
                    for query, vector in zip(queries, vectors):
                        start = perf_counter()
                        worker.dispatch("search", {"query": query})
                        samples[name]["total"].append((perf_counter()-start)*1000)
                        start = perf_counter()
                        methods[name](vector)
                        samples[name]["rank"].append((perf_counter()-start)*1000)
        report["latency"] = {name: {metric: latency(times) for metric, times in series.items()}
                             for name, series in samples.items()}
        return report


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--integrated", action="store_true")
    integrated = parser.parse_args().integrated
    report = evaluate(integrated)
    output = "window-transfer-integrated.json" if integrated else "window-transfer-v1.json"
    (ROOT/output).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(output)
