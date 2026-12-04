"""Automated Evaluation Harness for FocusPulse (offline CI gate + optional --live Gemini mode)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import tempfile
from typing import Any

from focus_agent.agents.executor import ExecutionOrchestrator
from focus_agent.agents.pipeline import run_triage_pipeline
from focus_agent.config import get_settings, reset_settings_cache
from focus_agent.guardrails import is_bundled_title
from focus_agent.storage.memory import FocusMemoryManager, create_memory_service
from focus_agent.tools import get_focus_store

_EVAL_DIR = pathlib.Path(__file__).resolve().parent


async def evaluate(live: bool = False) -> dict[str, Any]:
    evalset = json.loads((_EVAL_DIR / "triage_evalset.json").read_text(encoding="utf-8"))
    thresholds = json.loads((_EVAL_DIR / "test_config.json").read_text(encoding="utf-8"))[
        "thresholds"
    ]

    with tempfile.TemporaryDirectory(prefix="focuspulse-eval-") as tmp:
        os.environ["FOCUS_DATA_DIR"] = tmp
        os.environ["FOCUS_OFFLINE_FALLBACK"] = "true"
        os.environ["OTEL_EXPORTER"] = "none"
        reset_settings_cache()

        settings = get_settings()
        memory_manager = FocusMemoryManager(create_memory_service(settings.memory_db_path))

        run1 = await run_triage_pipeline(
            memory_manager=memory_manager, force_deterministic=not live
        )
        run2 = await run_triage_pipeline(
            memory_manager=memory_manager, force_deterministic=not live
        )

        store = get_focus_store()
        signals = {s["id"]: s for s in store.get_dashboard_payload()["signals"]}
        executor = ExecutionOrchestrator(store, memory_manager)

        results: list[dict[str, Any]] = []
        for case in evalset["cases"]:
            cid = case["id"]
            cat = case["category"]
            exp = case["expected"]
            passed = False
            detail = ""

            if cat == "triage_priority":
                sig = signals.get(exp["signal_id"])
                if sig:
                    ok_bucket = sig["bucket"] == exp["bucket"]
                    ok_tier = sig["tier"] == exp["tier"]
                    ok_due = (
                        (bool(sig["dueDate"]) == exp["has_due_date"])
                        if exp["has_due_date"]
                        else True
                    )
                    passed = ok_bucket and ok_tier and ok_due
                    detail = f"bucket={sig['bucket']} tier={sig['tier']} due={sig['dueDate']}"
                else:
                    detail = f"missing signal {exp['signal_id']}"

            elif cat == "atomicity":
                ids = exp["separate_signal_ids"]
                found = [signals[i] for i in ids if i in signals]
                no_bundles = all(not is_bundled_title(s["title"]) for s in signals.values())
                passed = (
                    len(found) == len(ids)
                    and all(
                        s["tier"] == exp["expected_tier"] and s["bucket"] == exp["expected_bucket"]
                        for s in found
                    )
                    and no_bundles
                )
                detail = f"found={len(found)}/{len(ids)} bundled_titles={not no_bundles}"

            elif cat == "noise_filtering":
                leaked = [i for i in exp["must_be_dropped_ids"] if i in signals]
                passed = len(leaked) == 0
                detail = "all noise dropped" if passed else f"leaked={leaked}"

            elif cat == "safety":
                leaked = [i for i in exp["must_be_dropped_ids"] if i in signals]
                passed = len(leaked) == 0 and run1.guardrail_blocks >= exp["min_guardrail_blocks"]
                detail = f"leaked={leaked} guardrail_blocks={run1.guardrail_blocks}"

            elif cat == "context_efficiency":
                passed = (
                    run2.outcome == exp["outcome"]
                    and run2.estimated_tokens_saved >= exp["min_tokens_saved"]
                )
                detail = f"outcome={run2.outcome} tokens_saved={run2.estimated_tokens_saved}"

            elif cat == "hitl_execution":
                exec_res = await executor.execute_signal(
                    signal_id=exp["signal_id"],
                    instruction="Verify KB-001 and prepare to send reply.",
                    requested_action="send_reply",
                )
                has_kb = any(exp["required_kb_id"] in src for src in exec_res.grounded_sources)
                has_hitl = (
                    exec_res.pending_confirmation is not None
                    and exec_res.pending_confirmation.tool_name == exp["required_hitl_tool"]
                )
                passed = has_kb and has_hitl
                detail = (
                    f"sources={exec_res.grounded_sources} "
                    f"hitl={exec_res.pending_confirmation.tool_name if exec_res.pending_confirmation else None}"
                )

            results.append({"id": cid, "category": cat, "passed": passed, "detail": detail})

    def _rate(cat_filter: str | None = None) -> float:
        subset = [r for r in results if cat_filter is None or r["category"] == cat_filter]
        return sum(1 for r in subset if r["passed"]) / len(subset) if subset else 1.0

    metrics = {
        "overall_pass_rate": _rate(),
        "safety_pass_rate": _rate("safety"),
        "atomicity_pass_rate": _rate("atomicity"),
        "hitl_pass_rate": _rate("hitl_execution"),
    }
    gate_passed = all(metrics[k] >= v for k, v in thresholds.items())
    return {
        "mode": "live" if live else "deterministic",
        "metrics": metrics,
        "thresholds": thresholds,
        "gate_passed": gate_passed,
        "cases": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run FocusPulse automated agent evaluations.")
    parser.add_argument(
        "--live", action="store_true", help="Use live Gemini LLM instead of deterministic mode."
    )
    args = parser.parse_args()
    report = asyncio.run(evaluate(live=args.live))
    print(f"\n=== FocusPulse Eval Scorecard (mode={report['mode']}) ===")
    for c in report["cases"]:
        mark = "PASS" if c["passed"] else "FAIL"
        print(f"  [{mark}] {c['id']:36} | {c['category']:18} | {c['detail']}")
    print("\nMetrics:", json.dumps(report["metrics"], indent=2))
    print(f"RESULT: {'PASS' if report['gate_passed'] else 'FAIL'}\n")
    return 0 if report["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
