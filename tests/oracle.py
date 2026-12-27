from __future__ import annotations

"""100% independent declarative row-at-a-time relational algebra oracle.

This oracle intentionally shares ZERO code or runtime representations with
`starter/engine.py` or `solution/engine.py`:
- Evaluates plans purely functionally, row-at-a-time (no batching, no vectors,
  no stateful Volcano iterator lifecycle).
- Represents exact DECIMAL numbers as exact `fractions.Fraction` rationals and
  formats decimal outputs using integer base-10 arithmetic.
- Evaluates multi-run `runs` workloads declaratively against each run's table
  snapshot (stateless by construction), serving as the ground truth for
  batch-size invariance and clean `reopen()` isolation.
"""

from collections import Counter, defaultdict
from fractions import Fraction
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1
VALID_TYPES = frozenset({"INT64", "DECIMAL", "FLOAT64", "VARCHAR", "BOOL", "NULL", "UNKNOWN"})
NULL_TYPES = frozenset({"NULL", "UNKNOWN"})
DECIMAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


class OracleError(Exception):
    def __init__(self, err_type: str, code: str, message: str) -> None:
        super().__init__(message)
        self.err_type = err_type
        self.code = code
        self.message = message

    def to_response(self) -> Dict[str, Any]:
        return {
            "status": "error",
            "error": {"type": self.err_type, "code": self.code, "message": self.message},
        }


def _norm_col(col: Dict[str, Any]) -> Dict[str, Any]:
    raw_t = str(col["type"]).upper()
    if raw_t not in VALID_TYPES:
        raise OracleError("InvalidPlanError", "UNKNOWN_TYPE", f"Unsupported type {raw_t}")
    dtype = "UNKNOWN" if raw_t in NULL_TYPES else raw_t
    out: Dict[str, Any] = {"name": str(col["name"]), "type": dtype}
    if col.get("scale") is not None:
        scale = col["scale"]
        if not isinstance(scale, int) or isinstance(scale, bool) or scale < 0:
            raise OracleError("InvalidPlanError", "INVALID_SCALE", f"Invalid scale {scale!r}")
        out["scale"] = scale
    if col.get("precision") is not None:
        prec = col["precision"]
        if not isinstance(prec, int) or isinstance(prec, bool) or prec <= 0:
            raise OracleError("InvalidPlanError", "INVALID_PRECISION", f"Invalid precision {prec!r}")
        if out.get("scale") is not None and out["scale"] > prec:
            raise OracleError("InvalidPlanError", "INVALID_PRECISION", "scale > precision")
        out["precision"] = prec
    return out


def _min_decimal_scale(frac: Fraction) -> int:
    d = frac.denominator
    c2 = 0
    while d % 2 == 0:
        d //= 2
        c2 += 1
    c5 = 0
    while d % 5 == 0:
        d //= 5
        c5 += 1
    if d != 1:
        raise ValueError(f"Non-terminating decimal fraction: {frac}")
    return max(c2, c5)


def _format_fraction_decimal(frac: Fraction, scale: Optional[int]) -> str:
    if frac == 0:
        if scale is None or scale == 0:
            return "0"
        return "0." + ("0" * scale)
    neg = frac < 0
    f_abs = -frac if neg else frac
    eff_scale = _min_decimal_scale(f_abs) if scale is None else scale
    factor = 10 ** eff_scale
    if (f_abs.numerator * factor) % f_abs.denominator != 0:
        raise OracleError("TypeAlignmentError", "DECIMAL_SCALE_OVERFLOW", f"Cannot represent {frac} at scale {eff_scale}")
    scaled = (f_abs.numerator * factor) // f_abs.denominator
    digits = str(scaled)
    if eff_scale == 0:
        body = digits
    else:
        if len(digits) <= eff_scale:
            digits = ("0" * (eff_scale - len(digits) + 1)) + digits
        body = digits[:-eff_scale] + "." + digits[-eff_scale:]
        if scale is None:
            body = body.rstrip("0").rstrip(".")
    return ("-" + body) if neg and body != "0" else body


def _parse_val(val: Any, col: Dict[str, Any]) -> Any:
    if val is None:
        return None
    t = col["type"]
    if t == "UNKNOWN":
        raise OracleError("TypeAlignmentError", "INVALID_VALUE_TYPE", f"Non-NULL in UNKNOWN col {col['name']}")
    if t == "BOOL":
        if not isinstance(val, bool):
            raise OracleError("TypeAlignmentError", "INVALID_VALUE_TYPE", f"Expected BOOL for {col['name']}")
        return val
    if t == "INT64":
        if isinstance(val, bool) or not isinstance(val, int):
            raise OracleError("TypeAlignmentError", "INVALID_VALUE_TYPE", f"Expected INT64 for {col['name']}")
        if val < INT64_MIN or val > INT64_MAX:
            raise OracleError("Int64OverflowError", "INT64_OVERFLOW", f"INT64 overflow: {val}")
        return val
    if t == "DECIMAL":
        if isinstance(val, (bool, float)):
            raise OracleError("TypeAlignmentError", "INVALID_VALUE_TYPE", f"Expected DECIMAL for {col['name']}")
        if isinstance(val, int):
            frac = Fraction(val, 1)
        elif isinstance(val, str):
            s = val.strip()
            if not DECIMAL_RE.match(s):
                raise OracleError("TypeAlignmentError", "INVALID_VALUE_TYPE", f"Invalid DECIMAL string: {val!r}")
            frac = Fraction(s)
        else:
            raise OracleError("TypeAlignmentError", "INVALID_VALUE_TYPE", f"Expected DECIMAL for {col['name']}")
        scale = col.get("scale")
        if scale is not None:
            if (frac.numerator * (10 ** scale)) % frac.denominator != 0:
                raise OracleError("TypeAlignmentError", "DECIMAL_SCALE_OVERFLOW", f"Scale overflow for {val!r}")
        prec = col.get("precision")
        if prec is not None and frac != 0:
            eff_scale = _min_decimal_scale(frac) if scale is None else scale
            scaled_abs = abs(frac.numerator) * (10 ** eff_scale) // frac.denominator
            if len(str(scaled_abs)) > prec:
                raise OracleError("TypeAlignmentError", "DECIMAL_PRECISION_OVERFLOW", f"Precision overflow for {val!r}")
        return frac
    if t == "FLOAT64":
        if isinstance(val, bool):
            raise OracleError("TypeAlignmentError", "INVALID_VALUE_TYPE", f"Expected FLOAT64 for {col['name']}")
        if isinstance(val, (int, float)):
            f = float(val)
        elif isinstance(val, str) and val in ("NaN", "Infinity", "-Infinity"):
            f = float(val)
        else:
            raise OracleError("TypeAlignmentError", "INVALID_VALUE_TYPE", f"Expected FLOAT64 for {col['name']}")
        return 0.0 if (not math.isnan(f) and f == 0.0) else f
    if t == "VARCHAR":
        if not isinstance(val, str):
            raise OracleError("TypeAlignmentError", "INVALID_VALUE_TYPE", f"Expected VARCHAR for {col['name']}")
        return val
    raise OracleError("InvalidPlanError", "UNKNOWN_TYPE", f"Unknown type {t}")


def _unify_col(left: Dict[str, Any], right: Dict[str, Any]) -> Dict[str, Any]:
    lt, rt = left["type"], right["type"]
    name = left["name"]
    if lt == "UNKNOWN" and rt == "UNKNOWN":
        return {"name": name, "type": "UNKNOWN"}
    if lt == "UNKNOWN":
        res = dict(right)
        res["name"] = name
        return res
    if rt == "UNKNOWN":
        return dict(left)
    if lt == rt:
        if lt == "DECIMAL":
            ls, rs = left.get("scale"), right.get("scale")
            scale = max(ls, rs) if (ls is not None and rs is not None) else None
            out: Dict[str, Any] = {"name": name, "type": "DECIMAL"}
            if scale is not None:
                out["scale"] = scale
                lp, rp = left.get("precision"), right.get("precision")
                if lp is not None and rp is not None:
                    out["precision"] = max(lp - ls, rp - rs) + scale
            return out
        return {"name": name, "type": lt}
    pair = {lt, rt}
    if pair == {"INT64", "DECIMAL"}:
        dec = left if lt == "DECIMAL" else right
        out = {"name": name, "type": "DECIMAL"}
        if dec.get("scale") is not None:
            out["scale"] = dec["scale"]
            if dec.get("precision") is not None:
                out["precision"] = max(dec["precision"] - dec["scale"], 19) + dec["scale"]
        return out
    if pair in ({"INT64", "FLOAT64"}, {"DECIMAL", "FLOAT64"}):
        return {"name": name, "type": "FLOAT64"}
    raise OracleError("TypeAlignmentError", "INCOMPATIBLE_TYPES", f"Cannot align {lt} and {rt} on '{name}'")


def _unify_schemas(ls: List[Dict[str, Any]], rs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if len(ls) != len(rs):
        raise OracleError("TypeAlignmentError", "ARITY_MISMATCH", f"Arity mismatch: {len(ls)} vs {len(rs)}")
    return [_unify_col(a, b) for a, b in zip(ls, rs)]


def _coerce_val(val: Any, src: Dict[str, Any], dst: Dict[str, Any]) -> Any:
    if val is None:
        return None
    dt = dst["type"]
    if dt == "DECIMAL":
        frac = val if isinstance(val, Fraction) else Fraction(val, 1)
        scale = dst.get("scale")
        if scale is not None and (frac.numerator * (10 ** scale)) % frac.denominator != 0:
            raise OracleError("TypeAlignmentError", "DECIMAL_SCALE_OVERFLOW", f"Cannot fit {frac} at scale {scale}")
        return frac
    if dt == "FLOAT64":
        f = float(val)
        return 0.0 if (not math.isnan(f) and f == 0.0) else f
    return val


def _coerce_rows(rows: List[List[Any]], src_s: List[Dict[str, Any]], dst_s: List[Dict[str, Any]]) -> List[List[Any]]:
    return [[_coerce_val(v, sc, dc) for v, sc, dc in zip(r, src_s, dst_s)] for r in rows]


def _val_key(val: Any, col: Dict[str, Any]) -> Tuple[str, Any]:
    if val is None:
        return ("NULL", None)
    t = col["type"]
    if t == "BOOL":
        return ("BOOL", bool(val))
    if t == "INT64":
        return ("INT64", int(val))
    if t == "VARCHAR":
        return ("VARCHAR", str(val))
    if t == "DECIMAL":
        return ("DECIMAL", val)  # Fraction is already canonical lowest-terms rational
    if t == "FLOAT64":
        if math.isnan(val):
            return ("FLOAT64", "NaN")
        return ("FLOAT64", 0.0 if val == 0.0 else float(val))
    return ("UNKNOWN", None)


def _row_key(row: Sequence[Any], schema: List[Dict[str, Any]]) -> Tuple[Tuple[str, Any], ...]:
    return tuple(_val_key(v, c) for v, c in zip(row, schema))


def _serialize_val(val: Any, col: Dict[str, Any]) -> Any:
    if val is None:
        return None
    t = col["type"]
    if t == "DECIMAL":
        return _format_fraction_decimal(val, col.get("scale"))
    if t == "FLOAT64":
        if math.isnan(val):
            return "NaN"
        if math.isinf(val):
            return "Infinity" if val > 0 else "-Infinity"
        return 0.0 if val == 0.0 else val
    return val


def _serialize_rows(rows: List[List[Any]], schema: List[Dict[str, Any]]) -> List[List[Any]]:
    return [[_serialize_val(v, c) for v, c in zip(r, schema)] for r in rows]


def _col_idx(schema: List[Dict[str, Any]], name: str) -> int:
    for idx, col in enumerate(schema):
        if col["name"] == name:
            return idx
    raise OracleError("SchemaMismatchError", "MISSING_COLUMN", f"Missing column {name}")


def _resolve_operand_meta(expr: Dict[str, Any], schema: List[Dict[str, Any]]) -> Tuple[str, Any, Dict[str, Any]]:
    if "col" in expr:
        idx = _col_idx(schema, expr["col"])
        return ("col", idx, schema[idx])
    if "lit" in expr:
        raw = expr["lit"]
        if expr.get("type") is not None:
            col = _norm_col({"name": "<lit>", "type": expr["type"], "scale": expr.get("scale"), "precision": expr.get("precision")})
        else:
            if raw is None:
                col = {"name": "<lit>", "type": "UNKNOWN"}
            elif isinstance(raw, bool):
                col = {"name": "<lit>", "type": "BOOL"}
            elif isinstance(raw, int):
                col = {"name": "<lit>", "type": "INT64"}
            elif isinstance(raw, float):
                col = {"name": "<lit>", "type": "FLOAT64"}
            elif isinstance(raw, str):
                col = {"name": "<lit>", "type": "VARCHAR"}
            else:
                raise OracleError("InvalidPlanError", "INVALID_OPERAND", f"Bad literal {raw!r}")
        return ("lit", _parse_val(raw, col), col)
    raise OracleError("InvalidPlanError", "INVALID_OPERAND", f"Bad operand {expr!r}")


def _validate_pred(expr: Dict[str, Any], schema: List[Dict[str, Any]]) -> None:
    if "op" not in expr:
        _, _, col = _resolve_operand_meta(expr, schema)
        if col["type"] not in ("BOOL", "UNKNOWN"):
            raise OracleError("TypeAlignmentError", "INVALID_PREDICATE_TYPE", f"Expected BOOL predicate, got {col['type']}")
        return
    op = expr["op"]
    if op in ("AND", "OR"):
        if not isinstance(expr.get("args"), list) or not expr["args"]:
            raise OracleError("InvalidPlanError", "INVALID_PREDICATE", f"{op} needs non-empty args")
        for a in expr["args"]:
            _validate_pred(a, schema)
    elif op == "NOT":
        _validate_pred(expr["arg"], schema)
    elif op in ("IS_NULL", "IS_NOT_NULL"):
        _resolve_operand_meta(expr["arg"], schema)
    elif op in ("=", "!=", "<", "<=", ">", ">=", "IS_DISTINCT_FROM", "IS_NOT_DISTINCT_FROM"):
        _, _, lc = _resolve_operand_meta(expr["left"], schema)
        _, _, rc = _resolve_operand_meta(expr["right"], schema)
        _unify_col(lc, rc)
    else:
        raise OracleError("InvalidPlanError", "UNKNOWN_PRED_OP", f"Unknown predicate op {op!r}")


def _eval_pred_3vl(expr: Dict[str, Any], schema: List[Dict[str, Any]], row: Sequence[Any]) -> Optional[bool]:
    if "op" not in expr:
        kind, payload, _ = _resolve_operand_meta(expr, schema)
        v = row[payload] if kind == "col" else payload
        return None if v is None else bool(v)
    op = expr["op"]
    if op == "AND":
        vals = [_eval_pred_3vl(a, schema, row) for a in expr["args"]]
        if any(v is False for v in vals):
            return False
        if any(v is None for v in vals):
            return None
        return True
    if op == "OR":
        vals = [_eval_pred_3vl(a, schema, row) for a in expr["args"]]
        if any(v is True for v in vals):
            return True
        if any(v is None for v in vals):
            return None
        return False
    if op == "NOT":
        v = _eval_pred_3vl(expr["arg"], schema, row)
        return None if v is None else (not v)
    if op in ("IS_NULL", "IS_NOT_NULL"):
        kind, payload, _ = _resolve_operand_meta(expr["arg"], schema)
        v = row[payload] if kind == "col" else payload
        return (v is None) if op == "IS_NULL" else (v is not None)
    lk, lp, lc = _resolve_operand_meta(expr["left"], schema)
    rk, rp, rc = _resolve_operand_meta(expr["right"], schema)
    unified = _unify_col(lc, rc)
    lv = row[lp] if lk == "col" else lp
    rv = row[rp] if rk == "col" else rp
    if op in ("IS_DISTINCT_FROM", "IS_NOT_DISTINCT_FROM"):
        cl = _coerce_val(lv, lc, unified)
        cr = _coerce_val(rv, rc, unified)
        eq = _val_key(cl, unified) == _val_key(cr, unified)
        return (not eq) if op == "IS_DISTINCT_FROM" else eq
    if lv is None or rv is None:
        return None
    cl = _coerce_val(lv, lc, unified)
    cr = _coerce_val(rv, rc, unified)
    if unified["type"] == "FLOAT64" and (math.isnan(cl) or math.isnan(cr)):
        return True if op == "!=" else False
    if op == "=":
        return bool(cl == cr)
    if op == "!=":
        return bool(cl != cr)
    if op == "<":
        return bool(cl < cr)
    if op == "<=":
        return bool(cl <= cr)
    if op == ">":
        return bool(cl > cr)
    return bool(cl >= cr)


def _eval_plan(plan: Dict[str, Any], tables: Dict[str, Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[List[Any]]]:
    op = plan.get("op")
    if op == "Scan":
        tname = plan["table"]
        if tname not in tables:
            raise OracleError("SchemaMismatchError", "MISSING_TABLE", f"Missing table {tname}")
        tbl = tables[tname]
        schema = [_norm_col(c) for c in tbl["schema"]]
        rows: List[List[Any]] = []
        for raw_row in tbl.get("rows", []):
            if len(raw_row) != len(schema):
                raise OracleError("SchemaMismatchError", "ROW_ARITY_MISMATCH", "Row length mismatch")
            rows.append([_parse_val(v, c) for v, c in zip(raw_row, schema)])
        return schema, rows

    if op == "Project":
        in_s, in_rows = _eval_plan(plan["input"], tables)
        cols = list(plan["columns"])
        aliases = plan.get("aliases")
        if aliases is not None and len(aliases) != len(cols):
            raise OracleError("InvalidPlanError", "ALIAS_MISMATCH", "Alias length mismatch")
        indices = [_col_idx(in_s, name) for name in cols]
        out_s = []
        for pos, idx in enumerate(indices):
            c = dict(in_s[idx])
            if aliases is not None:
                c["name"] = str(aliases[pos])
            out_s.append(c)
        out_rows = [[r[idx] for idx in indices] for r in in_rows]
        return out_s, out_rows

    if op == "Filter":
        in_s, in_rows = _eval_plan(plan["input"], tables)
        _validate_pred(plan["predicate"], in_s)
        kept = [r for r in in_rows if _eval_pred_3vl(plan["predicate"], in_s, r) is True]
        return in_s, kept

    if op == "Distinct":
        in_s, in_rows = _eval_plan(plan["input"], tables)
        seen = {}
        for r in in_rows:
            k = _row_key(r, in_s)
            if k not in seen:
                seen[k] = r
        return in_s, list(seen.values())

    if op in ("Union", "Intersect", "Except"):
        ls, lrows = _eval_plan(plan["left"], tables)
        rs, rrows = _eval_plan(plan["right"], tables)
        us = _unify_schemas(ls, rs)
        cl = _coerce_rows(lrows, ls, us)
        cr = _coerce_rows(rrows, rs, us)
        all_rows = bool(plan.get("all", False))

        if op == "Union":
            if all_rows:
                return us, cl + cr
            seen = {}
            for r in cl + cr:
                k = _row_key(r, us)
                if k not in seen:
                    seen[k] = r
            return us, list(seen.values())

        l_rep: Dict[Tuple[Tuple[str, Any], ...], List[Any]] = {}
        l_cnt: Counter = Counter()
        for r in cl:
            k = _row_key(r, us)
            l_cnt[k] += 1
            if k not in l_rep:
                l_rep[k] = r
        r_cnt: Counter = Counter(_row_key(r, us) for r in cr)

        out_rows: List[List[Any]] = []
        if op == "Intersect":
            for k, lc_val in l_cnt.items():
                rc_val = r_cnt.get(k, 0)
                if rc_val > 0:
                    copies = min(lc_val, rc_val) if all_rows else 1
                    out_rows.extend([l_rep[k]] * copies)
            return us, out_rows

        # Except
        for k, lc_val in l_cnt.items():
            rc_val = r_cnt.get(k, 0)
            if all_rows:
                copies = max(0, lc_val - rc_val)
                out_rows.extend([l_rep[k]] * copies)
            else:
                if rc_val == 0:
                    out_rows.append(l_rep[k])
        return us, out_rows

    if op == "GroupBy":
        in_s, in_rows = _eval_plan(plan["input"], tables)
        g_cols = list(plan.get("group_by", []))
        aggs = list(plan.get("aggregates", []))
        g_indices = [_col_idx(in_s, name) for name in g_cols]
        out_s = [dict(in_s[idx]) for idx in g_indices]
        parsed_aggs = []
        for idx_a, agg in enumerate(aggs):
            raw_f = str(agg.get("func", "")).upper()
            cname = agg.get("col")
            func = "COUNT_STAR" if (raw_f == "COUNT" and (cname is None or cname == "*")) else raw_f
            alias = str(agg.get("as", f"agg_{idx_a}"))
            if func == "COUNT_STAR":
                out_s.append({"name": alias, "type": "INT64"})
                parsed_aggs.append(("COUNT_STAR", None, None, {"name": alias, "type": "INT64"}))
            elif func in ("COUNT", "COUNT_DISTINCT"):
                cidx = _col_idx(in_s, cname)
                out_s.append({"name": alias, "type": "INT64"})
                parsed_aggs.append((func, cidx, in_s[cidx], {"name": alias, "type": "INT64"}))
            elif func == "SUM":
                cidx = _col_idx(in_s, cname)
                sc = in_s[cidx]
                if sc["type"] == "INT64":
                    oc = {"name": alias, "type": "INT64"}
                elif sc["type"] == "DECIMAL":
                    oc = {"name": alias, "type": "DECIMAL"}
                    if sc.get("scale") is not None:
                        oc["scale"] = sc["scale"]
                elif sc["type"] == "FLOAT64":
                    oc = {"name": alias, "type": "FLOAT64"}
                elif sc["type"] == "UNKNOWN":
                    oc = {"name": alias, "type": "UNKNOWN"}
                else:
                    raise OracleError("TypeAlignmentError", "INVALID_AGG_TYPE", f"SUM invalid on {sc['type']}")
                out_s.append(oc)
                parsed_aggs.append(("SUM", cidx, sc, oc))
            else:
                raise OracleError("InvalidPlanError", "UNKNOWN_AGG_FUNC", f"Unknown agg {raw_f!r}")

        buckets: Dict[Tuple[Tuple[str, Any], ...], List[List[Any]]] = defaultdict(list)
        key_reps: Dict[Tuple[Tuple[str, Any], ...], List[Any]] = {}
        for r in in_rows:
            k = tuple(_val_key(r[idx], in_s[idx]) for idx in g_indices)
            if k not in key_reps:
                key_reps[k] = [r[idx] for idx in g_indices]
            buckets[k].append(r)

        if not buckets and len(g_indices) == 0:
            key_reps[()] = []
            buckets[()] = []

        out_rows = []
        for k, grp_rows in buckets.items():
            row_out = list(key_reps[k])
            for func, cidx, sc, oc in parsed_aggs:
                if func == "COUNT_STAR":
                    row_out.append(len(grp_rows))
                elif func == "COUNT":
                    row_out.append(sum(1 for r in grp_rows if r[cidx] is not None))
                elif func == "COUNT_DISTINCT":
                    vals = {_val_key(r[cidx], sc) for r in grp_rows if r[cidx] is not None}
                    row_out.append(len(vals))
                elif func == "SUM":
                    non_null = [r[cidx] for r in grp_rows if r[cidx] is not None]
                    if not non_null:
                        row_out.append(None)
                    elif oc["type"] == "INT64":
                        total = sum(non_null)
                        if total < INT64_MIN or total > INT64_MAX:
                            raise OracleError("Int64OverflowError", "INT64_OVERFLOW", f"SUM overflow: {total}")
                        row_out.append(total)
                    elif oc["type"] == "DECIMAL":
                        row_out.append(sum(non_null, Fraction(0, 1)))
                    elif oc["type"] == "FLOAT64":
                        total_f = sum(non_null)
                        row_out.append(0.0 if (not math.isnan(total_f) and total_f == 0.0) else total_f)
                    else:
                        row_out.append(None)
            out_rows.append(row_out)
        return out_s, out_rows

    raise OracleError("InvalidPlanError", "UNKNOWN_OP", f"Unknown op {op!r}")


def evaluate(workload: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate a workload declaratively and return canonical oracle output."""
    try:
        base_tables = workload.get("tables", {})
        plan = workload["plan"]
        if "runs" in workload:
            runs_out: List[Dict[str, Any]] = []
            last_schema = None
            for step in workload["runs"]:
                action = step.get("action", "open")
                if action == "close":
                    runs_out.append({"action": "close", "rows": [], "partial": False})
                    continue
                step_tables = step.get("tables", base_tables)
                schema, rows = _eval_plan(plan, step_tables)
                last_schema = schema
                ser = _serialize_rows(rows, schema)
                runs_out.append(
                    {
                        "action": action,
                        "schema": schema,
                        "full_rows": ser,
                        "partial": step.get("max_batches") is not None,
                        "max_batches": step.get("max_batches"),
                        "batch_size": step.get("batch_size", workload.get("batch_size", 64)),
                    }
                )
            return {"status": "ok", "schema": last_schema, "runs": runs_out}

        schema, rows = _eval_plan(plan, base_tables)
        return {
            "status": "ok",
            "schema": schema,
            "rows": _serialize_rows(rows, schema),
            "batch_size": workload.get("batch_size", 64),
        }
    except OracleError as err:
        return err.to_response()
