# Reference Solution Notes (`db-query-type-align-22586`)

## Key Architectural Decisions

### 1. Safe Coercion Lattice & Exact Arithmetic
- **High-Precision Decimal Context**: All `DECIMAL` parsing, quantization, and `SUM` accumulation run under `Context(prec=76)` so 19-digit `INT64` values (`[-2^63, 2^63 - 1]`) promote into exact `DECIMAL` without precision loss (distinguishing `2^53 = 9007199254740992` from `2^53 + 1 = 9007199254740993`).
- **Lattice Rules (`unify_column_def`)**:
  - Untyped `NULL` / `UNKNOWN` acts as the bottom element $\bot$: `UNKNOWN + T -> T`, `UNKNOWN + UNKNOWN -> UNKNOWN`.
  - Numeric promotion chain: `INT64 < DECIMAL < FLOAT64`. `DECIMAL + DECIMAL` takes `max(scale)` when both scales are fixed (and computes `max(p1-s1, p2-s2) + scale` when both precisions are fixed), or variable-scale (`scale=None`) when either side is unscaled. `INT64 + DECIMAL` inherits the `DECIMAL` scale and promotes precision using `INT64`'s 19 integer digits.
  - `BOOL` and `VARCHAR` form isolated islands; pairing them with any different concrete type raises `TypeAlignmentError(code="INCOMPATIBLE_TYPES")`.
- **Canonical Formatting & Validation**:
  - `ScanOperator` rejects Python `bool` inside `INT64` / `DECIMAL` / `FLOAT64` columns and checks `[INT64_MIN, INT64_MAX]` bounds (`Int64OverflowError`).
  - `_canonical_decimal_str` uses `format(d, "f")` with trailing fractional zero stripping instead of `Decimal.normalize()` to avoid Python's scientific notation trap (`Decimal("100").normalize() -> Decimal("1E+2")`).
  - `FLOAT64` canonicalizes `-0.0` to `+0.0` at ingestion, coercion, aggregation, and serialization, and emits strict JSON tokens `"NaN"`, `"Infinity"`, `"-Infinity"`.

### 2. SQL 3VL vs Canonical Tagged Equivalence Keys
- **Eager Predicate Compilation (`FilterOperator.open`)**: Compiles and type-checks the entire predicate AST at `open()` time so incompatible predicates (e.g., `VARCHAR = INT64`) fail immediately even on empty tables.
- **Strict Kleene 3VL (`_eval_3vl`)**: Evaluates `AND`/`OR`/`NOT` over `{True, False, None}` (`UNKNOWN`), applies IEEE-754 rules for `NaN` in `=`, `!=`, `<`, `<=`, `>`, `>=`, and keeps rows strictly when the result is `True`.
- **Tagged Composite Keys (`canonical_value_key`)**: Every value in a composite hash key is tagged by canonical type: `("NULL", None)`, `("BOOL", bool)`, `("INT64", int)`, `("VARCHAR", str)`, `("DECIMAL", canonical_str)`, `("FLOAT64", "NaN" | +0.0 | float)`. This guarantees:
  - `BOOL(True)` never collides with `INT64(1)` or `DECIMAL("1")`.
  - `Decimal("1.0")`, `Decimal("1.00")`, and `INT64(1)` (coerced to `DECIMAL`) map to the identical key `("DECIMAL", "1")`.
  - All `NaN` values collapse to `("FLOAT64", "NaN")`, distinct from `("NULL", None)`.

### 3. Streaming Bag/Set Operators & Hash Aggregation
- `Union(all=True)` streams aligned batches without buffering; `Union(all=False)` and `Distinct` maintain a canonical `_seen` set and emit right-sized chunks (`1 <= num_rows <= batch_size`).
- `Intersect` and `Except` materialize canonical row multiplicity counts from the `right` child (`_right_counts`), then stream-probe the `left` child: decrementing counts for `INTERSECT ALL` (`min`) and `EXCEPT ALL` (`max(0, L - R)`), or tracking `_emitted` for distinct set semantics.
- `GroupByOperator` accumulates exact sums in Python arbitrary-precision `int` / `Decimal(prec=76)` / `float` and checks `INT64` bounds on the final group sum (ensuring order-independent cancellation such as `[INT64_MAX, 1, -1]` never triggers a spurious intermediate overflow). Global empty-input aggregation (`group_by == []`) produces 1 row; keyed empty-input produces 0 rows.

### 4. Clean `reopen()` & Partial-Consumption Isolation
- `Operator.reopen(ctx)` unconditionally executes `self.close()` followed by `self.open(target_ctx)`.
- Every stateful operator (`Scan`, `Project`, `Filter`, `Distinct`, `Union`, `Intersect`, `Except`, `GroupBy`) clears ALL hash tables, multiplicity counters, seen sets, output buffers, cursors, and `_exhausted`/`_built` flags in both `close()` and `open()`, and propagates recursively to all child operators. Mid-stream partial consumption followed by `reopen()` (with or without explicit `close()`, and even with swapped `batch_size` or `tables`) leaves zero residual state.
