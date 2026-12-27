from __future__ import annotations

"""44 deterministic hidden test cases for ClawHunt B6 Order #22586.

Categories:
- core   (16 cases): Type alignment lattice, 3VL vs NULL equivalence, set/bag
  multiplicity, GroupBy aggregates, batch-size invariance, reopen() isolation.
- edge   (20 cases): Python bool/int aliasing traps, INT64 overflow/bounds,
  -0.0 and NaN float64 semantics, Decimal scale/scientific/neg-zero formatting,
  empty inputs, all-NULL UNKNOWN columns, arity/agg/filter type errors,
  empty intermediate filtered batches, partial-consume reopen() across operators.
- legacy (8 cases): Backward-compatible single-batch/homogeneous baseline and
  realistic multi-stage analytics regression tests.
"""

from typing import Any, Dict, List

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1


def get_cases() -> List[Dict[str, Any]]:
    cases: List[Dict[str, Any]] = [
        # =====================================================================
        # CORE (16 cases)
        # =====================================================================
        {
            "id": "core_01_int64_decimal_union_exact",
            "category": "core",
            "blocking": True,
            "title": "INT64 + DECIMAL exact unification without float64 precision loss",
            "workload": {
                "tables": {
                    "l": {
                        "schema": [{"name": "id", "type": "INT64"}, {"name": "amt", "type": "INT64"}],
                        "rows": [[1, 9007199254740992], [2, 9007199254740993], [3, 1]],
                    },
                    "r": {
                        "schema": [{"name": "id", "type": "INT64"}, {"name": "amt", "type": "DECIMAL", "scale": 2}],
                        "rows": [[2, "9007199254740993.00"], [3, "1.00"], [4, "2.75"]],
                    },
                },
                "plan": {
                    "op": "Union",
                    "all": False,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
                "batch_size": 2,
            },
        },
        {
            "id": "core_02_int64_decimal_float64_chain",
            "category": "core",
            "blocking": False,
            "title": "3-way numeric lattice INT64 + DECIMAL + FLOAT64 with -0.0 canonicalization",
            "workload": {
                "tables": {
                    "t_int": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[0], [5]]},
                    "t_dec": {"schema": [{"name": "x", "type": "DECIMAL", "scale": 2}], "rows": [["-0.00"], ["2.50"]]},
                    "t_flt": {"schema": [{"name": "x", "type": "FLOAT64"}], "rows": [[-0.0], [2.5], [7.25]]},
                },
                "plan": {
                    "op": "Union",
                    "all": False,
                    "left": {
                        "op": "Union",
                        "all": True,
                        "left": {"op": "Scan", "table": "t_int"},
                        "right": {"op": "Scan", "table": "t_dec"},
                    },
                    "right": {"op": "Scan", "table": "t_flt"},
                },
                "batch_size": 2,
            },
        },
        {
            "id": "core_03_null_column_peer_and_unknown_resolution",
            "category": "core",
            "blocking": False,
            "title": "NULL column adopts concrete peer type or resolves to UNKNOWN",
            "workload": {
                "tables": {
                    "l": {
                        "schema": [
                            {"name": "c_int", "type": "NULL"},
                            {"name": "c_dec", "type": "DECIMAL", "scale": 3},
                            {"name": "c_unk", "type": "NULL"},
                            {"name": "c_str", "type": "NULL"},
                        ],
                        "rows": [[None, "3.125", None, None], [None, None, None, None]],
                    },
                    "r": {
                        "schema": [
                            {"name": "c_int", "type": "INT64"},
                            {"name": "c_dec", "type": "NULL"},
                            {"name": "c_unk", "type": "NULL"},
                            {"name": "c_str", "type": "VARCHAR"},
                        ],
                        "rows": [[42, None, None, "hi"], [None, None, None, None]],
                    },
                },
                "plan": {
                    "op": "Union",
                    "all": False,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
                "batch_size": 1,
            },
        },
        {
            "id": "core_04_type_error_bool_int64",
            "category": "core",
            "blocking": True,
            "title": "Reject BOOL + INT64 unification with TypeAlignmentError",
            "workload": {
                "tables": {
                    "l": {"schema": [{"name": "k", "type": "BOOL"}], "rows": [[True]]},
                    "r": {"schema": [{"name": "k", "type": "INT64"}], "rows": [[1]]},
                },
                "plan": {
                    "op": "Union",
                    "all": True,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
                "batch_size": 2,
            },
        },
        {
            "id": "core_05_type_error_varchar_int64",
            "category": "core",
            "blocking": True,
            "title": "Reject VARCHAR + INT64 unification in Intersect with TypeAlignmentError",
            "workload": {
                "tables": {
                    "l": {"schema": [{"name": "k", "type": "VARCHAR"}], "rows": [["1"]]},
                    "r": {"schema": [{"name": "k", "type": "INT64"}], "rows": [[1]]},
                },
                "plan": {
                    "op": "Intersect",
                    "all": False,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
                "batch_size": 2,
            },
        },
        {
            "id": "core_06_filter_3vl_truth_tables",
            "category": "core",
            "blocking": True,
            "title": "Strict SQL 3VL filter: NULL=NULL, NOT UNKNOWN, OR TRUE, AND FALSE",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [
                            {"name": "id", "type": "INT64"},
                            {"name": "a", "type": "INT64"},
                            {"name": "b", "type": "INT64"},
                            {"name": "flag", "type": "BOOL"},
                        ],
                        "rows": [
                            [1, None, None, False],
                            [2, None, None, True],
                            [3, 5, 5, False],
                            [4, 5, 6, False],
                            [5, None, 5, None],
                        ],
                    }
                },
                "plan": {
                    "op": "Filter",
                    "input": {"op": "Scan", "table": "t"},
                    "predicate": {
                        "op": "OR",
                        "args": [
                            {"op": "NOT", "arg": {"op": "=", "left": {"col": "a"}, "right": {"col": "b"}}},
                            {
                                "op": "AND",
                                "args": [
                                    {"col": "flag"},
                                    {"op": "NOT", "arg": {"op": "AND", "args": [{"op": "=", "left": {"col": "a"}, "right": {"lit": 1, "type": "INT64"}}, {"lit": False, "type": "BOOL"}]}},
                                ],
                            },
                        ],
                    },
                },
                "batch_size": 2,
            },
        },
        {
            "id": "core_07_filter_is_distinct_from_and_null_ops",
            "category": "core",
            "blocking": True,
            "title": "2-valued IS DISTINCT FROM / IS NOT DISTINCT FROM with NULL, Decimal, and NaN",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [
                            {"name": "id", "type": "INT64"},
                            {"name": "a", "type": "DECIMAL"},
                            {"name": "b", "type": "INT64"},
                            {"name": "f", "type": "FLOAT64"},
                        ],
                        "rows": [
                            [1, None, None, "NaN"],
                            [2, "1.00", 1, -0.0],
                            [3, "1.05", 1, 0.0],
                            [4, None, 1, None],
                        ],
                    }
                },
                "plan": {
                    "op": "Filter",
                    "input": {"op": "Scan", "table": "t"},
                    "predicate": {
                        "op": "AND",
                        "args": [
                            {"op": "IS_NOT_DISTINCT_FROM", "left": {"col": "a"}, "right": {"col": "b"}},
                            {
                                "op": "OR",
                                "args": [
                                    {"op": "IS_NOT_DISTINCT_FROM", "left": {"col": "f"}, "right": {"lit": "NaN", "type": "FLOAT64"}},
                                    {"op": "IS_NOT_DISTINCT_FROM", "left": {"col": "f"}, "right": {"lit": 0.0, "type": "FLOAT64"}},
                                ],
                            },
                        ],
                    },
                },
                "batch_size": 1,
            },
        },
        {
            "id": "core_08_distinct_multi_col_null_and_decimal_keys",
            "category": "core",
            "blocking": True,
            "title": "Distinct across multi-column NULL keys and Decimal scale equivalence",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [
                            {"name": "k1", "type": "INT64"},
                            {"name": "k2", "type": "VARCHAR"},
                            {"name": "k3", "type": "DECIMAL"},
                        ],
                        "rows": [
                            [None, None, None],
                            [None, None, None],
                            [None, "a", "1.0"],
                            [None, "a", "1.00"],
                            [1, None, "0.00"],
                            [1, None, "-0.0"],
                            [None, None, "1.000"],
                            [None, None, "1"],
                        ],
                    }
                },
                "plan": {"op": "Distinct", "input": {"op": "Scan", "table": "t"}},
                "batch_size": 2,
            },
        },
        {
            "id": "core_09_union_distinct_multi_batch_mixed_types",
            "category": "core",
            "blocking": False,
            "title": "UNION DISTINCT across multi-batch INT64/DECIMAL streams with NULL rows",
            "workload": {
                "tables": {
                    "l": {
                        "schema": [{"name": "k", "type": "INT64"}, {"name": "v", "type": "VARCHAR"}],
                        "rows": [[1, "a"], [1, "a"], [None, None], [2, None], [3, "c"]],
                    },
                    "r": {
                        "schema": [{"name": "k", "type": "DECIMAL"}, {"name": "v", "type": "VARCHAR"}],
                        "rows": [["1.00", "a"], [None, None], ["2.0", None], ["2.5", "b"]],
                    },
                },
                "plan": {
                    "op": "Union",
                    "all": False,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
                "batch_size": 2,
            },
        },
        {
            "id": "core_10_intersect_all_exact_min_multiplicity",
            "category": "core",
            "blocking": True,
            "title": "INTERSECT ALL exact min(left, right) bag multiplicity with NULLs and mixed types",
            "workload": {
                "tables": {
                    "l": {
                        "schema": [{"name": "k", "type": "INT64"}, {"name": "amt", "type": "DECIMAL"}],
                        "rows": [
                            [1, "10.0"],
                            [1, "10.00"],
                            [1, "10.000"],
                            [2, "5.5"],
                            [None, None],
                            [None, None],
                            [None, None],
                            [3, "0"],
                        ],
                    },
                    "r": {
                        "schema": [{"name": "k", "type": "DECIMAL"}, {"name": "amt", "type": "INT64"}],
                        "rows": [
                            ["1.0", 10],
                            ["1.00", 10],
                            [None, None],
                            [None, None],
                            ["3.0", 0],
                            ["3", 0],
                            ["4", 1],
                        ],
                    },
                },
                "plan": {
                    "op": "Intersect",
                    "all": True,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
                "batch_size": 2,
            },
        },
        {
            "id": "core_11_except_all_exact_subtraction",
            "category": "core",
            "blocking": True,
            "title": "EXCEPT ALL exact max(0, left - right) multiplicity with NULLs and mixed types",
            "workload": {
                "tables": {
                    "l": {
                        "schema": [{"name": "k", "type": "DECIMAL"}, {"name": "tag", "type": "VARCHAR"}],
                        "rows": [
                            ["1.0", "x"],
                            ["1.00", "x"],
                            ["1.000", "x"],
                            ["1", "x"],
                            ["2.0", "y"],
                            ["2.00", "y"],
                            [None, None],
                            [None, None],
                            [None, None],
                            ["5", "z"],
                        ],
                    },
                    "r": {
                        "schema": [{"name": "k", "type": "INT64"}, {"name": "tag", "type": "VARCHAR"}],
                        "rows": [
                            [1, "x"],
                            [1, "x"],
                            [2, "y"],
                            [2, "y"],
                            [2, "y"],
                            [None, None],
                        ],
                    },
                },
                "plan": {
                    "op": "Except",
                    "all": True,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
                "batch_size": 2,
            },
        },
        {
            "id": "core_12_groupby_multi_col_null_and_aggs",
            "category": "core",
            "blocking": True,
            "title": "GroupBy multi-column NULL keys with COUNT(*), COUNT, COUNT_DISTINCT, SUM",
            "workload": {
                "tables": {
                    "ledger": {
                        "schema": [
                            {"name": "dept", "type": "VARCHAR"},
                            {"name": "region", "type": "VARCHAR"},
                            {"name": "val", "type": "INT64"},
                        ],
                        "rows": [
                            [None, None, 10],
                            [None, None, 10],
                            [None, None, None],
                            [None, "us", 5],
                            [None, "us", 15],
                            ["eng", None, None],
                            ["eng", None, None],
                            ["eng", "eu", 7],
                            ["eng", "eu", 7],
                            ["eng", "eu", 3],
                        ],
                    }
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {"op": "Scan", "table": "ledger"},
                    "group_by": ["dept", "region"],
                    "aggregates": [
                        {"func": "COUNT_STAR", "as": "cnt_star"},
                        {"func": "COUNT", "col": "val", "as": "cnt_val"},
                        {"func": "COUNT_DISTINCT", "col": "val", "as": "cnt_dist"},
                        {"func": "SUM", "col": "val", "as": "sum_val"},
                    ],
                },
                "batch_size": 2,
            },
        },
        {
            "id": "core_13_groupby_decimal_count_distinct_and_exact_sum",
            "category": "core",
            "blocking": False,
            "title": "GroupBy COUNT_DISTINCT decimal normalization and high-precision SUM",
            "workload": {
                "tables": {
                    "tx": {
                        "schema": [
                            {"name": "acct", "type": "VARCHAR"},
                            {"name": "amt", "type": "DECIMAL"},
                        ],
                        "rows": [
                            ["a", "1.0"],
                            ["a", "1.00"],
                            ["a", "1.000"],
                            ["a", "-0.00"],
                            ["a", "0"],
                            ["a", None],
                            ["b", "10000000000000000.01"],
                            ["b", "0.02"],
                            ["b", "10000000000000000.010"],
                        ],
                    }
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {"op": "Scan", "table": "tx"},
                    "group_by": ["acct"],
                    "aggregates": [
                        {"func": "COUNT_STAR", "as": "n"},
                        {"func": "COUNT", "col": "amt", "as": "n_non_null"},
                        {"func": "COUNT_DISTINCT", "col": "amt", "as": "n_dist"},
                        {"func": "SUM", "col": "amt", "as": "total"},
                    ],
                },
                "batch_size": 2,
            },
        },
        {
            "id": "core_14_batch_size_invariance_deep_pipeline",
            "category": "core",
            "blocking": True,
            "title": "Identical results across batch_size 1, 2, 3, 7, and 100 on deep DAG",
            "workload": {
                "tables": {
                    "a": {
                        "schema": [{"name": "k", "type": "INT64"}, {"name": "v", "type": "INT64"}],
                        "rows": [[1, 10], [2, 20], [1, 10], [None, 5], [3, None], [2, 30], [4, 40]],
                    },
                    "b": {
                        "schema": [{"name": "k", "type": "DECIMAL"}, {"name": "v", "type": "DECIMAL", "scale": 1}],
                        "rows": [["1.0", "10.0"], ["2", "20.0"], ["5", "50.0"], [None, "5.0"]],
                    },
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {
                        "op": "Except",
                        "all": True,
                        "left": {
                            "op": "Union",
                            "all": True,
                            "left": {"op": "Scan", "table": "a"},
                            "right": {"op": "Scan", "table": "b"},
                        },
                        "right": {"op": "Scan", "table": "b"},
                    },
                    "group_by": ["k"],
                    "aggregates": [
                        {"func": "COUNT_STAR", "as": "c"},
                        {"func": "COUNT_DISTINCT", "col": "v", "as": "cd"},
                        {"func": "SUM", "col": "v", "as": "s"},
                    ],
                },
                "runs": [
                    {"action": "open", "batch_size": 1, "check_eof_idempotent": True},
                    {"action": "reopen", "batch_size": 2, "check_eof_idempotent": True},
                    {"action": "reopen", "batch_size": 3, "check_eof_idempotent": True},
                    {"action": "reopen", "batch_size": 7, "check_eof_idempotent": True},
                    {"action": "reopen", "batch_size": 100, "check_eof_idempotent": True},
                ],
            },
        },
        {
            "id": "core_15_reopen_full_consume_same_and_new_tables",
            "category": "core",
            "blocking": True,
            "title": "Full-consume reopen() resets GroupBy and Intersect ALL across table swaps",
            "workload": {
                "tables": {
                    "l": {"schema": [{"name": "k", "type": "VARCHAR"}, {"name": "x", "type": "INT64"}], "rows": [["a", 1], ["a", 1], ["b", 2], [None, 3]]},
                    "r": {"schema": [{"name": "k", "type": "VARCHAR"}, {"name": "x", "type": "INT64"}], "rows": [["a", 1], ["b", 2], ["b", 2], [None, 3]]},
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {
                        "op": "Intersect",
                        "all": True,
                        "left": {"op": "Scan", "table": "l"},
                        "right": {"op": "Scan", "table": "r"},
                    },
                    "group_by": ["k"],
                    "aggregates": [{"func": "COUNT_STAR", "as": "cnt"}, {"func": "SUM", "col": "x", "as": "sum_x"}],
                },
                "runs": [
                    {"action": "open", "batch_size": 2, "check_eof_idempotent": True},
                    {"action": "reopen", "batch_size": 1, "check_eof_idempotent": True},
                    {
                        "action": "reopen",
                        "batch_size": 3,
                        "tables": {
                            "l": {"schema": [{"name": "k", "type": "VARCHAR"}, {"name": "x", "type": "INT64"}], "rows": [["z", 9], ["z", 9]]},
                            "r": {"schema": [{"name": "k", "type": "VARCHAR"}, {"name": "x", "type": "INT64"}], "rows": [["z", 9], ["z", 9], ["a", 1]]},
                        },
                        "check_eof_idempotent": True,
                    },
                ],
            },
        },
        {
            "id": "core_16_reopen_partial_early_close_mid_stream",
            "category": "core",
            "blocking": True,
            "title": "Partial mid-stream consume followed by reopen() clears GroupBy/Union/Filter state",
            "workload": {
                "tables": {
                    "a": {
                        "schema": [{"name": "k", "type": "VARCHAR"}, {"name": "v", "type": "INT64"}],
                        "rows": [["g1", 10], ["g2", 20], ["g3", 30], ["g4", 40], ["g1", 5]],
                    },
                    "b": {
                        "schema": [{"name": "k", "type": "VARCHAR"}, {"name": "v", "type": "INT64"}],
                        "rows": [["g2", 20], ["g5", 50], ["g3", None]],
                    },
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {
                        "op": "Union",
                        "all": False,
                        "left": {
                            "op": "Filter",
                            "input": {"op": "Scan", "table": "a"},
                            "predicate": {"op": "IS_NOT_NULL", "arg": {"col": "v"}},
                        },
                        "right": {"op": "Scan", "table": "b"},
                    },
                    "group_by": ["k"],
                    "aggregates": [
                        {"func": "COUNT_STAR", "as": "cnt"},
                        {"func": "SUM", "col": "v", "as": "s"},
                    ],
                },
                "runs": [
                    {"action": "open", "batch_size": 1, "max_batches": 1},
                    {"action": "reopen", "batch_size": 2, "check_eof_idempotent": True},
                    {"action": "reopen", "batch_size": 1, "max_batches": 2, "close_after": True},
                    {"action": "reopen", "batch_size": 3, "check_eof_idempotent": True},
                ],
            },
        },
        # =====================================================================
        # EDGE (20 cases)
        # =====================================================================
        {
            "id": "edge_01_bool_vs_int64_non_aliasing",
            "category": "edge",
            "blocking": True,
            "title": "Python True==1 / False==0 trap must not alias BOOL and INT64 composite keys",
            "workload": {
                "tables": {
                    "l": {
                        "schema": [{"name": "flag", "type": "BOOL"}, {"name": "num", "type": "INT64"}],
                        "rows": [[True, 1], [False, 0], [True, 0], [False, 1], [True, 1], [None, 0], [False, None]],
                    },
                    "r": {
                        "schema": [{"name": "flag", "type": "BOOL"}, {"name": "num", "type": "INT64"}],
                        "rows": [[True, 0], [False, 1], [True, 1], [None, 0]],
                    },
                },
                "plan": {
                    "op": "Intersect",
                    "all": True,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
                "batch_size": 2,
            },
        },
        {
            "id": "edge_02_bool_rejected_in_int64_column",
            "category": "edge",
            "blocking": True,
            "title": "Reject Python bool inside INT64 column on Scan ingestion",
            "workload": {
                "tables": {
                    "t": {"schema": [{"name": "n", "type": "INT64"}], "rows": [[1], [True]]}
                },
                "plan": {"op": "Scan", "table": "t"},
                "batch_size": 2,
            },
        },
        {
            "id": "edge_03_int64_min_max_exact_boundaries",
            "category": "edge",
            "blocking": False,
            "title": "INT64_MIN and INT64_MAX exact retention across Distinct and DECIMAL promotion",
            "workload": {
                "tables": {
                    "l": {
                        "schema": [{"name": "x", "type": "INT64"}],
                        "rows": [[INT64_MIN], [INT64_MAX], [INT64_MAX - 1], [INT64_MIN]],
                    },
                    "r": {
                        "schema": [{"name": "x", "type": "DECIMAL", "scale": 1}],
                        "rows": [[f"{INT64_MAX}.0"], [f"{INT64_MIN}.0"]],
                    },
                },
                "plan": {
                    "op": "Union",
                    "all": False,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
                "batch_size": 2,
            },
        },
        {
            "id": "edge_04_int64_scan_overflow_error",
            "category": "edge",
            "blocking": True,
            "title": "INT64 value above INT64_MAX raises structured Int64OverflowError",
            "workload": {
                "tables": {
                    "t": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[INT64_MAX + 1]]}
                },
                "plan": {"op": "Scan", "table": "t"},
                "batch_size": 2,
            },
        },
        {
            "id": "edge_05_int64_sum_overflow_error",
            "category": "edge",
            "blocking": True,
            "title": "GroupBy SUM(INT64) overflow raises structured Int64OverflowError",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [{"name": "k", "type": "VARCHAR"}, {"name": "v", "type": "INT64"}],
                        "rows": [["a", INT64_MAX], ["a", 1]],
                    }
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {"op": "Scan", "table": "t"},
                    "group_by": ["k"],
                    "aggregates": [{"func": "SUM", "col": "v", "as": "s"}],
                },
                "batch_size": 1,
            },
        },
        {
            "id": "edge_06_int64_sum_cancellation_no_spurious_overflow",
            "category": "edge",
            "blocking": False,
            "title": "GroupBy SUM(INT64) [INT64_MAX, 1, -1] succeeds with order-independent exact sum",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [{"name": "k", "type": "VARCHAR"}, {"name": "v", "type": "INT64"}],
                        "rows": [["a", INT64_MAX], ["a", 1], ["a", -1], ["b", INT64_MIN], ["b", -5], ["b", 5]],
                    }
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {"op": "Scan", "table": "t"},
                    "group_by": ["k"],
                    "aggregates": [{"func": "SUM", "col": "v", "as": "s"}],
                },
                "batch_size": 1,
            },
        },
        {
            "id": "edge_07_float64_neg_zero_nan_inf_filter_and_groupby",
            "category": "edge",
            "blocking": True,
            "title": "FLOAT64 -0.0, NaN, Infinity across 3VL filter vs GroupBy equivalence",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [{"name": "k", "type": "FLOAT64"}, {"name": "v", "type": "FLOAT64"}],
                        "rows": [
                            [-0.0, 1.0],
                            [0.0, 2.0],
                            ["NaN", 3.0],
                            ["NaN", 4.0],
                            ["Infinity", 5.0],
                            ["-Infinity", -0.0],
                            [None, 6.0],
                        ],
                    }
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {
                        "op": "Filter",
                        "input": {"op": "Scan", "table": "t"},
                        "predicate": {
                            "op": "OR",
                            "args": [
                                {"op": "IS_NULL", "arg": {"col": "k"}},
                                {"op": "!=", "left": {"col": "k"}, "right": {"lit": "Infinity", "type": "FLOAT64"}},
                            ],
                        },
                    },
                    "group_by": ["k"],
                    "aggregates": [
                        {"func": "COUNT_STAR", "as": "cnt"},
                        {"func": "COUNT_DISTINCT", "col": "v", "as": "cd"},
                        {"func": "SUM", "col": "v", "as": "sv"},
                    ],
                },
                "batch_size": 2,
            },
        },
        {
            "id": "edge_08_decimal_scale_unification_multi_level",
            "category": "edge",
            "blocking": False,
            "title": "Multi-level DECIMAL(scale=1) + DECIMAL(scale=4) + INT64 -> DECIMAL(scale=4)",
            "workload": {
                "tables": {
                    "t1": {"schema": [{"name": "x", "type": "DECIMAL", "scale": 1}], "rows": [["10.5"], ["10.0"]]},
                    "t2": {"schema": [{"name": "x", "type": "DECIMAL", "scale": 4}], "rows": [["10.5000"], ["10.1234"]]},
                    "t3": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[10], [11]]},
                },
                "plan": {
                    "op": "Union",
                    "all": False,
                    "left": {
                        "op": "Union",
                        "all": False,
                        "left": {"op": "Scan", "table": "t1"},
                        "right": {"op": "Scan", "table": "t2"},
                    },
                    "right": {"op": "Scan", "table": "t3"},
                },
                "batch_size": 2,
            },
        },
        {
            "id": "edge_09_decimal_scientific_notation_and_neg_zero",
            "category": "edge",
            "blocking": False,
            "title": "Decimal normalization avoids scientific notation (1E+2) and eliminates -0.00",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [{"name": "d", "type": "DECIMAL"}],
                        "rows": [["100"], ["100.00"], ["1e-6"], ["0.0000010"], ["-0.00"], ["0.000"], ["1000.0"]],
                    }
                },
                "plan": {"op": "Distinct", "input": {"op": "Scan", "table": "t"}},
                "batch_size": 2,
            },
        },
        {
            "id": "edge_10_empty_left_right_and_both_set_ops",
            "category": "edge",
            "blocking": False,
            "title": "Empty left, empty right, and both empty across Except ALL with schema alignment",
            "workload": {
                "tables": {
                    "l": {"schema": [{"name": "x", "type": "INT64"}], "rows": []},
                    "r": {"schema": [{"name": "x", "type": "DECIMAL", "scale": 2}], "rows": [["1.00"]]},
                },
                "plan": {
                    "op": "Except",
                    "all": True,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
                "runs": [
                    {"action": "open", "batch_size": 2},
                    {
                        "action": "reopen",
                        "batch_size": 2,
                        "tables": {
                            "l": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[5], [5]]},
                            "r": {"schema": [{"name": "x", "type": "DECIMAL", "scale": 2}], "rows": []},
                        },
                    },
                    {
                        "action": "reopen",
                        "batch_size": 2,
                        "tables": {
                            "l": {"schema": [{"name": "x", "type": "INT64"}], "rows": []},
                            "r": {"schema": [{"name": "x", "type": "DECIMAL", "scale": 2}], "rows": []},
                        },
                    },
                ],
            },
        },
        {
            "id": "edge_11_groupby_empty_input_global_scalar",
            "category": "edge",
            "blocking": False,
            "title": "Global GroupBy (group_by=[]) on empty input yields 1 row (0 counts, NULL sum)",
            "workload": {
                "tables": {
                    "t": {"schema": [{"name": "k", "type": "VARCHAR"}, {"name": "v", "type": "DECIMAL", "scale": 2}], "rows": []}
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {"op": "Scan", "table": "t"},
                    "group_by": [],
                    "aggregates": [
                        {"func": "COUNT_STAR", "as": "c_all"},
                        {"func": "COUNT", "col": "v", "as": "c_v"},
                        {"func": "COUNT_DISTINCT", "col": "v", "as": "cd_v"},
                        {"func": "SUM", "col": "v", "as": "s_v"},
                    ],
                },
                "batch_size": 4,
            },
        },
        {
            "id": "edge_12_groupby_empty_input_keyed",
            "category": "edge",
            "blocking": False,
            "title": "Keyed GroupBy (group_by=['k']) on empty input yields 0 rows",
            "workload": {
                "tables": {
                    "t": {"schema": [{"name": "k", "type": "VARCHAR"}, {"name": "v", "type": "INT64"}], "rows": []}
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {"op": "Scan", "table": "t"},
                    "group_by": ["k"],
                    "aggregates": [{"func": "COUNT_STAR", "as": "c"}],
                },
                "batch_size": 4,
            },
        },
        {
            "id": "edge_13_all_null_unknown_columns_set_and_groupby",
            "category": "edge",
            "blocking": False,
            "title": "All-NULL UNKNOWN columns through Intersect ALL and GroupBy",
            "workload": {
                "tables": {
                    "l": {
                        "schema": [{"name": "u1", "type": "NULL"}, {"name": "u2", "type": "NULL"}],
                        "rows": [[None, None], [None, None], [None, None]],
                    },
                    "r": {
                        "schema": [{"name": "u1", "type": "NULL"}, {"name": "u2", "type": "NULL"}],
                        "rows": [[None, None], [None, None]],
                    },
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {
                        "op": "Intersect",
                        "all": True,
                        "left": {"op": "Scan", "table": "l"},
                        "right": {"op": "Scan", "table": "r"},
                    },
                    "group_by": ["u1"],
                    "aggregates": [
                        {"func": "COUNT_STAR", "as": "c_star"},
                        {"func": "COUNT", "col": "u2", "as": "c_u2"},
                        {"func": "COUNT_DISTINCT", "col": "u2", "as": "cd_u2"},
                        {"func": "SUM", "col": "u2", "as": "s_u2"},
                    ],
                },
                "batch_size": 1,
            },
        },
        {
            "id": "edge_14_arity_mismatch_type_alignment_error",
            "category": "edge",
            "blocking": True,
            "title": "Set operator with mismatched column counts raises TypeAlignmentError(ARITY_MISMATCH)",
            "workload": {
                "tables": {
                    "l": {"schema": [{"name": "a", "type": "INT64"}, {"name": "b", "type": "INT64"}], "rows": [[1, 2]]},
                    "r": {"schema": [{"name": "a", "type": "INT64"}], "rows": [[1]]},
                },
                "plan": {
                    "op": "Except",
                    "all": False,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
            },
        },
        {
            "id": "edge_15_invalid_sum_on_bool_or_varchar",
            "category": "edge",
            "blocking": True,
            "title": "GroupBy SUM on BOOL raises TypeAlignmentError(INVALID_AGG_TYPE)",
            "workload": {
                "tables": {
                    "t": {"schema": [{"name": "k", "type": "VARCHAR"}, {"name": "b", "type": "BOOL"}], "rows": [["a", True]]}
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {"op": "Scan", "table": "t"},
                    "group_by": ["k"],
                    "aggregates": [{"func": "SUM", "col": "b", "as": "s"}],
                },
            },
        },
        {
            "id": "edge_16_filter_incompatible_types_eager_on_empty_table",
            "category": "edge",
            "blocking": True,
            "title": "Filter VARCHAR = INT64 raises TypeAlignmentError eagerly even on empty table",
            "workload": {
                "tables": {
                    "t": {"schema": [{"name": "s", "type": "VARCHAR"}, {"name": "n", "type": "INT64"}], "rows": []}
                },
                "plan": {
                    "op": "Filter",
                    "input": {"op": "Scan", "table": "t"},
                    "predicate": {"op": "=", "left": {"col": "s"}, "right": {"col": "n"}},
                },
            },
        },
        {
            "id": "edge_17_cross_batch_empty_intermediate_filtered_batches",
            "category": "edge",
            "blocking": False,
            "title": "Filter with 5 consecutive empty filtered batches still yields matching tail rows",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [{"name": "id", "type": "INT64"}, {"name": "v", "type": "INT64"}],
                        "rows": [[1, None], [2, 1], [3, None], [4, 2], [5, 3], [6, 100], [7, None], [8, 200]],
                    }
                },
                "plan": {
                    "op": "Filter",
                    "input": {"op": "Scan", "table": "t"},
                    "predicate": {"op": ">=", "left": {"col": "v"}, "right": {"lit": 100, "type": "INT64"}},
                },
                "batch_size": 1,
            },
        },
        {
            "id": "edge_18_reopen_intersect_all_partial_mid_stream",
            "category": "edge",
            "blocking": True,
            "title": "Partial consume on Intersect ALL then reopen() restores exact right-side counts",
            "workload": {
                "tables": {
                    "l": {
                        "schema": [{"name": "k", "type": "INT64"}],
                        "rows": [[1], [1], [1], [2], [2], [3], [None], [None]],
                    },
                    "r": {
                        "schema": [{"name": "k", "type": "DECIMAL"}],
                        "rows": [["1.0"], ["1.00"], ["2"], [None], [None]],
                    },
                },
                "plan": {
                    "op": "Intersect",
                    "all": True,
                    "left": {"op": "Scan", "table": "l"},
                    "right": {"op": "Scan", "table": "r"},
                },
                "runs": [
                    {"action": "open", "batch_size": 1, "max_batches": 2},
                    {"action": "reopen", "batch_size": 2, "check_eof_idempotent": True},
                    {"action": "reopen", "batch_size": 1, "max_batches": 1, "close_after": True},
                    {"action": "reopen", "batch_size": 3, "check_eof_idempotent": True},
                ],
            },
        },
        {
            "id": "edge_19_reopen_distinct_partial_with_overlapping_dataset",
            "category": "edge",
            "blocking": True,
            "title": "Partial consume on Distinct then reopen() on overlapping dataset emits all keys cleanly",
            "workload": {
                "tables": {
                    "t": {"schema": [{"name": "k", "type": "VARCHAR"}, {"name": "v", "type": "INT64"}], "rows": [["a", 1], ["b", 2], ["c", 3], ["d", 4]]}
                },
                "plan": {"op": "Distinct", "input": {"op": "Scan", "table": "t"}},
                "runs": [
                    {"action": "open", "batch_size": 1, "max_batches": 2},
                    {
                        "action": "reopen",
                        "batch_size": 2,
                        "tables": {
                            "t": {
                                "schema": [{"name": "k", "type": "VARCHAR"}, {"name": "v", "type": "INT64"}],
                                "rows": [["a", 1], ["b", 2], ["a", 1], ["e", 5]],
                            }
                        },
                        "check_eof_idempotent": True,
                    },
                ],
            },
        },
        {
            "id": "edge_20_prime_batch_size_no_tail_drop_and_eof_idempotent",
            "category": "edge",
            "blocking": False,
            "title": "Prime batch_size=3 over 10 rows preserves tail rows across Except ALL over Union",
            "workload": {
                "tables": {
                    "a": {"schema": [{"name": "id", "type": "INT64"}], "rows": [[1], [2], [3], [4], [5], [6]]},
                    "b": {"schema": [{"name": "id", "type": "INT64"}], "rows": [[5], [6], [7], [8]]},
                    "c": {"schema": [{"name": "id", "type": "INT64"}], "rows": [[2], [6]]},
                },
                "plan": {
                    "op": "Except",
                    "all": True,
                    "left": {
                        "op": "Union",
                        "all": True,
                        "left": {"op": "Scan", "table": "a"},
                        "right": {"op": "Scan", "table": "b"},
                    },
                    "right": {"op": "Scan", "table": "c"},
                },
                "runs": [
                    {"action": "open", "batch_size": 3, "check_eof_idempotent": True},
                    {"action": "reopen", "batch_size": 1, "max_batches": 3},
                    {"action": "reopen", "batch_size": 3, "check_eof_idempotent": True},
                ],
            },
        },
        # =====================================================================
        # LEGACY (8 cases)
        # =====================================================================
        {
            "id": "legacy_01_basic_scan_single_batch",
            "category": "legacy",
            "blocking": False,
            "title": "Homogeneous single-batch Scan baseline",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [{"name": "id", "type": "INT64"}, {"name": "name", "type": "VARCHAR"}],
                        "rows": [[1, "a"], [2, "b"], [3, "c"]],
                    }
                },
                "plan": {"op": "Scan", "table": "t"},
                "batch_size": 16,
            },
        },
        {
            "id": "legacy_02_scan_multi_batch_chunking",
            "category": "legacy",
            "blocking": False,
            "title": "Homogeneous multi-batch Scan chunking",
            "workload": {
                "tables": {
                    "t": {"schema": [{"name": "x", "type": "INT64"}], "rows": [[1], [2], [3], [4], [5]]}
                },
                "plan": {"op": "Scan", "table": "t"},
                "batch_size": 2,
            },
        },
        {
            "id": "legacy_03_project_reorder_and_alias",
            "category": "legacy",
            "blocking": False,
            "title": "Project column subset, reordering, and aliasing",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [
                            {"name": "a", "type": "INT64"},
                            {"name": "b", "type": "VARCHAR"},
                            {"name": "c", "type": "BOOL"},
                        ],
                        "rows": [[10, "x", True], [20, "y", False]],
                    }
                },
                "plan": {
                    "op": "Project",
                    "columns": ["c", "a"],
                    "aliases": ["is_on", "code"],
                    "input": {"op": "Scan", "table": "t"},
                },
                "batch_size": 4,
            },
        },
        {
            "id": "legacy_04_filter_compound_non_null",
            "category": "legacy",
            "blocking": False,
            "title": "Compound non-NULL AND/OR/NOT filter baseline",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [
                            {"name": "id", "type": "INT64"},
                            {"name": "grp", "type": "VARCHAR"},
                            {"name": "ok", "type": "BOOL"},
                        ],
                        "rows": [[1, "a", True], [2, "a", False], [3, "b", True], [4, "b", False]],
                    }
                },
                "plan": {
                    "op": "Filter",
                    "input": {"op": "Scan", "table": "t"},
                    "predicate": {
                        "op": "OR",
                        "args": [
                            {"op": "AND", "args": [{"op": "=", "left": {"col": "grp"}, "right": {"lit": "a", "type": "VARCHAR"}}, {"col": "ok"}]},
                            {"op": "AND", "args": [{"op": "=", "left": {"col": "grp"}, "right": {"lit": "b", "type": "VARCHAR"}}, {"op": "NOT", "arg": {"col": "ok"}}]},
                        ],
                    },
                },
                "batch_size": 2,
            },
        },
        {
            "id": "legacy_05_distinct_homogeneous_basic",
            "category": "legacy",
            "blocking": False,
            "title": "Homogeneous non-NULL Distinct baseline",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [{"name": "k", "type": "INT64"}, {"name": "v", "type": "VARCHAR"}],
                        "rows": [[1, "p"], [2, "q"], [1, "p"], [3, "r"], [2, "q"]],
                    }
                },
                "plan": {"op": "Distinct", "input": {"op": "Scan", "table": "t"}},
                "batch_size": 10,
            },
        },
        {
            "id": "legacy_06_union_all_homogeneous_basic",
            "category": "legacy",
            "blocking": False,
            "title": "Homogeneous UNION ALL baseline",
            "workload": {
                "tables": {
                    "a": {"schema": [{"name": "k", "type": "INT64"}], "rows": [[1], [2]]},
                    "b": {"schema": [{"name": "k", "type": "INT64"}], "rows": [[2], [3]]},
                },
                "plan": {
                    "op": "Union",
                    "all": True,
                    "left": {"op": "Scan", "table": "a"},
                    "right": {"op": "Scan", "table": "b"},
                },
                "batch_size": 4,
            },
        },
        {
            "id": "legacy_07_filter_int64_vs_decimal_literal",
            "category": "legacy",
            "blocking": False,
            "title": "Filter comparing INT64 column against exact DECIMAL literal without float rounding",
            "workload": {
                "tables": {
                    "t": {
                        "schema": [{"name": "x", "type": "INT64"}],
                        "rows": [[9007199254740992], [9007199254740993], [10], [11], [None]],
                    }
                },
                "plan": {
                    "op": "Filter",
                    "input": {"op": "Scan", "table": "t"},
                    "predicate": {
                        "op": ">",
                        "left": {"col": "x"},
                        "right": {"lit": "9007199254740992.00", "type": "DECIMAL", "scale": 2},
                    },
                },
                "batch_size": 2,
            },
        },
        {
            "id": "legacy_08_end_to_end_analytics_pipeline",
            "category": "legacy",
            "blocking": False,
            "title": "End-to-end Filter -> Project -> Union ALL -> Except ALL -> GroupBy with reopen()",
            "workload": {
                "tables": {
                    "orders_int": {
                        "schema": [
                            {"name": "dept", "type": "VARCHAR"},
                            {"name": "amt", "type": "INT64"},
                            {"name": "valid", "type": "BOOL"},
                        ],
                        "rows": [
                            ["eng", 100, True],
                            ["eng", 100, True],
                            ["ops", 50, False],
                            [None, 25, True],
                            ["ops", 75, None],
                        ],
                    },
                    "orders_dec": {
                        "schema": [
                            {"name": "dept", "type": "VARCHAR"},
                            {"name": "amt", "type": "DECIMAL", "scale": 2},
                        ],
                        "rows": [["eng", "100.50"], ["ops", "20.25"], [None, "25.00"]],
                    },
                    "refunds": {
                        "schema": [
                            {"name": "dept", "type": "VARCHAR"},
                            {"name": "amt", "type": "DECIMAL", "scale": 2},
                        ],
                        "rows": [["eng", "100.00"], [None, "25.00"]],
                    },
                },
                "plan": {
                    "op": "GroupBy",
                    "input": {
                        "op": "Except",
                        "all": True,
                        "left": {
                            "op": "Union",
                            "all": True,
                            "left": {
                                "op": "Project",
                                "columns": ["dept", "amt"],
                                "input": {
                                    "op": "Filter",
                                    "input": {"op": "Scan", "table": "orders_int"},
                                    "predicate": {"col": "valid"},
                                },
                            },
                            "right": {"op": "Scan", "table": "orders_dec"},
                        },
                        "right": {"op": "Scan", "table": "refunds"},
                    },
                    "group_by": ["dept"],
                    "aggregates": [
                        {"func": "COUNT_STAR", "as": "orders"},
                        {"func": "COUNT_DISTINCT", "col": "amt", "as": "uniq_amts"},
                        {"func": "SUM", "col": "amt", "as": "net_amt"},
                    ],
                },
                "runs": [
                    {"action": "open", "batch_size": 1, "max_batches": 1},
                    {"action": "reopen", "batch_size": 2, "check_eof_idempotent": True},
                    {"action": "reopen", "batch_size": 5, "check_eof_idempotent": True},
                ],
            },
        },
    ]
    return cases
