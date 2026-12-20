"""Single hybrid prediction engine with a four-step recovery state machine.

The same analysis pipeline is used at every level. Levels are state, not
separate prediction algorithms. This code cannot guarantee lottery outcomes.
"""
from __future__ import annotations

import json
import math
import random
import statistics
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

BIG = "BIG"
SMALL = "SMALL"
LEVEL_LIMIT = 4
HISTORY_LIMIT = 120


def _digit(row: Any) -> Optional[int]:
    if not isinstance(row, dict):
        return None
    value = row.get("number", row.get("result", row.get("openNumber")))
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return int(digits[-1]) if digits else None


def _issue(row: Any) -> Optional[str]:
    if not isinstance(row, dict):
        return None
    value = row.get("issueNumber", row.get("issue", row.get("period")))
    return str(value) if value is not None else None


def _side(number: int) -> str:
    return BIG if number >= 5 else SMALL


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _safe_mean(values: Sequence[float], default: float = 0.0) -> float:
    return statistics.fmean(values) if values else default


def _entropy(counts: Counter) -> float:
    total = sum(counts.values())
    if total <= 0:
        return 0.0
    return -sum((n / total) * math.log2(n / total) for n in counts.values() if n)


def _normalise(values: dict[str, float]) -> dict[str, float]:
    total = sum(max(0.0, value) for value in values.values())
    if total <= 0:
        return {key: 0.5 for key in values}
    return {key: max(0.0, value) / total for key, value in values.items()}


@dataclass
class Prediction:
    issue: str
    side: str
    digit: int
    level: int
    confidence: float
    score_big: float
    score_small: float
    analysis: dict[str, Any]
    created_at: str


@dataclass
class CycleState:
    level: int = 1
    wins: int = 0
    losses: int = 0
    cycles_completed: int = 0
    last_issue: Optional[str] = None
    last_prediction: Optional[dict[str, Any]] = None
    stopped_after_level_four: bool = False


class HybridEngine:
    """One analysis engine; four attempts are managed by one shared state."""

    def __init__(self, state_path: Optional[str] = None, seed: Optional[int] = None):
        self.rng = random.Random(seed)
        self.state_path = Path(state_path) if state_path else None
        self.state = CycleState()
        self.metrics = Counter()
        self.outcomes: list[dict[str, Any]] = []
        self._load_state()

    @property
    def level(self) -> int:
        return self.state.level

    def _load_state(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.state = CycleState(**raw.get("state", {}))
            self.metrics.update(raw.get("metrics", {}))
            self.outcomes = list(raw.get("outcomes", []))[-500:]
        except (OSError, ValueError, TypeError):
            self.metrics["state_load_errors"] += 1

    def _save_state(self) -> None:
        if not self.state_path:
            return
        payload = {
            "state": asdict(self.state),
            "metrics": dict(self.metrics),
            "outcomes": self.outcomes[-500:],
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self.state_path)
        except OSError:
            self.metrics["state_save_errors"] += 1

    def reset_cycle(self) -> None:
        self.state.level = 1
        self.state.stopped_after_level_four = False
        self.state.last_prediction = None
        self._save_state()

    def _clean_history(self, rows: Iterable[Any]) -> list[int]:
        result: list[int] = []
        seen_issues: set[str] = set()
        for row in rows:
            issue = _issue(row)
            if issue and issue in seen_issues:
                continue
            if issue:
                seen_issues.add(issue)
            number = _digit(row)
            if number is not None and 0 <= number <= 9:
                result.append(number)
            if len(result) >= HISTORY_LIMIT:
                break
        return result

    def _recency_scores(self, numbers: Sequence[int]) -> dict[str, float]:
        scores = {BIG: 0.0, SMALL: 0.0}
        weight_sum = 0.0
        for index, number in enumerate(numbers[:60]):
            weight = 0.965 ** index
            scores[_side(number)] += weight
            weight_sum += weight
        if not weight_sum:
            return {BIG: 0.5, SMALL: 0.5}
        return {key: value / weight_sum for key, value in scores.items()}

    def _frequency_scores(self, numbers: Sequence[int]) -> dict[str, float]:
        counts = Counter(_side(number) for number in numbers[:80])
        # Beta-style smoothing avoids claiming certainty on short samples.
        big = (counts[BIG] + 2.0) / (len(numbers[:80]) + 4.0)
        return {BIG: big, SMALL: 1.0 - big}

    def _transition_scores(self, numbers: Sequence[int]) -> dict[str, float]:
        transitions = {BIG: Counter(), SMALL: Counter()}
        for older, newer in zip(numbers[1:], numbers[:-1]):
            transitions[_side(older)][_side(newer)] += 1
        previous = _side(numbers[0]) if numbers else None
        if previous is None:
            return {BIG: 0.5, SMALL: 0.5}
        counts = transitions[previous]
        total = sum(counts.values())
        return {
            BIG: (counts[BIG] + 1.0) / (total + 2.0),
            SMALL: (counts[SMALL] + 1.0) / (total + 2.0),
        }

    def _streak_scores(self, numbers: Sequence[int]) -> dict[str, float]:
        if not numbers:
            return {BIG: 0.5, SMALL: 0.5}
        current = _side(numbers[0])
        streak = 0
        for number in numbers:
            if _side(number) != current:
                break
            streak += 1
        # A streak is a weak feature, not a rule that assumes reversal.
        strength = min(streak, 5) / 25.0
        return {
            current: 0.5 + strength,
            (SMALL if current == BIG else BIG): 0.5 - strength,
        }

    def _digit_scores(self, numbers: Sequence[int], preferred_side: str) -> dict[int, float]:
        allowed = range(5, 10) if preferred_side == BIG else range(0, 5)
        counts = Counter(number for number in numbers[:100] if number in allowed)
        total = sum(counts.values())
        return {
            number: (counts[number] + 1.0) / (total + len(list(allowed)))
            for number in allowed
        }

    def _volatility(self, numbers: Sequence[int]) -> float:
        if len(numbers) < 2:
            return 0.0
        changes = sum(_side(a) != _side(b) for a, b in zip(numbers, numbers[1:]))
        return changes / (len(numbers) - 1)

    def _analysis(self, numbers: Sequence[int]) -> dict[str, Any]:
        if not numbers:
            raise ValueError("No valid settled digits in API history")
        recency = self._recency_scores(numbers)
        frequency = self._frequency_scores(numbers)
        transition = self._transition_scores(numbers)
        streak = self._streak_scores(numbers)
        # Same weighted formula is deliberately used for every recovery level.
        combined = {
            side: (
                0.35 * recency[side]
                + 0.30 * frequency[side]
                + 0.25 * transition[side]
                + 0.10 * streak[side]
            )
            for side in (BIG, SMALL)
        }
        normalised = _normalise(combined)
        ordered = sorted(normalised.items(), key=lambda item: item[1], reverse=True)
        confidence = abs(ordered[0][1] - ordered[1][1])
        recent = numbers[:20]
        counts = Counter(_side(number) for number in recent)
        return {
            "sample_size": len(numbers),
            "recent_digits": list(recent[:10]),
            "big_frequency": round(frequency[BIG], 4),
            "small_frequency": round(frequency[SMALL], 4),
            "recency_big": round(recency[BIG], 4),
            "recency_small": round(recency[SMALL], 4),
            "transition_big": round(transition[BIG], 4),
            "transition_small": round(transition[SMALL], 4),
            "streak_big": round(streak[BIG], 4),
            "streak_small": round(streak[SMALL], 4),
            "volatility": round(self._volatility(numbers), 4),
            "entropy": round(_entropy(counts), 4),
            "score_big": round(normalised[BIG], 6),
            "score_small": round(normalised[SMALL], 6),
            "confidence_gap": round(confidence, 6),
        }

    def predict(self, rows: Sequence[Any], issue: str) -> Prediction:
        if self.state.stopped_after_level_four:
            self.reset_cycle()
        if not issue:
            raise ValueError("A target issue is required")
        if str(issue) == self.state.last_issue:
            raise ValueError("Duplicate issue: prediction already processed")
        numbers = self._clean_history(rows)
        report = self._analysis(numbers)
        side = BIG if report["score_big"] >= report["score_small"] else SMALL
        digit_scores = self._digit_scores(numbers, side)
        # Select the most supported digit; randomise only exact score ties.
        best_score = max(digit_scores.values())
        tied = [number for number, score in digit_scores.items() if score == best_score]
        digit = self.rng.choice(tied)
        prediction = Prediction(
            issue=str(issue),
            side=side,
            digit=digit,
            level=self.state.level,
            confidence=report["confidence_gap"],
            score_big=report["score_big"],
            score_small=report["score_small"],
            analysis=report,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        self.state.last_issue = str(issue)
        self.state.last_prediction = asdict(prediction)
        self.metrics["predictions"] += 1
        self.metrics[f"level_{self.state.level}_predictions"] += 1
        self._save_state()
        return prediction

    def resolve(self, won: bool, issue: Optional[str] = None) -> dict[str, Any]:
        prediction = self.state.last_prediction
        if not prediction:
            raise ValueError("There is no pending hybrid prediction to resolve")
        if issue is not None and str(issue) != str(prediction["issue"]):
            raise ValueError("Result issue does not match the pending prediction")
        level_used = int(prediction["level"])
        record = {
            "issue": prediction["issue"],
            "level": level_used,
            "won": bool(won),
            "predicted_side": prediction["side"],
            "resolved_at": datetime.now(timezone.utc).isoformat(),
        }
        self.outcomes.append(record)
        self.outcomes = self.outcomes[-500:]
        self.state.last_prediction = None
        if won:
            self.state.wins += 1
            self.state.cycles_completed += 1
            self.state.level = 1
            self.state.stopped_after_level_four = False
            outcome = "WIN_RESET_LEVEL_1"
        else:
            self.state.losses += 1
            if level_used >= LEVEL_LIMIT:
                self.state.level = 1
                self.state.stopped_after_level_four = True
                outcome = "LEVEL_4_LOSS_CYCLE_CLOSED"
            else:
                self.state.level = level_used + 1
                outcome = f"LOSS_ADVANCE_LEVEL_{self.state.level}"
        self.metrics["wins" if won else "losses"] += 1
        self.metrics[f"level_{level_used}_{'wins' if won else 'losses'}"] += 1
        self._save_state()
        return {
            "outcome": outcome,
            "level_used": level_used,
            "next_level": self.state.level,
            "cycle_closed": self.state.stopped_after_level_four,
            "record": record,
        }


    def abandon_pending(self) -> None:
        """Clear an unresolved in-memory prediction after a process restart.

        The recovery level is retained; the caller must fetch fresh API history
        and create a new prediction for a new issue.
        """
        if self.state.last_prediction:
            self.metrics["pending_abandoned_on_restart"] += 1
            self.state.last_prediction = None
            self._save_state()

    def report(self) -> dict[str, Any]:
        total = self.state.wins + self.state.losses
        return {
            "level": self.state.level,
            "wins": self.state.wins,
            "losses": self.state.losses,
            "win_rate": round(self.state.wins / total, 4) if total else None,
            "cycles_completed": self.state.cycles_completed,
            "metrics": dict(self.metrics),
            "recent_outcomes": self.outcomes[-20:],
        }

    def force_reset(self) -> None:
        self.state = CycleState()
        self._save_state()

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "engine": "single-hybrid-four-level",
            "level": self.state.level,
            "pending": bool(self.state.last_prediction),
            "history_limit": HISTORY_LIMIT,
            "analysis_features": [
                "recency_weighting", "frequency_smoothing", "markov_transition",
                "streak_context", "volatility", "entropy", "digit_frequency",
            ],
        }
