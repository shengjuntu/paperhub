from __future__ import annotations
from typing import Iterable, Protocol
from confgrab.model import PaperRecord

class ConferenceAdapter(Protocol):
    venue: str
    source: str

    def iter_papers(self, year: int) -> Iterable[PaperRecord]:
        ...

