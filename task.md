# Task Specification: Vectorized Query Execution Engine (`db-query-type-align-22586`)

- **Order ID**: `#22586`
- **Track**: 数据库内核 · Feature Implementation · 专家 (Database Kernel · Feature Implementation · Expert)
- **Benchmark ID**: `db-query-type-align-22586`
- **Runtime**: Pure Python 3.9+ standard library only (macOS & Linux, zero third-party packages)

## Problem Overview

Vectorized query execution engines (e.g., DuckDB, Velox, DataFusion) process columnar batches through pull-based operator pipelines. Real-world database kernel bugs frequently occur at the intersection of five areas:

1. **Multi-Column Type Alignment & Safe Coercion Lattice**: Unifying heterogeneous input schemas without silently losing integer precision (`INT64` + `DECIMAL` -> exact `DECIMAL`, preserving scale and distinguishing `2^53` from `2^53 + 1`), promoting numeric types to `FLOAT64` with `-0.0` canonicalization and IEEE `NaN` handling, resolving untyped `NULL` columns to concrete peer types or `UNKNOWN`, rejecting incompatible pairs (`BOOL` + `INT64`, `VARCHAR` + `INT64`, arity mismatches) with structured `TypeAlignmentError`, and enforcing signed 64-bit `INT64` bounds.
2. **SQL 3-Valued Logic (3VL) vs NULL Equivalence (`IS NOT DISTINCT FROM`)**: Enforcing strict Kleene 3VL in `Filter` predicates (`NULL = NULL` -> `UNKNOWN`, `NOT UNKNOWN` -> `UNKNOWN`, `FALSE AND UNKNOWN` -> `FALSE`, `TRUE OR UNKNOWN` -> `TRUE`) while applying 2-valued `IS NOT DISTINCT FROM` equivalence in `IS [NOT] DISTINCT FROM`, `DISTINCT`, `GROUP BY`, `COUNT_DISTINCT`, `UNION`, `INTERSECT`, and `EXCEPT` across multi-column composite keys — without falling into Python's `True == 1` / `False == 0` / `Decimal("1.0") != str("1.00")` / `NaN != NaN` hashing traps.
3. **Exact Duplicate Counting (Set vs Bag / Multiset Semantics)**: Implementing `UNION`, `UNION ALL`, `INTERSECT`, `INTERSECT ALL` (`min(left, right)`), `EXCEPT`, `EXCEPT ALL` (`max(0, left - right)`), and hash `GROUP BY` (`COUNT_STAR`, `COUNT`, `COUNT_DISTINCT`, exact `SUM` with order-independent `INT64` overflow checks and empty-input global vs keyed semantics).
4. **Cross-Batch Vectorized Execution Without Residue**: Producing identical canonical multisets across arbitrary `batch_size` values (`1, 2, 3, 7, 100`), skipping intermediate empty filtered batches without premature EOF, preserving tail rows, and respecting `1 <= batch.num_rows <= batch_size`.
5. **Clean `reopen()` / `close()` Lifecycle Isolation**: Supporting repeated `open -> next_batch* -> close -> reopen -> next_batch*` cycles — including **mid-stream partial consumption followed immediately by `reopen()`** with swapped `batch_size` or `tables` — with 100% reset of hash tables, probe-side multiplicity counters, seen-key sets, buffers, and cursors.

## Starter vs Target Scope

- `starter/engine.py` provides the minimal typed columnar batch skeleton (`Scan`, `Project`, basic non-NULL 2-valued `Filter`, naive single-batch `Distinct`, homogeneous `Union(all=True)`), CLI, and 8 passing base tests in `starter/test_base.py`.
- Candidates implement the full feature specification in `engine.py` without breaking any baseline test. See `instruction.md` for the complete normative contract, `RUBRIC.md` for weighted scoring, and `BLOCKING.md` for hard failure gates.
