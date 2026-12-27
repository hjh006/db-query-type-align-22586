from __future__ import annotations

from decimal import Decimal
import itertools
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Dict, List, Sequence

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import engine  # noqa: E402


def _canon_cell(v: Any) -> Any:
    if v is None:
        return ("NULL",)
    if isinstance(v, bool):
        return ("BOOL", v)
    if isinstance(v, int):
        return ("INT", v)
    if isinstance(v, float):
        if math.isnan(v):
            return ("FLOAT", "NAN")
        return ("FLOAT", 0.0 if v == 0.0 else v)
    if isinstance(v, Decimal):
        return ("DEC", engine._canonical_decimal_key(v))
    return ("STR", v)


def _canon_multiset(rows: Sequence[Sequence[Any]]) -> List[tuple]:
    return sorted(tuple(_canon_cell(v) for v in r) for r in rows)


def _pull_all(op: engine.Operator, batch_size: int) -> tuple:
    schema = op.output_schema
    rows: List[List[Any]] = []
    sizes: List[int] = []
    while True:
        batch = op.next_batch()
        if batch is None:
            break
        self_rows = batch.to_rows()
        if not (1 <= len(self_rows) <= batch_size):
            raise AssertionError(f"Batch size invariant violated: {len(self_rows)} not in [1, {batch_size}]")
        if batch.schema != schema:
            raise AssertionError(f"Batch schema {batch.schema} != operator schema {schema}")
        sizes.append(len(self_rows))
        rows.extend(self_rows)
    # Extra pull at EOF must stay None
    if op.next_batch() is not None:
        raise AssertionError("Operator did not stay at EOF after returning None")
    return schema, rows, sizes


class TypeAlignmentTests(unittest.TestCase):
    def test_int64_decimal_exact_precision_2p53(self) -> None:
        a = 1 << 53       # 9007199254740992
        b = (1 << 53) + 1 # 9007199254740993
        tables = {
            "l": {
                "schema": [{"name": "x", "type": "INT64"}],
                "rows": [[a], [b], [engine.INT64_MIN], [engine.INT64_MAX]],
            },
            "r": {
                "schema": [{"name": "y", "type": "DECIMAL", "scale": 2, "precision": 18}],
                "rows": [[f"{a}.00"], ["10.50"], [f"{engine.INT64_MIN}.00"]],
            },
        }
        # UNION DISTINCT preserves 2^53 and 2^53 + 1 separately and preserves scale=2
        res = engine.run({
            "tables": tables,
            "plan": {"op": "Union", "all": False, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}},
            "batch_size": 2,
        })
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["schema"], [{"name": "x", "type": "DECIMAL", "scale": 2, "precision": 21}])
        self.assertEqual(
            sorted(res["rows"]),
            sorted([
                [f"{a}.00"],
                [f"{b}.00"],
                [f"{engine.INT64_MIN}.00"],
                [f"{engine.INT64_MAX}.00"],
                ["10.50"],
            ]),
        )

        # INTERSECT matches 2^53 and INT64_MIN, excludes 2^53 + 1
        res_i = engine.run({
            "tables": tables,
            "plan": {"op": "Intersect", "all": False, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}},
            "batch_size": 3,
        })
        self.assertEqual(res_i["status"], "ok")
        self.assertEqual(sorted(res_i["rows"]), sorted([[f"{a}.00"], [f"{engine.INT64_MIN}.00"]]))

        # EXCEPT leaves 2^53 + 1 and INT64_MAX
        res_e = engine.run({
            "tables": tables,
            "plan": {"op": "Except", "all": False, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}},
            "batch_size": 1,
        })
        self.assertEqual(res_e["status"], "ok")
        self.assertEqual(sorted(res_e["rows"]), sorted([[f"{b}.00"], [f"{engine.INT64_MAX}.00"]]))

    def test_decimal_scale_alignment_and_negative_zero_and_high_precision(self) -> None:
        tables = {
            "l": {
                "schema": [{"name": "d", "type": "DECIMAL", "scale": 2, "precision": 10}],
                "rows": [["-0.00"], ["1.20"], ["123456789012345678901234567890.12"]],
            },
            "r": {
                "schema": [{"name": "d2", "type": "DECIMAL", "scale": 4, "precision": 12}],
                "rows": [["0.0000"], ["1.2000"], ["123456789012345678901234567890.1200"], ["1.2005"]],
            },
        }
        res = engine.run({
            "tables": tables,
            "plan": {"op": "Union", "all": False, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}},
            "batch_size": 2,
        })
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["schema"], [{"name": "d", "type": "DECIMAL", "scale": 4, "precision": 12}])
        self.assertEqual(
            sorted(res["rows"]),
            sorted([
                ["0.0000"],
                ["1.2000"],
                ["1.2005"],
                ["123456789012345678901234567890.1200"],
            ]),
        )

    def test_decimal_nonzero_digits_not_silently_rounded(self) -> None:
        res = engine.run({
            "tables": {
                "t": {"schema": [{"name": "d", "type": "DECIMAL", "scale": 2}], "rows": [["1.234"], ["1.2300"]]}
            },
            "plan": {"op": "Scan", "table": "t"},
        })
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["rows"], [["1.234"], ["1.23"]])

    def test_float64_promotion_neg_zero_and_nan(self) -> None:
        nan = float("nan")
        tables = {
            "l": {"schema": [{"name": "v", "type": "INT64"}], "rows": [[0], [2]]},
            "m": {"schema": [{"name": "v", "type": "DECIMAL", "scale": 2}], "rows": [["-0.00"], ["2.00"]]},
            "r": {"schema": [{"name": "v", "type": "FLOAT64"}], "rows": [[-0.0], [nan], ["NaN"], [float("inf")]]},
        }
        plan = {
            "op": "Union",
            "all": False,
            "left": {"op": "Union", "all": True, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "m"}},
            "right": {"op": "Scan", "table": "r"},
        }
        op = engine.build_operator(plan)
        op.open(engine.ExecutionContext(tables=tables, batch_size=2))
        schema, rows, _ = _pull_all(op, 2)
        op.close()
        self.assertEqual(schema.to_list(), [{"name": "v", "type": "FLOAT64"}])
        # Should contain exactly 4 distinct values: 0.0, 2.0, NaN, inf
        self.assertEqual(len(rows), 4)
        for r in rows:
            if r[0] == 0.0:
                self.assertEqual(math.copysign(1.0, r[0]), 1.0)
        self.assertEqual(sum(1 for r in rows if math.isnan(r[0])), 1)
        self.assertEqual(sum(1 for r in rows if math.isinf(r[0]) and r[0] > 0), 1)

    def test_null_column_resolution_lattice(self) -> None:
        tables = {
            "n1": {"schema": [{"name": "c", "type": "NULL"}], "rows": [[None]]},
            "n2": {"schema": [{"name": "c", "type": "NULL"}], "rows": [[None], [None]]},
            "i": {"schema": [{"name": "c", "type": "INT64"}], "rows": [[42]]},
            "b": {"schema": [{"name": "c", "type": "BOOL"}], "rows": [[True]]},
            "s": {"schema": [{"name": "c", "type": "VARCHAR"}], "rows": [["hi"]]},
            "d": {"schema": [{"name": "c", "type": "DECIMAL", "scale": 3, "precision": 10}], "rows": [["1.234"]]},
        }
        # NULL + NULL -> UNKNOWN
        res_nn = engine.run({
            "tables": tables,
            "plan": {"op": "Union", "all": True, "left": {"op": "Scan", "table": "n1"}, "right": {"op": "Scan", "table": "n2"}},
        })
        self.assertEqual(res_nn["status"], "ok")
        self.assertEqual(res_nn["schema"], [{"name": "c", "type": "UNKNOWN"}])
        self.assertEqual(res_nn["rows"], [[None], [None], [None]])

        # (NULL + NULL) + INT64 -> INT64
        res_nni = engine.run({
            "tables": tables,
            "plan": {
                "op": "Union",
                "all": False,
                "left": {"op": "Union", "all": True, "left": {"op": "Scan", "table": "n1"}, "right": {"op": "Scan", "table": "n2"}},
                "right": {"op": "Scan", "table": "i"},
            },
        })
        self.assertEqual(res_nni["status"], "ok")
        self.assertEqual(res_nni["schema"], [{"name": "c", "type": "INT64"}])
        self.assertEqual(_canon_multiset(res_nni["rows"]), _canon_multiset([[None], [42]]))

        # NULL resolves to BOOL, VARCHAR, DECIMAL(scale=3, precision=10)
        for tbl, expected_schema in [
            ("b", [{"name": "c", "type": "BOOL"}]),
            ("s", [{"name": "c", "type": "VARCHAR"}]),
            ("d", [{"name": "c", "type": "DECIMAL", "scale": 3, "precision": 10}]),
        ]:
            res = engine.run({
                "tables": tables,
                "plan": {"op": "Union", "all": True, "left": {"op": "Scan", "table": "n1"}, "right": {"op": "Scan", "table": tbl}},
            })
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["schema"], expected_schema)

    def test_incompatible_types_and_arity_mismatch_even_on_empty_inputs(self) -> None:
        base_tables = {
            "b": {"schema": [{"name": "x", "type": "BOOL"}], "rows": []},
            "i": {"schema": [{"name": "x", "type": "INT64"}], "rows": []},
            "d": {"schema": [{"name": "x", "type": "DECIMAL", "scale": 2}], "rows": []},
            "f": {"schema": [{"name": "x", "type": "FLOAT64"}], "rows": []},
            "s": {"schema": [{"name": "x", "type": "VARCHAR"}], "rows": []},
            "pair": {"schema": [{"name": "x", "type": "INT64"}, {"name": "y", "type": "INT64"}], "rows": []},
        }
        bad_pairs = [
            ("b", "i"), ("b", "d"), ("b", "f"), ("b", "s"),
            ("s", "i"), ("s", "d"), ("s", "f"), ("s", "b"),
            ("i", "pair"), ("pair", "s"),
        ]
        for op_name in ("Union", "Intersect", "Except"):
            for lt, rt in bad_pairs:
                res = engine.run({
                    "tables": base_tables,
                    "plan": {"op": op_name, "all": False, "left": {"op": "Scan", "table": lt}, "right": {"op": "Scan", "table": rt}},
                })
                self.assertEqual(res["status"], "error", f"{op_name}({lt}, {rt}) should fail")
                self.assertEqual(res["error"]["type"], "TypeAlignmentError")

    def test_python_bool_int_trap_and_int64_bounds(self) -> None:
        # Reject bool inside INT64 / DECIMAL / FLOAT64 and int inside BOOL
        for dtype, bad_val in [
            ("INT64", True),
            ("INT64", False),
            ("INT64", 1.0),
            ("INT64", "1"),
            ("DECIMAL", True),
            ("DECIMAL", "abc"),
            ("DECIMAL", "NaN"),
            ("DECIMAL", "Infinity"),
            ("FLOAT64", True),
            ("FLOAT64", "1.5"),
            ("BOOL", 1),
            ("BOOL", 0),
            ("VARCHAR", 123),
            ("NULL", 0),
            ("UNKNOWN", "x"),
        ]:
            res = engine.run({
                "tables": {"t": {"schema": [{"name": "c", "type": dtype}], "rows": [[bad_val]]}},
                "plan": {"op": "Scan", "table": "t"},
            })
            self.assertEqual(res["status"], "error", f"{dtype} with {bad_val!r} should fail")
            self.assertEqual(res["error"]["type"], "TypeAlignmentError")

        # Signed 64-bit bounds in Scan
        for bad_int in (engine.INT64_MAX + 1, engine.INT64_MIN - 1):
            res = engine.run({
                "tables": {"t": {"schema": [{"name": "c", "type": "INT64"}], "rows": [[bad_int]]}},
                "plan": {"op": "Scan", "table": "t"},
            })
            self.assertEqual(res["status"], "error")
            self.assertEqual(res["error"]["type"], "Int64OverflowError")


class ThreeValuedLogicTests(unittest.TestCase):
    def test_kleene_truth_tables(self) -> None:
        rows = [
            [1, True, True],
            [2, True, False],
            [3, True, None],
            [4, False, True],
            [5, False, False],
            [6, False, None],
            [7, None, True],
            [8, None, False],
            [9, None, None],
        ]
        tables = {
            "t": {
                "schema": [
                    {"name": "id", "type": "INT64"},
                    {"name": "a", "type": "BOOL"},
                    {"name": "b", "type": "BOOL"},
                ],
                "rows": rows,
            }
        }
        # AND: only (True, True)
        res_and = engine.run({
            "tables": tables,
            "plan": {
                "op": "Filter",
                "predicate": {"op": "AND", "args": [{"col": "a"}, {"col": "b"}]},
                "input": {"op": "Scan", "table": "t"},
            },
            "batch_size": 2,
        })
        self.assertEqual([r[0] for r in res_and["rows"]], [1])

        # NOT (a AND b): FALSE becomes TRUE (ids 2, 4, 5, 6, 8); UNKNOWN stays UNKNOWN (ids 3, 7, 9)!
        res_nand = engine.run({
            "tables": tables,
            "plan": {
                "op": "Filter",
                "predicate": {"op": "NOT", "arg": {"op": "AND", "args": [{"col": "a"}, {"col": "b"}]}},
                "input": {"op": "Scan", "table": "t"},
            },
            "batch_size": 2,
        })
        self.assertEqual([r[0] for r in res_nand["rows"]], [2, 4, 5, 6, 8])

        # OR: TRUE if either is TRUE (ids 1, 2, 3, 4, 7)
        res_or = engine.run({
            "tables": tables,
            "plan": {
                "op": "Filter",
                "predicate": {"op": "OR", "args": [{"col": "a"}, {"col": "b"}]},
                "input": {"op": "Scan", "table": "t"},
            },
            "batch_size": 2,
        })
        self.assertEqual([r[0] for r in res_or["rows"]], [1, 2, 3, 4, 7])

        # NOT (a OR b): only (False, False) -> id 5; (False, None) and (None, False) stay UNKNOWN!
        res_nor = engine.run({
            "tables": tables,
            "plan": {
                "op": "Filter",
                "predicate": {"op": "NOT", "arg": {"op": "OR", "args": [{"col": "a"}, {"col": "b"}]}},
                "input": {"op": "Scan", "table": "t"},
            },
            "batch_size": 2,
        })
        self.assertEqual([r[0] for r in res_nor["rows"]], [5])

    def test_null_comparisons_and_distinct_from_and_nan(self) -> None:
        nan = float("nan")
        tables = {
            "t": {
                "schema": [
                    {"name": "id", "type": "INT64"},
                    {"name": "x", "type": "FLOAT64"},
                    {"name": "y", "type": "FLOAT64"},
                ],
                "rows": [
                    [1, None, None],
                    [2, None, 1.0],
                    [3, nan, nan],
                    [4, nan, 1.0],
                    [5, -0.0, 0.0],
                    [6, 1.0, 1.0],
                    [7, 1.0, 2.0],
                ],
            }
        }
        def run_pred(pred: Dict[str, Any]) -> List[int]:
            res = engine.run({
                "tables": tables,
                "plan": {"op": "Filter", "predicate": pred, "input": {"op": "Scan", "table": "t"}},
                "batch_size": 2,
            })
            self.assertEqual(res["status"], "ok", res)
            return [r[0] for r in res["rows"]]

        # NULL = NULL -> UNKNOWN; NaN = NaN -> FALSE (IEEE); -0.0 = 0.0 -> TRUE
        self.assertEqual(run_pred({"op": "=", "left": {"col": "x"}, "right": {"col": "y"}}), [5, 6])
        # NOT (x = y): NULL stays UNKNOWN -> excluded; NaN = NaN is False -> NOT False is True!
        self.assertEqual(run_pred({"op": "NOT", "arg": {"op": "=", "left": {"col": "x"}, "right": {"col": "y"}}}), [3, 4, 7])
        # x != y (IEEE): NULL excluded; NaN != NaN -> True!
        self.assertEqual(run_pred({"op": "!=", "left": {"col": "x"}, "right": {"col": "y"}}), [3, 4, 7])
        self.assertEqual(run_pred({"op": "<>", "left": {"col": "x"}, "right": {"col": "y"}}), [3, 4, 7])
        # x < y: NULL and NaN excluded
        self.assertEqual(run_pred({"op": "<", "left": {"col": "x"}, "right": {"col": "y"}}), [7])
        # IS NULL / IS NOT NULL (NaN is NOT NULL!)
        self.assertEqual(run_pred({"op": "IS_NULL", "arg": {"col": "x"}}), [1, 2])
        self.assertEqual(run_pred({"op": "IS_NOT_NULL", "arg": {"col": "x"}}), [3, 4, 5, 6, 7])
        # IS NOT DISTINCT FROM (2-valued: NULL==NULL, NaN==NaN, -0.0==0.0)
        self.assertEqual(run_pred({"op": "IS_NOT_DISTINCT_FROM", "left": {"col": "x"}, "right": {"col": "y"}}), [1, 3, 5, 6])
        # IS DISTINCT FROM (2-valued negation)
        self.assertEqual(run_pred({"op": "IS_DISTINCT_FROM", "left": {"col": "x"}, "right": {"col": "y"}}), [2, 4, 7])

    def test_filter_cross_type_exact_decimal_and_errors(self) -> None:
        a = 1 << 53
        b = a + 1
        tables = {
            "t": {
                "schema": [
                    {"name": "n", "type": "INT64"},
                    {"name": "flag", "type": "BOOL"},
                ],
                "rows": [[a, True], [b, False], [None, None]],
            }
        }
        # Exact INT64 vs DECIMAL comparison distinguishes 2^53 from 2^53 + 1
        res = engine.run({
            "tables": tables,
            "plan": {
                "op": "Filter",
                "predicate": {"op": "=", "left": {"col": "n"}, "right": {"lit": f"{b}.00", "type": "DECIMAL", "scale": 2}},
                "input": {"op": "Scan", "table": "t"},
            },
        })
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["rows"], [[b, False]])

        # INT64 vs INT64 overflow literal -> Int64OverflowError
        res_ovf = engine.run({
            "tables": tables,
            "plan": {
                "op": "Filter",
                "predicate": {"op": "<", "left": {"col": "n"}, "right": {"lit": engine.INT64_MAX + 1, "type": "INT64"}},
                "input": {"op": "Scan", "table": "t"},
            },
        })
        self.assertEqual(res_ovf["status"], "error")
        self.assertEqual(res_ovf["error"]["type"], "Int64OverflowError")

        # INT64 vs DECIMAL literal larger than INT64_MAX is valid!
        res_big = engine.run({
            "tables": tables,
            "plan": {
                "op": "Filter",
                "predicate": {"op": "<", "left": {"col": "n"}, "right": {"lit": str(engine.INT64_MAX + 1), "type": "DECIMAL"}},
                "input": {"op": "Scan", "table": "t"},
            },
        })
        self.assertEqual(res_big["status"], "ok")
        self.assertEqual(len(res_big["rows"]), 2)

        # BOOL vs INT64 comparison rejected even inside FALSE AND (...)
        res_bad = engine.run({
            "tables": tables,
            "plan": {
                "op": "Filter",
                "predicate": {
                    "op": "AND",
                    "args": [
                        {"lit": False, "type": "BOOL"},
                        {"op": "=", "left": {"col": "flag"}, "right": {"lit": 1, "type": "INT64"}},
                    ],
                },
                "input": {"op": "Scan", "table": "t"},
            },
        })
        self.assertEqual(res_bad["status"], "error")
        self.assertEqual(res_bad["error"]["type"], "TypeAlignmentError")

        # Non-boolean column as bare predicate rejected
        res_nonbool = engine.run({
            "tables": tables,
            "plan": {"op": "Filter", "predicate": {"col": "n"}, "input": {"op": "Scan", "table": "t"}},
        })
        self.assertEqual(res_nonbool["status"], "error")
        self.assertEqual(res_nonbool["error"]["type"], "TypeAlignmentError")

    def test_filter_skips_intermediate_empty_batches(self) -> None:
        rows = [[i, i in (1, 10)] for i in range(1, 11)]
        tables = {"t": {"schema": [{"name": "id", "type": "INT64"}, {"name": "keep", "type": "BOOL"}], "rows": rows}}
        op = engine.build_operator({"op": "Filter", "predicate": {"col": "keep"}, "input": {"op": "Scan", "table": "t"}})
        op.open(engine.ExecutionContext(tables=tables, batch_size=2))
        _, out, sizes = _pull_all(op, 2)
        op.close()
        self.assertEqual(out, [[1, True], [10, True]])
        self.assertEqual(sizes, [1, 1])


class SetAndBagSemanticsTests(unittest.TestCase):
    def test_multiset_composite_keys_with_null_nan_decimal_negzero(self) -> None:
        nan = float("nan")
        tables = {
            "l": {
                "schema": [
                    {"name": "k1", "type": "INT64"},
                    {"name": "k2", "type": "FLOAT64"},
                    {"name": "k3", "type": "DECIMAL", "scale": 1},
                    {"name": "k4", "type": "BOOL"},
                ],
                "rows": [
                    [None, nan, "1.0", True],
                    [None, nan, "1.0", True],
                    [None, nan, "1.0", True],
                    [1, -0.0, "-0.0", False],
                    [1, 0.0, "0.0", False],
                    [2, None, None, None],
                    [3, 5.5, "2.5", True],
                ],
            },
            "r": {
                "schema": [
                    {"name": "k1", "type": "INT64"},
                    {"name": "k2", "type": "FLOAT64"},
                    {"name": "k3", "type": "DECIMAL", "scale": 2},
                    {"name": "k4", "type": "BOOL"},
                ],
                "rows": [
                    [None, nan, "1.00", True],
                    [None, nan, "1.00", True],
                    [1, 0.0, "0.00", False],
                    [1, -0.0, "0.00", False],
                    [1, 0.0, "-0.00", False],
                    [4, 9.0, "3.00", False],
                ],
            },
        }
        k_nan = (None, nan, Decimal("1.00"), True)
        k_zero = (1, 0.0, Decimal("0.00"), False)
        k_two = (2, None, None, None)
        k_three = (3, 5.5, Decimal("2.50"), True)
        k_four = (4, 9.0, Decimal("3.00"), False)

        expected = {
            ("Union", True): [k_nan]*5 + [k_zero]*5 + [k_two] + [k_three] + [k_four],
            ("Union", False): [k_nan, k_zero, k_two, k_three, k_four],
            ("Intersect", True): [k_nan]*2 + [k_zero]*2,
            ("Intersect", False): [k_nan, k_zero],
            ("Except", True): [k_nan]*1 + [k_two] + [k_three],
            ("Except", False): [k_two, k_three],
        }
        for (op_name, all_flag), exp_rows in expected.items():
            plan = {"op": op_name, "all": all_flag, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}}
            for bsize in (1, 2, 3, 7, 100):
                op = engine.build_operator(plan)
                op.open(engine.ExecutionContext(tables=tables, batch_size=bsize))
                _, rows, _ = _pull_all(op, bsize)
                op.close()
                self.assertEqual(
                    _canon_multiset(rows),
                    _canon_multiset(exp_rows),
                    f"{op_name}(all={all_flag}) failed at batch_size={bsize}",
                )

    def test_empty_side_set_operators(self) -> None:
        tables = {
            "empty": {"schema": [{"name": "x", "type": "INT64"}], "rows": []},
            "nonempty": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [1], [2]]},
        }
        cases = [
            ("Union", True, "empty", "nonempty", [[1], [1], [2]]),
            ("Union", False, "empty", "nonempty", [[1], [2]]),
            ("Intersect", True, "empty", "nonempty", []),
            ("Intersect", True, "nonempty", "empty", []),
            ("Except", True, "empty", "nonempty", []),
            ("Except", True, "nonempty", "empty", [[1], [1], [2]]),
            ("Except", False, "nonempty", "empty", [[1], [2]]),
            ("Union", True, "empty", "empty", []),
        ]
        for op_name, all_flag, lt, rt, exp in cases:
            res = engine.run({
                "tables": tables,
                "plan": {"op": op_name, "all": all_flag, "left": {"op": "Scan", "table": lt}, "right": {"op": "Scan", "table": rt}},
                "batch_size": 2,
            })
            self.assertEqual(res["status"], "ok")
            self.assertEqual(_canon_multiset(res["rows"]), _canon_multiset(exp))


class GroupByTests(unittest.TestCase):
    def test_group_by_aggregates_and_composite_keys(self) -> None:
        nan = float("nan")
        tables = {
            "sales": {
                "schema": [
                    {"name": "g1", "type": "VARCHAR"},
                    {"name": "g2", "type": "FLOAT64"},
                    {"name": "v", "type": "INT64"},
                    {"name": "d", "type": "DECIMAL", "scale": 2},
                ],
                "rows": [
                    ["a", -0.0, 10, "1.00"],
                    ["a", 0.0, 10, "1.0"],
                    ["a", 0.0, None, None],
                    [None, nan, 5, "2.50"],
                    [None, nan, 7, "2.50"],
                    ["empty_vals", 1.0, None, None],
                ],
            }
        }
        plan = {
            "op": "GroupBy",
            "group_by": ["g1", "g2"],
            "aggregates": [
                {"fn": "COUNT_STAR", "as": "cnt_star"},
                {"fn": "COUNT", "col": "v", "as": "cnt_v"},
                {"fn": "COUNT_DISTINCT", "col": "d", "as": "cd_d"},
                {"fn": "SUM", "col": "v", "as": "sum_v"},
                {"fn": "SUM", "col": "d", "as": "sum_d"},
            ],
            "input": {"op": "Scan", "table": "sales"},
        }
        expected = [
            ["a", 0.0, 3, 2, 1, 20, Decimal("2.00")],
            [None, nan, 2, 2, 1, 12, Decimal("5.00")],
            ["empty_vals", 1.0, 1, 0, 0, None, None],
        ]
        for bsize in (1, 2, 3, 7, 100):
            op = engine.build_operator(plan)
            op.open(engine.ExecutionContext(tables=tables, batch_size=bsize))
            schema, rows, _ = _pull_all(op, bsize)
            op.close()
            self.assertEqual(
                schema.to_list(),
                [
                    {"name": "g1", "type": "VARCHAR"},
                    {"name": "g2", "type": "FLOAT64"},
                    {"name": "cnt_star", "type": "INT64"},
                    {"name": "cnt_v", "type": "INT64"},
                    {"name": "cd_d", "type": "INT64"},
                    {"name": "sum_v", "type": "INT64"},
                    {"name": "sum_d", "type": "DECIMAL", "scale": 2},
                ],
            )
            self.assertEqual(_canon_multiset(rows), _canon_multiset(expected))

    def test_count_distinct_nan_and_neg_zero(self) -> None:
        nan = float("nan")
        tables = {
            "t": {
                "schema": [{"name": "x", "type": "FLOAT64"}],
                "rows": [[nan], [nan], [None], [-0.0], [0.0], [1.0]],
            }
        }
        res = engine.run({
            "tables": tables,
            "plan": {
                "op": "GroupBy",
                "group_by": [],
                "aggregates": [
                    {"fn": "COUNT_STAR", "as": "cs"},
                    {"fn": "COUNT", "col": "x", "as": "c"},
                    {"fn": "COUNT_DISTINCT", "col": "x", "as": "cd"},
                ],
                "input": {"op": "Scan", "table": "t"},
            },
        })
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["rows"], [[6, 5, 3]])  # NaN, 0.0, 1.0

    def test_empty_input_global_vs_keyed_groupby(self) -> None:
        tables = {
            "t": {
                "schema": [{"name": "k", "type": "VARCHAR"}, {"name": "v", "type": "INT64"}],
                "rows": [],
            }
        }
        aggs = [
            {"fn": "COUNT_STAR", "as": "cs"},
            {"fn": "COUNT", "col": "v", "as": "c"},
            {"fn": "COUNT_DISTINCT", "col": "v", "as": "cd"},
            {"fn": "SUM", "col": "v", "as": "s"},
        ]
        # Global agg on empty input -> 1 row
        res_global = engine.run({
            "tables": tables,
            "plan": {"op": "GroupBy", "group_by": [], "aggregates": aggs, "input": {"op": "Scan", "table": "t"}},
        })
        self.assertEqual(res_global["status"], "ok")
        self.assertEqual(res_global["rows"], [[0, 0, 0, None]])

        # Keyed agg on empty input -> 0 rows
        res_keyed = engine.run({
            "tables": tables,
            "plan": {"op": "GroupBy", "group_by": ["k"], "aggregates": aggs, "input": {"op": "Scan", "table": "t"}},
        })
        self.assertEqual(res_keyed["status"], "ok")
        self.assertEqual(res_keyed["rows"], [])
        self.assertEqual(res_keyed["batch_count"], 0)

    def test_int64_sum_order_independent_overflow(self) -> None:
        plan = {
            "op": "GroupBy",
            "group_by": [],
            "aggregates": [{"fn": "SUM", "col": "v", "as": "s"}],
            "input": {"op": "Scan", "table": "t"},
        }
        # All 6 permutations of [INT64_MAX, 1, -1] must succeed with INT64_MAX
        for perm in itertools.permutations([engine.INT64_MAX, 1, -1]):
            res = engine.run({
                "tables": {"t": {"schema": [{"name": "v", "type": "INT64"}], "rows": [[x] for x in perm]}},
                "plan": plan,
                "batch_size": 1,
            })
            self.assertEqual(res["status"], "ok", f"Failed on {perm}: {res}")
            self.assertEqual(res["rows"], [[engine.INT64_MAX]])

        # All permutations of [INT64_MIN, -1, 1] must succeed with INT64_MIN
        for perm in itertools.permutations([engine.INT64_MIN, -1, 1]):
            res = engine.run({
                "tables": {"t": {"schema": [{"name": "v", "type": "INT64"}], "rows": [[x] for x in perm]}},
                "plan": plan,
                "batch_size": 2,
            })
            self.assertEqual(res["status"], "ok", f"Failed on {perm}: {res}")
            self.assertEqual(res["rows"], [[engine.INT64_MIN]])

        # True overflow & underflow must raise Int64OverflowError
        for vals in ([engine.INT64_MAX, 1], [engine.INT64_MIN, -1], [engine.INT64_MAX, 10, -5]):
            res = engine.run({
                "tables": {"t": {"schema": [{"name": "v", "type": "INT64"}], "rows": [[x] for x in vals]}},
                "plan": plan,
            })
            self.assertEqual(res["status"], "error")
            self.assertEqual(res["error"]["type"], "Int64OverflowError")

    def test_decimal_and_float64_exact_sum(self) -> None:
        # 60-digit exact DECIMAL sum (exceeds Python default prec=28!)
        big = "1" + ("0" * 30)
        tiny = "0." + ("0" * 29) + "1"
        res_dec = engine.run({
            "tables": {"t": {"schema": [{"name": "d", "type": "DECIMAL"}], "rows": [[big], [tiny], ["-0.0"]]}},
            "plan": {
                "op": "GroupBy",
                "group_by": [],
                "aggregates": [{"fn": "SUM", "col": "d", "as": "s"}],
                "input": {"op": "Scan", "table": "t"},
            },
        })
        self.assertEqual(res_dec["status"], "ok")
        self.assertEqual(res_dec["rows"], [[f"{big}.{'0'*29}1"]])

        # FLOAT64 order-independent cancellation & overflow handling
        op = engine.build_operator({
            "op": "GroupBy",
            "group_by": [],
            "aggregates": [{"fn": "SUM", "col": "f", "as": "s"}],
            "input": {"op": "Scan", "table": "t"},
        })
        for vals, check in [
            ([1e16, 1.0, -1e16], lambda x: x == 1.0),
            ([1e308, 1e308, -1e308], lambda x: x == 1e308),
            ([1e308, 1e308], lambda x: math.isinf(x) and x > 0),
            ([float("inf"), float("-inf")], lambda x: math.isnan(x)),
            ([-0.0, 0.0], lambda x: x == 0.0 and math.copysign(1.0, x) == 1.0),
        ]:
            op.open(engine.ExecutionContext(tables={"t": {"schema": [{"name": "f", "type": "FLOAT64"}], "rows": [[v] for v in vals]}}, batch_size=2))
            _, out, _ = _pull_all(op, 2)
            op.close()
            self.assertTrue(check(out[0][0]), f"Unexpected float sum {out[0][0]!r} for {vals}")

    def test_sum_rejects_bool_and_varchar_and_handles_null_col(self) -> None:
        for dtype, val in [("BOOL", True), ("VARCHAR", "1")]:
            res = engine.run({
                "tables": {"t": {"schema": [{"name": "c", "type": dtype}], "rows": [[val]]}},
                "plan": {
                    "op": "GroupBy",
                    "group_by": [],
                    "aggregates": [{"fn": "SUM", "col": "c", "as": "s"}],
                    "input": {"op": "Scan", "table": "t"},
                },
            })
            self.assertEqual(res["status"], "error")
            self.assertEqual(res["error"]["type"], "TypeAlignmentError")

        res_null = engine.run({
            "tables": {"t": {"schema": [{"name": "c", "type": "NULL"}], "rows": [[None], [None]]}},
            "plan": {
                "op": "GroupBy",
                "group_by": [],
                "aggregates": [{"fn": "SUM", "col": "c", "as": "s"}],
                "input": {"op": "Scan", "table": "t"},
            },
        })
        self.assertEqual(res_null["status"], "ok")
        self.assertEqual(res_null["schema"], [{"name": "s", "type": "UNKNOWN"}])
        self.assertEqual(res_null["rows"], [[None]])


class LifecycleAndBatchInvarianceTests(unittest.TestCase):
    def test_midstream_reopen_without_close_and_swapped_tables_and_batch_size(self) -> None:
        t1 = {
            "l": {"schema": [{"name": "k", "type": "INT64"}], "rows": [[1], [1], [1], [2], [2], [3], [None], [None]]},
            "r": {"schema": [{"name": "k", "type": "INT64"}], "rows": [[1], [1], [2], [None]]},
        }
        t2 = {
            "l": {"schema": [{"name": "k", "type": "INT64"}], "rows": [[10], [10], [20], [1], [None]]},
            "r": {"schema": [{"name": "k", "type": "INT64"}], "rows": [[10], [30]]},
        }
        plans_and_expected_t2 = [
            ({"op": "Scan", "table": "l"}, [[10], [10], [20], [1], [None]]),
            ({"op": "Project", "columns": ["k"], "aliases": ["kk"], "input": {"op": "Scan", "table": "l"}}, [[10], [10], [20], [1], [None]]),
            ({"op": "Filter", "predicate": {"op": "IS_NOT_NULL", "arg": {"col": "k"}}, "input": {"op": "Scan", "table": "l"}}, [[10], [10], [20], [1]]),
            ({"op": "Distinct", "input": {"op": "Scan", "table": "l"}}, [[10], [20], [1], [None]]),
            ({"op": "Union", "all": True, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}}, [[10], [10], [20], [1], [None], [10], [30]]),
            ({"op": "Union", "all": False, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}}, [[10], [20], [1], [None], [30]]),
            ({"op": "Intersect", "all": True, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}}, [[10]]),
            ({"op": "Intersect", "all": False, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}}, [[10]]),
            ({"op": "Except", "all": True, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}}, [[10], [20], [1], [None]]),
            ({"op": "Except", "all": False, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}}, [[20], [1], [None]]),
            ({
                "op": "GroupBy",
                "group_by": ["k"],
                "aggregates": [{"fn": "COUNT_STAR", "as": "cnt"}],
                "input": {"op": "Scan", "table": "l"},
            }, [[10, 2], [20, 1], [1, 1], [None, 1]]),
        ]
        for plan, exp_t2 in plans_and_expected_t2:
            op = engine.build_operator(plan)
            # Run 1: open with t1, batch_size=1, consume ONLY 1 batch (mid-stream!)
            op.open(engine.ExecutionContext(tables=t1, batch_size=1))
            b1 = op.next_batch()
            self.assertIsNotNone(b1)
            self.assertEqual(b1.num_rows, 1)
            # Immediately reopen WITHOUT calling close(), swapping both tables and batch_size!
            op.reopen(engine.ExecutionContext(tables=t2, batch_size=2))
            _, rows2, _ = _pull_all(op, 2)
            self.assertEqual(_canon_multiset(rows2), _canon_multiset(exp_t2), f"Mid-stream reopen failed for {plan['op']}")
            # Close (idempotent double close) and reopen without args (reuses t2)
            op.close()
            op.close()
            op.reopen()
            _, rows3, _ = _pull_all(op, 2)
            self.assertEqual(_canon_multiset(rows3), _canon_multiset(exp_t2), f"No-arg reopen failed for {plan['op']}")
            op.close()

    def test_multi_run_api_and_cli_and_nan_json(self) -> None:
        workload = {
            "plan": {
                "op": "Except",
                "all": True,
                "left": {"op": "Scan", "table": "l"},
                "right": {"op": "Scan", "table": "r"},
            },
            "runs": [
                {
                    "tables": {
                        "l": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [1], [1], [2]]},
                        "r": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1]]},
                    },
                    "batch_size": 1,
                    "max_batches": 1,
                    "close": False,
                },
                {
                    "tables": {
                        "l": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [1], [2], [2]]},
                        "r": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [2]]},
                    },
                    "batch_size": 2,
                },
            ],
        }
        res = engine.run(workload)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(res["runs"]), 2)
        self.assertEqual(res["runs"][0]["batch_sizes"], [1])
        self.assertEqual(sorted(res["runs"][1]["rows"]), [[1], [2]])

        # CLI handles NaN / Infinity / numeric -0.0 safely under allow_nan=False
        nan_workload = {
            "tables": {
                "t": {"schema": [{"name": "f", "type": "FLOAT64"}], "rows": [["NaN"], [-0.0], ["Infinity"], ["-Infinity"]]}
            },
            "plan": {"op": "Distinct", "input": {"op": "Scan", "table": "t"}},
            "batch_size": 2,
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(nan_workload, tf)
            tf_path = Path(tf.name)
        try:
            proc = subprocess.run(
                [sys.executable, str(HERE / "engine.py"), str(tf_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "ok", payload)
            self.assertEqual(payload["rows"], [["NaN"], [0.0], ["Infinity"], ["-Infinity"]])
            self.assertNotIn("-0.0", proc.stdout)
        finally:
            tf_path.unlink(missing_ok=True)

        # CLI returns structured error JSON for incompatible alignment
        err_workload = {
            "tables": {
                "a": {"schema": [{"name": "x", "type": "BOOL"}], "rows": [[True]]},
                "b": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1]]},
            },
            "plan": {"op": "Union", "left": {"op": "Scan", "table": "a"}, "right": {"op": "Scan", "table": "b"}},
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(err_workload, tf)
            err_path = Path(tf.name)
        try:
            proc = subprocess.run(
                [sys.executable, str(HERE / "engine.py"), str(err_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["error"]["type"], "TypeAlignmentError")
        finally:
            err_path.unlink(missing_ok=True)

        # Multi-run default close=False when max_batches is specified without close
        res_implicit = engine.run({
            "plan": {"op": "Intersect", "all": True, "left": {"op": "Scan", "table": "l"}, "right": {"op": "Scan", "table": "r"}},
            "runs": [
                {
                    "tables": {
                        "l": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [1], [2], [2]]},
                        "r": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [1], [2]]},
                    },
                    "batch_size": 1,
                    "max_batches": 1,
                },
                {
                    "tables": {
                        "l": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [1], [2], [2]]},
                        "r": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [2], [2]]},
                    },
                    "batch_size": 2,
                },
            ],
        })
        self.assertEqual(res_implicit["status"], "ok")
        self.assertEqual(sorted(res_implicit["runs"][1]["rows"]), [[1], [2], [2]])

    def test_error_state_and_recovery_lifecycle(self) -> None:
        op = engine.build_operator({"op": "Scan", "table": "t"})
        with self.assertRaises(engine.InvalidPlanError):
            op.next_batch()
        with self.assertRaises(engine.SchemaMismatchError):
            op.open(engine.ExecutionContext(tables={}))
        # Recover via reopen with valid ctx
        op.reopen(engine.ExecutionContext(tables={"t": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[7]]}}))
        _, rows, _ = _pull_all(op, 64)
        self.assertEqual(rows, [[7]])
        op.close()
        with self.assertRaises(engine.InvalidPlanError):
            op.next_batch()

    def test_nested_pipeline_cross_batch_invariance(self) -> None:
        tables = {
            "a": {
                "schema": [{"name": "g", "type": "VARCHAR"}, {"name": "v", "type": "INT64"}, {"name": "flag", "type": "BOOL"}],
                "rows": [
                    ["x", 1, True], ["x", 2, None], ["x", 3, False],
                    ["y", 10, True], ["y", 10, True], ["z", None, True],
                ],
            },
            "b": {
                "schema": [{"name": "g", "type": "VARCHAR"}, {"name": "v", "type": "DECIMAL", "scale": 2}, {"name": "flag", "type": "BOOL"}],
                "rows": [
                    ["x", "1.00", True], ["y", "10.00", True], ["w", "5.50", True],
                ],
            },
        }
        plan = {
            "op": "GroupBy",
            "group_by": ["g"],
            "aggregates": [
                {"fn": "COUNT_STAR", "as": "cnt"},
                {"fn": "COUNT", "col": "v", "as": "non_null_v"},
                {"fn": "COUNT_DISTINCT", "col": "v", "as": "dist_v"},
                {"fn": "SUM", "col": "v", "as": "sum_v"},
            ],
            "input": {
                "op": "Filter",
                "predicate": {"op": "OR", "args": [{"col": "flag"}, {"op": "IS_NULL", "arg": {"col": "v"}}]},
                "input": {
                    "op": "Union",
                    "all": True,
                    "left": {"op": "Scan", "table": "a"},
                    "right": {"op": "Scan", "table": "b"},
                },
            },
        }
        baseline = None
        for bsize in (1, 2, 3, 7, 100):
            op = engine.build_operator(plan)
            op.open(engine.ExecutionContext(tables=tables, batch_size=bsize))
            schema, rows, _ = _pull_all(op, bsize)
            op.close()
            canon = _canon_multiset(rows)
            if baseline is None:
                baseline = canon
                self.assertEqual(schema.to_list()[4], {"name": "sum_v", "type": "DECIMAL", "scale": 2})
                self.assertEqual(
                    canon,
                    _canon_multiset([
                        ["x", 2, 2, 1, Decimal("2.00")],
                        ["y", 3, 3, 1, Decimal("30.00")],
                        ["z", 1, 0, 0, None],
                        ["w", 1, 1, 1, Decimal("5.50")],
                    ]),
                )
            else:
                self.assertEqual(canon, baseline, f"Mismatch at batch_size={bsize}")


class ValidationAndMiscEdgeCaseTests(unittest.TestCase):
    def test_invalid_plans_and_schemas(self) -> None:
        bad_workloads = [
            ({"plan": {"op": "NoSuchOp"}}, "InvalidPlanError"),
            ({"plan": {"op": "Scan", "table": "missing"}, "tables": {}}, "SchemaMismatchError"),
            ({"plan": {"op": "Scan", "table": "t"}, "tables": {"t": {"schema": [], "rows": []}}}, "InvalidPlanError"),
            ({"plan": {"op": "Scan", "table": "t"}, "tables": {"t": {"schema": [{"name": "a", "type": "INT64"}], "rows": [[1, 2]]}}}, "SchemaMismatchError"),
            ({"plan": {"op": "Scan", "table": "t"}, "tables": {"t": {"schema": [{"name": "a", "type": "BOGUS"}], "rows": []}}}, "InvalidPlanError"),
            ({"plan": {"op": "Scan", "table": "t"}, "tables": {"t": {"schema": [{"name": "a", "type": "DECIMAL", "scale": -1}], "rows": []}}}, "InvalidPlanError"),
            ({"plan": {"op": "Scan", "table": "t"}, "tables": {"t": {"schema": [{"name": "a", "type": "DECIMAL", "precision": 0}], "rows": []}}}, "InvalidPlanError"),
            ({"plan": {"op": "Scan", "table": "t"}, "tables": {"t": {"schema": [{"name": "a", "type": "INT64"}], "rows": []}}, "batch_size": 0}, "InvalidPlanError"),
            ({"plan": {"op": "Scan", "table": "t"}, "tables": {"t": {"schema": [{"name": "a", "type": "INT64"}], "rows": []}}, "batch_size": True}, "InvalidPlanError"),
            ({"plan": {"op": "Project", "columns": [], "input": {"op": "Scan", "table": "t"}}, "tables": {"t": {"schema": [{"name": "a", "type": "INT64"}], "rows": []}}}, "InvalidPlanError"),
            ({"plan": {"op": "Project", "columns": ["a"], "aliases": ["x", "y"], "input": {"op": "Scan", "table": "t"}}, "tables": {"t": {"schema": [{"name": "a", "type": "INT64"}], "rows": []}}}, "InvalidPlanError"),
            ({"plan": {"op": "GroupBy", "group_by": [], "aggregates": [], "input": {"op": "Scan", "table": "t"}}, "tables": {"t": {"schema": [{"name": "a", "type": "INT64"}], "rows": []}}}, "InvalidPlanError"),
            ({"plan": {"op": "GroupBy", "group_by": [], "aggregates": [{"fn": "NOPE", "col": "a"}], "input": {"op": "Scan", "table": "t"}}, "tables": {"t": {"schema": [{"name": "a", "type": "INT64"}], "rows": []}}}, "InvalidPlanError"),
            ({"plan": {"op": "Filter", "predicate": {"op": "NOPE"}, "input": {"op": "Scan", "table": "t"}}, "tables": {"t": {"schema": [{"name": "a", "type": "INT64"}], "rows": []}}}, "InvalidPlanError"),
            ({"plan": {"op": "Scan", "table": "t"}, "tables": {"t": {"schema": [{"name": "f", "type": "FLOAT64"}], "rows": [["-0.0"]]}}}, "TypeAlignmentError"),
        ]
        for wl, err_type in bad_workloads:
            res = engine.run(wl)
            self.assertEqual(res["status"], "error", f"Expected error for {wl}")
            self.assertEqual(res["error"]["type"], err_type, f"Wrong error for {wl}: {res}")

    def test_reopen_without_context_raises(self) -> None:
        op = engine.build_operator({"op": "Scan", "table": "t"})
        with self.assertRaises(engine.InvalidPlanError):
            op.reopen()

    def test_project_duplicate_columns_and_groupby_distinct_keys_only(self) -> None:
        tables = {"t": {"schema": [{"name": "id", "type": "INT64"}], "rows": [[1], [2], [1], [None], [None]]}}
        res_proj = engine.run({
            "tables": tables,
            "plan": {"op": "Project", "columns": ["id", "id"], "aliases": ["a", "b"], "input": {"op": "Scan", "table": "t"}},
            "batch_size": 2,
        })
        self.assertEqual(res_proj["status"], "ok")
        self.assertEqual(res_proj["rows"], [[1, 1], [2, 2], [1, 1], [None, None], [None, None]])

        res_gb = engine.run({
            "tables": tables,
            "plan": {"op": "GroupBy", "group_by": ["id"], "aggregates": [], "input": {"op": "Scan", "table": "t"}},
            "batch_size": 2,
        })
        self.assertEqual(res_gb["status"], "ok")
        self.assertEqual(_canon_multiset(res_gb["rows"]), _canon_multiset([[1], [2], [None]]))

    def test_groupby_alias_variants_and_space_sql_filter_ops(self) -> None:
        tables = {"t": {"schema": [{"name": "x", "type": "INT64"}, {"name": "y", "type": "DECIMAL", "scale": 2}], "rows": [[1, "1.00"], [None, None], [2, "2.50"]]}}
        res_f = engine.run({
            "tables": tables,
            "plan": {
                "op": "Filter",
                "predicate": {
                    "op": "OR",
                    "args": [
                        {"op": "IS NOT DISTINCT FROM", "left": {"col": "x"}, "right": {"col": "y"}},
                        {"op": "IS NULL", "arg": {"col": "x"}},
                    ],
                },
                "input": {"op": "Scan", "table": "t"},
            },
        })
        self.assertEqual(res_f["status"], "ok")
        self.assertEqual(res_f["rows"], [[1, "1.00"], [None, None]])

        res_g = engine.run({
            "tables": tables,
            "plan": {
                "op": "GroupBy",
                "group_by": [],
                "aggregates": [
                    {"fn": "COUNT", "col": "*", "alias": "c_star"},
                    {"fn": "COUNT", "column": "x", "distinct": True, "name": "c_dist"},
                ],
                "input": {"op": "Scan", "table": "t"},
            },
        })
        self.assertEqual(res_g["status"], "ok")
        self.assertEqual(res_g["rows"], [[3, 2]])


if __name__ == "__main__":
    unittest.main()
