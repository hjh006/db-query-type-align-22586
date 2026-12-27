from __future__ import annotations

from decimal import Decimal
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import unittest

SOLUTION_DIR = Path(os.environ.get("CANDIDATE_DIR", Path(__file__).resolve().parent))
if str(SOLUTION_DIR) not in sys.path:
    sys.path.insert(0, str(SOLUTION_DIR))

import engine  # noqa: E402


class SolutionEngineTests(unittest.TestCase):
    def test_01_int64_decimal_exact_coercion_no_float_loss(self) -> None:
        workload = {
            "tables": {
                "left_t": {
                    "schema": [{"name": "v", "type": "INT64"}],
                    "rows": [[9007199254740992], [9007199254740993], [1]],
                },
                "right_t": {
                    "schema": [{"name": "v", "type": "DECIMAL", "scale": 2}],
                    "rows": [["9007199254740993.00"], ["1.00"], ["2.50"]],
                },
            },
            "plan": {
                "op": "Union",
                "all": False,
                "left": {"op": "Scan", "table": "left_t"},
                "right": {"op": "Scan", "table": "right_t"},
            },
            "batch_size": 2,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["schema"], [{"name": "v", "type": "DECIMAL", "scale": 2}])
        self.assertEqual(
            sorted(res["rows"]),
            [["1.00"], ["2.50"], ["9007199254740992.00"], ["9007199254740993.00"]],
        )

    def test_02_float64_promotion_neg_zero_and_nan(self) -> None:
        workload = {
            "tables": {
                "a": {
                    "schema": [{"name": "x", "type": "INT64"}],
                    "rows": [[0], [2]],
                },
                "b": {
                    "schema": [{"name": "x", "type": "FLOAT64"}],
                    "rows": [[-0.0], ["NaN"], ["NaN"], [None]],
                },
            },
            "plan": {
                "op": "Union",
                "all": False,
                "left": {"op": "Scan", "table": "a"},
                "right": {"op": "Scan", "table": "b"},
            },
            "batch_size": 2,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["schema"], [{"name": "x", "type": "FLOAT64"}])
        vals = [r[0] for r in res["rows"]]
        self.assertEqual(len(vals), 4)
        self.assertIn(0.0, vals)
        self.assertIn(2.0, vals)
        self.assertIn("NaN", vals)
        self.assertIn(None, vals)
        for v in vals:
            if isinstance(v, float) and v == 0.0:
                self.assertEqual(math.copysign(1.0, v), 1.0)

    def test_03_null_column_peer_and_unknown_resolution(self) -> None:
        workload = {
            "tables": {
                "l": {
                    "schema": [
                        {"name": "c1", "type": "NULL"},
                        {"name": "c2", "type": "DECIMAL", "scale": 3},
                        {"name": "c3", "type": "NULL"},
                    ],
                    "rows": [[None, "1.250", None]],
                },
                "r": {
                    "schema": [
                        {"name": "c1", "type": "INT64"},
                        {"name": "c2", "type": "NULL"},
                        {"name": "c3", "type": "NULL"},
                    ],
                    "rows": [[7, None, None]],
                },
            },
            "plan": {
                "op": "Union",
                "all": True,
                "left": {"op": "Scan", "table": "l"},
                "right": {"op": "Scan", "table": "r"},
            },
            "batch_size": 1,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(
            res["schema"],
            [
                {"name": "c1", "type": "INT64"},
                {"name": "c2", "type": "DECIMAL", "scale": 3},
                {"name": "c3", "type": "UNKNOWN"},
            ],
        )

    def test_04_incompatible_type_errors(self) -> None:
        for ltype, rtype in [("BOOL", "INT64"), ("VARCHAR", "INT64"), ("BOOL", "DECIMAL"), ("VARCHAR", "FLOAT64")]:
            workload = {
                "tables": {
                    "a": {"schema": [{"name": "k", "type": ltype}], "rows": []},
                    "b": {"schema": [{"name": "k", "type": rtype}], "rows": []},
                },
                "plan": {
                    "op": "Union",
                    "all": True,
                    "left": {"op": "Scan", "table": "a"},
                    "right": {"op": "Scan", "table": "b"},
                },
            }
            res = engine.run(workload)
            self.assertEqual(res["status"], "error")
            self.assertEqual(res["error"]["type"], "TypeAlignmentError")
            self.assertEqual(res["error"]["code"], "INCOMPATIBLE_TYPES")

    def test_05_int64_overflow_scan_and_sum(self) -> None:
        scan_overflow = {
            "tables": {
                "t": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[engine.INT64_MAX + 1]]}
            },
            "plan": {"op": "Scan", "table": "t"},
        }
        r1 = engine.run(scan_overflow)
        self.assertEqual(r1["status"], "error")
        self.assertEqual(r1["error"]["type"], "Int64OverflowError")
        self.assertEqual(r1["error"]["code"], "INT64_OVERFLOW")

        sum_overflow = {
            "tables": {
                "t": {
                    "schema": [{"name": "g", "type": "VARCHAR"}, {"name": "x", "type": "INT64"}],
                    "rows": [["a", engine.INT64_MAX], ["a", 1]],
                }
            },
            "plan": {
                "op": "GroupBy",
                "input": {"op": "Scan", "table": "t"},
                "group_by": ["g"],
                "aggregates": [{"func": "SUM", "col": "x", "as": "s"}],
            },
            "batch_size": 1,
        }
        r2 = engine.run(sum_overflow)
        self.assertEqual(r2["status"], "error")
        self.assertEqual(r2["error"]["code"], "INT64_OVERFLOW")

    def test_06_bool_rejected_in_int64_column_and_non_aliasing(self) -> None:
        bad = {
            "tables": {"t": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[True]]}},
            "plan": {"op": "Scan", "table": "t"},
        }
        r_bad = engine.run(bad)
        self.assertEqual(r_bad["status"], "error")
        self.assertEqual(r_bad["error"]["code"], "INVALID_VALUE_TYPE")

        good = {
            "tables": {
                "t": {
                    "schema": [{"name": "b", "type": "BOOL"}, {"name": "n", "type": "INT64"}],
                    "rows": [[True, 1], [False, 0], [True, 0], [False, 1], [True, 1]],
                }
            },
            "plan": {"op": "Distinct", "input": {"op": "Scan", "table": "t"}},
            "batch_size": 2,
        }
        r_good = engine.run(good)
        self.assertEqual(r_good["status"], "ok")
        self.assertEqual(len(r_good["rows"]), 4)

    def test_07_filter_3vl_semantics(self) -> None:
        workload = {
            "tables": {
                "t": {
                    "schema": [
                        {"name": "id", "type": "INT64"},
                        {"name": "a", "type": "INT64"},
                        {"name": "b", "type": "INT64"},
                    ],
                    "rows": [
                        [1, None, None],
                        [2, 5, 5],
                        [3, 5, 6],
                        [4, None, 5],
                    ],
                }
            },
            "plan": {
                "op": "Filter",
                "input": {"op": "Scan", "table": "t"},
                "predicate": {
                    "op": "NOT",
                    "arg": {"op": "=", "left": {"col": "a"}, "right": {"col": "b"}},
                },
            },
            "batch_size": 1,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        # Row 1 (NULL=NULL -> UNKNOWN -> NOT UNKNOWN = UNKNOWN -> filtered out)
        # Row 4 (NULL=5 -> UNKNOWN -> filtered out)
        # Only Row 3 (5=6 -> FALSE -> NOT FALSE = TRUE) passes!
        self.assertEqual(res["rows"], [[3, 5, 6]])

    def test_08_filter_is_distinct_and_not_distinct_from(self) -> None:
        workload = {
            "tables": {
                "t": {
                    "schema": [
                        {"name": "id", "type": "INT64"},
                        {"name": "a", "type": "DECIMAL"},
                        {"name": "b", "type": "INT64"},
                    ],
                    "rows": [
                        [1, None, None],
                        [2, "1.00", 1],
                        [3, "1.50", 1],
                        [4, None, 1],
                    ],
                }
            },
            "plan": {
                "op": "Filter",
                "input": {"op": "Scan", "table": "t"},
                "predicate": {
                    "op": "IS_NOT_DISTINCT_FROM",
                    "left": {"col": "a"},
                    "right": {"col": "b"},
                },
            },
            "batch_size": 2,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["rows"], [[1, None, None], [2, "1", 1]])

    def test_09_decimal_equivalence_1_0_vs_1_00(self) -> None:
        workload = {
            "tables": {
                "t": {
                    "schema": [{"name": "d", "type": "DECIMAL"}],
                    "rows": [["1.0"], ["1.00"], ["1.000"], ["-0.00"], ["0"], ["100.00"]],
                }
            },
            "plan": {"op": "Distinct", "input": {"op": "Scan", "table": "t"}},
            "batch_size": 2,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(sorted(res["rows"]), [["0"], ["1"], ["100"]])

    def test_10_intersect_and_intersect_all_multiplicity(self) -> None:
        tables = {
            "l": {
                "schema": [{"name": "k", "type": "INT64"}, {"name": "d", "type": "DECIMAL"}],
                "rows": [[1, "1.0"], [1, "1.00"], [1, "1.000"], [None, None], [None, None], [2, "5"]],
            },
            "r": {
                "schema": [{"name": "k", "type": "DECIMAL"}, {"name": "d", "type": "INT64"}],
                "rows": [["1.00", 1], ["1", 1], [None, None], [None, None], [None, None]],
            },
        }
        res_all = engine.run(
            {
                "tables": tables,
                "plan": {"op": "Intersect", "all": True, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}},
                "batch_size": 2,
            }
        )
        self.assertEqual(res_all["status"], "ok")
        self.assertEqual(len(res_all["rows"]), 4)
        self.assertEqual(res_all["rows"].count(["1", "1"]), 2)
        self.assertEqual(res_all["rows"].count([None, None]), 2)

        res_dist = engine.run(
            {
                "tables": tables,
                "plan": {"op": "Intersect", "all": False, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}},
                "batch_size": 1,
            }
        )
        self.assertEqual(res_dist["status"], "ok")
        self.assertEqual(len(res_dist["rows"]), 2)

    def test_11_except_and_except_all_multiplicity(self) -> None:
        tables = {
            "l": {
                "schema": [{"name": "k", "type": "INT64"}],
                "rows": [[1], [1], [1], [2], [None], [None], [None]],
            },
            "r": {
                "schema": [{"name": "k", "type": "INT64"}],
                "rows": [[1], [2], [2], [None]],
            },
        }
        res_all = engine.run(
            {
                "tables": tables,
                "plan": {"op": "Except", "all": True, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}},
                "batch_size": 2,
            }
        )
        self.assertEqual(res_all["status"], "ok")
        self.assertEqual(res_all["rows"].count([1]), 2)
        self.assertEqual(res_all["rows"].count([None]), 2)
        self.assertEqual(res_all["rows"].count([2]), 0)

        res_dist = engine.run(
            {
                "tables": tables,
                "plan": {"op": "Except", "all": False, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}},
                "batch_size": 1,
            }
        )
        self.assertEqual(res_dist["status"], "ok")
        self.assertEqual(res_dist["rows"], [])

    def test_12_groupby_multi_col_null_and_exact_decimal(self) -> None:
        workload = {
            "tables": {
                "sales": {
                    "schema": [
                        {"name": "dept", "type": "VARCHAR"},
                        {"name": "sub", "type": "INT64"},
                        {"name": "amt", "type": "DECIMAL", "scale": 2},
                    ],
                    "rows": [
                        [None, None, "1.00"],
                        [None, None, "1.00"],
                        [None, None, None],
                        ["a", 1, "10.25"],
                        ["a", 1, "20.75"],
                    ],
                }
            },
            "plan": {
                "op": "GroupBy",
                "input": {"op": "Scan", "table": "sales"},
                "group_by": ["dept", "sub"],
                "aggregates": [
                    {"func": "COUNT_STAR", "as": "c_all"},
                    {"func": "COUNT", "col": "amt", "as": "c_amt"},
                    {"func": "COUNT_DISTINCT", "col": "amt", "as": "cd_amt"},
                    {"func": "SUM", "col": "amt", "as": "s_amt"},
                ],
            },
            "batch_size": 1,
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        by_key = {(r[0], r[1]): r[2:] for r in res["rows"]}
        self.assertEqual(by_key[(None, None)], [3, 2, 1, "2.00"])
        self.assertEqual(by_key[("a", 1)], [2, 2, 2, "31.00"])

    def test_13_groupby_empty_global_vs_keyed(self) -> None:
        tables = {"empty": {"schema": [{"name": "k", "type": "VARCHAR"}, {"name": "v", "type": "INT64"}], "rows": []}}
        g_global = engine.run(
            {
                "tables": tables,
                "plan": {
                    "op": "GroupBy",
                    "input": {"op": "Scan", "table": "empty"},
                    "group_by": [],
                    "aggregates": [
                        {"func": "COUNT_STAR", "as": "c"},
                        {"func": "COUNT", "col": "v", "as": "cv"},
                        {"func": "COUNT_DISTINCT", "col": "v", "as": "cdv"},
                        {"func": "SUM", "col": "v", "as": "sv"},
                    ],
                },
            }
        )
        self.assertEqual(g_global["status"], "ok")
        self.assertEqual(g_global["rows"], [[0, 0, 0, None]])

        g_keyed = engine.run(
            {
                "tables": tables,
                "plan": {
                    "op": "GroupBy",
                    "input": {"op": "Scan", "table": "empty"},
                    "group_by": ["k"],
                    "aggregates": [{"func": "COUNT_STAR", "as": "c"}],
                },
            }
        )
        self.assertEqual(g_keyed["status"], "ok")
        self.assertEqual(g_keyed["rows"], [])

    def test_14_batch_size_invariance(self) -> None:
        tables = {
            "t1": {
                "schema": [{"name": "k", "type": "INT64"}, {"name": "v", "type": "DECIMAL", "scale": 2}],
                "rows": [[1, "1.10"], [2, "2.20"], [1, "1.10"], [None, "3.30"], [3, None], [2, "4.40"], [1, "5.50"]],
            }
        }
        plan = {
            "op": "GroupBy",
            "input": {"op": "Scan", "table": "t1"},
            "group_by": ["k"],
            "aggregates": [
                {"func": "COUNT_STAR", "as": "cnt"},
                {"func": "COUNT_DISTINCT", "col": "v", "as": "cd"},
                {"func": "SUM", "col": "v", "as": "s"},
            ],
        }
        baseline = None
        for bs in (1, 2, 3, 7, 50):
            res = engine.run({"tables": tables, "plan": plan, "batch_size": bs})
            self.assertEqual(res["status"], "ok")
            for sz in res["batch_sizes"]:
                self.assertTrue(1 <= sz <= bs)
            canon = sorted(res["rows"], key=lambda r: (r[0] is None, str(r[0])))
            if baseline is None:
                baseline = canon
            else:
                self.assertEqual(canon, baseline)

    def test_15_partial_consume_reopen_groupby_and_distinct_direct_api(self) -> None:
        tables = {
            "t": {
                "schema": [{"name": "k", "type": "VARCHAR"}, {"name": "v", "type": "INT64"}],
                "rows": [["a", 1], ["b", 2], ["c", 3], ["a", 4], ["b", 5], ["d", 6]],
            }
        }
        plan = {
            "op": "GroupBy",
            "input": {"op": "Scan", "table": "t"},
            "group_by": ["k"],
            "aggregates": [{"func": "COUNT_STAR", "as": "c"}, {"func": "SUM", "col": "v", "as": "s"}],
        }
        op = engine.build_operator(plan)
        op.open(engine.ExecutionContext(tables=tables, batch_size=1))
        first = op.next_batch()
        self.assertIsNotNone(first)
        self.assertEqual(first.num_rows, 1)
        # Mid-stream reopen WITHOUT explicit close and WITHOUT reaching EOF
        op.reopen(engine.ExecutionContext(tables=tables, batch_size=2))
        all_rows = []
        while (b := op.next_batch()) is not None:
            self.assertTrue(1 <= b.num_rows <= 2)
            all_rows.extend(b.to_rows())
        # Idempotent EOF check
        self.assertIsNone(op.next_batch())
        self.assertIsNone(op.next_batch())
        op.close()
        self.assertEqual(sorted(all_rows), [["a", 2, 5], ["b", 2, 7], ["c", 1, 3], ["d", 1, 6]])

    def test_16_partial_consume_reopen_intersect_all_and_except_all(self) -> None:
        tables = {
            "l": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [1], [2], [2], [3]]},
            "r": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [1], [2]]},
        }
        for op_name, expected in [("Intersect", [[1], [1], [2]]), ("Except", [[2], [3]])]:
            workload = {
                "tables": tables,
                "plan": {"op": op_name, "all": True, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}},
                "runs": [
                    {"action": "open", "batch_size": 1, "max_batches": 1},
                    {"action": "reopen", "batch_size": 2, "check_eof_idempotent": True},
                ],
            }
            res = engine.run(workload)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(len(res["runs"][0]["rows"]), 1)
            self.assertFalse(res["runs"][0]["eof"])
            self.assertEqual(sorted(res["runs"][1]["rows"]), expected)
            self.assertTrue(res["runs"][1]["eof"])

    def test_17_reopen_with_new_tables_no_distinct_residue(self) -> None:
        t_a = {"t": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [2], [3]]}}
        t_b = {"t": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [2], [1]]}}
        workload = {
            "tables": t_a,
            "plan": {"op": "Distinct", "input": {"op": "Scan", "table": "t"}},
            "runs": [
                {"action": "open", "batch_size": 1, "max_batches": 2},
                {"action": "reopen", "batch_size": 2, "tables": t_b},
            ],
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(sorted(res["runs"][1]["rows"]), [[1], [2]])

    def test_18_direct_exception_classes_and_cli_roundtrip(self) -> None:
        op = engine.build_operator(
            {
                "op": "Union",
                "all": True,
                "left": {"op": "Scan", "table": "a"},
                "right": {"op": "Scan", "table": "b"},
            }
        )
        ctx = engine.ExecutionContext(
            tables={
                "a": {"schema": [{"name": "x", "type": "BOOL"}], "rows": [[True]]},
                "b": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1]]},
            }
        )
        with self.assertRaises(engine.TypeAlignmentError) as cm:
            op.open(ctx)
        self.assertEqual(cm.exception.code, "INCOMPATIBLE_TYPES")

        sample_path = Path(__file__).resolve().parent.parent / "starter" / "sample.json"
        proc = subprocess.run(
            [sys.executable, str(SOLUTION_DIR / "engine.py"), str(sample_path)],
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
