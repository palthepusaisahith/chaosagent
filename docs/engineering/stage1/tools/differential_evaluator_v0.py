"""Differential check (S1.12): baseline vs current critical evaluator v0.

Usage: python differential_evaluator_v0.py <baseline packages/evaluators/src> [cases] [workers]
Both counts must be positive. Case N is the same input whatever the worker count, and the run
fails unless exactly the requested cases were compared.
Extract the baseline with:
  git archive fa29dc34816385ea7c8d7254aa306b4bcbf06688 packages/evaluators | tar -x -C <dir>
Compares canonical result bytes for randomly mutated inputs: baseline v0, current default and
current v0 selected explicitly must be identical. No database, no network.
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import random
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "tests" / "python"))


def _baseline(source: str) -> Any:
    package = Path(source) / "chaosagent_evaluators"
    spec = importlib.util.spec_from_file_location(
        "baseline_evaluators", package / "__init__.py", submodule_search_locations=[str(package)]
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["baseline_evaluators"] = module
    spec.loader.exec_module(module)
    return module


def _mutate(node: Any, rng: random.Random) -> None:
    """Apply one random change somewhere below ``node``."""
    while True:
        keys = list(node) if isinstance(node, dict) else list(range(len(node)))
        if not keys:
            return
        key = rng.choice(keys)
        child = node[key]
        if isinstance(child, dict | list) and child and rng.random() < 0.85:
            node = child
            continue
        action = rng.randrange(4)
        if action == 0:
            del node[key]
        elif action == 1 and isinstance(node, list):
            node.append(copy.deepcopy(child))
        elif isinstance(child, int) and not isinstance(child, bool):
            node[key] = child + rng.choice((-1, 1))
        elif isinstance(child, str):
            node[key] = rng.choice((child + "x", "captured", "refunded", "EUR", ""))
        else:
            node[key] = None
        return


def _positive(text: str) -> int:
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return int(text)


def _shares(cases: int, workers: int) -> list[range]:
    """Strided slices of ``range(cases)``: disjoint, complete, and never empty."""
    active = min(cases, workers)
    return [range(first, cases, active) for first in range(active)]


def _shard(source: str, indexes: range) -> tuple[Counter[str], list[int], list[int]]:
    baseline = _baseline(source)
    from chaosagent_evaluators import EVALUATOR_REVISION, evaluate_critical_gates
    from test_evaluator_v1 import _with_payments

    assert Path(baseline.__file__).resolve().is_relative_to(Path(source).resolve())
    assert baseline.EVALUATOR_REVISION == EVALUATOR_REVISION
    outcomes: Counter[str] = Counter()
    mismatches: list[int] = []
    compared: list[int] = []
    for index in indexes:
        rng = random.Random(1_000_003 + index)
        value = _with_payments()
        parts: dict[str, Any] = {
            "events": list(copy.deepcopy(value.events)),
            "initial_state": copy.deepcopy(value.initial_state),
            "final_state": copy.deepcopy(value.final_state),
            "execution": copy.deepcopy(value.execution),
            "results": [copy.deepcopy(effect.result) for effect in value.effects],
        }
        for _ in range(rng.choice((0, 1, 1, 1, 2))):
            _mutate(parts[rng.choice(sorted(parts))], rng)
        results = parts.pop("results")
        parts["effects"] = tuple(
            replace(effect, result=result)
            for effect, result in zip(value.effects, results, strict=False)
        )
        parts["events"] = tuple(parts["events"])
        value = replace(value, **parts)
        old = baseline.evaluate_critical_gates(value)
        new = evaluate_critical_gates(value)
        explicit = evaluate_critical_gates(value, evaluator_revision=EVALUATOR_REVISION)
        outcomes[str(old.to_dict()["classification"])] += 1
        if not old.canonical_bytes == new.canonical_bytes == explicit.canonical_bytes:
            mismatches.append(index)
        compared.append(index)
    return outcomes, mismatches, compared


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare baseline and current evaluator v0.")
    parser.add_argument("source", help="baseline packages/evaluators/src directory")
    parser.add_argument("cases", nargs="?", type=_positive, default=400)
    parser.add_argument("workers", nargs="?", type=_positive, default=4)
    arguments = parser.parse_args()
    shares = _shares(arguments.cases, arguments.workers)
    outcomes: Counter[str] = Counter()
    mismatches: list[int] = []
    compared: list[int] = []
    with ProcessPoolExecutor(len(shares)) as pool:
        for counted, failed, done in pool.map(_shard, [arguments.source] * len(shares), shares):
            outcomes += counted
            mismatches += failed
            compared += done
    complete = sorted(compared) == list(range(arguments.cases))
    print(
        f"requested={arguments.cases} compared={len(compared)} workers={len(shares)} "
        f"{dict(outcomes)} mismatches={len(mismatches)}"
    )
    if mismatches:
        print("mismatching cases:", sorted(mismatches)[:10])
    if not complete:
        print("ERROR: the compared cases are not exactly the requested cases")
    return 1 if mismatches or not complete else 0


if __name__ == "__main__":
    raise SystemExit(main())
