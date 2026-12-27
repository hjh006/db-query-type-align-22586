# Instruction: Vectorized Database Query Execution Engine — Type Alignment, 3VL/NULL Equivalence, Duplicate Counting, Cross-Batch Isolation & Clean `reopen()`

You are working in `/workspace` (containing `engine.py`, `sample.json`, and `test_base.py`). Your goal is to implement the complete expert-level vectorized query execution feature set in `engine.py` using **pure Python 3.9+ standard library only** (zero third-party dependencies).

All 8 existing baseline tests in `test_base.py` must continue to pass, and your engine must satisfy every requirement below via both its Python API (`run(workload)` and the pull-based `Operator` classes) and CLI (`python3 engine.py <workload.json>`).

---

## 1. Type System & Safe Coercion Lattice

Supported column types: `INT64`, `DECIMAL`, `FLOAT64`, `VARCHAR`, `BOOL`, and untyped `NULL` (normalized to `UNKNOWN` when unresolved).

### 1.1 Schema & Value Validation (`Scan` & Literals)
- `ColumnDef` fields: `name`, `type`, optional `scale` (non-negative int), optional `precision` (positive int, `scale <= precision`).
- Input column type `"NULL"` or `"UNKNOWN"` normalizes to `"UNKNOWN"` in resolved schemas.
- `None` (SQL `NULL`) is valid in any column.
- Non-`None` values must strictly match their column type:
  - `UNKNOWN`/`NULL`: any non-`None` value raises `TypeAlignmentError(code="INVALID_VALUE_TYPE")`.
  - `BOOL`: must be Python `bool` (`isinstance(v, bool)`). Integers `0`/`1` are rejected (`INVALID_VALUE_TYPE`).
  - `INT64`: must be Python `int` and **not** `bool` (`isinstance(True, int)` must be rejected with `INVALID_VALUE_TYPE`). Values outside `[-2^63, 2^63 - 1]` (`[-9223372036854775808, 9223372036854775807]`) raise `Int64OverflowError(code="INT64_OVERFLOW")`.
  - `DECIMAL`: accepts exact decimal strings, non-bool `int`, or `Decimal`; rejects `bool`, `float`, and non-finite values (`NaN`/`Infinity`) with `INVALID_VALUE_TYPE`. Exact arithmetic only (never convert through binary `float`). Canonicalize `-0`/`-0.00` to `0`. If `scale` is specified, reject values that cannot be represented exactly at `scale` (`DECIMAL_SCALE_OVERFLOW`); if `precision` is specified, reject values exceeding `precision` digits (`DECIMAL_PRECISION_OVERFLOW`).
  - `FLOAT64`: accepts `float`, non-bool `int`, `Decimal`, or IEEE JSON string tokens `"NaN"`, `"Infinity"`, `"-Infinity"`; rejects `bool` and arbitrary strings (`INVALID_VALUE_TYPE`). Canonicalize `-0.0` to `+0.0` (`math.copysign(1.0, val) == +1.0`).
  - `VARCHAR`: must be `str` (`INVALID_VALUE_TYPE`).

### 1.2 Multi-Column Type Alignment (`unify_column_def` / `unify_schemas`)
Used across `Union`, `Intersect`, `Except`, and binary `Filter` comparison operands:
- **Arity check** (set/bag ops): differing column counts raise `TypeAlignmentError(code="ARITY_MISMATCH")`. Output column names come from the `left` input schema.
- **Bottom element (`NULL` / `UNKNOWN`)**:
  - `UNKNOWN` + `UNKNOWN` -> `UNKNOWN`
  - `UNKNOWN` + `T` -> `T` (preserving `T`'s `scale`/`precision`)
- **Identity**: `T` + `T` -> `T`. For `DECIMAL` + `DECIMAL`:
  - If both specify `scale`: unified `scale = max(s1, s2)`; if both also specify `precision`: `precision = max(p1 - s1, p2 - s2) + scale`.
  - If either has `scale is None`: unified `scale = None`, `precision = None` (exact variable-scale decimal).
- **Safe Numeric Promotion Chain** (`INT64 < DECIMAL < FLOAT64`):
  - `INT64` + `DECIMAL` -> exact `DECIMAL` (never lossy float!). Preserves the `DECIMAL` column's `scale`; if both `precision` and `scale` are present on the `DECIMAL` side, unified `precision = max(p - s, 19) + s`.
  - `INT64` + `FLOAT64` -> `FLOAT64`
  - `DECIMAL` + `FLOAT64` -> `FLOAT64`
- **Incompatible pairs**: Any pairing involving `BOOL` or `VARCHAR` with a different concrete type (e.g., `BOOL` + `INT64`, `VARCHAR` + `INT64`, `BOOL` + `VARCHAR`, `VARCHAR` + `FLOAT64`, `BOOL` + `DECIMAL`) raises `TypeAlignmentError(code="INCOMPATIBLE_TYPES")`.

### 1.3 Canonical JSON Serialization
Outputs must be strict JSON (`json.dumps(..., allow_nan=False)`):
- `DECIMAL`: fixed-point decimal string (never scientific notation like `"1E+2"`, never `"-0"` or `"-0.00"`). If column `scale` is set, format with exactly `scale` fractional digits (e.g. `"1.00"`, `"9007199254740993.00"`). If `scale is None`, strip trailing fractional zeros (e.g., `"1.00"` -> `"1"`, `"1.50"` -> `"1.5"`, `"0.0000010"` -> `"0.000001"`).
- `FLOAT64`: canonical `+0.0` for zero; `"NaN"`, `"Infinity"`, `"-Infinity"` for non-finite values.

---

## 2. SQL 3-Valued Logic (3VL) vs NULL Equivalence (`IS NOT DISTINCT FROM`)

### 2.1 `Filter` Predicates (Strict Kleene 3VL)
- Eagerly validate predicate column references, operand types, and comparison compatibility in `FilterOperator.open()` (even on empty tables).
- Bare column/literal predicates (`{"col": "flag"}`, `{"lit": true}`) must have type `BOOL` or `UNKNOWN` (else `TypeAlignmentError(code="INVALID_PREDICATE_TYPE")`).
- Comparisons `=`, `!=`, `<`, `<=`, `>`, `>=`:
  - Align operand types using the coercion lattice; if either value is `NULL`, result is `UNKNOWN` (`None`).
  - For `FLOAT64`, `NaN` follows IEEE-754 (`NaN = NaN` -> `FALSE`, `NaN != NaN` -> `TRUE`, `<`/`<=`/`>`/`>=` with `NaN` -> `FALSE`).
- Logical connectives:
  - `AND`: any `FALSE` -> `FALSE` (even with `UNKNOWN`); else any `UNKNOWN` -> `UNKNOWN`; else `TRUE`.
  - `OR`: any `TRUE` -> `TRUE` (even with `UNKNOWN`); else any `UNKNOWN` -> `UNKNOWN`; else `FALSE`.
  - `NOT`: `NOT TRUE -> FALSE`, `NOT FALSE -> TRUE`, `NOT UNKNOWN -> UNKNOWN`.
- 2-valued null/equivalence predicates:
  - `IS_NULL` / `IS_NOT_NULL`: always returns `TRUE` or `FALSE`.
  - `IS_DISTINCT_FROM` / `IS_NOT_DISTINCT_FROM`: validates operand type compatibility via the coercion lattice and returns 2-valued `BOOL` using canonical equivalence (`NULL` equals `NULL`, `Decimal("1.0")` equals `Decimal("1.00")` and `INT64(1)`, `-0.0` equals `+0.0`, `NaN` equals `NaN` and is distinct from `NULL`).
- A row passes `Filter` **if and only if** the predicate evaluates to `TRUE` (`FALSE` and `UNKNOWN` are excluded).

### 2.2 Composite Key Equivalence (`DISTINCT`, `GROUP BY`, Set/Bag Ops, `COUNT_DISTINCT`)
- Multi-column composite keys use `IS NOT DISTINCT FROM` semantics:
  - `NULL` matches `NULL` in each column position (`(NULL, 1)` != `(1, NULL)` != `(NULL, NULL)`).
  - `Decimal("1.0")`, `Decimal("1.00")`, and `INT64(1)` (once coerced to `DECIMAL`) hash and compare equal.
  - `-0.0` and `+0.0` hash and compare equal.
  - All `NaN` values hash and compare equal to each other (and distinct from `NULL`).
  - Type-tagged keys MUST prevent Python's `True == 1` / `False == 0` / `Decimal("1") == True` hash aliasing!

---

## 3. Exact Duplicate Counting (Set vs Bag Semantics) & `GroupBy`

- **`Union`** (`all: false | true`):
  - `all: true`: multiset sum (`count_L + count_R`).
  - `all: false`: set union (`1` if `count_L + count_R > 0`).
- **`Intersect`** (`all: false | true`):
  - `all: false`: set intersection (`1` if `count_L > 0 and count_R > 0`).
  - `all: true`: multiset intersection (`min(count_L, count_R)`).
- **`Except`** (`all: false | true`):
  - `all: false`: set difference (`1` if `count_L > 0 and count_R == 0`).
  - `all: true`: multiset difference (`max(0, count_L - count_R)`).
- **`GroupBy`** (`group_by: [...]`, `aggregates: [...]`):
  - Supported aggregate functions:
    - `COUNT_STAR` (also `func: "COUNT"` with `col: "*"` or `col: null`): returns `INT64`, counts all rows in group.
    - `COUNT` (`col`): returns `INT64`, counts non-`NULL` values.
    - `COUNT_DISTINCT` (`col`): returns `INT64`, counts distinct non-`NULL` values under canonical equivalence.
    - `SUM` (`col`): returns `INT64` (checked for signed 64-bit overflow on the exact final group sum -> `Int64OverflowError(code="INT64_OVERFLOW")` — order-independent!), exact `DECIMAL` (preserving input `scale`), `FLOAT64` (`-0.0 -> 0.0`), or `UNKNOWN` (on `UNKNOWN` column). `SUM` on `BOOL` or `VARCHAR` raises `TypeAlignmentError(code="INVALID_AGG_TYPE")`. `SUM` over zero non-`NULL` values returns `NULL`.
  - Empty input behavior:
    - `group_by == []` (global scalar aggregation): returns **1 row** (`COUNT* = 0`, `SUM = NULL`).
    - `len(group_by) > 0`: returns **0 rows**.

---

## 4. Cross-Batch Vectorized Execution & Clean `reopen()` Lifecycle

- Every operator implements `open(ctx)`, `next_batch() -> Optional[DataBatch]`, `close()`, `reopen(ctx=None)`.
- **Batch invariant**: Every non-`None` `DataBatch` yielded by `next_batch()` MUST satisfy `1 <= batch.num_rows <= ctx.batch_size` (never yield empty 0-row batches; skip intermediate empty filtered batches without prematurely signaling EOF).
- **Idempotent EOF**: Once `next_batch()` returns `None`, subsequent `next_batch()` calls before `reopen()` MUST continue returning `None`.
- **Batch-size invariance**: Output multisets and schemas MUST be identical regardless of `batch_size` (1, 2, 3, 7, 100, etc.).
- **Clean `close()` / `reopen()` isolation**:
  - `reopen(ctx=None)` MUST completely reset all internal state (hash tables, seen-key sets, multiplicity counters, output buffers, emission cursors, child iterators) even when invoked **mid-stream after partial batch consumption** (before EOF, with or without an explicit prior `close()`), and even when a new `ExecutionContext` swaps `batch_size` or `tables`.
- **Multi-run workload protocol**:
  - When `workload` includes `"runs": [...]`, build the operator tree **once** and execute each step (`action` in `{"open", "reopen", "close"}`, optional `batch_size`, `tables`, `max_batches`, `close_after`, `check_eof_idempotent`), returning `{"status": "ok", "schema": <last_schema>, "runs": [...]}` (each non-close run entry containing `action`, `schema`, `rows`, `batch_count`, `batch_sizes`, `eof`).
  - On any `QueryError`, `run(workload)` closes the operator cleanly and returns `{"status": "error", "error": {"type": ..., "code": ..., "message": ..., "details": ...}}`.
