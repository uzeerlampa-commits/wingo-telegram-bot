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

# ---------------------------------------------------------------------------
# REAL ENGINE VALIDATION, HISTORY DIAGNOSTICS, AND OFFLINE BACKTESTING
# These utilities inspect the same prediction pipeline. They do not introduce
# a different algorithm at Levels 2, 3, or 4.
# ---------------------------------------------------------------------------

@dataclass
class HistoryDiagnostics:
    """Descriptive checks for an API history snapshot."""

    valid_rows: int
    invalid_rows: int
    duplicate_issues: int
    missing_issues: int
    newest_issue: Optional[str]
    oldest_issue: Optional[str]
    digit_counts: dict[int, int]
    side_counts: dict[str, int]
    side_switches: int
    volatility: float
    entropy: float
    warnings: list[str]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BacktestTrade:
    """One chronological, out-of-sample backtest observation."""

    issue: str
    predicted_side: str
    actual_side: str
    predicted_digit: int
    actual_digit: int
    correct_side: bool
    correct_digit: bool
    sample_size: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class HybridHistoryTools:
    """Read-only helpers for validating and describing settled API history."""

    @staticmethod
    def inspect(rows: Sequence[Any]) -> HistoryDiagnostics:
        valid: list[tuple[Optional[str], int]] = []
        invalid = 0
        duplicate = 0
        missing = 0
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                invalid += 1
                continue
            issue = _issue(row)
            if issue is None:
                missing += 1
            elif issue in seen:
                duplicate += 1
                continue
            else:
                seen.add(issue)
            digit = _digit(row)
            if digit is None or digit < 0 or digit > 9:
                invalid += 1
                continue
            valid.append((issue, digit))
        digits = [item[1] for item in valid]
        sides = [_side(value) for value in digits]
        switches = sum(a != b for a, b in zip(sides, sides[1:]))
        side_counts = Counter(sides)
        warnings: list[str] = []
        if len(valid) < 20:
            warnings.append("History contains fewer than 20 valid settled rows.")
        if invalid:
            warnings.append(f"{invalid} rows have invalid result digits or row shapes.")
        if duplicate:
            warnings.append(f"{duplicate} duplicate issue rows were ignored.")
        if missing:
            warnings.append(f"{missing} rows do not contain an issue identifier.")
        if len(side_counts) < 2 and digits:
            warnings.append("All valid rows currently belong to one side; this is descriptive only.")
        return HistoryDiagnostics(
            valid_rows=len(valid),
            invalid_rows=invalid,
            duplicate_issues=duplicate,
            missing_issues=missing,
            newest_issue=valid[0][0] if valid else None,
            oldest_issue=valid[-1][0] if valid else None,
            digit_counts=dict(Counter(digits)),
            side_counts=dict(side_counts),
            side_switches=switches,
            volatility=round(switches / max(1, len(sides) - 1), 6),
            entropy=round(_entropy(side_counts), 6),
            warnings=warnings,
        )

    @staticmethod
    def validate_issue_order(rows: Sequence[Any]) -> dict[str, Any]:
        """Check numeric issue ordering without changing or sorting API rows."""
        issues = [_issue(row) for row in rows if isinstance(row, dict)]
        present = [value for value in issues if value is not None]
        numeric = [int(value) for value in present if value.isdigit()]
        numeric_only = len(numeric) == len(present)
        descending = all(a >= b for a, b in zip(numeric, numeric[1:])) if numeric_only else None
        duplicates = len(present) - len(set(present))
        return {
            "rows": len(rows),
            "issues_found": len(present),
            "numeric_issues": numeric_only,
            "newest_first": descending,
            "duplicate_issue_count": duplicates,
            "safe_to_use": bool(present) and duplicates == 0,
        }

    @staticmethod
    def rolling_side_rates(numbers: Sequence[int], windows: Sequence[int] = (5, 10, 20, 50)) -> dict[str, Any]:
        """Return descriptive rates for several recent windows."""
        output: dict[str, Any] = {}
        for window in windows:
            if window <= 0:
                continue
            sample = list(numbers[:window])
            big = sum(1 for number in sample if _side(number) == BIG)
            total = len(sample)
            output[str(window)] = {
                "sample_size": total,
                "big_rate": round(big / total, 6) if total else None,
                "small_rate": round((total - big) / total, 6) if total else None,
            }
        return output

    @staticmethod
    def digit_distribution(numbers: Sequence[int]) -> dict[str, Any]:
        """Describe digit distribution with smoothed relative frequencies."""
        counts = Counter(number for number in numbers if 0 <= number <= 9)
        total = sum(counts.values())
        denominator = total + 10
        return {
            "sample_size": total,
            "counts": {str(number): counts[number] for number in range(10)},
            "smoothed_rates": {
                str(number): round((counts[number] + 1) / denominator, 6)
                for number in range(10)
            },
        }

    @staticmethod
    def longest_runs(numbers: Sequence[int]) -> dict[str, Any]:
        """Find the longest BIG and SMALL runs in the supplied sequence."""
        result = {BIG: 0, SMALL: 0}
        current_side: Optional[str] = None
        current_length = 0
        for number in numbers:
            side = _side(number)
            if side == current_side:
                current_length += 1
            else:
                current_side = side
                current_length = 1
            result[side] = max(result[side], current_length)
        return result

    @staticmethod
    def gap_since_side(numbers: Sequence[int]) -> dict[str, Optional[int]]:
        """Count observations since the most recent appearance of each side."""
        output: dict[str, Optional[int]] = {}
        for side in (BIG, SMALL):
            try:
                output[side] = next(
                    index for index, number in enumerate(numbers) if _side(number) == side
                )
            except StopIteration:
                output[side] = None
        return output

    @staticmethod
    def transition_matrix(numbers: Sequence[int]) -> dict[str, dict[str, int]]:
        """Return the observed first-order transition counts."""
        matrix = {
            BIG: {BIG: 0, SMALL: 0},
            SMALL: {BIG: 0, SMALL: 0},
        }
        for previous, current in zip(numbers[1:], numbers[:-1]):
            matrix[_side(previous)][_side(current)] += 1
        return matrix

    @staticmethod
    def confidence_label(gap: float) -> str:
        """Use cautious descriptive labels; never describe a prediction as certain."""
        value = _clamp(float(gap))
        if value < 0.05:
            return "very_low_separation"
        if value < 0.15:
            return "low_separation"
        if value < 0.30:
            return "moderate_separation"
        return "high_separation_not_a_win_probability"

    @staticmethod
    def compare_windows(numbers: Sequence[int]) -> dict[str, Any]:
        """Compare the same descriptive side rate over short and long windows."""
        windows = (5, 10, 20, 40, 80)
        rates = HybridHistoryTools.rolling_side_rates(numbers, windows)
        available = [
            (int(key), value["big_rate"])
            for key, value in rates.items()
            if value["big_rate"] is not None
        ]
        drift = None
        if len(available) >= 2:
            drift = round(available[0][1] - available[-1][1], 6)
        return {"windows": rates, "short_minus_long_big_rate": drift}

    @staticmethod
    def result_consistency(rows: Sequence[Any]) -> dict[str, Any]:
        """Check whether rows expose the fields expected by the live adapter."""
        field_counts = Counter()
        valid = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key in ("number", "result", "openNumber"):
                if key in row and row[key] is not None:
                    field_counts[key] += 1
                    break
            else:
                continue
            if _digit(row) is not None:
                valid += 1
        return {
            "rows": len(rows),
            "recognized_result_fields": dict(field_counts),
            "valid_digit_rows": valid,
            "valid_ratio": round(valid / len(rows), 6) if rows else 0.0,
        }


class HybridBacktester:
    """Chronological evaluation using only history available before each row.

    Backtesting is descriptive and is not a promise about future performance.
    Each test point uses a fresh engine with the exact same weighted formula.
    """

    def __init__(self, minimum_history: int = 20, maximum_points: int = 300):
        self.minimum_history = max(5, int(minimum_history))
        self.maximum_points = max(1, int(maximum_points))

    def run(self, rows: Sequence[Any]) -> dict[str, Any]:
        clean_rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            issue = _issue(row)
            digit = _digit(row)
            if issue is None or digit is None or issue in seen:
                continue
            seen.add(issue)
            clean_rows.append(row)
        # API is newest-first. Reverse it to evaluate strictly forward in time.
        chronological = list(reversed(clean_rows))
        start = max(self.minimum_history, len(chronological) - self.maximum_points)
        trades: list[BacktestTrade] = []
        for index in range(start, len(chronological)):
            history = list(reversed(chronological[:index]))
            target = chronological[index]
            actual_digit = _digit(target)
            issue = _issue(target)
            if actual_digit is None or issue is None:
                continue
            engine = HybridEngine(seed=17)
            try:
                prediction = engine.predict(history, f"backtest-{issue}")
            except (ValueError, TypeError):
                continue
            actual_side = _side(actual_digit)
            trades.append(BacktestTrade(
                issue=issue,
                predicted_side=prediction.side,
                actual_side=actual_side,
                predicted_digit=prediction.digit,
                actual_digit=actual_digit,
                correct_side=prediction.side == actual_side,
                correct_digit=prediction.digit == actual_digit,
                sample_size=prediction.analysis["sample_size"],
            ))
        total = len(trades)
        side_wins = sum(item.correct_side for item in trades)
        digit_wins = sum(item.correct_digit for item in trades)
        return {
            "observations": total,
            "side_correct": side_wins,
            "side_accuracy": round(side_wins / total, 6) if total else None,
            "digit_correct": digit_wins,
            "digit_accuracy": round(digit_wins / total, 6) if total else None,
            "method": "same_hybrid_formula_all_levels",
            "chronological_out_of_sample": True,
            "warning": "Historical accuracy is not a guarantee of future outcomes.",
            "trades": [item.as_dict() for item in trades],
        }


class HybridEngineDiagnostics:
    """Diagnostics facade for the production real-prediction engine."""

    @staticmethod
    def inspect_engine(engine: HybridEngine) -> dict[str, Any]:
        report = engine.report()
        health = engine.health()
        return {
            "health": health,
            "report": report,
            "state_invariants": {
                "level_in_range": 1 <= engine.state.level <= LEVEL_LIMIT,
                "pending_issue_matches_last_issue": (
                    not engine.state.last_prediction
                    or str(engine.state.last_prediction.get("issue"))
                    == str(engine.state.last_issue)
                ),
                "pending_level_in_range": (
                    not engine.state.last_prediction
                    or 1 <= int(engine.state.last_prediction.get("level", 0)) <= LEVEL_LIMIT
                ),
                "cycle_closed_flag": bool(engine.state.stopped_after_level_four),
            },
        }

    @staticmethod
    def verify_cycle_transitions() -> dict[str, Any]:
        """Exercise every state transition without network access or real wagers."""
        rows = [
            {"issueNumber": str(900000000000 - index), "number": index % 10}
            for index in range(80)
        ]
        engine = HybridEngine(seed=7)
        observed: list[dict[str, Any]] = []
        for expected_level in range(1, LEVEL_LIMIT + 1):
            issue = f"dry-run-{expected_level}"
            prediction = engine.predict(rows, issue)
            if prediction.level != expected_level:
                raise AssertionError(
                    f"Expected level {expected_level}, got {prediction.level}"
                )
            result = engine.resolve(False, issue)
            observed.append(result)
        if not observed[-1]["cycle_closed"]:
            raise AssertionError("Level four loss did not close the cycle")
        next_prediction = engine.predict(rows, "dry-run-new-cycle")
        if next_prediction.level != 1:
            raise AssertionError("New cycle did not restart at Level one")
        win_result = engine.resolve(True, "dry-run-new-cycle")
        if win_result["next_level"] != 1:
            raise AssertionError("A win did not reset the engine to Level one")
        return {
            "ok": True,
            "transitions": observed,
            "new_cycle_level": next_prediction.level,
            "win_reset_level": win_result["next_level"],
        }

    @staticmethod
    def validate_prediction(prediction: Prediction) -> dict[str, Any]:
        errors: list[str] = []
        if prediction.side not in (BIG, SMALL):
            errors.append("side must be BIG or SMALL")
        if not 0 <= prediction.digit <= 9:
            errors.append("digit must be between zero and nine")
        if prediction.side in (BIG, SMALL):
            if (prediction.side == BIG) != (prediction.digit >= 5):
                errors.append("digit does not match predicted side")
        if not 1 <= prediction.level <= LEVEL_LIMIT:
            errors.append("level must be between one and four")
        if not prediction.issue:
            errors.append("issue must not be empty")
        if not 0.0 <= prediction.confidence <= 1.0:
            errors.append("confidence gap must be between zero and one")
        return {"ok": not errors, "errors": errors}

    @staticmethod
    def summarize_outcomes(outcomes: Sequence[dict[str, Any]]) -> dict[str, Any]:
        """Produce per-level descriptive results without mixing demo sessions."""
        levels: dict[str, dict[str, int]] = {
            str(level): {"wins": 0, "losses": 0, "total": 0}
            for level in range(1, LEVEL_LIMIT + 1)
        }
        for item in outcomes:
            level = str(item.get("level", ""))
            if level not in levels:
                continue
            bucket = levels[level]
            bucket["total"] += 1
            bucket["wins" if item.get("won") else "losses"] += 1
        for bucket in levels.values():
            bucket["win_rate"] = (
                round(bucket["wins"] / bucket["total"], 6)
                if bucket["total"] else None
            )
        return {"levels": levels, "total_outcomes": sum(v["total"] for v in levels.values())}

    @staticmethod
    def export_snapshot(engine: HybridEngine) -> dict[str, Any]:
        """Return a JSON-safe diagnostic snapshot without exposing secrets."""
        return {
            "engine": "single-hybrid-four-level",
            "level_limit": LEVEL_LIMIT,
            "history_limit": HISTORY_LIMIT,
            "state": asdict(engine.state),
            "metrics": dict(engine.metrics),
            "outcomes": engine.outcomes[-100:],
            "health": engine.health(),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }


def validate_history_payload(payload: Any) -> dict[str, Any]:
    """Validate the outer response shape before passing rows to the engine."""
    if not isinstance(payload, dict):
        return {"ok": False, "error": "API payload must be a JSON object", "rows": []}
    data = payload.get("data")
    if not isinstance(data, dict):
        return {"ok": False, "error": "API payload is missing the data object", "rows": []}
    rows = data.get("list", data.get("records", []))
    if not isinstance(rows, list):
        return {"ok": False, "error": "API history list is not an array", "rows": []}
    diagnostics = HybridHistoryTools.inspect(rows)
    if diagnostics.valid_rows == 0:
        return {
            "ok": False,
            "error": "API history contains no valid settled digits",
            "rows": [],
            "diagnostics": diagnostics.as_dict(),
        }
    return {
        "ok": True,
        "error": None,
        "rows": rows,
        "diagnostics": diagnostics.as_dict(),
    }


def explain_prediction(prediction: Prediction) -> dict[str, Any]:
    """Build a compact, user-safe explanation of the engine's selected side."""
    validation = HybridEngineDiagnostics.validate_prediction(prediction)
    analysis = prediction.analysis
    chosen = prediction.side
    other = SMALL if chosen == BIG else BIG
    return {
        "valid": validation["ok"],
        "validation_errors": validation["errors"],
        "issue": prediction.issue,
        "level": prediction.level,
        "side": chosen,
        "digit": prediction.digit,
        "score_for_side": analysis.get(f"score_{chosen.lower()}"),
        "score_for_other_side": analysis.get(f"score_{other.lower()}"),
        "confidence_label": HybridHistoryTools.confidence_label(prediction.confidence),
        "sample_size": analysis.get("sample_size", 0),
        "features": [
            "recency_weighting",
            "frequency_smoothing",
            "markov_transition",
            "streak_context",
            "volatility",
            "entropy",
            "digit_frequency",
        ],
        "warning": "Scores are heuristic comparisons, not calibrated probabilities.",
    }


def engine_configuration() -> dict[str, Any]:
    """Expose stable configuration values for support and deployment checks."""
    return {
        "engine_name": "single-hybrid-four-level",
        "level_limit": LEVEL_LIMIT,
        "history_limit": HISTORY_LIMIT,
        "same_formula_at_every_level": True,
        "side_threshold": 5,
        "weights": {
            "recency": 0.35,
            "frequency": 0.30,
            "transition": 0.25,
            "streak": 0.10,
        },
        "supports_persistent_state": True,
        "supports_offline_backtest": True,
        "supports_cycle_transition_self_test": True,
        "win_guarantee": False,
    }


def run_engine_self_check() -> dict[str, Any]:
    """Fast deterministic smoke test suitable for a deployment health check."""
    cycle = HybridEngineDiagnostics.verify_cycle_transitions()
    sample = [
        {"issueNumber": str(1000 - index), "number": (index * 7) % 10}
        for index in range(100)
    ]
    engine = HybridEngine(seed=123)
    prediction = engine.predict(sample, "self-check-issue")
    validation = HybridEngineDiagnostics.validate_prediction(prediction)
    if not validation["ok"]:
        raise AssertionError(validation["errors"])
    diagnostics = HybridHistoryTools.inspect(sample)
    if diagnostics.valid_rows != 100:
        raise AssertionError("History parser did not retain all sample rows")
    payload_check = validate_history_payload({"data": {"list": sample}})
    if not payload_check["ok"]:
        raise AssertionError(payload_check.get("error"))
    return {
        "ok": True,
        "cycle_test": cycle["ok"],
        "prediction_test": validation,
        "history_rows": diagnostics.valid_rows,
        "payload_test": payload_check["ok"],
        "configuration": engine_configuration(),
    }

class HybridPerformanceAudit:
    """Statistical audit helpers for completed REAL-engine observations.

    This class does not feed back into prediction selection. Its purpose is
    to make live performance measurable without changing the shared formula.
    """

    @staticmethod
    def streak_summary(outcomes: Sequence[dict[str, Any]]) -> dict[str, int]:
        current_win = 0
        current_loss = 0
        longest_win = 0
        longest_loss = 0
        for item in outcomes:
            won = bool(item.get("won"))
            if won:
                current_win += 1
                current_loss = 0
            else:
                current_loss += 1
                current_win = 0
            longest_win = max(longest_win, current_win)
            longest_loss = max(longest_loss, current_loss)
        return {
            "current_win_streak": current_win,
            "current_loss_streak": current_loss,
            "longest_win_streak": longest_win,
            "longest_loss_streak": longest_loss,
        }

    @staticmethod
    def level_distribution(outcomes: Sequence[dict[str, Any]]) -> dict[str, Any]:
        counts = Counter(int(item.get("level", 0)) for item in outcomes)
        total = sum(counts.values())
        return {
            "counts": {str(level): counts[level] for level in range(1, LEVEL_LIMIT + 1)},
            "shares": {
                str(level): round(counts[level] / total, 6) if total else None
                for level in range(1, LEVEL_LIMIT + 1)
            },
            "unknown_level_records": counts[0] + sum(
                count for level, count in counts.items()
                if level < 0 or level > LEVEL_LIMIT
            ),
        }

    @staticmethod
    def calibration_buckets(
        observations: Sequence[dict[str, Any]],
        bucket_size: int = 10,
    ) -> dict[str, Any]:
        """Summarize score gaps by decile-like buckets, not as true probabilities."""
        size = max(1, int(bucket_size))
        buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in observations:
            try:
                gap = _clamp(float(item.get("confidence", 0.0)))
            except (TypeError, ValueError):
                continue
            bucket_index = min(99, int(gap * 100 // size) * size)
            buckets[f"{bucket_index:02d}-{min(100, bucket_index + size):02d}"].append(item)
        result = {}
        for name, values in sorted(buckets.items()):
            total = len(values)
            wins_count = sum(bool(value.get("won")) for value in values)
            result[name] = {
                "count": total,
                "observed_win_fraction": round(wins_count / total, 6) if total else None,
            }
        return {
            "buckets": result,
            "warning": "Confidence gap is a score difference, not a calibrated probability.",
        }

    @staticmethod
    def issue_audit(outcomes: Sequence[dict[str, Any]]) -> dict[str, Any]:
        issues = [
            str(item.get("issue"))
            for item in outcomes
            if item.get("issue") is not None
        ]
        duplicates = len(issues) - len(set(issues))
        return {
            "records": len(issues),
            "unique_issues": len(set(issues)),
            "duplicate_issue_records": duplicates,
            "duplicate_free": duplicates == 0,
        }

    @staticmethod
    def full_audit(engine: HybridEngine) -> dict[str, Any]:
        outcomes = list(engine.outcomes)
        summary = HybridEngineDiagnostics.summarize_outcomes(outcomes)
        return {
            "engine": engine_configuration(),
            "performance": summary,
            "streaks": HybridPerformanceAudit.streak_summary(outcomes),
            "level_distribution": HybridPerformanceAudit.level_distribution(outcomes),
            "issue_integrity": HybridPerformanceAudit.issue_audit(outcomes),
            "state_integrity": HybridEngineDiagnostics.inspect_engine(engine)["state_invariants"],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "interpretation": (
                "Historical observations describe prior results only; they do not "
                "guarantee the next outcome or justify increasing a stake."
            ),
        }

    @staticmethod
    def compare_level_outcomes(
        outcomes: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compare outcomes by level while preserving the shared prediction method."""
        grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for item in outcomes:
            try:
                level = int(item.get("level", 0))
            except (TypeError, ValueError):
                continue
            if 1 <= level <= LEVEL_LIMIT:
                grouped[level].append(item)
        comparison = {}
        for level in range(1, LEVEL_LIMIT + 1):
            group = grouped[level]
            count = len(group)
            wins_count = sum(bool(item.get("won")) for item in group)
            comparison[str(level)] = {
                "observations": count,
                "wins": wins_count,
                "losses": count - wins_count,
                "observed_win_fraction": round(wins_count / count, 6) if count else None,
            }
        return {
            "levels": comparison,
            "same_prediction_formula": True,
            "warning": "Level comparisons are descriptive and may be affected by small samples.",
        }
