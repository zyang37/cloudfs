"""Rank background reads using a session's recent foreground requests."""

from __future__ import annotations

from collections import deque
from sys import float_info

HISTORY = 256
DECAY = 0.5 ** (1 / 32)
Key = tuple[str, str]


def _pair(value: object) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and all(isinstance(part, str) for part in value)
    )


class Learned:
    """Estimate the time saved per request after a command displays a directory."""

    def __init__(self) -> None:
        self.context: Key | None = None
        self.transitions: deque[tuple[Key, Key]] = deque(maxlen=HISTORY)
        self.timings: deque[tuple[Key, float]] = deque(maxlen=HISTORY)

    def observe(self, read: Key | None, context: Key | None) -> None:
        """Associate the first foreground read with the last directory shown."""

        if self.context and read:
            self.transitions.append((self.context, read))
        if context:
            self.context = context

    def scores(self) -> dict[Key, float]:
        """Rank by add-one demand counts times mean seconds per call. A common
        probability denominator and latency scale do not affect the order."""
        counts = {}
        weight = 1.0
        for context, target in reversed(self.transitions):
            if context == self.context:
                counts[target] = counts.get(target, 0.0) + weight
                weight *= DECAY

        times = {}
        for target, seconds in self.timings:
            total, n = times.get(target, (0.0, 0))
            times[target] = total + seconds, n + 1
        typical = sum(t for _, t in self.timings) / len(self.timings) if times else 1.0
        scores = {target: count + 1 for target, count in counts.items()}
        for target, (total, n) in times.items():
            scores[target] = scores.get(target, 1.0) * (total / n) / typical
        return scores

    def dump(self) -> dict:
        return {
            "context": self.context,
            "transitions": list(self.transitions),
            "timings": list(self.timings),
        }

    @classmethod
    def load(cls, state: object) -> Learned:
        model = cls()
        if not isinstance(state, dict):
            return model
        if _pair(context := state.get("context")):
            model.context = tuple(context)
        transitions = state.get("transitions")
        if isinstance(transitions, list):
            for entry in transitions[-HISTORY:]:
                if (
                    isinstance(entry, (list, tuple))
                    and len(entry) == 2
                    and all(_pair(p) for p in entry)
                ):
                    model.transitions.append((tuple(entry[0]), tuple(entry[1])))
        timings = state.get("timings")
        if isinstance(timings, list):
            for entry in timings[-HISTORY:]:
                if (
                    isinstance(entry, (list, tuple))
                    and len(entry) == 2
                    and _pair(entry[0])
                ):
                    seconds = entry[1]
                    if (
                        isinstance(seconds, (int, float))
                        and 0 < seconds <= float_info.max
                    ):
                        model.timings.append((tuple(entry[0]), seconds))
        return model
