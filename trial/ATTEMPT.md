# 独立模型试做记录（Order #22586）

- **试做模型**：Google Gemini Pro（通过独立隔离对话上下文执行单次盲测）。
- **时间界限**：输入副本于 `2026-12-27T12:48:08Z` 准备完毕，答卷于 `2026-12-27T12:53:27Z` 收录完成。
- **盲测隔离边界**：独立子代理仅获得 `task.md` 与 `starter/` 下 5 个起始文件（`engine.py`、`test_base.py`、`sample.json`、`SEED.txt`、`README.md`），未提供 `solution/`、`tests/`、`RUBRIC.md`、`BLOCKING.md` 或任何隐藏测试用例。
- **原始答卷产物**：本目录 `engine.py`（SHA-256: `b3264d28ae0738ac2e25dacdcf88326a6c9ace8a6df405ff2cce43f54fee7d3c`）、`test.py`（27 项自测，运行 27/27 通过）、`notes.md` 均原样保留、未做任何事后修改；`answer.patch` 由 `diff -u starter/engine.py trial/engine.py` 生成。
- **独立判分结果**（由根目录 `python3 verify.py --all` 实跑独立 Oracle `tests/oracle.py` 得出）：
  - 基础回归 `starter/test_base.py`：**8/8 PASS**
  - 独立自测 `trial/test.py`：**27/27 PASS**
  - 隐藏 44 项评测套件：**28/44 PASS（加权行为得分 `60.88%`，即 `36.53/60.00`）**
    - `core`: **8/16**
    - `edge`: **13/20**
    - `legacy`: **7/8**
  - **真实失分归因（展现本题对强模型的真实专家级区分度）**：
    1. **Decimal 规范化格式偏差（5 项）**：`core_08`、`core_10`、`core_11`、`core_13`、`edge_09` 保留了尾随零（如 `"1.000"`、`"10.00"`、`"3.000"`），未按契约规范化为最简非科学计数法 Decimal 字符串（`"1"`、`"10"`、`"3"`）。
    2. **多轮运行结果字段缺失（8 项）**：`core_14`、`core_15`、`core_16`、`edge_10`、`edge_18`、`edge_19`、`edge_20`、`legacy_08` 在多轮 `"runs"` 输出中省略了 `"eof"` 布尔标志。
    3. **非有限浮点 JSON 合规边界（2 项）**：`core_07`、`edge_07` 仅在 CLI 出口转换 `NaN`/`Infinity`，`run()` 返回对象仍含原 Python `float('nan')` 导致严格 JSON 序列化失败。
    4. **错误码细粒度不匹配（1 项）**：`edge_02` 返回 `TYPE_MISMATCH` 而非契约定义的 `INVALID_VALUE_TYPE`。
  - **阻断项**：触发 11 项行为契约阻断（故总评判定 `PARTIAL / NEEDS_FIX`，见 `review.json`）。
- **复现命令**：`python3 verify.py --all`；原始重放输出见 `trial/replay.stdout`、`trial/replay.stderr`、`trial/replay.exit` 与 `evidence/report.json`。
