"""Exploratory check on synthetic materials only. Never reads held-out queries."""
from pathlib import Path
from tempfile import TemporaryDirectory

from .evaluate import ROOT, populate, read
from memora.core import Library
from memora.organization import analyze
from memora.worker import Worker


def evaluate():
    labels = {row["id"]: row["topic"] for row in read(ROOT / "sources.jsonl") if "topic" in row}
    with TemporaryDirectory() as folder, Library(Path(folder) / "topics.db") as lib:
        ids = populate(lib)
        worker = Worker(lib)
        if not worker.get_encoder():
            raise RuntimeError("Local E5 Small INT8 required")
        list(analyze(lib, worker.background))
        assigned = linked = same = 0
        for item in worker.dispatch("list", {}):
            assigned += bool(item["category_id"])
            hits = worker.dispatch("related", {"id": item["id"]})["hits"]
            linked += bool(hits)
            same += any(labels[ids[h["id"]]] == labels[ids[item["id"]]] for h in hits)
        return dict(total=len(ids), assigned=assigned, linked=linked, same_topic_at_3=same)


if __name__ == "__main__":
    print(evaluate())
