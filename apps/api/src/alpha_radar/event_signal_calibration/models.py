from __future__ import annotations

from math import exp, isfinite, log, sqrt
from statistics import mean, median

from pydantic import BaseModel, ConfigDict, Field

from alpha_radar.event_adaptive.replay import Candidate, Opportunity

from .config import CONTINUOUS, EVIDENCE, FEATURES, REGIMES


def clamp(p: float) -> float:
    return max(1e-8, min(1 - 1e-8, p))


def logit(p: float) -> float:
    p = clamp(p)
    return log(p / (1 - p))


def sigmoid(z: float) -> float:
    return 1 / (1 + exp(-max(-35.0, min(35.0, z))))


def raw_features(c: Candidate) -> list[float | None]:
    values: list[float | None] = [
        float(c.evidence[key]) if key in c.evidence else None for key in EVIDENCE
    ] + [c.features.get(key) for key in CONTINUOUS]
    return [
        *values,
        float(c.symbol == "BTCUSDT"),
        float(c.horizon == 30),
        float(c.side == "higher"),
        *(float(c.regime == regime) for regime in REGIMES),
        *(float(value is None) for value in values),
    ]


def allows(name: str, c: Candidate) -> bool:
    if name == "C1a":
        return (
            c.evidence.get("failed_breakout") is True
            and c.evidence.get("momentum_deceleration") is True
        )
    if name == "C1b":
        return c.evidence.get("wick_rejection") is True and c.evidence.get("acceleration") is False
    return True


class Normalizer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    medians: list[float]
    means: list[float]
    scales: list[float]
    active: list[int]

    @classmethod
    def fit(cls, candidates: list[Candidate]) -> Normalizer:
        vectors = [raw_features(c) for c in candidates]
        medians: list[float] = []
        means: list[float] = []
        scales: list[float] = []
        for col in zip(*vectors, strict=True):
            observed = [x for x in col if x is not None]
            med = float(median(observed)) if observed else 0.0
            filled = [med if x is None else x for x in col]
            avg = mean(filled)
            scale = sqrt(mean((x - avg) ** 2 for x in filled))
            medians.append(med)
            means.append(avg)
            scales.append(scale)
        return cls(
            medians=medians,
            means=means,
            scales=scales,
            active=[i for i, scale in enumerate(scales) if scale > 1e-12],
        )

    def transform(self, c: Candidate) -> list[float]:
        values = raw_features(c)
        filled = [self.medians[i] if value is None else value for i, value in enumerate(values)]
        return [
            max(
                -8.0,
                min(
                    8.0,
                    (filled[i] - self.means[i]) / self.scales[i],
                ),
            )
            for i in self.active
        ]


def logistic(
    x: list[list[float]], y: list[float], penalty: float
) -> tuple[list[float], dict[str, float | int | bool]]:
    if not x or len(x) != len(y):
        raise ValueError("Empty or mismatched training input")
    matrix = [[1.0, *row] for row in x]
    weights = [logit((sum(y) + 1) / (len(y) + 2)), *([0.0] * len(x[0]))]
    step = 1 / (0.25 * mean(sum(v * v for v in row) for row in matrix) + penalty)
    gradient: list[float] = []
    _iteration = 0
    for _iteration in range(800):
        errors = [
            sigmoid(sum(w * v for w, v in zip(weights, row, strict=True))) - label
            for row, label in zip(matrix, y, strict=True)
        ]
        gradient = [
            sum(e * row[j] for e, row in zip(errors, matrix, strict=True)) / len(y)
            + (penalty * weights[j] if j else 0)
            for j in range(len(weights))
        ]
        weights = [w - step * g for w, g in zip(weights, gradient, strict=True)]
        if max(abs(g) for g in gradient) < 1e-6:
            break
    scores = [
        clamp(sigmoid(sum(w * v for w, v in zip(weights, row, strict=True)))) for row in matrix
    ]
    objective = -mean(
        label * log(p) + (1 - label) * log(1 - p) for label, p in zip(y, scores, strict=True)
    )
    objective += penalty / 2 * sum(w * w for w in weights[1:])
    return weights, {
        "iterations": _iteration + 1,
        "gradient_max": max(abs(g) for g in gradient),
        "converged": max(abs(g) for g in gradient) < 1e-6,
        "objective": objective,
        "penalty": penalty,
    }


class Node(BaseModel):
    model_config = ConfigDict(extra="forbid")
    n: int
    wins: int
    probability: float
    feature: int | None = None
    threshold: float | None = None
    gain: float = 0
    left: Node | None = None
    right: Node | None = None

    def predict(self, vector: list[float]) -> float:
        if self.feature is None or self.threshold is None:
            return self.probability
        child = self.left if vector[self.feature] <= self.threshold else self.right
        if child is None:
            raise ValueError("Incomplete decision tree")
        return child.predict(vector)


def tree(x: list[list[float]], y: list[float], depth: int = 0) -> Node:
    n, wins = len(y), int(sum(y))
    node = Node(n=n, wins=wins, probability=(wins + 1) / (n + 2))
    if depth >= 2 or n < 100 or wins in (0, n):
        return node
    impurity = wins * (n - wins) / n
    best: tuple[float, int, float] | None = None
    for column in range(len(x[0])):
        rows = sorted((row[column], label) for row, label in zip(x, y, strict=True))
        left_wins = 0.0
        for count, (value, label) in enumerate(rows[:-1], 1):
            left_wins += label
            if count < 50 or n - count < 50 or value == rows[count][0]:
                continue
            right_wins = wins - left_wins
            gain = (
                impurity
                - left_wins * (count - left_wins) / count
                - right_wins * (n - count - right_wins) / (n - count)
            )
            if gain > 1e-12 and (best is None or gain > best[0] + 1e-12):
                best = gain, column, (value + rows[count][0]) / 2
    if best is None:
        return node
    gain, column, threshold = best
    left = [i for i, row in enumerate(x) if row[column] <= threshold]
    right = [i for i, row in enumerate(x) if row[column] > threshold]
    node.feature, node.threshold, node.gain = column, threshold, gain
    node.left = tree([x[i] for i in left], [y[i] for i in left], depth + 1)
    node.right = tree([x[i] for i in right], [y[i] for i in right], depth + 1)
    return node


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    global_rate: float
    groups: dict[str, float] = Field(default_factory=dict)
    normalizer: Normalizer | None = None
    weights: list[float] = Field(default_factory=lambda: list[float]())
    coefficients: dict[str, float] = Field(default_factory=dict)
    node: Node | None = None
    optimizer: dict[str, float | int | bool] = Field(default_factory=dict)
    calibration: list[float] | None = None
    calibration_n: int = 0
    calibration_status: str = "not_fitted"
    calibration_optimizer: dict[str, float | int | bool] = Field(default_factory=dict)
    train_ids_sha256: str = ""
    train_start: int = 0
    train_end: int = 0
    calibration_start: int = 0
    calibration_end: int = 0

    def tree_rules(self) -> list[dict[str, object]]:
        rules: list[dict[str, object]] = []
        if self.node is None or self.normalizer is None:
            return rules
        normalizer = self.normalizer

        def visit(node: Node, conditions: list[str]) -> None:
            if node.feature is None or node.threshold is None:
                rules.append(
                    {
                        "conditions": conditions,
                        "training_n": node.n,
                        "training_wins": node.wins,
                        "smoothed_raw": node.probability,
                    }
                )
                return
            original = normalizer.active[node.feature]
            limit = node.threshold * normalizer.scales[original] + normalizer.means[original]
            if node.left:
                visit(node.left, conditions + [f"{FEATURES[original]} <= {limit:.8g}"])
            if node.right:
                visit(node.right, conditions + [f"{FEATURES[original]} > {limit:.8g}"])

        visit(self.node, [])
        return rules

    def raw(self, c: Candidate) -> float:
        if self.name == "B0":
            return self.global_rate
        if self.name == "B1":
            return self.groups.get(f"{c.symbol}/{c.horizon}", self.global_rate)
        if self.name in ("C0", "C1a", "C1b"):
            return clamp((c.score or 0) / 100)
        if self.normalizer is None:
            raise ValueError("Missing normalizer")
        vector = self.normalizer.transform(c)
        if self.name == "C2":
            return clamp(
                sigmoid(
                    self.weights[0]
                    + sum(w * v for w, v in zip(self.weights[1:], vector, strict=True))
                )
            )
        if self.name == "C3" and self.node:
            return clamp(self.node.predict(vector))
        raise ValueError("Unknown model")

    def predict(self, c: Candidate) -> float:
        p = self.raw(c)
        return (
            clamp(sigmoid(self.calibration[0] + self.calibration[1] * logit(p)))
            if self.calibration
            else p
        )


def fit(name: str, items: list[Opportunity]) -> Model:
    usable = [item for item in items if item.label.result in ("win", "loss")]
    if not usable:
        raise ValueError("No settled training samples")
    candidates = [item.candidate for item in usable]
    y = [float(item.label.result == "win") for item in usable]
    if any(not isfinite(v) for c in candidates for v in c.features.values()):
        raise ValueError("Non-finite feature")
    model = Model(name=name, global_rate=(sum(y) + 1) / (len(y) + 2))
    if name == "B1":
        for symbol in ("BTCUSDT", "ETHUSDT"):
            for horizon in (10, 30):
                selected = [
                    item
                    for item in usable
                    if (item.candidate.symbol, item.candidate.horizon) == (symbol, horizon)
                ]
                model.groups[f"{symbol}/{horizon}"] = (
                    sum(item.label.result == "win" for item in selected) + 20 * model.global_rate
                ) / (len(selected) + 20)
    if name in ("C2", "C3"):
        model.normalizer = Normalizer.fit(candidates)
        x = [model.normalizer.transform(c) for c in candidates]
        if name == "C2":
            model.weights, model.optimizer = logistic(x, y, 0.1)
            model.coefficients = {
                "intercept": model.weights[0],
                **{
                    FEATURES[i]: weight
                    for i, weight in zip(model.normalizer.active, model.weights[1:], strict=True)
                },
            }
        else:
            model.node = tree(x, y)
    return model


def calibrate(model: Model, items: list[Opportunity]) -> None:
    selected = [
        item
        for item in items
        if item.label.result in ("win", "loss") and allows(model.name, item.candidate)
    ]
    y = [float(item.label.result == "win") for item in selected]
    model.calibration_n = len(selected)
    if len(y) < 100 or min(sum(y), len(y) - sum(y)) < 20:
        model.calibration_status = "insufficient_samples_raw_not_probability_claim"
        return
    model.calibration, model.calibration_optimizer = logistic(
        [[logit(model.raw(item.candidate))] for item in selected], y, 0.01
    )
    model.calibration_status = "fitted_requires_out_of_time_reliability"
