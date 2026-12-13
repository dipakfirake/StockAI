from __future__ import annotations

import pytest

from backend.services.eval_harness import run_all_evals_suite, run_phase3_eval_suite


@pytest.mark.asyncio
async def test_phase3_eval_suite_all_pass():
    res = await run_phase3_eval_suite()
    assert res["total_evals"] == 8
    failed = [r for r in res["results"] if not r["passed"]]
    assert res["evals_passed"] == 8, f"Failed Phase 3 evals: {failed}"

    combined = await run_all_evals_suite()
    assert combined["total_evals"] >= 42
    assert combined["evals_passed"] == combined["total_evals"]
