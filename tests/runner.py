from __future__ import annotations

import argparse
from collections import Counter
import copy
import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import traceback
from typing import Any, Dict, List, Optional, Tuple

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent

if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import cases as cases_mod  # noqa: E402
import oracle as oracle_mod  # noqa: E402


def _load_candidate_engine(candidate_dir: Path) -> Any:
    engine_path = candidate_dir / "engine.py"
    if not engine_path.is_file():
        raise FileNotFoundError(f"Candidate engine.py not found at {engine_path}")
    mod_name = f"_candidate_engine_{abs(hash(str(engine_path.resolve())))}"
    spec = importlib.util.spec_from_file_location(mod_name, str(engine_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to create module spec for {engine_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(mod_name, None)
    return module


def _strict_cell_token(val: Any) -> Tuple[str, Any]:
    if val is None:
        return ("NoneType", None)
    if isinstance(val, bool):
        return ("bool", val)
    if isinstance(val, int):
        return ("int", val)
    if isinstance(val, float):
        if math.isnan(val):
            return ("float_raw_nan", "INVALID_RAW_NAN")
        if math.isinf(val):
            return ("float_raw_inf", str(val))
        if val == 0.0:
            sign = math.copysign(1.0, val)
            if sign < 0:
                return ("float_neg_zero", "-0.0")
            return ("float", 0.0)
        return ("float", val)
    if isinstance(val, str):
        return ("str", val)
    return (type(val).__name__, repr(val))


def _row_multiset(rows: List[List[Any]]) -> Counter:
    return Counter(tuple(_strict_cell_token(cell) for cell in row) for row in rows)


def _check_batch_sizes(batch_sizes: Any, max_batch_size: int, total_rows: int) -> Optional[str]:
    if not isinstance(batch_sizes, list):
        return f"batch_sizes must be a list, got {type(batch_sizes).__name__}"
    for idx, sz in enumerate(batch_sizes):
        if not isinstance(sz, int) or isinstance(sz, bool) or sz <= 0 or sz > max_batch_size:
            return f"batch_sizes[{idx}]={sz!r} violates 1 <= size <= {max_batch_size}"
    if sum(batch_sizes) != total_rows:
        return f"sum(batch_sizes)={sum(batch_sizes)} != len(rows)={total_rows}"
    return None


def _compare_result(actual: Any, expected: Dict[str, Any]) -> Tuple[bool, str]:
    if not isinstance(actual, dict):
        return False, f"Candidate returned non-dict: {type(actual).__name__}"

    # Verify strict JSON serializability (no raw NaN / Infinity / Decimal objects leaked)
    try:
        json.dumps(actual, allow_nan=False)
    except (TypeError, ValueError) as exc:
        return False, f"Output is not strict JSON-serializable: {exc}"

    exp_status = expected["status"]
    act_status = actual.get("status")
    if act_status != exp_status:
        return False, f"Status mismatch: expected {exp_status!r}, got {act_status!r} ({actual.get('error')})"

    if exp_status == "error":
        exp_err = expected["error"]
        act_err = actual.get("error")
        if not isinstance(act_err, dict):
            return False, f"Error payload missing or non-dict: {act_err!r}"
        if act_err.get("type") != exp_err["type"]:
            return False, f"Error type mismatch: expected {exp_err['type']!r}, got {act_err.get('type')!r}"
        if act_err.get("code") != exp_err["code"]:
            return False, f"Error code mismatch: expected {exp_err['code']!r}, got {act_err.get('code')!r}"
        return True, "ok"

    # Multi-run lifecycle comparison
    if "runs" in expected:
        act_runs = actual.get("runs")
        exp_runs = expected["runs"]
        if not isinstance(act_runs, list) or len(act_runs) != len(exp_runs):
            return False, f"Runs count mismatch: expected {len(exp_runs)}, got {len(act_runs) if isinstance(act_runs, list) else type(act_runs).__name__}"
        for idx, (ar, er) in enumerate(zip(act_runs, exp_runs)):
            if er["action"] == "close":
                if ar.get("action") != "close":
                    return False, f"Run {idx}: expected close action"
                continue
            if ar.get("schema") != er["schema"]:
                return False, f"Run {idx}: schema mismatch: expected {er['schema']}, got {ar.get('schema')}"
            act_rows = ar.get("rows")
            if not isinstance(act_rows, list):
                return False, f"Run {idx}: rows must be a list"
            bs_err = _check_batch_sizes(ar.get("batch_sizes"), er["batch_size"], len(act_rows))
            if bs_err:
                return False, f"Run {idx}: {bs_err}"
            exp_ms = _row_multiset(er["full_rows"])
            act_ms = _row_multiset(act_rows)
            if er["partial"]:
                max_b = er["max_batches"]
                if len(ar["batch_sizes"]) > max_b:
                    return False, f"Run {idx} (partial): yielded {len(ar['batch_sizes'])} batches > max_batches={max_b}"
                for k, cnt in act_ms.items():
                    if cnt > exp_ms.get(k, 0):
                        return False, f"Run {idx} (partial): unexpected row {k!r} count {cnt} > oracle {exp_ms.get(k, 0)}"
            else:
                if ar.get("eof") is not True:
                    return False, f"Run {idx} (full): expected eof=True, got {ar.get('eof')!r}"
                if act_ms != exp_ms:
                    return False, f"Run {idx} (full): multiset mismatch:\n  expected={er['full_rows']}\n  actual={act_rows}"
        return True, "ok"

    # Single-run comparison
    if actual.get("schema") != expected["schema"]:
        return False, f"Schema mismatch: expected {expected['schema']}, got {actual.get('schema')}"
    act_rows = actual.get("rows")
    if not isinstance(act_rows, list):
        return False, f"rows must be a list, got {type(act_rows).__name__}"
    bs_err = _check_batch_sizes(actual.get("batch_sizes"), expected["batch_size"], len(act_rows))
    if bs_err:
        return False, bs_err
    act_ms = _row_multiset(act_rows)
    exp_ms = _row_multiset(expected["rows"])
    if act_ms != exp_ms:
        return False, f"Row multiset mismatch:\n  expected={expected['rows']}\n  actual={act_rows}"
    return True, "ok"


def run_unittest_file(test_file: Path, candidate_dir: Path) -> Dict[str, Any]:
    env = os.environ.copy()
    env["CANDIDATE_DIR"] = str(candidate_dir.resolve())
    proc = subprocess.run(
        [sys.executable, str(test_file), "-v"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        check=False,
    )
    return {
        "file": str(test_file),
        "passed": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def evaluate_candidate(
    candidate_dir: Path,
    case_id: Optional[str] = None,
    run_base: bool = True,
    run_candidate_tests: bool = False,
) -> Dict[str, Any]:
    weights_cfg = json.loads((TESTS_DIR / "weights.json").read_text(encoding="utf-8"))
    cat_weights: Dict[str, float] = weights_cfg["category_weights"]
    all_cases = cases_mod.get_cases()
    if case_id is not None:
        selected = [c for c in all_cases if c["id"] == case_id]
        if not selected:
            raise ValueError(f"Unknown case id: {case_id}")
    else:
        selected = all_cases

    mod = _load_candidate_engine(candidate_dir)

    case_results: List[Dict[str, Any]] = []
    category_counts: Dict[str, Dict[str, int]] = {}
    blockers: List[str] = []

    for case in selected:
        cid = case["id"]
        cat = case["category"]
        category_counts.setdefault(cat, {"passed": 0, "total": 0})
        category_counts[cat]["total"] += 1

        expected = oracle_mod.evaluate(copy.deepcopy(case["workload"]))
        try:
            actual = mod.run(copy.deepcopy(case["workload"]))
            ok, reason = _compare_result(actual, expected)
        except Exception as exc:
            ok = False
            reason = f"Unhandled {type(exc).__name__}: {exc}"

        if ok:
            category_counts[cat]["passed"] += 1
        elif case.get("blocking", False):
            blockers.append(cid)

        case_results.append(
            {
                "id": cid,
                "category": cat,
                "blocking": bool(case.get("blocking", False)),
                "passed": ok,
                "reason": reason,
            }
        )

    weighted_score = 0.0
    total_weight = 0.0
    for cat, stats in category_counts.items():
        w = cat_weights.get(cat, 0.0)
        if stats["total"] > 0 and w > 0:
            weighted_score += w * (stats["passed"] / stats["total"])
            total_weight += w
    if total_weight > 0:
        weighted_score = round(weighted_score / total_weight, 6)

    base_res = None
    if run_base:
        base_res = run_unittest_file(REPO_ROOT / "starter" / "test_base.py", candidate_dir)

    cand_test_res = None
    cand_test_path = candidate_dir / "test.py"
    if run_candidate_tests and cand_test_path.is_file():
        cand_test_res = run_unittest_file(cand_test_path, candidate_dir)

    passed_total = sum(1 for r in case_results if r["passed"])
    return {
        "candidate": str(candidate_dir),
        "cases_passed": passed_total,
        "cases_total": len(case_results),
        "categories": category_counts,
        "weighted_score": weighted_score,
        "blockers": blockers,
        "blocker_count": len(blockers),
        "base_tests": base_res,
        "candidate_tests": cand_test_res,
        "results": case_results,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Hidden oracle runner for db-query-type-align-22586")
    parser.add_argument("--candidate", type=str, default=str(REPO_ROOT / "solution"), help="Candidate directory containing engine.py")
    parser.add_argument("--case", type=str, default=None, help="Run a single hidden case by id")
    parser.add_argument("--list", action="store_true", help="List all hidden cases and exit")
    parser.add_argument("--skip-base", action="store_true", help="Skip starter/test_base.py")
    parser.add_argument("--run-candidate-tests", action="store_true", help="Also run <candidate>/test.py if present")
    parser.add_argument("--json", action="store_true", help="Output full JSON report")
    parser.add_argument("--reward-file", type=str, default=None, help="Write scalar reward (0 or 1) to path")
    args = parser.parse_args(argv)

    if args.list:
        for c in cases_mod.get_cases():
            blk = " [BLOCKING]" if c.get("blocking") else ""
            print(f"{c['id']} ({c['category']}){blk}: {c['title']}")
        return 0

    report = evaluate_candidate(
        candidate_dir=Path(args.candidate),
        case_id=args.case,
        run_base=not args.skip_base,
        run_candidate_tests=args.run_candidate_tests,
    )

    all_passed = (
        report["cases_passed"] == report["cases_total"]
        and report["blocker_count"] == 0
        and (report["base_tests"] is None or report["base_tests"]["passed"])
        and (report["candidate_tests"] is None or report["candidate_tests"]["passed"])
    )

    if args.reward_file:
        rpath = Path(args.reward_file)
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rpath.write_text("1\n" if all_passed else "0\n", encoding="utf-8")

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        base_str = "SKIP" if report["base_tests"] is None else ("PASS" if report["base_tests"]["passed"] else "FAIL")
        cand_str = "SKIP" if report["candidate_tests"] is None else ("PASS" if report["candidate_tests"]["passed"] else "FAIL")
        print(
            f"Candidate: {report['candidate']} | "
            f"Base: {base_str} | CandTests: {cand_str} | "
            f"Hidden: {report['cases_passed']}/{report['cases_total']} | "
            f"Score: {report['weighted_score']:.4f} | Blockers: {report['blocker_count']}"
        )
        for cat, st in sorted(report["categories"].items()):
            print(f"  - {cat:6s}: {st['passed']}/{st['total']}")
        failures = [r for r in report["results"] if not r["passed"]]
        if failures:
            print("Failures:")
            for f in failures:
                blk = " [BLOCKING]" if f["blocking"] else ""
                print(f"  FAIL {f['id']}{blk}: {f['reason']}")

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
