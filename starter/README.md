# Starter Workspace — Vectorized Query Execution Engine

This directory contains the starter skeleton for the vectorized batch query execution engine benchmark (`db-query-type-align-22586`).

## Files
- `engine.py` — Minimal vectorized batch operator skeleton (`Scan`, `Project`, basic non-NULL `Filter`, single-batch `Distinct`, homogeneous `Union(all=True)`), CLI entry point, and Python API.
- `sample.json` — Sample JSON workload executable via `python3 engine.py sample.json`.
- `test_base.py` — Baseline unit tests (8 tests) that pass on the starter implementation and must remain passing after feature implementation.
- `SEED.txt` — Deterministic benchmark seed metadata.

## Quickstart
```bash
python3 engine.py sample.json
python3 -m unittest test_base.py -v
```
