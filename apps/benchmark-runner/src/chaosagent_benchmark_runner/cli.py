"""Separate offline plan, database preparation, guarded execution and publication commands."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from chaosagent_persistence import create_postgres_engine

from .manifest import BenchmarkError, build_experiment, load_experiment
from .publication import collect_publication, planned_publication, write_publication
from .runner import execute_experiment, prepare_experiment, require_live_opt_in


def _root() -> Path:
    for candidate in (Path.cwd(), *Path.cwd().parents):
        if (candidate / "benchmarks/shipment-refund").is_dir():
            return candidate
    raise BenchmarkError("run this command from the ChaosAgent repository")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="chaosagent-benchmark")
    sub = parser.add_subparsers(dest="operation", required=True)
    plan = sub.add_parser("plan", help="offline smoke planning; never creates Runs or calls OpenAI")
    plan.add_argument("--experiment-id", required=True)
    plan.add_argument("--output", type=Path, required=True)
    plan.add_argument("--trials-per-cell", type=int, choices=(1, 2), default=2)
    plan.add_argument("--seed", type=int, default=1616)
    plan.add_argument("--max-batch-accounting-microusd", type=int, default=2_000_000)
    for operation in ("prepare", "execute", "publish"):
        command = sub.add_parser(operation)
        command.add_argument("--manifest", type=Path, required=True)
        if operation == "execute":
            command.add_argument("--allow-live-openai", action="store_true")
        if operation == "publish":
            command.add_argument("--output", type=Path)
            command.add_argument(
                "--plan-only",
                action="store_true",
                help="offline plan preview only; no database or result claims",
            )
    arguments = parser.parse_args(argv)
    engine = None
    try:
        if arguments.operation == "execute":
            require_live_opt_in(arguments.allow_live_openai)
        root = _root()
        if arguments.operation == "plan":
            experiment = build_experiment(
                root,
                arguments.experiment_id,
                trials_per_cell=arguments.trials_per_cell,
                seed=arguments.seed,
                max_batch_accounting_microusd=arguments.max_batch_accounting_microusd,
            )
            arguments.output.parent.mkdir(parents=True, exist_ok=True)
            with arguments.output.open("xb") as stream:
                stream.write(experiment.canonical_bytes)
            print(
                f"Offline plan: {len(experiment.to_dict()['execution_order'])} planned Runs. "
                "No benchmark results exist; no Runs prepared or executed."
            )
            return 0
        experiment = load_experiment(arguments.manifest.read_bytes())
        if arguments.operation == "publish" and arguments.plan_only:
            if arguments.output is None:
                raise BenchmarkError("plan-only preview requires an explicit --output directory")
            write_publication(planned_publication(experiment), arguments.output)
            print("Offline plan preview only. NO BENCHMARK RESULTS EXIST YET.")
            return 0
        database_url = os.environ.get("CHAOSAGENT_DATABASE_URL", "")
        if not database_url:
            raise BenchmarkError("CHAOSAGENT_DATABASE_URL is required")
        engine = create_postgres_engine(database_url)
        if arguments.operation == "prepare":
            prepare_experiment(engine, experiment, root)
            print("Prepared frozen Run identities and Campaign memberships; no provider invoked.")
        elif arguments.operation == "execute":
            execute_experiment(engine, experiment, root, allow_live=arguments.allow_live_openai)
            print("Execution finished. Reconstruct authoritative outcomes with publish.")
        else:
            destination = arguments.output or (
                root / "benchmarks/shipment-refund/results" / experiment.to_dict()["experiment_id"]
            )
            write_publication(collect_publication(engine, experiment, root), destination)
            print("Publication reconstructed and validated from persisted data.")
        return 0
    except BenchmarkError as error:
        print(f"Benchmark stopped: {error}", file=sys.stderr)
        return 1
    except Exception:
        print("Benchmark stopped safely: configuration/database/artifact error.", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
