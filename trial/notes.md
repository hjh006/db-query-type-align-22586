# Engineering Notes — Vectorized Query Execution Engine (`db-query-type-align-22586`)

## Summary of Changes
Implemented the full feature contract in `starter/engine.py` (pure Python 3.9+ standard library only) without modifying `test_base.py`, `sample.json`, `SEED.txt`, or `README.md`.

### 1. Type Alignment Lattice & Exact Precision
- Implemented `_align_column_defs` and `_align_schemas` across `INT64`, `DECIMAL`, `FLOAT64`, `VARCHAR`, `BOOL`, `NULL`, and `UNKNOWN`.
- Numeric coercion lattice promotes `INT64 + DECIMAL -> DECIMAL` (exact `Decimal`, preserving scale and distinguishing `2^53` from `2^53 + 1`), and `INT64/DECIMAL + FLOAT64 -> FLOAT64`.
- `NULL`/`UNKNOWN` resolves to peer concrete types, and `NULL + NULL` / `NULL + UNKNOWN` / `UNKNOWN + UNKNOWN` resolves to `UNKNOWN`.
- Incompatible pairs (`BOOL` with numeric/`VARCHAR`, `VARCHAR` with numeric/`BOOL`) and arity mismatches raise structured `TypeAlignmentError` during `open()`, including on empty inputs.
- Enforced signed 64-bit bounds `[INT64_MIN, INT64_MAX]` with `Int64OverflowError` in `Scan`, typed `INT64` filter literals, and `GroupBy` `SUM`/`COUNT`.
- Added precision-safe decimal conversion (`_decimal_to_int_and_scale`, `_int_and_scale_to_decimal`, `_normalize_decimal`) that avoids Python's default 28-digit `Decimal` context rounding and never silently truncates nonzero fractional digits.
- Canonicalized `FLOAT64` `-0.0` to `+0.0` and normalized `DECIMAL` `-0.0` / `-0.00` to positive zero; preserved IEEE `NaN` semantics in numeric comparisons while grouping all `NaN` values under one canonical key in equivalence contexts.

### 2. Canonical Keys & 3-Valued Logic (3VL)
- Built type-tagged canonical keys (`_canonical_value_key` / `_canonical_row_key`) to eliminate Python's `True == 1`, `False == 0`, `Decimal("1.0") != "1.00"`, and `NaN != NaN` hashing pitfalls.
- Upgraded `FilterOperator` to compile predicates once in `open()` (statically catching schema/type errors even on empty or short-circuited inputs) and evaluate strict Kleene 3VL for `AND`, `OR`, `NOT`, and standard comparisons (`=`, `!=`, `<>`, `<`, `<=`, `>`, `>=`), keeping only rows where the root evaluates to `True`.
- Added 2-valued `IS_NULL` / `IS_NOT_NULL` and `IS_DISTINCT_FROM` / `IS_NOT_DISTINCT_FROM` (also accepting space-separated SQL forms) using the shared alignment lattice and canonical equivalence keys.

### 3. Set/Bag Semantics & Hash `GroupBy`
- Implemented `DistinctOperator`, `UnionOperator` (`UNION` / `UNION ALL`), `IntersectOperator` (`INTERSECT` / `INTERSECT ALL` with `min(left, right)`), and `ExceptOperator` (`EXCEPT` / `EXCEPT ALL` with `max(0, left - right)`) over a shared `_SetOperator` base with aligned schema coercion and buffered batch emission.
- Implemented `GroupByOperator` supporting `COUNT_STAR`, `COUNT`, `COUNT_DISTINCT`, and exact `SUM`:
  - `INT64` `SUM` accumulates in arbitrary-precision Python `int` and validates `[INT64_MIN, INT64_MAX]` only at finalization (strictly order-independent).
  - `DECIMAL` `SUM` uses exact integer-scaled arithmetic (immune to default 28-digit context rounding).
  - `FLOAT64` `SUM` handles `NaN`/`Inf` explicitly and uses `math.fsum` with exact `Fraction` overflow fallback.
  - Empty input produces 1 row (`0` counts, `None` sums) for global aggregation and 0 rows for keyed aggregation.

### 4. Vectorized Batching, Lifecycle Isolation & CLI
- Output buffering in `Distinct`, `Union`, `Intersect`, and `Except` ensures intermediate empty batches are skipped without premature EOF, tail rows are preserved, and every emitted batch respects `1 <= batch.num_rows <= ctx.batch_size`.
- Every operator validates open state, makes `close()` idempotent while preserving `self._ctx` for no-arg `reopen()`, resets all hash tables/counters/buffers/cursors on both `close()` and `open()`, and implements `reopen(ctx)` as `close(); open(target)` to guarantee full mid-stream partial-consumption isolation.
- Implemented multi-run `"runs"` execution in `run(workload)` with per-run `tables`, `batch_size`, `max_batches`, and `close` options.
- Preserved `allow_nan=False` strict JSON CLI output in `main()` by sanitizing non-finite floats only at the JSON serialization boundary while keeping Python `float('nan')` / `float('inf')` values in `run()`.

## Verification
Run from `starter/`:
- `python3 -m unittest test_base.py -v`
- `python3 -m unittest test.py -v`
- `python3 engine.py sample.json`
