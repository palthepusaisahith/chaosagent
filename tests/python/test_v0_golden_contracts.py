"""S1.0 golden compatibility tests: v0 behaviour, digests and export bytes must not change.

Baselines were recorded from the pre-Stage-1 code before any production change. A failure
here is a v0 compatibility break; never re-record an existing golden to silence it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import _golden_cases as cases
import pytest


def _load(path: Path) -> dict[str, object]:
    return cast(dict[str, object], json.loads(path.read_text("utf-8")))


OPENAI_GOLDEN = _load(cases.OPENAI_GOLDEN)
DIGEST_GOLDEN = _load(cases.DIGEST_GOLDEN)
EXPORT_GOLDEN = _load(cases.EXPORT_GOLDEN)


def test_every_recorded_openai_case_is_still_defined() -> None:
    assert set(OPENAI_GOLDEN) == {case.name for case in cases.OPENAI_CASES}
    assert len(OPENAI_GOLDEN) >= 20


@pytest.mark.parametrize("case", cases.OPENAI_CASES, ids=lambda case: case.name)
def test_openai_responses_v0_behaviour_is_byte_identical(case: cases.OpenAICase) -> None:
    """Request JSON, client options, AgentOutput and error class/message are pinned."""
    assert cases.run_openai_case(case) == OPENAI_GOLDEN[case.name]


PRE_S1_INVENTORY_SIZE = 49  # 29 benchmark documents + 20 contract schema files, pre-S1


def test_v0_documents_and_schemas_are_unchanged() -> None:
    """The closed pre-S1 inventory: exactly these 49 values, never extended by later stages."""
    assert len(DIGEST_GOLDEN) == PRE_S1_INVENTORY_SIZE
    assert not any("-v1." in path for path in DIGEST_GOLDEN), "v1 pins live in S1.1 fixtures"
    current = cases.document_digests()
    for path, recorded in DIGEST_GOLDEN.items():
        assert path in current, f"recorded v0 document {path} disappeared"
        assert current[path] == recorded, f"v0 document or canonical digest changed: {path}"


def test_export_bundle_v0_bytes_are_unchanged() -> None:
    assert cases.export_bundle_identity() == EXPORT_GOLDEN["bundle"]
