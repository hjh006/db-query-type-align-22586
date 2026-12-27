from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ENGINE_DIR = Path(os.environ.get("CANDIDATE_DIR", Path(__file__).resolve().parent))
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

import engine  # noqa: E402


class BaseEngineTests(unittest.TestCase):
    def test_01_scan_basic_homogeneous(self) -> None:
        workload = {
            "tables": {
                "t1": {
                    "schema": [
                        {"name": "id", "type": "INT64"},
                        {"name": "label", "type": "VARCHAR"},
                    ],
                    "rows": [[1, "alpha"], [2, "beta"], [3, "gamma"]],
                }
            },
            "plan": {"op": "Scan", "table": "t1"},
            "batch_size": 10,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(
            res["schema"],
            [{"name": "id", "type": "INT64"}, {"name": "label", "type": "VARCHAR"}],
        )
        self.assertEqual(res["rows"], [[1, "alpha"], [2, "beta"], [3, "gamma"]])
        self.assertEqual(res["batch_sizes"], [3])

    def test_02_scan_multi_batch_chunking(self) -> None:
        workload = {
            "tables": {
                "nums": {
                    "schema": [{"name": "n", "type": "INT64"}],
                    "rows": [[10], [20], [30], [40], [50]],
                }
            },
            "plan": {"op": "Scan", "table": "nums"},
            "batch_size": 2,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["rows"], [[10], [20], [30], [40], [50]])
        self.assertEqual(res["batch_count"], 3)
        self.assertEqual(res["batch_sizes"], [2, 2, 1])

    def test_03_project_reorder_and_alias(self) -> None:
        workload = {
            "tables": {
                "users": {
                    "schema": [
                        {"name": "id", "type": "INT64"},
                        {"name": "name", "type": "VARCHAR"},
                        {"name": "active", "type": "BOOL"},
                    ],
                    "rows": [[1, "ada", True], [2, "lin", False]],
                }
            },
            "plan": {
                "op": "Project",
                "columns": ["name", "id"],
                "aliases": ["user_name", "uid"],
                "input": {"op": "Scan", "table": "users"},
            },
            "batch_size": 4,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(
            res["schema"],
            [{"name": "user_name", "type": "VARCHAR"}, {"name": "uid", "type": "INT64"}],
        )
        self.assertEqual(res["rows"], [["ada", 1], ["lin", 2]])

    def test_04_filter_simple_non_null(self) -> None:
        workload = {
            "tables": {
                "items": {
                    "schema": [
                        {"name": "sku", "type": "VARCHAR"},
                        {"name": "qty", "type": "INT64"},
                    ],
                    "rows": [["a", 5], ["b", 12], ["c", 18], ["d", 10]],
                }
            },
            "plan": {
                "op": "Filter",
                "predicate": {
                    "op": ">",
                    "left": {"col": "qty"},
                    "right": {"lit": 10, "type": "INT64"},
                },
                "input": {"op": "Scan", "table": "items"},
            },
            "batch_size": 10,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["rows"], [["b", 12], ["c", 18]])

    def test_05_filter_compound_non_null_logic(self) -> None:
        workload = {
            "tables": {
                "events": {
                    "schema": [
                        {"name": "id", "type": "INT64"},
                        {"name": "tag", "type": "VARCHAR"},
                        {"name": "ok", "type": "BOOL"},
                    ],
                    "rows": [
                        [1, "core", True],
                        [2, "core", False],
                        [3, "edge", True],
                        [4, "edge", False],
                    ],
                }
            },
            "plan": {
                "op": "Filter",
                "predicate": {
                    "op": "AND",
                    "args": [
                        {"op": "=", "left": {"col": "tag"}, "right": {"lit": "core", "type": "VARCHAR"}},
                        {"op": "NOT", "arg": {"col": "ok"}},
                    ],
                },
                "input": {"op": "Scan", "table": "events"},
            },
            "batch_size": 10,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["rows"], [[2, "core", False]])

    def test_06_distinct_homogeneous_single_batch(self) -> None:
        workload = {
            "tables": {
                "dups": {
                    "schema": [
                        {"name": "k", "type": "INT64"},
                        {"name": "v", "type": "VARCHAR"},
                    ],
                    "rows": [[1, "x"], [2, "y"], [1, "x"], [3, "z"], [2, "y"]],
                }
            },
            "plan": {
                "op": "Distinct",
                "input": {"op": "Scan", "table": "dups"},
            },
            "batch_size": 10,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(sorted(res["rows"]), [[1, "x"], [2, "y"], [3, "z"]])

    def test_07_union_all_homogeneous_same_schema(self) -> None:
        workload = {
            "tables": {
                "a": {
                    "schema": [{"name": "id", "type": "INT64"}, {"name": "s", "type": "VARCHAR"}],
                    "rows": [[1, "one"], [2, "two"]],
                },
                "b": {
                    "schema": [{"name": "id", "type": "INT64"}, {"name": "s", "type": "VARCHAR"}],
                    "rows": [[2, "two"], [3, "three"]],
                },
            },
            "plan": {
                "op": "Union",
                "all": True,
                "left": {"op": "Scan", "table": "a"},
                "right": {"op": "Scan", "table": "b"},
            },
            "batch_size": 4,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(
            sorted(res["rows"]),
            [[1, "one"], [2, "two"], [2, "two"], [3, "three"]],
        )

    def test_08_cli_sample_json(self) -> None:
        sample_path = Path(__file__).resolve().parent / "sample.json"
        engine_path = ENGINE_DIR / "engine.py"
        proc = subprocess.run(
            [sys.executable, str(engine_path), str(sample_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["rows"], [[101, "west"], [102, "east"], [103, "west"]])


if __name__ == "__main__":
    unittest.main()
