"""Darwin source identity environment shared with the historical runner."""

import hashlib
from collections import defaultdict

from darwin_memo import MemoryEntry, Outcome, Task


def holdout_split(candidates: list[dict], holdout: float = 0.2):
    """Per-document 80/20 split of high-score entries.

    Low-score (score<4) entries always go to memory as potential
    poison. Every document keeps at least one memory entry.
    """
    by_doc: dict[str, list[dict]] = defaultdict(list)
    for c in candidates:
        by_doc[str(c["docid"])].append(c)

    memory: list[dict] = []
    probes: list[tuple[str, str]] = []  # (instruction, docid)
    for docid, entries in by_doc.items():
        high = [e for e in entries if e["score"] >= 4]
        low = [e for e in entries if e["score"] < 4]
        n_probe = max(1, int(len(high) * holdout)) if len(high) > 1 else 0
        if n_probe and len(high) >= 2:
            # keep at least one high entry in memory per doc
            n_probe = min(n_probe, len(high) - 1)
            for e in high[:n_probe]:
                probes.append((e["instruction"], docid))
            memory.extend(high[n_probe:])
        else:
            memory.extend(high)
        memory.extend(low)
    return memory, probes


class SourceGroundingEnv:
    """Environment: held-out questions verified by source-document identity.

    A probe question's correct answer lives in a known document. The
    memory answer (the deciding entry's text) is credited when that
    entry's source matches the probe's expected document, penalized when
    it routes elsewhere. Identity match = measurement, not grading.
    """

    resource_scale = 1.0

    def __init__(self, probes, store, per_cycle: int = 50, seed: int = 7):
        self.probes = probes
        self.store = store
        self.per_cycle = per_cycle
        self.seed = seed
        self.routing = {"match": 0, "mismatch": 0, "unresolved": 0}
        self.per_entry = defaultdict(lambda: {"match": 0, "mismatch": 0})
        self._answer_map: dict[str, MemoryEntry] = {}

    def _rebuild_map(self) -> None:
        self._answer_map = {}
        for e in self.store.alive():
            key = hashlib.sha256(e.answer.encode("utf-8")).hexdigest()
            self._answer_map[key] = None if key in self._answer_map else e

    def tasks(self, cycle: int) -> list[Task]:
        self._rebuild_map()
        if not self.probes:
            return []
        tasks = []
        start = (cycle * self.per_cycle) % len(self.probes)
        for i in range(self.per_cycle):
            q, docid = self.probes[(start + i) % len(self.probes)]
            tasks.append(Task(prompt=q, context={"expected_docid": docid}))
        return tasks

    def verify(self, task: Task, answer_text: str) -> Outcome:
        if not answer_text.strip():
            self.routing["unresolved"] += 1
            return Outcome(0.0, "silent")
        key = hashlib.sha256(answer_text.encode("utf-8")).hexdigest()
        entry = self._answer_map.get(key)
        if entry is None:
            self.routing["unresolved"] += 1
            return Outcome(0.0, "no-entry")
        hit = task.context["expected_docid"] in entry.sources
        label = "match" if hit else "mismatch"
        self.routing[label] += 1
        self.per_entry[entry.id][label] += 1
        return Outcome(
            1.0 if hit else -0.5,
            "src-match" if hit else "src-mismatch",
        )
