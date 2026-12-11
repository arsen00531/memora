"""Paired position experiment with the exact INT8 windows used by production."""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from benchmark.evaluate import ROOT, populate, read
from benchmark.long_documents import CASES, build_files, quality
from benchmark.semantic import offline
from memora.core import Library
from memora.semantic import Retrieval
from memora.worker import Worker


FACTS = [(fact, query) for _, _, fact, query in CASES] + [
    ("Насос перестал всасывать воздух после замены растрескавшегося шланга.",
     "Что заменили, чтобы насос больше не захватывал воздух?"),
    ("Трещину в плитке заметили при боковом освещении янтарной лампой.",
     "Каким светом обнаружили повреждение плитки?"),
    ("Образцы песка запечатали воском перед перевозкой через ручей.",
     "Чем загерметизировали пробы песка для переправы?"),
    ("На исследовательском плоту закрепили балласт под кормовой скамьёй.",
     "Где разместили груз для устойчивости плота?"),
]
FILLER = ("Испытательная лаборатория регистрировала последовательность электромеханических "
          "переключений. Ответственный проверял воспроизводимость промежуточных показаний "
          "измерительного преобразователя.")


def window_matrix(worker):
    """Keep stored vectors for short fragments, observe Encoder's actual long windows."""
    engine = worker.retrieval
    encoder = worker.encoder
    buckets = []
    starts = []
    offsets = {}
    for fid, original in zip(engine.index.ids, engine.index.matrix):
        body = worker.lib.fragment(int(fid))["body"]
        starts.append(len(buckets))
        encoding = encoder.tokenizer.encode("passage: " + body)
        if len(encoding.ids) <= 512:
            buckets.append(original)
            continue
        windows = []
        batch = encoder._batch

        def capture(ids):
            vectors = batch(ids)
            windows.extend(vectors)
            return vectors

        with patch.object(encoder, "_batch", capture):
            pooled = encoder.encode([body])[0]
        if len(windows) < 2 or not np.allclose(pooled, original, atol=1e-6):
            raise RuntimeError("Stored embedding and observed window pooling differ")
        buckets.extend(windows)
        offsets[int(fid)] = encoding.offsets
    return np.stack(buckets), np.asarray(starts), offsets


def max_search(fragment_ids, matrix, starts):

    def search(vector, limit=50):
        best = np.maximum.reduceat(matrix @ vector, starts)
        order = np.argsort(-best, kind="stable")[:limit]
        return [(int(fragment_ids[i]), float(best[i])) for i in order]

    return search

def window_index(worker):
    matrix, starts, offsets = window_matrix(worker)
    return max_search(worker.retrieval.index.ids, matrix, starts), offsets, len(matrix)


def dev_metrics(worker, ids):
    hits = pdf = negatives = 0
    reciprocal = 0.
    ranks = {}
    for q in read(ROOT / "dev.jsonl"):
        rows = worker.dispatch("search", {"query": q["query"]})["hits"]
        if not q["expected"]:
            negatives += bool(rows)
            continue
        target = q["expected"][0]
        rank = next((i for i, row in enumerate(rows, 1) if ids[row["id"]] == target["id"]), 0)
        hits += bool(rank)
        reciprocal += 1/rank if rank else 0
        pdf += bool(target["page"] and rank == 1 and rows[0]["page"] == target["page"])
        ranks[q["qid"]] = rank
    return dict(hit5=hits, mrr5=round(reciprocal/len(ranks), 4), pdf_top1=pdf,
                negative_with_hits=negatives, ranks=ranks)


def paired_results(worker, targets, offsets):
    rows = []
    for mid, (fact, query) in zip(targets, FACTS):
        fragments = worker.lib.db.execute(
            "SELECT id,body FROM fragments WHERE material_id=?", (mid,)).fetchall()
        if len(fragments) != 1 or fragments[0]["id"] not in offsets:
            raise RuntimeError("Expected one multi-window fragment per target")
        fid, body = fragments[0]
        start = len("passage: ") + body.index(fact)
        first_token = next(i for i, (a, b) in enumerate(offsets[fid]) if a <= start < b)
        hits = worker.dispatch("search", {"query": query})["hits"]
        rank = next((i for i, row in enumerate(hits, 1)
                     if row["id"] == mid and fact in row["excerpt"]), 0)
        rows.append(dict(query=query, fact=fact, first_token=first_token, rank=rank))
    return rows


def compare(worker, ids, collect_cases):
    worker.dispatch("search", {"query": "проверка"})
    search, offsets, vectors = window_index(worker)

    def measure():
        return dict(dev=dev_metrics(worker, ids), cases=collect_cases(offsets))

    mean = measure()
    with patch.object(worker.retrieval.index, "search", search):
        maximum = measure()
    return dict(fragments=len(worker.retrieval.index.ids), window_vectors=vectors,
                mean=mean, maximum=maximum)


def run():
    sys.addaudithook(offline)
    with TemporaryDirectory() as tmp, Library(Path(tmp)/"positions.db") as lib:
        ids = populate(lib)
        worker = Worker(lib)
        worker.retrieval = Retrieval(lib, worker.get_encoder(), window_search=False)
        targets = []
        report = {}
        for name, pos in (("start", 0), ("middle", 9), ("end", 17)):
            for i, (fact, _) in enumerate(FACTS):
                sentences = [FILLER] * 17
                sentences.insert(pos, fact)
                body = " ".join(sentences)
                if name == "start":
                    mid = lib.add_note(body, f"Протокол {i+1}")["id"]
                    targets.append(mid)
                    ids[mid] = f"probe-{i+1}"
                else:
                    lib.edit_note(targets[i], body, f"Протокол {i+1}")
            report[name] = compare(worker, ids, lambda offsets: paired_results(worker, targets, offsets))
        for mid in targets:
            lib.delete(mid)
            del ids[mid]
        long_ids = {kind: lib.add_file(path)["id"] for kind, path in build_files(Path(tmp)).items()}
        ids.update({mid: f"long-{kind}" for kind, mid in long_ids.items()})
        report["original_long_files"] = compare(worker, ids, lambda _: quality(worker, long_ids, "semantic"))
        return dict(model=worker.encoder.key, scenarios=report)


if __name__ == "__main__":
    report = run()
    (ROOT/"window-positions-v1.json").write_text(json.dumps(report, ensure_ascii=False, indent=2)
                                                + "\n", encoding="utf-8")
    for name, scenario in report["scenarios"].items():
        for mode in ("mean", "maximum"):
            result = scenario[mode]
            metric = "supported" if name == "original_long_files" else "rank"
            print(name, mode, sum(bool(row[metric]) for row in result["cases"]), result["dev"]["hit5"])
