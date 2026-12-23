"""Random BIG/SMALL prediction engine.

The available user-supplied source described a uniform random digit 0-9,
with BIG for 5-9 and SMALL for 0-4. Only the supplied core behavior is
implemented here; unavailable additional methods are not fabricated.
"""
import random
import os
import requests
from dataclasses import dataclass
from datetime import datetime, timezone

@dataclass
class Prediction:
    issue: str
    side: str
    digit: int
    level: int = 1
    confidence: float = 0.0

class RandomPredictionEngine:
    def __init__(self, seed=None, state_path=None):
        self.rng = random.Random(seed)
        self.history = []
        self.prediction_count = 0
        self.pending = None

    def generate_prediction(self):
        digit = self.rng.randint(0, 9)
        side = "Big" if digit >= 5 else "Small"
        result = f"{side} {digit}"
        self.history.append(result)
        self.prediction_count += 1
        return result

    def show_prediction(self):
        return self.generate_prediction()

    def predict(self, rows, issue):
        if not issue:
            raise ValueError("A target issue is required")
        if self.pending is not None:
            raise ValueError("Previous prediction is still pending")
        base_url = os.getenv("PREDICTION_BACKEND_URL", "").rstrip("/")
        api_key = os.getenv("PREDICTION_BACKEND_KEY", "")
        if not base_url:
            raise RuntimeError("PREDICTION_BACKEND_URL is not configured")
        response = requests.get(f"{base_url}/predict", params={"issue": str(issue)},
                                headers={"X-API-Key": api_key}, timeout=20)
        response.raise_for_status()
        data = response.json()
        side = str(data["side"]).upper()
        digit = int(data["digit"])
        if side not in ("BIG", "SMALL") or not 0 <= digit <= 9:
            raise ValueError("Backend returned an invalid prediction")
        result = Prediction(str(issue), side, digit, 1, float(data.get("confidence", 0.0)))
        self.pending = result
        return result

    def resolve(self, won, issue=None):
        if self.pending is None:
            raise ValueError("There is no pending prediction to resolve")
        if issue is not None and str(issue) != self.pending.issue:
            raise ValueError("Result issue does not match pending prediction")
        result = {"outcome": "WIN" if won else "LOSS",
                  "level_used": 1, "next_level": 1, "cycle_closed": False}
        self.pending = None
        return result

    def abandon_pending(self):
        self.pending = None
