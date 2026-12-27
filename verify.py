from __future__ import annotations

import argparse
import ast
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from typing import Any, Dict, List, Optional, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parent
TESTS_DIR = REPO_ROOT / "tests"

if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import cases as cases_mod  # noqa: E402
import runner as runner_mod  # noqa: E402


REQUIRED_FILES = [
    "README.md",
    "task.md",
    "instruction.md",
    "task.toml",
    "ENVIRONMENT.md",
    "RUBRIC.md",
    "BLOCKING.md",
    "SOURCES.md",
    "environment/Dockerfile",
    "starter/README.md",
    "starter/SEED.txt",
    "starter/sample.json",
    "starter/engine.py",
    "starter/test_base.py",
    "solution/engine.py",
    "solution/test.py",
    "solution/notes.md",
    "solution/answer.patch",
    "solution/solve.sh",
    "solution/review.json",
    "tests/oracle.py",
    "tests/cases.py",
    "tests/mutation.json",
    "tests/runner.py",
    "tests/weights.json",
    "tests/test.sh",
    "verify.py",
]


def _is_stdlib_module(mod_name: str, local_names: Set[str]) -> bool:
    if mod_name in local_names or mod_name == "__future__":
        return True
    if hasattr(sys, "stdlib_module_names"):
        if mod_name in sys.stdlib_module_names:
            return True
    if mod_name in sys.builtin_module_names:
        return True
    spec = importlib.util.find_spec(mod_name)
    if spec is None:
        return False
    if spec.origin in (None, "built-in", "frozen"):
        return True
    stdlib_dir = Path(sysconfig.get_paths()["stdlib"]).resolve()
    try:
        origin_path = Path(spec.origin).resolve()
        return stdlib_dir in origin_path.parents or origin_path == stdlib_dir
    except Exception:
        return False


def _collect_top_imports(py_path: Path) -> Set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    mods: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                mods.add(node.module.split(".")[0])
    return mods


def check_static_integrity(skip_frozen: bool = False) -> Tuple[bool, List[str]]:
    errors: List[str] = []

    if sys.version_info < (3, 9):
        errors.append(f"Python >= 3.9 required, got {sys.version}")

    for rel in REQUIRED_FILES:
        if not (REPO_ROOT / rel).is_file():
            errors.append(f"Missing required file: {rel}")

    if errors:
        return False, errors

    # Zero third-party imports check
    local_allowed = {"engine", "cases", "oracle", "runner"}
    py_files = [
        REPO_ROOT / "starter" / "engine.py",
        REPO_ROOT / "starter" / "test_base.py",
        REPO_ROOT / "solution" / "engine.py",
        REPO_ROOT / "solution" / "test.py",
        REPO_ROOT / "tests" / "oracle.py",
        REPO_ROOT / "tests" / "cases.py",
        REPO_ROOT / "tests" / "runner.py",
        REPO_ROOT / "verify.py",
    ]
    for pf in py_files:
        for mod in sorted(_collect_top_imports(pf)):
            if not _is_stdlib_module(mod, local_allowed):
                errors.append(f"Non-stdlib import '{mod}' detected in {pf.relative_to(REPO_ROOT)}")

    # Oracle independence check
    oracle_imports = _collect_top_imports(REPO_ROOT / "tests" / "oracle.py")
    forbidden_oracle = oracle_imports & {"engine", "starter", "solution"}
    if forbidden_oracle:
        errors.append(f"Oracle must not import engine/starter/solution: {sorted(forbidden_oracle)}")

    # Verify answer.patch transforms starter/engine.py into solution/engine.py cleanly
    patch_path = REPO_ROOT / "solution" / "answer.patch"
    if patch_path.stat().st_size == 0:
        errors.append("solution/answer.patch is empty")
    elif not skip_frozen:
        with tempfile.TemporaryDirectory(prefix="verify_patch_") as tmp:
            tmp_engine = Path(tmp) / "engine.py"
            shutil.copy2(REPO_ROOT / "starter" / "engine.py", tmp_engine)
            proc = subprocess.run(
                ["patch", "-u", str(tmp_engine), str(patch_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                errors.append(f"answer.patch failed to apply cleanly: {proc.stdout} {proc.stderr}")
            else:
                patched = tmp_engine.read_text(encoding="utf-8")
                expected = (REPO_ROOT / "solution" / "engine.py").read_text(encoding="utf-8")
                if patched != expected:
                    errors.append("Patched starter/engine.py does not match solution/engine.py")

    frozen_path = TESTS_DIR / "frozen.json"
    if not skip_frozen and frozen_path.is_file():
        import hashlib

        frozen_map = json.loads(frozen_path.read_text(encoding="utf-8"))
        for rel, exp in sorted(frozen_map.items()):
            fp = REPO_ROOT / rel
            if not fp.is_file() or fp.is_symlink():
                errors.append(f"B0: missing frozen file {rel}")
            elif hashlib.sha256(fp.read_bytes()).hexdigest() != exp:
                errors.append(f"B0: sha256 mismatch for {rel}")

    return len(errors) == 0, errors


def build_mutant_dir(tmp_root: Path) -> Path:
    mut_cfg = json.loads((TESTS_DIR / "mutation.json").read_text(encoding="utf-8"))
    mut_dir = tmp_root / "mutant"
    mut_dir.mkdir(parents=True, exist_ok=True)
    target_name = mut_cfg["target_file"]
    src = (REPO_ROOT / "solution" / target_name).read_text(encoding="utf-8")
    search = mut_cfg["search"]
    replace = mut_cfg["replace"]
    if search not in src:
        raise RuntimeError(f"Mutation search snippet not found in solution/{target_name}")
    if src.count(search) != 1:
        raise RuntimeError(f"Mutation search snippet matched {src.count(search)} times (expected 1)")
    mutated = src.replace(search, replace, 1)
    (mut_dir / target_name).write_text(mutated, encoding="utf-8")
    return mut_dir


def run_all(case_id: Optional[str] = None, skip_frozen: bool = False) -> int:
    ok_static, static_errors = check_static_integrity(skip_frozen=skip_frozen)
    if not ok_static:
        print("STATIC INTEGRITY FAILED:")
        for err in static_errors:
            print(f"  - {err}")
        return 1

    targets: Tuple[str, ...]
    if (REPO_ROOT / "trial" / "engine.py").is_file():
        targets = ("starter", "solution", "mutant", "trial")
    else:
        targets = ("starter", "solution", "mutant")

    print(f"Running ClawHunt B6 verifier (Python {sys.version.split()[0]}, platform={sys.platform})")
    print(f"Targets: {', '.join(targets)}")
    print("-" * 78)

    overall_ok = True
    with tempfile.TemporaryDirectory(prefix="clawhunt_b6_mut_") as tmp_str:
        tmp_root = Path(tmp_str)
        for target in targets:
            if target == "mutant":
                cand_dir = build_mutant_dir(tmp_root)
                run_cand_tests = False
            else:
                cand_dir = REPO_ROOT / target
                run_cand_tests = target == "solution"

            report = runner_mod.evaluate_candidate(
                candidate_dir=cand_dir,
                case_id=case_id,
                run_base=True,
                run_candidate_tests=run_cand_tests,
            )

            base_ok = bool(report["base_tests"] and report["base_tests"]["passed"])
            cand_ok = True if report["candidate_tests"] is None else bool(report["candidate_tests"]["passed"])
            cat_summary = " ".join(f"{k}:{v['passed']}/{v['total']}" for k, v in sorted(report["categories"].items()))
            unit_label = "N/A " if report["candidate_tests"] is None else ("PASS" if cand_ok else "FAIL")
            print(
                f"[{target:8s}] base={'PASS' if base_ok else 'FAIL'} "
                f"unit={unit_label} "
                f"hidden={report['cases_passed']:2d}/{report['cases_total']:2d} ({cat_summary}) "
                f"score={report['weighted_score']:.4f} blockers={report['blocker_count']}"
            )

            if case_id is not None:
                continue

            if target == "starter":
                if not base_ok:
                    print("  ERROR: starter MUST pass 100% of starter/test_base.py!")
                    overall_ok = False
                if report["cases_passed"] == report["cases_total"]:
                    print("  ERROR: starter unexpectedly passed all hidden tests!")
                    overall_ok = False
            elif target == "solution":
                if not base_ok:
                    print("  ERROR: solution failed starter/test_base.py!")
                    overall_ok = False
                if not cand_ok:
                    print("  ERROR: solution failed solution/test.py!")
                    overall_ok = False
                if report["cases_passed"] != report["cases_total"] or report["blocker_count"] != 0:
                    print("  ERROR: solution did not pass 100% of hidden cases with 0 blockers!")
                    for r in report["results"]:
                        if not r["passed"]:
                            print(f"    FAIL {r['id']}: {r['reason']}")
                    overall_ok = False
            elif target == "mutant":
                if not base_ok:
                    print("  WARNING: mutant broke base tests (expected subtle mutant passing base tests)")
                if report["cases_passed"] == report["cases_total"]:
                    print("  ERROR: mutant was NOT caught by hidden test suite!")
                    overall_ok = False
                else:
                    caught = [r["id"] for r in report["results"] if not r["passed"]]
                    print(f"           mutant caught cleanly by {len(caught)} hidden case(s): {', '.join(caught)}")

    print("-" * 78)
    if overall_ok:
        print("VERIFICATION PASSED")
        return 0
    print("VERIFICATION FAILED")
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark verifier for db-query-type-align-22586")
    parser.add_argument("--all", action="store_true", help="Verify starter, solution, mutant (and trial if present)")
    parser.add_argument("--candidate", type=str, default=None, help="Verify a specific candidate directory")
    parser.add_argument("--case", type=str, default=None, help="Filter to a single hidden case id")
    parser.add_argument("--list", action="store_true", help="List all hidden test cases")
    parser.add_argument("--skip-frozen", action="store_true", help="Skip frozen patch/tree checks")
    args = parser.parse_args(argv)

    if args.list:
        for c in cases_mod.get_cases():
            blk = " [BLOCKING]" if c.get("blocking") else ""
            print(f"{c['id']} ({c['category']}){blk}: {c['title']}")
        return 0

    if args.candidate:
        cand_path = Path(args.candidate)
        if not cand_path.is_absolute():
            cand_path = REPO_ROOT / cand_path
        report = runner_mod.evaluate_candidate(
            candidate_dir=cand_path,
            case_id=args.case,
            run_base=True,
            run_candidate_tests=(cand_path / "test.py").is_file(),
        )
        base_ok = bool(report["base_tests"] and report["base_tests"]["passed"])
        cand_ok = True if report["candidate_tests"] is None else bool(report["candidate_tests"]["passed"])
        print(
            f"Candidate: {cand_path} | base={'PASS' if base_ok else 'FAIL'} | "
            f"hidden={report['cases_passed']}/{report['cases_total']} | "
            f"score={report['weighted_score']:.4f} | blockers={report['blocker_count']}"
        )
        for r in report["results"]:
            if not r["passed"]:
                print(f"  FAIL {r['id']}: {r['reason']}")
        ok = base_ok and cand_ok and report["cases_passed"] == report["cases_total"] and report["blocker_count"] == 0
        return 0 if ok else 1

    # Default or --all
    return run_all(case_id=args.case, skip_frozen=args.skip_frozen)


if __name__ == "__main__":
    raise SystemExit(main())
