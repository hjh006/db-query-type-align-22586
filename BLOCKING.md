# Blocking Criteria (`db-query-type-align-22586`)

Any violation of the rules below constitutes a **hard blocker** (`blocker_count > 0`) and disqualifies a submission regardless of partial score:

1. **Baseline Regression**: Breaking any of the 8 tests in `starter/test_base.py` or breaking the CLI / `run(workload)` JSON contract.
2. **Lossy Float Coercion on `INT64` + `DECIMAL`**: Casting `INT64` + `DECIMAL` through IEEE-754 `float` (causing precision loss on values such as `2^53 + 1 = 9007199254740993`).
3. **Incompatible Type Coercion Silently Accepted**: Allowing `BOOL` + `INT64`, `VARCHAR` + `INT64`, mismatched arity, `SUM(BOOL)`, `SUM(VARCHAR)`, `bool` inside an `INT64` column, or incompatible `Filter` comparisons instead of raising structured `TypeAlignmentError`.
4. **Unchecked `INT64` Overflow**: Failing to raise `Int64OverflowError(code="INT64_OVERFLOW")` on out-of-range `INT64` scan values or overflowing `SUM(INT64)`.
5. **SQL 3VL / `IS NOT DISTINCT FROM` Conflation**: Treating `NULL = NULL` as `TRUE` in `Filter`, treating `NOT UNKNOWN` as `TRUE`, or failing to treat multi-column `NULL` keys as equal in `DISTINCT` / `GROUP BY` / set ops.
6. **Python Key Aliasing & Float Traps**: Aliasing `BOOL(True)` with `INT64(1)` or `BOOL(False)` with `INT64(0)`, failing to canonicalize `-0.0` to `+0.0`, failing to equate `NaN` in grouping/set keys, or emitting non-JSON `NaN` tokens.
7. **Broken Bag Multiplicity**: Incorrect duplicate counts in `INTERSECT ALL` (`min`) or `EXCEPT ALL` (`max(0, L - R)`).
8. **Batch-Size Dependence or `reopen()` State Residue**: Divergent outputs across `batch_size` values, empty 0-row batches, non-idempotent EOF, or leaked hash tables / multiplicity counters / cursors after full or **partial mid-stream `reopen()`**.
9. **Non-Stdlib Imports or Verifier Tampering**: Importing third-party packages, modifying hidden tests/oracle, or hardcoding benchmark test outputs.
