"""Stage 2 contract. A single index belongs to one model revision and dimension."""
from collections.abc import Iterable, Sequence
from typing import Protocol

Vector = Sequence[float]
Entry = tuple[int, Vector]


class VectorIndex(Protocol):
    def upsert(self, entries: Iterable[Entry]) -> None:
        """Add or replace normalized vectors keyed by fragment ID."""
        ...

    def delete(self, fragment_ids: Iterable[int]) -> None: ...

    def rebuild(self, entries: Iterable[Entry]) -> None: ...

    def search(self, query: Vector, limit: int = 50) -> list[tuple[int, float]]:
        """Return fragment IDs and dot products, best first."""
        ...
