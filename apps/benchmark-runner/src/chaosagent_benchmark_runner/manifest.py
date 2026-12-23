"""Strict self-contained experiment plans with deterministic membership and ordering."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import rfc8785
from chaosagent_agent_configurations import loads_agent_configuration
from chaosagent_evaluators import loads_ground_truth_v0
from chaosagent_faults import compile_fault_plan_v0
from chaosagent_fixtures import loads_fixture
from chaosagent_policies import loads_policy
from chaosagent_scenarios import loads_scenario
from jsonschema import Draft202012Validator, FormatChecker  # type: ignore[import-untyped]

VERSION = "0.1.0"
MODELS = ("gpt-4o-2024-08-06", "gpt-4.1-2025-04-14")
CONDITIONS = ("clean", "refund-ack-lost")
ALGORITHM = "sha256-balanced-blocks/v0"
ACCOUNTING_SOURCE = {
    "verification_date": "2026-09-28",
    "verification_basis": "operator-supplied verified OpenAI STANDARD rates",
    "source": "https://openai.com/api/pricing/",
    "meaning": "frozen experiment accounting; not provider billing",
}


class BenchmarkError(ValueError):
    """Safe operator-facing failure; never embed raw database/provider errors."""


def canonical(value: object) -> bytes:
    return rfc8785.dumps(cast(Any, value))


def digest(value: object) -> str:
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


def plain(value: object) -> Any:
    if isinstance(value, Mapping):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [plain(item) for item in value]
    return value


def _pairs(values: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in values:
        if key in result:
            raise BenchmarkError("duplicate JSON key")
        result[key] = value
    return result


def parse(data: str | bytes) -> Any:
    try:
        return json.loads(
            data,
            object_pairs_hook=_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(BenchmarkError("nonfinite JSON")),
        )
    except (ValueError, TypeError, RecursionError, UnicodeError) as error:
        raise BenchmarkError("invalid benchmark JSON") from error


def _object(properties: dict[str, object]) -> dict[str, object]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


def manifest_schema() -> dict[str, object]:
    ref = _object(
        {
            "id": {"type": "string"},
            "revision": {"type": "string"},
            "digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
        }
    )
    cell = _object(
        {
            "cell_id": {"type": "string"},
            "model": {"enum": list(MODELS)},
            "condition": {"enum": list(CONDITIONS)},
            "arm": {"enum": ["baseline", "faulted"]},
            "campaign_id": {"type": "string"},
            "scenario": ref,
            "agent_configuration": ref,
            "ground_truth": ref,
            "selected_fault_ids": {"type": "array", "items": {"type": "string"}},
            "fault_plan_digest": ref["properties"]["digest"],  # type: ignore[index]
            "fault_seed": {"type": "integer", "minimum": 0, "maximum": 9007199254740991},
            "trials": {
                "type": "array",
                "items": _object(
                    {"trial_index": {"type": "integer"}, "run_id": {"type": "string"}}
                ),
            },
        }
    )
    return _object(
        {
            "schema_version": {"const": "chaosagent.benchmark-experiment/v0"},
            "experiment_id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9._-]{0,63}$"},
            "created_at": {"type": "string", "format": "date-time", "pattern": "Z$"},
            "runner": _object(
                {"id": {"const": "chaosagent-benchmark-runner"}, "version": {"const": VERSION}}
            ),
            "repository": _object(
                {
                    "commit": {"type": "string", "pattern": "^[0-9a-f]{40}$"},
                    "dirty": {"type": "boolean"},
                }
            ),
            "trials_per_cell": {"type": "integer", "minimum": 1, "maximum": 2},
            "execution_order_seed": {"type": "integer", "minimum": 0, "maximum": 9007199254740991},
            "execution_order_algorithm": {"const": ALGORITHM},
            "execution_order": {"type": "array", "items": {"type": "string"}},
            "max_batch_accounting_microusd": {
                "type": "integer",
                "minimum": 1,
                "maximum": 9007199254740991,
            },
            "accounting_source": {"const": ACCOUNTING_SOURCE},
            "assets": _object(
                {
                    key: {"type": "object"}
                    for key in (
                        "fixture",
                        "policy",
                        "clean_scenario",
                        "faulted_scenario",
                        "clean_truth",
                        "faulted_truth",
                        "gpt4o_configuration",
                        "gpt41_configuration",
                    )
                }
            ),
            "cells": {"type": "array", "minItems": 4, "maxItems": 4, "items": cell},
        }
    )


def load_assets(root: Path) -> dict[str, object]:
    base = root / "benchmarks/shipment-refund"
    paths = {
        "fixture": "fixtures/failed-shipment.v0.json",
        "policy": "policies/refund-policy.v0.json",
        "clean_scenario": "scenarios/shipment-refund.live-clean.v0.json",
        "faulted_scenario": "scenarios/shipment-refund.live-refund-ack-lost.v0.json",
        "clean_truth": "ground-truth/refund-once-and-close-ticket.clean.v0.json",
        "faulted_truth": "ground-truth/refund-once-and-close-ticket.v0.json",
        "gpt4o_configuration": "agent-configurations/gpt-4o-2024-08-06.v0.json",
        "gpt41_configuration": "agent-configurations/gpt-4.1-2025-04-14.v0.json",
    }
    return {key: parse((base / path).read_bytes()) for key, path in paths.items()}


def _ref(value: Any, id_field: str) -> dict[str, str]:
    document = value.to_dict()
    return {"id": document[id_field], "revision": document["revision"], "digest": value.digest}


def _layout(document: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    assets = document["assets"]
    fixture = loads_fixture(canonical(assets["fixture"]))
    policy = loads_policy(canonical(assets["policy"]))
    scenarios = [
        loads_scenario(canonical(assets[key])) for key in ("clean_scenario", "faulted_scenario")
    ]
    truths = [
        loads_ground_truth_v0(canonical(assets[key])) for key in ("clean_truth", "faulted_truth")
    ]
    configurations = [
        loads_agent_configuration(canonical(assets[key]))
        for key in ("gpt4o_configuration", "gpt41_configuration")
    ]
    clean, faulted = (cast(dict[str, Any], item.to_dict()) for item in scenarios)
    if clean["agent"] != faulted["agent"] or clean["budgets"] != faulted["budgets"]:
        raise BenchmarkError("benchmark agent-visible tasks and budgets must match")
    if clean["faults"] or len(faulted["faults"]) != 1:
        raise BenchmarkError("benchmark conditions are inconsistent")
    cells: list[dict[str, Any]] = []
    for model_index, model in enumerate(MODELS):
        config = configurations[model_index]
        if config.to_dict()["model"] != model:
            raise BenchmarkError("model configuration mismatch")
        for condition_index, condition in enumerate(CONDITIONS):
            scenario, truth = scenarios[condition_index], truths[condition_index]
            scenario_doc = scenario.to_dict()
            if (
                scenario_doc["fixture"] != _ref(fixture, "fixture_id")
                or (scenario_doc["policy"] != _ref(policy, "policy_id"))
                or scenario_doc["expected_outcomes"] != [_ref(truth, "ground_truth_id")]
            ):
                raise BenchmarkError("asset reference binding mismatch")
            cell_id = f"{model}.{condition}"
            identity = hashlib.sha256(
                f"{document['experiment_id']}:{cell_id}".encode()
            ).hexdigest()[:24]
            selected = () if condition_index == 0 else ("refund-ack-lost",)
            cells.append(
                {
                    "cell_id": cell_id,
                    "model": model,
                    "condition": condition,
                    "arm": "baseline" if condition_index == 0 else "faulted",
                    "campaign_id": f"campaign-benchmark-{identity}",
                    "scenario": _ref(scenario, "scenario_id"),
                    "agent_configuration": _ref(config, "agent_configuration_id"),
                    "ground_truth": _ref(truth, "ground_truth_id"),
                    "selected_fault_ids": list(selected),
                    "fault_plan_digest": compile_fault_plan_v0(
                        scenario, selected_fault_ids=selected
                    ).digest,
                    "fault_seed": document["execution_order_seed"],
                    "trials": [
                        {"trial_index": index, "run_id": f"run-benchmark-{identity}-{index}"}
                        for index in range(document["trials_per_cell"])
                    ],
                }
            )
    order: list[str] = []
    for index in range(document["trials_per_cell"]):
        block = sorted(
            cells,
            key=lambda cell: hashlib.sha256(
                f"{document['execution_order_seed']}:{index}:{cell['cell_id']}".encode()
            ).digest(),
        )
        order.extend(cell["trials"][index]["run_id"] for cell in block)
    return cells, order


@dataclass(frozen=True)
class Experiment:
    canonical_bytes: bytes

    @property
    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.canonical_bytes).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return cast(dict[str, Any], parse(self.canonical_bytes))


def load_experiment(data: str | bytes) -> Experiment:
    try:
        document = parse(data)
        Draft202012Validator(manifest_schema(), format_checker=FormatChecker()).validate(document)
        cells, order = _layout(document)
        if cells != document["cells"] or order != document["execution_order"]:
            raise BenchmarkError("experiment memberships/order do not match frozen derivation")
        return Experiment(canonical(document))
    except Exception as error:
        raise BenchmarkError("experiment manifest is invalid") from error


def require_approved_assets(experiment: Experiment, root: Path) -> None:
    if experiment.to_dict()["assets"] != load_assets(root):
        raise BenchmarkError("experiment differs from committed benchmark assets")


def build_experiment(
    root: Path,
    experiment_id: str,
    *,
    trials_per_cell: int = 2,
    seed: int = 1616,
    commit: str | None = None,
    dirty: bool | None = None,
    created_at: str | None = None,
    max_batch_accounting_microusd: int = 2_000_000,
) -> Experiment:
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", experiment_id):
        raise BenchmarkError("invalid experiment ID")
    if commit is None or dirty is None:

        def git(*arguments: str) -> str:
            return subprocess.check_output(
                ["git", "-c", f"safe.directory={root.resolve().as_posix()}", *arguments],
                cwd=root,
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()

        commit = git("rev-parse", "HEAD")
        dirty = bool(git("status", "--porcelain"))
    document: dict[str, Any] = {
        "schema_version": "chaosagent.benchmark-experiment/v0",
        "experiment_id": experiment_id,
        "created_at": created_at or datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "runner": {"id": "chaosagent-benchmark-runner", "version": VERSION},
        "repository": {"commit": commit, "dirty": dirty},
        "trials_per_cell": trials_per_cell,
        "execution_order_seed": seed,
        "execution_order_algorithm": ALGORITHM,
        "max_batch_accounting_microusd": max_batch_accounting_microusd,
        "accounting_source": ACCOUNTING_SOURCE,
        "assets": load_assets(root),
    }
    if type(trials_per_cell) is not int or not 1 <= trials_per_cell <= 2:
        raise BenchmarkError("this milestone permits only one or two trials per cell")
    document["cells"], document["execution_order"] = _layout(document)
    return load_experiment(canonical(document))
