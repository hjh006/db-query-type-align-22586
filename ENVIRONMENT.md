# Runtime Environment Specification

- **Language**: Python 3.9+ (`from __future__ import annotations`, tested on Python 3.9.6+ through 3.12+).
- **Dependencies**: **Zero third-party packages** — Python standard library only (`dataclasses`, `decimal`, `fractions`, `json`, `math`, `collections`, `re`, `sys`, `unittest`, etc.).
- **Operating Systems**: Cross-platform — works natively on both **macOS** and **Linux** without platform-specific syscalls or shell restrictions.
- **Interpreter Flags**: Run standard `python3` (do not run with `-O`, as assertions and runtime validation remain enabled).
- **Container**: `environment/Dockerfile` builds a minimal `python:3.11-slim` image containing `/workspace` populated from `starter/`, verified offline with zero network access required.
