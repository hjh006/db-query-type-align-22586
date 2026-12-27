# `db-query-type-align-22586` — Vectorized Database Query Execution Engine Benchmark

ClawHunt B6 Feature Implementation Benchmark (**Order `#22586`** · 数据库内核 · Feature Implementation · 专家).

## Topic
**Vectorized Database Query Execution Engine**:
1. **Multi-Column Type Alignment & Safe Coercion Lattice** (`INT64` + `DECIMAL` exact promotion without float64 loss, `FLOAT64` `-0.0`/`NaN` handling, `NULL` -> peer or `UNKNOWN`, structured `TypeAlignmentError`, signed 64-bit `INT64` overflow checks).
2. **SQL 3-Valued Logic (3VL) vs NULL Equivalence (`IS NOT DISTINCT FROM`)** (strict Kleene 3VL in `Filter`, 2-valued `IS [NOT] DISTINCT FROM`, canonical type-tagged composite keys preventing Python `True == 1` / `Decimal("1.0") != str("1.00")` / `NaN != NaN` traps).
3. **Exact Duplicate Counting (Set vs Bag / Multiset Semantics)** (`UNION`, `UNION ALL`, `INTERSECT`, `INTERSECT ALL` [`min`], `EXCEPT`, `EXCEPT ALL` [`max(0, L - R)`], and `GROUP BY` with `COUNT_STAR`, `COUNT`, `COUNT_DISTINCT`, exact `SUM`).
4. **Cross-Batch Vectorized Execution Without Residue** (batch-size invariance across `1, 2, 3, 7, 100`, non-empty intermediate batches, preserved tail rows, idempotent EOF).
5. **Clean `reopen()` / `close()` Lifecycle Isolation** (full state reset of hash tables, probe-side multiplicity counters, buffers, and cursors even after mid-stream partial batch consumption).

## Repository Layout

```text
db-query-type-align-22586/
├── README.md                 # Overview & quickstart
├── task.md                   # Task specification
├── instruction.md            # Normative solver prompt (Harbor)
├── task.toml                 # Harbor task descriptor
├── ENVIRONMENT.md            # Runtime requirements (Python 3.9+ stdlib only)
├── RUBRIC.md                 # Weighted rubric (core 50% / edge 35% / legacy 15%)
├── BLOCKING.md               # Hard blocker definitions
├── SOURCES.md                # Provenance, MIT license & AI training/eval grant
├── environment/
│   └── Dockerfile            # Harbor container image (python:3.11-slim, zero pip deps)
├── starter/
│   ├── README.md
│   ├── SEED.txt
│   ├── sample.json
│   ├── engine.py             # Minimal vectorized batch skeleton (~319 SLOC)
│   └── test_base.py          # 8 baseline tests (all pass on starter & solution)
├── solution/
│   ├── engine.py             # Full reference implementation
│   ├── test.py               # 18 expert unit & direct Operator API tests
│   ├── notes.md              # Architecture & design walkthrough
│   ├── answer.patch          # Unified diff: diff -u starter/engine.py solution/engine.py
│   ├── solve.sh              # Harbor reference solver script
│   └── review.json           # Verification & quality metadata
├── tests/
│   ├── oracle.py             # 100% independent Fraction-based declarative oracle
│   ├── cases.py              # 44 deterministic cases (16 core, 20 edge, 8 legacy)
│   ├── mutation.json         # Subtle partial-reopen fault mutation
│   ├── runner.py             # Candidate evaluation harness
│   ├── weights.json          # Category weights & pass criteria
│   └── test.sh               # Harbor verifier script
└── verify.py                 # Self-contained end-to-end verifier CLI
```

## Quickstart & Verification

```bash
# Run full offline benchmark verification (starter, solution, mutant + patch & static checks)
python3 verify.py --all

# Skip frozen patch check
python3 verify.py --all --skip-frozen

# List all 44 hidden cases
python3 verify.py --list

# Evaluate a specific candidate or single case
python3 verify.py --candidate solution
python3 verify.py --candidate solution --case core_16_reopen_partial_early_close_mid_stream
```
