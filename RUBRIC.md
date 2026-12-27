# Scoring Rubric (`db-query-type-align-22586`)

Evaluation combines baseline regression tests (`starter/test_base.py`), 44 hidden oracle-verified cases (`tests/cases.py` verified against the independent declarative `Fraction`-based relational oracle in `tests/oracle.py`), and hard blocking gates (`BLOCKING.md`).

## Category Weights (`tests/weights.json`)

| Category | Cases | Weight | Focus Areas |
| --- | ---: | ---: | --- |
| `core` | 16 | 50% | Safe coercion lattice (`INT64`+`DECIMAL` exactness, `FLOAT64` promotion, `NULL`->peer/`UNKNOWN`, incompatible type errors), SQL 3VL vs `IS [NOT] DISTINCT FROM`, multi-column `NULL` keys, `UNION`/`INTERSECT`/`EXCEPT` `[ALL]`, `GROUP BY` aggregates, batch-size invariance, full and partial `reopen()` cleanup |
| `edge` | 20 | 35% | `BOOL` vs `INT64` non-aliasing & ingestion rejection, `INT64` bounds & scan/`SUM` overflow & cancellation, `-0.0`/`NaN`/`Infinity` float semantics, multi-level `DECIMAL` scale/scientific-notation/neg-zero formatting, empty inputs & global vs keyed `GroupBy`, all-NULL `UNKNOWN` columns, arity/agg/eager-filter type errors, empty intermediate filtered batches, partial-consume `reopen()` across `Intersect ALL` / `Distinct` / `Except ALL` |
| `legacy` | 8 | 15% | Backward compatibility with starter `Scan`/`Project`/`Filter`/`Distinct`/`Union ALL` plus exact `INT64` vs `DECIMAL` filter literal and end-to-end multi-stage analytics pipeline |

## Expert Mastery Dimensions

1. **Type Safety & Exact Arithmetic**: Zero precision loss across `INT64` + `DECIMAL` (`2^53` vs `2^53 + 1`), exact scale unification, canonical decimal/float formatting, strict `TypeAlignmentError` and `Int64OverflowError` codes.
2. **Logical & Equivalence Rigor**: Exact separation between 3VL `Filter` truth tables and 2-valued `IS NOT DISTINCT FROM` composite key hashing, with type-tagged keys immune to Python's `True == 1` / `NaN != NaN` traps.
3. **Bag vs Set Multiplicity**: Exact `min(L, R)` for `INTERSECT ALL`, `max(0, L - R)` for `EXCEPT ALL`, and accurate `COUNT_STAR` / `COUNT` / `COUNT_DISTINCT` / `SUM` semantics (including empty-table rules).
4. **Vectorized Batch & Lifecycle Hygiene**: Strict `1 <= batch.num_rows <= batch_size`, idempotent EOF, zero dropped tail rows, and 100% state isolation across mid-stream partial consumption + `reopen()`.

## Passing Criteria
- `starter/test_base.py`: **100% PASS (8/8)**
- Hidden suite (`tests/cases.py`): **100% PASS (44/44)**, weighted score **1.0000**
- Blocking failures (`BLOCKING.md`): **0**
