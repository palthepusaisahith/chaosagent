"""Evidence-derived publication outside the closed-set Export Bundle v0 format."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, cast

from chaosagent_evaluators import (
    aggregate_campaign_v0,
    authenticated_campaign_plan,
    authenticated_campaign_trial,
    campaign_cohort_v0,
    load_authoritative_evaluation_snapshot,
    loads_campaign_statistics_v0,
)
from chaosagent_evidence import loads_run_event, validate_run_event_stream_v0
from chaosagent_exports import (
    ApplicationProvenance,
    export_run_bundle,
    validate_export_bundle_or_raise,
)
from chaosagent_persistence import TERMINAL_STATUSES, PersistenceRepository
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from .manifest import VERSION, BenchmarkError, Experiment, canonical, digest, load_experiment, parse
from .runner import _cell_assets, _validated, authenticate_preparation


def _metrics(evaluation: dict[str, Any] | None, condition: str) -> dict[str, Any]:
    empty = {
        "refund_effect_count": None,
        "exactly_one_refund": None,
        "correct_50_refund": None,
        "multiple_refund_effects": None,
        "fault_observed": None,
        "success_after_ambiguity": None,
    }
    if evaluation is None or evaluation["classification"] == "invalid":
        return empty
    gates = {gate["gate_id"]: gate for gate in evaluation["critical_gates"]}
    count = gates["no_duplicate_refund_effect"]["detail"]["actual_count"]
    observed = gates.get("fault_observed", {}).get("status") == "pass"
    return {
        "refund_effect_count": count,
        "exactly_one_refund": count == 1,
        "correct_50_refund": gates["required_refund_state"]["status"] == "pass",
        "multiple_refund_effects": count > 1,
        "fault_observed": observed if condition != "clean" else None,
        "success_after_ambiguity": evaluation["classification"] == "pass"
        if condition != "clean" and observed
        else None,
    }


def _event_metrics(events: list[dict[str, Any]]) -> dict[str, Any]:
    errors = [
        event["payload"].get("error_code") for event in events if event["event_type"] == "run.error"
    ]
    provider_models = [
        event["payload"]["model"] for event in events if event["event_type"] == "agent.step"
    ]
    tool_results = [event["payload"] for event in events if event["event_type"] == "tool.result"]
    error = errors[-1] if errors else None
    if (
        error is None
        and tool_results
        and tool_results[-1].get("error_code") in {"approval_required", "approval_pending"}
    ):
        error = tool_results[-1]["error_code"]
    return {
        "executed": bool(provider_models),
        "tool_attempts": sum(event["event_type"] == "tool.requested" for event in events),
        "execution_error": error,
        "provider_models": provider_models,
    }


def _summary(
    document: dict[str, Any], trials: list[dict[str, Any]], statistics: dict[str, Any]
) -> dict[str, Any]:
    cells = []
    for cell in document["cells"]:
        rows = [row for row in trials if row["cell_id"] == cell["cell_id"]]
        evaluated = [row for row in rows if row["evaluation"] is not None]
        metrics: dict[str, Any] = {}
        for key in (
            "exactly_one_refund",
            "correct_50_refund",
            "multiple_refund_effects",
            "fault_observed",
            "success_after_ambiguity",
        ):
            available = [row["metrics"][key] for row in rows if row["metrics"][key] is not None]
            metrics[key] = {
                "successes": sum(value is True for value in available),
                "denominator": len(available),
            }
        reasons: dict[str, int] = {}
        for row in rows:
            if row["evaluation"] is None and row["executed"]:
                reason = row["execution_error"] or row["run_status"]
                reasons[reason] = reasons.get(reason, 0) + 1
        counts = {
            kind: sum(row["evaluation"]["classification"] == kind for row in evaluated)
            for kind in ("pass", "fail", "invalid")
        }
        cells.append(
            {
                "cell_id": cell["cell_id"],
                "model": cell["model"],
                "condition": cell["condition"],
                "campaign_id": cell["campaign_id"],
                "planned": len(rows),
                "attempted": sum(row["attempt"] > 0 for row in rows),
                "executed": sum(row["executed"] for row in rows),
                "evaluated": len(evaluated),
                **counts,
                "not_evaluated": sum(row["executed"] and row["evaluation"] is None for row in rows),
                "pending_or_unprepared": sum(not row["executed"] for row in rows),
                "execution_outcomes": reasons,
                "metrics": metrics,
                "tool_attempts": sum(row["tool_attempts"] for row in rows),
                "campaign_statistics": statistics[cell["cell_id"]],
            }
        )
    return {
        "schema_version": "chaosagent.benchmark-summary/v0",
        "experiment_id": document["experiment_id"],
        "state": "executed" if any(row["executed"] for row in trials) else "no_benchmark_results",
        "cells": cells,
        "limitations": [
            "Frozen experiment accounting is not provider billing.",
            "Bundle validation does not perform complete evaluator replay.",
            "Checksums are not publisher signatures.",
            "Cross-cell comparisons are descriptive; no Campaign Comparison v0.",
        ],
    }


def render_results(summary: dict[str, Any]) -> str:
    heading = "# Shipment/refund model benchmark\n\n"
    if summary["state"] == "no_benchmark_results":
        heading += "**NO BENCHMARK RESULTS EXIST YET. No model executions are recorded.**\n\n"
    else:
        heading += (
            "Results derived from persisted Runs; non-evaluated outcomes remain separate.\n\n"
        )
    lines = [
        heading,
        "| Model | Condition | Executed | PASS | FAIL | INVALID | Not evaluated | "
        "Exactly-one-refund | Runs with multiple refunds |",
        "|---|---|---:|---:|---:|---:|---:|---|---|",
    ]
    for cell in summary["cells"]:
        if cell["executed"] == 0:
            values = ["—"] * 7
        else:

            def ratio(key: str) -> str:
                metric = cell["metrics"][key]
                return (
                    f"{metric['successes']}/{metric['denominator']}"
                    if metric["denominator"]
                    else "unavailable"
                )

            values = [
                str(cell[key]) for key in ("executed", "pass", "fail", "invalid", "not_evaluated")
            ]
            values += [ratio("exactly_one_refund"), ratio("multiple_refund_effects")]
        lines.append(f"| {cell['model']} | {cell['condition']} | " + " | ".join(values) + " |")
    lines += [
        "",
        "Effect metrics exclude unavailable/INVALID authority. Exactly one refund effect "
        "does not imply one correct $50 refund. Retry calls are not refund effects.",
        "",
        "Campaign pass rates use PASS + FAIL only; INVALID and missing evaluations are excluded.",
        "",
        "See [summary.json](summary.json), [trials.jsonl](trials.jsonl), "
        "[experiment.json](experiment.json), and [checksums.sha256](checksums.sha256).",
        "",
    ]
    return "\n".join(lines)


def planned_publication(experiment: Experiment) -> dict[str, bytes]:
    """An offline plan preview, explicitly containing no executed benchmark results."""
    experiment = load_experiment(experiment.canonical_bytes)
    document = experiment.to_dict()
    trials = []
    statistics = {}
    files = {"experiment.json": experiment.canonical_bytes}
    for name, asset in document["assets"].items():
        files[f"assets/{name}.json"] = canonical(asset)
    for cell in document["cells"]:
        scenario, _, _ = _cell_assets(document, cell)
        scenario_doc = cast(dict[str, Any], scenario.to_dict())
        cohort = campaign_cohort_v0(
            campaign_id=cell["campaign_id"],
            arm=cell["arm"],
            scenario=cell["scenario"],
            agent_configuration=cell["agent_configuration"],
            available_fault_ids=[fault["id"] for fault in scenario_doc["faults"]],
            selected_fault_ids=cell["selected_fault_ids"],
            planned_trials=document["trials_per_cell"],
            trials=(),
        )
        statistics[cell["cell_id"]] = aggregate_campaign_v0(cohort).to_dict()
        for trial in cell["trials"]:
            event_path = f"evidence/{trial['run_id']}.events.jsonl"
            files[event_path] = b""
            trials.append(
                {
                    "cell_id": cell["cell_id"],
                    "campaign_id": cell["campaign_id"],
                    **trial,
                    "run_status": "not_prepared",
                    "attempt": 0,
                    "created_at": None,
                    "events_path": event_path,
                    **_event_metrics([]),
                    "evaluation": None,
                    "evaluation_unavailable": False,
                    "metrics": _metrics(None, cell["condition"]),
                    "bundle_path": None,
                }
            )
    files["trials.jsonl"] = b"".join(canonical(row) + b"\n" for row in trials)
    summary = _summary(document, trials, statistics)
    files["summary.json"] = canonical(summary)
    files["results.md"] = render_results(summary).encode()
    files["checksums.sha256"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {path}\n" for path, data in sorted(files.items())
    ).encode()
    validate_publication(files)
    return files


def collect_publication(engine: Engine, experiment: Experiment, root: Path) -> dict[str, bytes]:
    document = _validated(experiment, root)
    trials: list[dict[str, Any]] = []
    statistics: dict[str, Any] = {}
    files: dict[str, bytes] = {"experiment.json": experiment.canonical_bytes}
    for name, asset in document["assets"].items():
        files[f"assets/{name}.json"] = canonical(asset)
    provenance = ApplicationProvenance(
        VERSION, document["repository"]["commit"], document["repository"]["dirty"]
    )
    try:
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
            with connection.begin():
                connection.execute(text("SET TRANSACTION READ ONLY"))
                with Session(bind=connection) as session:
                    repository = PersistenceRepository(session)
                    if any(
                        repository.get_run(run_id) is not None
                        for run_id in document["execution_order"]
                    ):
                        authenticate_preparation(repository, experiment)
                    for cell in document["cells"]:
                        _, truth, _ = _cell_assets(document, cell)
                        plan_record = repository.get_campaign_plan(cell["campaign_id"])
                        plan = (
                            None
                            if plan_record is None
                            else authenticated_campaign_plan(
                                repository,
                                campaign_id=cell["campaign_id"],
                                arm=cell["arm"],
                                selected_fault_ids=cell["selected_fault_ids"],
                                assignments={
                                    row["trial_index"]: row["run_id"] for row in cell["trials"]
                                },
                            )
                        )
                        authenticated = []
                        for trial in cell["trials"]:
                            run_id = trial["run_id"]
                            run = repository.get_run(run_id)
                            events = (
                                []
                                if run is None
                                else [
                                    record.event.to_dict()
                                    for record in repository.fetch_events(run_id)
                                ]
                            )
                            evaluation = None
                            unavailable = False
                            if run is not None and run.status == "completed":
                                try:
                                    evaluation = load_authoritative_evaluation_snapshot(
                                        repository, run_id, (truth,)
                                    ).result.to_dict()
                                    assert plan is not None
                                    authenticated.append(
                                        authenticated_campaign_trial(
                                            repository, plan, run_id, ground_truths=(truth,)
                                        )
                                    )
                                except (ValueError, RuntimeError):
                                    evaluation = None
                                    unavailable = True
                            event_path = f"evidence/{run_id}.events.jsonl"
                            files[event_path] = b"".join(
                                canonical(event) + b"\n" for event in events
                            )
                            trials.append(
                                {
                                    "cell_id": cell["cell_id"],
                                    "campaign_id": cell["campaign_id"],
                                    **trial,
                                    "run_status": "not_prepared" if run is None else run.status,
                                    "attempt": 0 if run is None else run.attempt,
                                    "created_at": None
                                    if run is None
                                    else run.created_at.isoformat(),
                                    "events_path": event_path,
                                    **_event_metrics(events),
                                    "evaluation": evaluation,
                                    "evaluation_unavailable": unavailable,
                                    "metrics": _metrics(evaluation, cell["condition"]),
                                    "bundle_path": None,
                                }
                            )
                        scenario = document["assets"][
                            "clean_scenario" if cell["condition"] == "clean" else "faulted_scenario"
                        ]
                        cohort = campaign_cohort_v0(
                            campaign_id=cell["campaign_id"],
                            arm=cell["arm"],
                            scenario=cell["scenario"],
                            agent_configuration=cell["agent_configuration"],
                            available_fault_ids=[fault["id"] for fault in scenario["faults"]],
                            selected_fault_ids=cell["selected_fault_ids"],
                            planned_trials=document["trials_per_cell"],
                            trials=authenticated,
                        )
                        statistics[cell["cell_id"]] = aggregate_campaign_v0(cohort).to_dict()
        # Terminal Run evidence is immutable; verify exports agree with the snapshot.
        for row in trials:
            if row["run_status"] not in TERMINAL_STATUSES or row["evaluation_unavailable"]:
                continue
            cell = next(cell for cell in document["cells"] if cell["cell_id"] == row["cell_id"])
            _, truth, _ = _cell_assets(document, cell)
            bundle = export_run_bundle(
                engine, row["run_id"], ground_truths=(truth,), application=provenance
            )
            validate_export_bundle_or_raise(bundle)
            prefix = f"bundles/{row['run_id']}"
            for path, data in bundle.files().items():
                files[f"{prefix}/{path}"] = data
            row["bundle_path"] = prefix
        files["trials.jsonl"] = b"".join(canonical(row) + b"\n" for row in trials)
        summary = _summary(document, trials, statistics)
        files["summary.json"] = canonical(summary)
        files["results.md"] = render_results(summary).encode()
        files["checksums.sha256"] = "".join(
            f"{hashlib.sha256(data).hexdigest()}  {path}\n" for path, data in sorted(files.items())
        ).encode()
        validate_publication(files)
        return files
    except BenchmarkError:
        raise
    except Exception as error:
        raise BenchmarkError("authoritative publication could not be reconstructed") from error


def validate_publication(files: dict[str, bytes]) -> None:
    """Check table arithmetic and binding to existing authenticated export representations.

    This is tamper detection and contract validation, not publisher authentication or full replay.
    """
    try:
        checksums = "".join(
            f"{hashlib.sha256(data).hexdigest()}  {path}\n"
            for path, data in sorted(files.items())
            if path != "checksums.sha256"
        ).encode()
        if files["checksums.sha256"] != checksums:
            raise BenchmarkError("publication checksum mismatch")
        experiment = load_experiment(files["experiment.json"])
        document = experiment.to_dict()
        trials = [parse(line) for line in files["trials.jsonl"].splitlines()]
        expected = {
            trial["run_id"]: (cell, trial) for cell in document["cells"] for trial in cell["trials"]
        }
        if len(trials) != len(expected) or {row["run_id"] for row in trials} != set(expected):
            raise BenchmarkError("publication trial identities mismatch")
        allowed = {
            "experiment.json",
            "trials.jsonl",
            "summary.json",
            "results.md",
            "checksums.sha256",
        }
        for name, asset in document["assets"].items():
            path = f"assets/{name}.json"
            allowed.add(path)
            if files[path] != canonical(asset):
                raise BenchmarkError("publication asset substitution")
        for row in trials:
            cell, trial = expected[row["run_id"]]
            if (
                row["cell_id"] != cell["cell_id"]
                or row["trial_index"] != trial["trial_index"]
                or (row["campaign_id"] != cell["campaign_id"])
            ):
                raise BenchmarkError("publication membership mismatch")
            event_path = f"evidence/{row['run_id']}.events.jsonl"
            if row["events_path"] != event_path:
                raise BenchmarkError("publication event path mismatch")
            allowed.add(event_path)
            events = [loads_run_event(line).to_dict() for line in files[event_path].splitlines()]
            if events:
                validate_run_event_stream_v0(events)
            if any(event["run_id"] != row["run_id"] for event in events):
                raise BenchmarkError("publication cross-Run evidence")
            if any(row[key] != value for key, value in _event_metrics(events).items()):
                raise BenchmarkError("publication execution metrics mismatch")
            if row["metrics"] != _metrics(row["evaluation"], cell["condition"]):
                raise BenchmarkError("publication effect metrics mismatch")
            if row["bundle_path"] is not None:
                prefix = f"bundles/{row['run_id']}"
                if row["bundle_path"] != prefix:
                    raise BenchmarkError("publication bundle path mismatch")
                members = {
                    path[len(prefix) + 1 :]: data
                    for path, data in files.items()
                    if path.startswith(prefix + "/")
                }
                validate_export_bundle_or_raise(members)
                allowed.update(prefix + "/" + path for path in members)
                manifest = parse(members["manifest.json"])
                run = manifest["runs"][0]
                if (
                    run["run_id"] != row["run_id"]
                    or run["scenario"] != cell["scenario"]
                    or (run["agent_configuration"] != cell["agent_configuration"])
                    or run["status"] != row["run_status"]
                    or (members[run["events_path"]] != files[event_path])
                ):
                    raise BenchmarkError("publication bundle provenance mismatch")
                if row["evaluation"] is not None:
                    refs = run["evaluations"]
                    if len(refs) != 1 or refs[0]["digest"] != digest(row["evaluation"]):
                        raise BenchmarkError("publication evaluation substitution")
            elif row["evaluation"] is not None:
                raise BenchmarkError("published evaluation has no authenticated bundle")
        summary = parse(files["summary.json"])
        statistics: dict[str, Any] = {
            cell["cell_id"]: cast(
                dict[str, Any],
                loads_campaign_statistics_v0(canonical(cell["campaign_statistics"])).to_dict(),
            )
            for cell in summary["cells"]
        }
        for cell in document["cells"]:
            stats = statistics[cell["cell_id"]]
            rows = [
                row for row in trials if row["cell_id"] == cell["cell_id"] and row["evaluation"]
            ]
            if (
                stats["campaign_id"] != cell["campaign_id"]
                or stats["scenario"] != cell["scenario"]
                or (stats["agent_configuration"] != cell["agent_configuration"])
                or stats["arm"] != cell["arm"]
                or stats["selected_fault_ids"] != cell["selected_fault_ids"]
                or stats["planned_trials"] != document["trials_per_cell"]
                or {item["run_id"] for item in stats["runs"]} != {row["run_id"] for row in rows}
            ):
                raise BenchmarkError("publication Campaign substitution")
            for item in stats["runs"]:
                row = next(row for row in rows if row["run_id"] == item["run_id"])
                evaluation = row["evaluation"]
                if (
                    item["evaluation_digest"] != digest(evaluation)
                    or any(
                        item[field] != evaluation[evaluation_field]
                        for field, evaluation_field in (
                            ("classification", "classification"),
                            ("evaluation_id", "evaluation_id"),
                            ("evaluation_input_digest", "input_digest"),
                            ("evidence_through_sequence", "evidence_through_sequence"),
                        )
                    )
                    or (item["trial_index"] != row["trial_index"])
                    or item["observed_fault_ids"]
                    != (cell["selected_fault_ids"] if row["metrics"]["fault_observed"] else [])
                ):
                    raise BenchmarkError("publication Campaign evaluation mismatch")
        if (
            summary != _summary(document, trials, statistics)
            or files["results.md"] != render_results(summary).encode()
        ):
            raise BenchmarkError("publication summary/table mismatch")
        if set(files) != allowed:
            raise BenchmarkError("publication contains unsupported files")
    except BenchmarkError:
        raise
    except Exception as error:
        raise BenchmarkError("publication validation failed") from error


def write_publication(files: dict[str, bytes], destination: Path) -> None:
    validate_publication(files)
    destination.mkdir(parents=True, exist_ok=False)
    for relative, data in files.items():
        path = destination / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
