"""Scoring rules and calibration diagnostics for probability forecasts."""

from __future__ import annotations

import numpy as np
import pandas as pd


def log_loss(y, p) -> float:
    y = np.asarray(y, float)
    p = np.clip(np.asarray(p, float), 1e-6, 1 - 1e-6)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def brier(y, p) -> float:
    y, p = np.asarray(y, float), np.asarray(p, float)
    return float(np.mean((p - y) ** 2))


def ece(y, p, bins: int = 10) -> float:
    """Expected calibration error: average |predicted - observed| over
    equal-count bins, weighted by bin size."""
    t = reliability_table(y, p, bins)
    return float((t["n"] * (t["mean_pred"] - t["observed"]).abs()).sum() / t["n"].sum())


def reliability_table(y, p, bins: int = 10) -> pd.DataFrame:
    df = pd.DataFrame({"y": np.asarray(y, float), "p": np.asarray(p, float)})
    df["bin"] = pd.qcut(df.p, bins, labels=False, duplicates="drop")
    t = df.groupby("bin").agg(n=("y", "size"), mean_pred=("p", "mean"), observed=("y", "mean"))
    return t.reset_index(drop=True)


def summarize(y, p) -> dict:
    return {"n": int(len(y)), "log_loss": log_loss(y, p), "brier": brier(y, p),
            "ece": ece(y, p) if len(y) >= 50 else float("nan"),
            "accuracy": float(np.mean((np.asarray(p) > 0.5) == (np.asarray(y) > 0.5)))}


def paired_logloss_diff(y, p_a, p_b, n_boot: int = 2000, seed: int = 0) -> dict:
    """Log loss of A minus log loss of B with a bootstrap 95% interval.
    Negative = A is better."""
    y = np.asarray(y, float)
    p_a, p_b = np.asarray(p_a, float), np.asarray(p_b, float)
    la = -(y * np.log(np.clip(p_a, 1e-6, 1)) + (1 - y) * np.log(np.clip(1 - p_a, 1e-6, 1)))
    lb = -(y * np.log(np.clip(p_b, 1e-6, 1)) + (1 - y) * np.log(np.clip(1 - p_b, 1e-6, 1)))
    d = la - lb
    rng = np.random.default_rng(seed)
    boots = np.array([d[rng.integers(0, len(d), len(d))].mean() for _ in range(n_boot)])
    return {"diff": float(d.mean()), "lo": float(np.quantile(boots, 0.025)),
            "hi": float(np.quantile(boots, 0.975)), "n": int(len(d))}


def bootstrap_mean_ci(x, n_boot: int = 2000, seed: int = 0) -> tuple[float, float, float]:
    x = np.asarray(x, float)
    if len(x) == 0:
        return float("nan"), float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    boots = np.array([x[rng.integers(0, len(x), len(x))].mean() for _ in range(n_boot)])
    return float(x.mean()), float(np.quantile(boots, 0.025)), float(np.quantile(boots, 0.975))
