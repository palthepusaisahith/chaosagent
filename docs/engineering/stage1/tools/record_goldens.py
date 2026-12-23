"""Record Stage 1 (S1.0) golden compatibility baselines. Append-only.

Run from the repository root with the workspace virtualenv and pinned Prettier installed:

    .venv/Scripts/python.exe docs/engineering/stage1/tools/record_goldens.py

Existing recorded values are never overwritten. If a newly computed value differs from a
recorded one, the script exits non-zero and writes nothing: that difference is a v0
compatibility break to investigate, not a baseline to refresh.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "tests" / "python"))

import _golden_cases as cases  # noqa: E402


def _merge(
    path: Path, computed: dict[str, object]
) -> tuple[dict[str, object], list[str], list[str]]:
    existing: dict[str, object] = {}
    if path.exists():
        existing = json.loads(path.read_text("utf-8"))
    conflicts = [
        key for key, value in computed.items() if key in existing and existing[key] != value
    ]
    added = [key for key in computed if key not in existing]
    merged = dict(existing)
    for key in added:
        merged[key] = computed[key]
    return merged, conflicts, added


def _load_adapter(path: str) -> type:
    import importlib.util

    spec = importlib.util.spec_from_file_location("baseline_openai_adapter", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.OpenAIResponsesAdapter  # type: ignore[no-any-return]


def _format_fixture(path: Path, values: dict[str, object]) -> bytes:
    """Format the JSON container while preserving the recorded values and byte digests."""
    result = subprocess.run(
        [
            "node",
            str(ROOT / "node_modules/prettier/bin/prettier.cjs"),
            "--stdin-filepath",
            str(path),
        ],
        cwd=ROOT,
        input=json.dumps(values, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8"),
        stdout=subprocess.PIPE,
        check=True,
    )
    if json.loads(result.stdout) != values:
        raise ValueError(f"formatting changed recorded values in {path.name}")
    return result.stdout


def main() -> int:
    # Optional: --baseline-adapter <path> computes OpenAI expectations with the PRE-refactor
    # adapter (git show a0525e9b0d50f23c586d9526f8de18626a1a7fa9:./packages/providers-openai/...).
    baseline = None
    if len(sys.argv) == 3 and sys.argv[1] == "--baseline-adapter":
        baseline = _load_adapter(sys.argv[2])
    targets = {
        cases.OPENAI_GOLDEN: {
            case.name: cases.run_openai_case(case, baseline) for case in cases.OPENAI_CASES
        },
        cases.DIGEST_GOLDEN: dict(cases.document_digests()),
        cases.EXPORT_GOLDEN: {"bundle": cases.export_bundle_identity()},
    }
    pending: list[tuple[Path, dict[str, object]]] = []
    failed = False
    for path, computed in targets.items():
        if path == cases.DIGEST_GOLDEN and path.exists():
            # The pre-S1 v0 inventory is closed (F07): verify recorded entries, never append.
            recorded = json.loads(path.read_text("utf-8"))
            computed = {key: value for key, value in computed.items() if key in recorded}
        merged, conflicts, added = _merge(path, computed)
        if conflicts:
            failed = True
            print(f"CONFLICT {path.name}: recorded values differ for {conflicts}", file=sys.stderr)
        print(f"{path.name}: {len(added)} new, {len(computed) - len(added)} unchanged")
        pending.append((path, merged))
    if failed:
        print("Nothing written. Investigate the compatibility break.", file=sys.stderr)
        return 1
    # Finish all formatting and value checks before writing any fixture.
    formatted = [(path, _format_fixture(path, merged)) for path, merged in pending]
    for path, data in formatted:
        if path.exists() and path.read_bytes() == data:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
