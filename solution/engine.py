from __future__ import annotations

from dataclasses import dataclass
from decimal import Context, Decimal, Inexact, InvalidOperation, localcontext
import json
import math
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1
VALID_TYPES = ("INT64", "DECIMAL", "FLOAT64", "VARCHAR", "BOOL", "NULL", "UNKNOWN")
NULL_TYPES = ("NULL", "UNKNOWN")
NUMERIC_TYPES = ("INT64", "DECIMAL", "FLOAT64")
DECIMAL_CTX = Context(prec=76)


class QueryError(Exception):
    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code, self.message, self.details = code, message, details or {}

    def to_dict(self) -> Dict[str, Any]:
        return {"type": self.__class__.__name__, "code": self.code, "message": self.message, "details": self.details}


class TypeAlignmentError(QueryError):
    pass


class Int64OverflowError(QueryError):
    pass


class SchemaMismatchError(QueryError):
    pass


class InvalidPlanError(QueryError):
    pass


@dataclass(frozen=True)
class ColumnDef:
    name: str
    dtype: str
    scale: Optional[int] = None
    precision: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"name": self.name, "type": self.dtype}
        if self.scale is not None:
            out["scale"] = self.scale
        if self.precision is not None:
            out["precision"] = self.precision
        return out

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ColumnDef:
        raw_dtype = str(data["type"]).upper()
        if raw_dtype not in VALID_TYPES:
            raise InvalidPlanError("UNKNOWN_TYPE", f"Unsupported column type: {raw_dtype}")
        dtype = "UNKNOWN" if raw_dtype in NULL_TYPES else raw_dtype
        scale = data.get("scale")
        precision = data.get("precision")
        if scale is not None:
            if not isinstance(scale, int) or isinstance(scale, bool) or scale < 0:
                raise InvalidPlanError("INVALID_SCALE", f"Column scale must be a non-negative int, got {scale!r}")
        if precision is not None:
            if not isinstance(precision, int) or isinstance(precision, bool) or precision <= 0:
                raise InvalidPlanError("INVALID_PRECISION", f"Column precision must be a positive int, got {precision!r}")
            if scale is not None and scale > precision:
                raise InvalidPlanError("INVALID_PRECISION", f"Column scale {scale} exceeds precision {precision}")
        return cls(str(data["name"]), dtype, scale, precision)


@dataclass(frozen=True)
class Schema:
    columns: Tuple[ColumnDef, ...]

    def column_index(self, name: str) -> int:
        for idx, col in enumerate(self.columns):
            if col.name == name:
                return idx
        raise SchemaMismatchError("MISSING_COLUMN", f"Column not found: {name}")

    def to_list(self) -> List[Dict[str, Any]]:
        return [c.to_dict() for c in self.columns]

    @classmethod
    def from_list(cls, items: Sequence[Dict[str, Any]]) -> Schema:
        return cls(tuple(ColumnDef.from_dict(item) for item in items))


@dataclass
class ColumnVector:
    dtype: str
    values: List[Any]
    scale: Optional[int] = None
    precision: Optional[int] = None

    def __len__(self) -> int:
        return len(self.values)


@dataclass
class DataBatch:
    schema: Schema
    columns: List[ColumnVector]

    @property
    def num_rows(self) -> int:
        return len(self.columns[0].values) if self.columns else 0

    def to_rows(self) -> List[List[Any]]:
        return [[col.values[i] for col in self.columns] for i in range(self.num_rows)] if self.columns else []

    @classmethod
    def from_rows(cls, schema: Schema, rows: Sequence[Sequence[Any]]) -> DataBatch:
        cols = [ColumnVector(c.dtype, [r[i] for r in rows], c.scale, c.precision) for i, c in enumerate(schema.columns)]
        return cls(schema=schema, columns=cols)


@dataclass
class ExecutionContext:
    tables: Dict[str, Dict[str, Any]]
    batch_size: int = 64

    def __post_init__(self) -> None:
        if not isinstance(self.batch_size, int) or isinstance(self.batch_size, bool) or self.batch_size <= 0:
            raise InvalidPlanError("INVALID_BATCH_SIZE", f"batch_size must be a positive int, got {self.batch_size!r}")


# ---------------------------------------------------------------------------
# Type Alignment Lattice, Value Validation, Coercion, and Canonical Keys
# ---------------------------------------------------------------------------

def _is_null_type(dtype: str) -> bool:
    return dtype in NULL_TYPES


def _canonical_decimal_str(d: Decimal) -> str:
    if d == 0:
        return "0"
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _quantize_decimal_exact(d: Decimal, scale: int) -> Decimal:
    if d == 0:
        d = Decimal(0)
    quantum = Decimal(1).scaleb(-scale)
    with localcontext(DECIMAL_CTX) as ctx:
        ctx.traps[Inexact] = True
        try:
            q = d.quantize(quantum)
        except Inexact as exc:
            raise TypeAlignmentError(
                "DECIMAL_SCALE_OVERFLOW",
                f"Decimal value {d} cannot be represented at scale {scale} without precision loss",
                {"value": str(d), "scale": scale},
            ) from exc
    return Decimal(0).quantize(quantum) if q == 0 else q


def _check_decimal_precision(d: Decimal, precision: int) -> None:
    tup = d.as_tuple()
    digits_len = len(tup.digits)
    if d == 0:
        return
    if digits_len > precision:
        raise TypeAlignmentError(
            "DECIMAL_PRECISION_OVERFLOW",
            f"Decimal value {d} exceeds precision {precision}",
            {"value": str(d), "precision": precision},
        )


def parse_and_validate_value(val: Any, col: ColumnDef) -> Any:
    if val is None:
        return None
    dtype = col.dtype
    if _is_null_type(dtype):
        raise TypeAlignmentError(
            "INVALID_VALUE_TYPE",
            f"Non-NULL value {val!r} is not valid for NULL/UNKNOWN column '{col.name}'",
            {"column": col.name, "expected": "UNKNOWN", "value": repr(val)},
        )
    if dtype == "BOOL":
        if not isinstance(val, bool):
            raise TypeAlignmentError(
                "INVALID_VALUE_TYPE",
                f"Expected BOOL for column '{col.name}', got {type(val).__name__}",
                {"column": col.name, "expected": "BOOL", "actual": type(val).__name__},
            )
        return val
    if dtype == "INT64":
        if isinstance(val, bool) or not isinstance(val, int):
            raise TypeAlignmentError(
                "INVALID_VALUE_TYPE",
                f"Expected INT64 for column '{col.name}', got {type(val).__name__}",
                {"column": col.name, "expected": "INT64", "actual": type(val).__name__},
            )
        if val < INT64_MIN or val > INT64_MAX:
            raise Int64OverflowError(
                "INT64_OVERFLOW",
                f"INT64 value {val} out of signed 64-bit range in column '{col.name}'",
                {"column": col.name, "value": str(val)},
            )
        return val
    if dtype == "DECIMAL":
        if isinstance(val, (bool, float)):
            raise TypeAlignmentError(
                "INVALID_VALUE_TYPE",
                f"Expected DECIMAL string/int/Decimal for column '{col.name}', got {type(val).__name__}",
                {"column": col.name, "expected": "DECIMAL", "actual": type(val).__name__},
            )
        if isinstance(val, Decimal):
            d = val
        elif isinstance(val, (int, str)):
            with localcontext(DECIMAL_CTX):
                try:
                    d = Decimal(val)
                except InvalidOperation as exc:
                    raise TypeAlignmentError(
                        "INVALID_VALUE_TYPE",
                        f"Invalid DECIMAL literal {val!r} for column '{col.name}'",
                        {"column": col.name, "value": repr(val)},
                    ) from exc
        else:
            raise TypeAlignmentError(
                "INVALID_VALUE_TYPE",
                f"Expected DECIMAL for column '{col.name}', got {type(val).__name__}",
                {"column": col.name, "expected": "DECIMAL", "actual": type(val).__name__},
            )
        if not d.is_finite():
            raise TypeAlignmentError(
                "INVALID_VALUE_TYPE",
                f"Non-finite DECIMAL value {val!r} is not allowed in column '{col.name}'",
                {"column": col.name, "value": repr(val)},
            )
        if d == 0:
            d = Decimal(0)
        if col.scale is not None:
            d = _quantize_decimal_exact(d, col.scale)
        if col.precision is not None:
            _check_decimal_precision(d, col.precision)
        return d
    if dtype == "FLOAT64":
        if isinstance(val, bool):
            raise TypeAlignmentError(
                "INVALID_VALUE_TYPE",
                f"Expected FLOAT64 for column '{col.name}', got bool",
                {"column": col.name, "expected": "FLOAT64", "actual": "bool"},
            )
        if isinstance(val, (int, float, Decimal)):
            f = float(val)
        elif isinstance(val, str) and val in ("NaN", "Infinity", "-Infinity"):
            f = float(val)
        else:
            raise TypeAlignmentError(
                "INVALID_VALUE_TYPE",
                f"Expected FLOAT64 for column '{col.name}', got {val!r}",
                {"column": col.name, "expected": "FLOAT64", "actual": type(val).__name__},
            )
        if not math.isnan(f) and f == 0.0:
            f = 0.0
        return f
    if dtype == "VARCHAR":
        if not isinstance(val, str):
            raise TypeAlignmentError(
                "INVALID_VALUE_TYPE",
                f"Expected VARCHAR for column '{col.name}', got {type(val).__name__}",
                {"column": col.name, "expected": "VARCHAR", "actual": type(val).__name__},
            )
        return val
    raise InvalidPlanError("UNKNOWN_TYPE", f"Unsupported column type: {dtype}")


def unify_column_def(left: ColumnDef, right: ColumnDef) -> ColumnDef:
    l_type = "UNKNOWN" if _is_null_type(left.dtype) else left.dtype
    r_type = "UNKNOWN" if _is_null_type(right.dtype) else right.dtype

    if l_type == "UNKNOWN" and r_type == "UNKNOWN":
        return ColumnDef(name=left.name, dtype="UNKNOWN")
    if l_type == "UNKNOWN":
        return ColumnDef(name=left.name, dtype=r_type, scale=right.scale, precision=right.precision)
    if r_type == "UNKNOWN":
        return ColumnDef(name=left.name, dtype=l_type, scale=left.scale, precision=left.precision)

    if l_type == r_type:
        if l_type == "DECIMAL":
            if left.scale is not None and right.scale is not None:
                scale: Optional[int] = max(left.scale, right.scale)
            else:
                scale = None
            if (
                scale is not None
                and left.precision is not None
                and right.precision is not None
                and left.scale is not None
                and right.scale is not None
            ):
                int_digits = max(left.precision - left.scale, right.precision - right.scale)
                precision: Optional[int] = int_digits + scale
            else:
                precision = None
            return ColumnDef(name=left.name, dtype="DECIMAL", scale=scale, precision=precision)
        return ColumnDef(name=left.name, dtype=l_type)

    pair = {l_type, r_type}
    if pair == {"INT64", "DECIMAL"}:
        dec_col = left if l_type == "DECIMAL" else right
        scale = dec_col.scale
        if dec_col.precision is not None and dec_col.scale is not None:
            int_digits = max(dec_col.precision - dec_col.scale, 19)
            precision = int_digits + dec_col.scale
        else:
            precision = None
        return ColumnDef(name=left.name, dtype="DECIMAL", scale=scale, precision=precision)

    if pair in ({"INT64", "FLOAT64"}, {"DECIMAL", "FLOAT64"}):
        return ColumnDef(name=left.name, dtype="FLOAT64")

    raise TypeAlignmentError(
        "INCOMPATIBLE_TYPES",
        f"Cannot align incompatible column types {l_type} and {r_type} for column '{left.name}'",
        {"column": left.name, "left_type": l_type, "right_type": r_type},
    )


def unify_schemas(left: Schema, right: Schema) -> Schema:
    if len(left.columns) != len(right.columns):
        raise TypeAlignmentError(
            "ARITY_MISMATCH",
            f"Cannot align schemas with different column counts: {len(left.columns)} vs {len(right.columns)}",
            {"left_arity": len(left.columns), "right_arity": len(right.columns)},
        )
    unified = tuple(unify_column_def(lc, rc) for lc, rc in zip(left.columns, right.columns))
    return Schema(unified)


def coerce_value(val: Any, src: ColumnDef, dst: ColumnDef) -> Any:
    if val is None:
        return None
    if dst.dtype == "DECIMAL":
        with localcontext(DECIMAL_CTX):
            d = val if isinstance(val, Decimal) else Decimal(val)
        if d == 0:
            d = Decimal(0)
        if dst.scale is not None:
            d = _quantize_decimal_exact(d, dst.scale)
        return d
    if dst.dtype == "FLOAT64":
        f = float(val)
        if not math.isnan(f) and f == 0.0:
            f = 0.0
        return f
    return val


def coerce_batch(batch: DataBatch, target_schema: Schema) -> DataBatch:
    src_schema = batch.schema
    if src_schema == target_schema:
        return batch
    out_cols: List[ColumnVector] = []
    for idx, dst_col in enumerate(target_schema.columns):
        src_col = src_schema.columns[idx]
        src_vals = batch.columns[idx].values
        if src_col.dtype == dst_col.dtype and src_col.scale == dst_col.scale:
            coerced = list(src_vals)
        else:
            coerced = [coerce_value(v, src_col, dst_col) for v in src_vals]
        out_cols.append(ColumnVector(dst_col.dtype, coerced, dst_col.scale, dst_col.precision))
    return DataBatch(schema=target_schema, columns=out_cols)


def canonical_value_key(val: Any, col: ColumnDef) -> Tuple[str, Any]:
    if val is None:
        return ("NULL", None)
    dtype = col.dtype
    if dtype == "BOOL":
        return ("BOOL", bool(val))
    if dtype == "INT64":
        return ("INT64", int(val))
    if dtype == "VARCHAR":
        return ("VARCHAR", str(val))
    if dtype == "DECIMAL":
        return ("DECIMAL", _canonical_decimal_str(val))
    if dtype == "FLOAT64":
        if math.isnan(val):
            return ("FLOAT64", "NaN")
        return ("FLOAT64", 0.0 if val == 0.0 else float(val))
    return ("UNKNOWN", None)


def canonical_row_key(row: Sequence[Any], schema: Schema) -> Tuple[Tuple[str, Any], ...]:
    return tuple(canonical_value_key(val, col) for val, col in zip(row, schema.columns))


def serialize_value(val: Any, col: ColumnDef) -> Any:
    if val is None:
        return None
    dtype = col.dtype
    if dtype == "DECIMAL":
        if col.scale is not None:
            q = _quantize_decimal_exact(val, col.scale)
            return format(q, "f")
        return _canonical_decimal_str(val)
    if dtype == "FLOAT64":
        if math.isnan(val):
            return "NaN"
        if math.isinf(val):
            return "Infinity" if val > 0 else "-Infinity"
        return 0.0 if val == 0.0 else val
    return val


def serialize_row(row: Sequence[Any], schema: Schema) -> List[Any]:
    return [serialize_value(val, col) for val, col in zip(row, schema.columns)]


# ---------------------------------------------------------------------------
# Vectorized Pull-Based Operators
# ---------------------------------------------------------------------------

class Operator:
    """Base pull-based vectorized batch operator with clean open/close/reopen lifecycle."""

    def __init__(self) -> None:
        self._ctx: Optional[ExecutionContext] = None
        self._schema: Optional[Schema] = None
        self._is_open: bool = False
        self._exhausted: bool = False

    @property
    def output_schema(self) -> Schema:
        if self._schema is None:
            raise InvalidPlanError("OPERATOR_NOT_OPEN", "Operator schema unavailable before open()")
        return self._schema

    def open(self, ctx: ExecutionContext) -> None:
        self._ctx = ctx
        self._is_open = True
        self._exhausted = False

    def next_batch(self) -> Optional[DataBatch]:
        raise NotImplementedError

    def close(self) -> None:
        self._is_open = False
        self._exhausted = True

    def reopen(self, ctx: Optional[ExecutionContext] = None) -> None:
        target = ctx if ctx is not None else self._ctx
        if target is None:
            raise InvalidPlanError("REOPEN_WITHOUT_CONTEXT", "Cannot reopen operator without ExecutionContext")
        self.close()
        self.open(target)


class ScanOperator(Operator):
    def __init__(self, table: str) -> None:
        super().__init__()
        self.table = table
        self._raw_rows: List[Sequence[Any]] = []
        self._cursor: int = 0

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        if self.table not in ctx.tables:
            raise SchemaMismatchError("MISSING_TABLE", f"Table not found: {self.table}")
        tbl = ctx.tables[self.table]
        self._schema = Schema.from_list(tbl["schema"])
        self._raw_rows = list(tbl.get("rows", []))
        self._cursor = 0

    def next_batch(self) -> Optional[DataBatch]:
        assert self._ctx is not None and self._schema is not None
        if self._exhausted or self._cursor >= len(self._raw_rows):
            self._exhausted = True
            return None
        end = min(self._cursor + self._ctx.batch_size, len(self._raw_rows))
        chunk = self._raw_rows[self._cursor:end]
        self._cursor = end
        ncols = len(self._schema.columns)
        validated_rows: List[List[Any]] = []
        for raw_row in chunk:
            if len(raw_row) != ncols:
                raise SchemaMismatchError(
                    "ROW_ARITY_MISMATCH",
                    f"Row length {len(raw_row)} does not match schema length {ncols} in table '{self.table}'",
                )
            validated_rows.append(
                [parse_and_validate_value(raw_row[i], self._schema.columns[i]) for i in range(ncols)]
            )
        return DataBatch.from_rows(self._schema, validated_rows)

    def close(self) -> None:
        self._raw_rows = []
        self._cursor = 0
        super().close()


class ProjectOperator(Operator):
    def __init__(self, child: Operator, columns: Sequence[str], aliases: Optional[Sequence[str]] = None) -> None:
        super().__init__()
        self.child = child
        self.columns = list(columns)
        self.aliases = list(aliases) if aliases is not None else None
        self._indices: List[int] = []

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        self.child.open(ctx)
        in_s = self.child.output_schema
        if self.aliases is not None and len(self.aliases) != len(self.columns):
            raise InvalidPlanError("ALIAS_MISMATCH", "aliases length must match columns length")
        self._indices = [in_s.column_index(name) for name in self.columns]
        out_cols = [
            ColumnDef(
                name=self.aliases[pos] if self.aliases is not None else in_s.columns[idx].name,
                dtype=in_s.columns[idx].dtype,
                scale=in_s.columns[idx].scale,
                precision=in_s.columns[idx].precision,
            )
            for pos, idx in enumerate(self._indices)
        ]
        self._schema = Schema(tuple(out_cols))

    def next_batch(self) -> Optional[DataBatch]:
        assert self._schema is not None
        if self._exhausted:
            return None
        batch = self.child.next_batch()
        if batch is None:
            self._exhausted = True
            return None
        cols = [
            ColumnVector(
                dtype=self._schema.columns[pos].dtype,
                values=list(batch.columns[idx].values),
                scale=self._schema.columns[pos].scale,
                precision=self._schema.columns[pos].precision,
            )
            for pos, idx in enumerate(self._indices)
        ]
        return DataBatch(schema=self._schema, columns=cols)

    def close(self) -> None:
        self._indices = []
        self.child.close()
        super().close()


class FilterOperator(Operator):
    """Vectorized SQL 3VL Filter with Safe Coercion Lattice and IS [NOT] DISTINCT FROM."""

    def __init__(self, child: Operator, predicate: Dict[str, Any]) -> None:
        super().__init__()
        self.child = child
        self.predicate = predicate
        self._compiled: Any = None

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        self.child.open(ctx)
        self._schema = self.child.output_schema
        self._compiled = self._compile_pred(self.predicate, self._schema)

    def _compile_operand(self, expr: Dict[str, Any], schema: Schema) -> Tuple[str, Any, ColumnDef]:
        if not isinstance(expr, dict):
            raise InvalidPlanError("INVALID_OPERAND", f"Operand must be a dict, got {expr!r}")
        if "col" in expr:
            idx = schema.column_index(expr["col"])
            return ("col", idx, schema.columns[idx])
        if "lit" in expr:
            raw_val = expr["lit"]
            if "type" in expr and expr["type"] is not None:
                cdef = ColumnDef.from_dict(
                    {
                        "name": "<literal>",
                        "type": expr["type"],
                        "scale": expr.get("scale"),
                        "precision": expr.get("precision"),
                    }
                )
            else:
                if raw_val is None:
                    cdef = ColumnDef("<literal>", "UNKNOWN")
                elif isinstance(raw_val, bool):
                    cdef = ColumnDef("<literal>", "BOOL")
                elif isinstance(raw_val, int):
                    cdef = ColumnDef("<literal>", "INT64")
                elif isinstance(raw_val, float):
                    cdef = ColumnDef("<literal>", "FLOAT64")
                elif isinstance(raw_val, str):
                    cdef = ColumnDef("<literal>", "VARCHAR")
                else:
                    raise InvalidPlanError("INVALID_OPERAND", f"Cannot infer type for literal {raw_val!r}")
            parsed = parse_and_validate_value(raw_val, cdef)
            return ("lit", parsed, cdef)
        raise InvalidPlanError("INVALID_OPERAND", f"Unsupported operand: {expr!r}")

    def _compile_pred(self, expr: Dict[str, Any], schema: Schema) -> Tuple[Any, ...]:
        if not isinstance(expr, dict):
            raise InvalidPlanError("INVALID_PREDICATE", f"Predicate must be a dict, got {expr!r}")
        if "op" not in expr:
            kind, payload, cdef = self._compile_operand(expr, schema)
            if cdef.dtype not in ("BOOL", "UNKNOWN"):
                raise TypeAlignmentError(
                    "INVALID_PREDICATE_TYPE",
                    f"Boolean predicate expected BOOL or UNKNOWN, got {cdef.dtype}",
                    {"actual_type": cdef.dtype},
                )
            return ("BOOL_ATOM", kind, payload)

        op = expr["op"]
        if op in ("AND", "OR"):
            args = expr.get("args")
            if not isinstance(args, list) or not args:
                raise InvalidPlanError("INVALID_PREDICATE", f"{op} requires a non-empty list of args")
            return (op, [self._compile_pred(a, schema) for a in args])
        if op == "NOT":
            return ("NOT", self._compile_pred(expr["arg"], schema))
        if op in ("IS_NULL", "IS_NOT_NULL"):
            return (op, self._compile_operand(expr["arg"], schema))
        if op in ("=", "!=", "<", "<=", ">", ">=", "IS_DISTINCT_FROM", "IS_NOT_DISTINCT_FROM"):
            l_op = self._compile_operand(expr["left"], schema)
            r_op = self._compile_operand(expr["right"], schema)
            unified = unify_column_def(l_op[2], r_op[2])
            return (op, l_op, r_op, unified)
        raise InvalidPlanError("UNKNOWN_PRED_OP", f"Unsupported predicate operator: {op!r}")

    @staticmethod
    def _eval_operand_val(compiled_op: Tuple[str, Any, ColumnDef], row: Sequence[Any]) -> Any:
        kind, payload, _ = compiled_op
        return row[payload] if kind == "col" else payload

    def _eval_3vl(self, node: Tuple[Any, ...], row: Sequence[Any]) -> Optional[bool]:
        tag = node[0]
        if tag == "BOOL_ATOM":
            _, kind, payload = node
            val = row[payload] if kind == "col" else payload
            return None if val is None else bool(val)
        if tag == "AND":
            has_unknown = False
            for child_node in node[1]:
                res = self._eval_3vl(child_node, row)
                if res is False:
                    return False
                if res is None:
                    has_unknown = True
            return None if has_unknown else True
        if tag == "OR":
            has_unknown = False
            for child_node in node[1]:
                res = self._eval_3vl(child_node, row)
                if res is True:
                    return True
                if res is None:
                    has_unknown = True
            return None if has_unknown else False
        if tag == "NOT":
            res = self._eval_3vl(node[1], row)
            return None if res is None else (not res)
        if tag == "IS_NULL":
            return self._eval_operand_val(node[1], row) is None
        if tag == "IS_NOT_NULL":
            return self._eval_operand_val(node[1], row) is not None

        _, l_op, r_op, unified = node
        lv = self._eval_operand_val(l_op, row)
        rv = self._eval_operand_val(r_op, row)

        if tag in ("IS_DISTINCT_FROM", "IS_NOT_DISTINCT_FROM"):
            cl = coerce_value(lv, l_op[2], unified)
            cr = coerce_value(rv, r_op[2], unified)
            same = canonical_value_key(cl, unified) == canonical_value_key(cr, unified)
            return (not same) if tag == "IS_DISTINCT_FROM" else same

        if lv is None or rv is None:
            return None

        cl = coerce_value(lv, l_op[2], unified)
        cr = coerce_value(rv, r_op[2], unified)

        if unified.dtype == "FLOAT64" and (math.isnan(cl) or math.isnan(cr)):
            return True if tag == "!=" else False

        if tag == "=":
            return bool(cl == cr)
        if tag == "!=":
            return bool(cl != cr)
        if tag == "<":
            return bool(cl < cr)
        if tag == "<=":
            return bool(cl <= cr)
        if tag == ">":
            return bool(cl > cr)
        return bool(cl >= cr)

    def next_batch(self) -> Optional[DataBatch]:
        assert self._schema is not None and self._compiled is not None
        if self._exhausted:
            return None
        while True:
            batch = self.child.next_batch()
            if batch is None:
                self._exhausted = True
                return None
            kept = [row for row in batch.to_rows() if self._eval_3vl(self._compiled, row) is True]
            if kept:
                return DataBatch.from_rows(self._schema, kept)

    def close(self) -> None:
        self._compiled = None
        self.child.close()
        super().close()


class DistinctOperator(Operator):
    """Cross-batch streaming Distinct using canonical IS NOT DISTINCT FROM keys."""

    def __init__(self, child: Operator) -> None:
        super().__init__()
        self.child = child
        self._seen: Set[Tuple[Tuple[str, Any], ...]] = set()
        self._out_buf: List[List[Any]] = []
        self._child_eof: bool = False

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        self._seen = set()
        self._out_buf = []
        self._child_eof = False
        self.child.open(ctx)
        self._schema = self.child.output_schema

    def next_batch(self) -> Optional[DataBatch]:
        assert self._ctx is not None and self._schema is not None
        if self._exhausted:
            return None
        bs = self._ctx.batch_size
        while len(self._out_buf) < bs and not self._child_eof:
            batch = self.child.next_batch()
            if batch is None:
                self._child_eof = True
                break
            for row in batch.to_rows():
                key = canonical_row_key(row, self._schema)
                if key not in self._seen:
                    self._seen.add(key)
                    self._out_buf.append(row)
        if not self._out_buf:
            self._exhausted = True
            return None
        chunk = self._out_buf[:bs]
        self._out_buf = self._out_buf[bs:]
        return DataBatch.from_rows(self._schema, chunk)

    def close(self) -> None:
        self._seen.clear()
        self._out_buf.clear()
        self._child_eof = True
        self.child.close()
        super().close()


class UnionOperator(Operator):
    """Vectorized UNION [ALL] with multi-column type alignment and canonical deduplication."""

    def __init__(self, left: Operator, right: Operator, all_rows: bool = False) -> None:
        super().__init__()
        self.left = left
        self.right = right
        self.all_rows = all_rows
        self._reading_right: bool = False
        self._seen: Set[Tuple[Tuple[str, Any], ...]] = set()
        self._out_buf: List[List[Any]] = []
        self._inputs_eof: bool = False

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        self._reading_right = False
        self._seen = set()
        self._out_buf = []
        self._inputs_eof = False
        self.left.open(ctx)
        self.right.open(ctx)
        self._schema = unify_schemas(self.left.output_schema, self.right.output_schema)

    def _pull_aligned_input(self) -> Optional[DataBatch]:
        assert self._schema is not None
        if not self._reading_right:
            batch = self.left.next_batch()
            if batch is not None:
                return coerce_batch(batch, self._schema)
            self._reading_right = True
        batch = self.right.next_batch()
        if batch is None:
            return None
        return coerce_batch(batch, self._schema)

    def next_batch(self) -> Optional[DataBatch]:
        assert self._ctx is not None and self._schema is not None
        if self._exhausted:
            return None
        if self.all_rows:
            batch = self._pull_aligned_input()
            if batch is None:
                self._exhausted = True
                return None
            return batch

        bs = self._ctx.batch_size
        while len(self._out_buf) < bs and not self._inputs_eof:
            batch = self._pull_aligned_input()
            if batch is None:
                self._inputs_eof = True
                break
            for row in batch.to_rows():
                key = canonical_row_key(row, self._schema)
                if key not in self._seen:
                    self._seen.add(key)
                    self._out_buf.append(row)
        if not self._out_buf:
            self._exhausted = True
            return None
        chunk = self._out_buf[:bs]
        self._out_buf = self._out_buf[bs:]
        return DataBatch.from_rows(self._schema, chunk)

    def close(self) -> None:
        self._seen.clear()
        self._out_buf.clear()
        self._reading_right = False
        self._inputs_eof = True
        self.left.close()
        self.right.close()
        super().close()


class IntersectOperator(Operator):
    """Vectorized INTERSECT [ALL] with multi-column type alignment and exact bag multiplicity."""

    def __init__(self, left: Operator, right: Operator, all_rows: bool = False) -> None:
        super().__init__()
        self.left = left
        self.right = right
        self.all_rows = all_rows
        self._built: bool = False
        self._right_counts: Dict[Tuple[Tuple[str, Any], ...], int] = {}
        self._emitted: Set[Tuple[Tuple[str, Any], ...]] = set()
        self._out_buf: List[List[Any]] = []
        self._left_eof: bool = False

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        self._built = False
        self._right_counts = {}
        self._emitted = set()
        self._out_buf = []
        self._left_eof = False
        self.left.open(ctx)
        self.right.open(ctx)
        self._schema = unify_schemas(self.left.output_schema, self.right.output_schema)

    def _build_right_table(self) -> None:
        assert self._schema is not None
        while True:
            batch = self.right.next_batch()
            if batch is None:
                break
            aligned = coerce_batch(batch, self._schema)
            for row in aligned.to_rows():
                key = canonical_row_key(row, self._schema)
                self._right_counts[key] = self._right_counts.get(key, 0) + 1
        self._built = True

    def next_batch(self) -> Optional[DataBatch]:
        assert self._ctx is not None and self._schema is not None
        if self._exhausted:
            return None
        if not self._built:
            self._build_right_table()
        bs = self._ctx.batch_size
        while len(self._out_buf) < bs and not self._left_eof:
            batch = self.left.next_batch()
            if batch is None:
                self._left_eof = True
                break
            aligned = coerce_batch(batch, self._schema)
            for row in aligned.to_rows():
                key = canonical_row_key(row, self._schema)
                if self.all_rows:
                    rem = self._right_counts.get(key, 0)
                    if rem > 0:
                        self._right_counts[key] = rem - 1
                        self._out_buf.append(row)
                else:
                    if key in self._right_counts and key not in self._emitted:
                        self._emitted.add(key)
                        self._out_buf.append(row)
        if not self._out_buf:
            self._exhausted = True
            return None
        chunk = self._out_buf[:bs]
        self._out_buf = self._out_buf[bs:]
        return DataBatch.from_rows(self._schema, chunk)

    def close(self) -> None:
        self._right_counts.clear()
        self._emitted.clear()
        self._out_buf.clear()
        self._built = False
        self._left_eof = True
        self.left.close()
        self.right.close()
        super().close()


class ExceptOperator(Operator):
    """Vectorized EXCEPT [ALL] with multi-column type alignment and exact bag subtraction."""

    def __init__(self, left: Operator, right: Operator, all_rows: bool = False) -> None:
        super().__init__()
        self.left = left
        self.right = right
        self.all_rows = all_rows
        self._built: bool = False
        self._right_counts: Dict[Tuple[Tuple[str, Any], ...], int] = {}
        self._emitted: Set[Tuple[Tuple[str, Any], ...]] = set()
        self._out_buf: List[List[Any]] = []
        self._left_eof: bool = False

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        self._built = False
        self._right_counts = {}
        self._emitted = set()
        self._out_buf = []
        self._left_eof = False
        self.left.open(ctx)
        self.right.open(ctx)
        self._schema = unify_schemas(self.left.output_schema, self.right.output_schema)

    def _build_right_table(self) -> None:
        assert self._schema is not None
        while True:
            batch = self.right.next_batch()
            if batch is None:
                break
            aligned = coerce_batch(batch, self._schema)
            for row in aligned.to_rows():
                key = canonical_row_key(row, self._schema)
                self._right_counts[key] = self._right_counts.get(key, 0) + 1
        self._built = True

    def next_batch(self) -> Optional[DataBatch]:
        assert self._ctx is not None and self._schema is not None
        if self._exhausted:
            return None
        if not self._built:
            self._build_right_table()
        bs = self._ctx.batch_size
        while len(self._out_buf) < bs and not self._left_eof:
            batch = self.left.next_batch()
            if batch is None:
                self._left_eof = True
                break
            aligned = coerce_batch(batch, self._schema)
            for row in aligned.to_rows():
                key = canonical_row_key(row, self._schema)
                if self.all_rows:
                    rem = self._right_counts.get(key, 0)
                    if rem > 0:
                        self._right_counts[key] = rem - 1
                    else:
                        self._out_buf.append(row)
                else:
                    if key not in self._right_counts and key not in self._emitted:
                        self._emitted.add(key)
                        self._out_buf.append(row)
        if not self._out_buf:
            self._exhausted = True
            return None
        chunk = self._out_buf[:bs]
        self._out_buf = self._out_buf[bs:]
        return DataBatch.from_rows(self._schema, chunk)

    def close(self) -> None:
        self._right_counts.clear()
        self._emitted.clear()
        self._out_buf.clear()
        self._built = False
        self._left_eof = True
        self.left.close()
        self.right.close()
        super().close()


class _AggSpec:
    def __init__(self, func: str, col_idx: Optional[int], src_col: Optional[ColumnDef], out_col: ColumnDef) -> None:
        self.func = func
        self.col_idx = col_idx
        self.src_col = src_col
        self.out_col = out_col


class _GroupAccumulator:
    def __init__(self, key_values: List[Any], specs: Sequence[_AggSpec]) -> None:
        self.key_values = key_values
        self.states: List[Any] = []
        for spec in specs:
            if spec.func in ("COUNT_STAR", "COUNT"):
                self.states.append(0)
            elif spec.func == "COUNT_DISTINCT":
                self.states.append(set())
            elif spec.func == "SUM":
                self.states.append([False, None])

    def update(self, row: Sequence[Any], specs: Sequence[_AggSpec]) -> None:
        for i, spec in enumerate(specs):
            if spec.func == "COUNT_STAR":
                self.states[i] += 1
                continue
            assert spec.col_idx is not None and spec.src_col is not None
            val = row[spec.col_idx]
            if val is None:
                continue
            if spec.func == "COUNT":
                self.states[i] += 1
            elif spec.func == "COUNT_DISTINCT":
                self.states[i].add(canonical_value_key(val, spec.src_col))
            elif spec.func == "SUM":
                has_val, acc = self.states[i]
                dtype = spec.src_col.dtype
                if dtype == "INT64":
                    self.states[i] = [True, val if not has_val else acc + val]
                elif dtype == "DECIMAL":
                    with localcontext(DECIMAL_CTX):
                        total = val if not has_val else acc + val
                    self.states[i] = [True, total]
                elif dtype == "FLOAT64":
                    total_f = val if not has_val else acc + val
                    self.states[i] = [True, total_f]

    def finalize(self, specs: Sequence[_AggSpec]) -> List[Any]:
        out = list(self.key_values)
        for i, spec in enumerate(specs):
            if spec.func in ("COUNT_STAR", "COUNT"):
                out.append(self.states[i])
            elif spec.func == "COUNT_DISTINCT":
                out.append(len(self.states[i]))
            elif spec.func == "SUM":
                has_val, total = self.states[i]
                if not has_val:
                    out.append(None)
                else:
                    dtype = spec.out_col.dtype
                    if dtype == "INT64":
                        if total < INT64_MIN or total > INT64_MAX:
                            raise Int64OverflowError(
                                "INT64_OVERFLOW",
                                f"SUM(INT64) overflowed signed 64-bit bounds: {total}",
                                {"aggregate": spec.out_col.name, "value": str(total)},
                            )
                        out.append(total)
                    elif dtype == "DECIMAL":
                        if total == 0:
                            total = Decimal(0)
                        if spec.out_col.scale is not None:
                            total = _quantize_decimal_exact(total, spec.out_col.scale)
                        out.append(total)
                    elif dtype == "FLOAT64":
                        if not math.isnan(total) and total == 0.0:
                            total = 0.0
                        out.append(total)
                    else:
                        out.append(None)
        return out


class GroupByOperator(Operator):
    """Vectorized hash aggregation with multi-column NULL equivalence and clean reopen()."""

    def __init__(self, child: Operator, group_by: Sequence[str], aggregates: Sequence[Dict[str, Any]]) -> None:
        super().__init__()
        self.child = child
        self.group_by = list(group_by)
        self.aggregates = list(aggregates)
        self._group_indices: List[int] = []
        self._agg_specs: List[_AggSpec] = []
        self._built: bool = False
        self._result_rows: List[List[Any]] = []
        self._emit_cursor: int = 0

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        self._built = False
        self._result_rows = []
        self._emit_cursor = 0
        self.child.open(ctx)
        in_s = self.child.output_schema
        self._group_indices = [in_s.column_index(col_name) for col_name in self.group_by]
        out_cols: List[ColumnDef] = [in_s.columns[idx] for idx in self._group_indices]
        self._agg_specs = []
        for idx_agg, agg in enumerate(self.aggregates):
            raw_func = str(agg.get("func", "")).upper()
            col_name = agg.get("col")
            if raw_func == "COUNT" and (col_name is None or col_name == "*"):
                func = "COUNT_STAR"
            else:
                func = raw_func
            alias = str(agg.get("as", f"agg_{idx_agg}"))
            if func == "COUNT_STAR":
                out_col = ColumnDef(alias, "INT64")
                self._agg_specs.append(_AggSpec("COUNT_STAR", None, None, out_col))
                out_cols.append(out_col)
            elif func in ("COUNT", "COUNT_DISTINCT"):
                if not col_name or col_name == "*":
                    raise InvalidPlanError("INVALID_AGG", f"{func} requires a column name")
                c_idx = in_s.column_index(col_name)
                src_col = in_s.columns[c_idx]
                out_col = ColumnDef(alias, "INT64")
                self._agg_specs.append(_AggSpec(func, c_idx, src_col, out_col))
                out_cols.append(out_col)
            elif func == "SUM":
                if not col_name or col_name == "*":
                    raise InvalidPlanError("INVALID_AGG", "SUM requires a column name")
                c_idx = in_s.column_index(col_name)
                src_col = in_s.columns[c_idx]
                if src_col.dtype == "INT64":
                    out_col = ColumnDef(alias, "INT64")
                elif src_col.dtype == "DECIMAL":
                    out_col = ColumnDef(alias, "DECIMAL", scale=src_col.scale)
                elif src_col.dtype == "FLOAT64":
                    out_col = ColumnDef(alias, "FLOAT64")
                elif _is_null_type(src_col.dtype):
                    out_col = ColumnDef(alias, "UNKNOWN")
                else:
                    raise TypeAlignmentError(
                        "INVALID_AGG_TYPE",
                        f"SUM is not supported on column '{src_col.name}' of type {src_col.dtype}",
                        {"column": src_col.name, "type": src_col.dtype},
                    )
                self._agg_specs.append(_AggSpec("SUM", c_idx, src_col, out_col))
                out_cols.append(out_col)
            else:
                raise InvalidPlanError("UNKNOWN_AGG_FUNC", f"Unsupported aggregate function: {raw_func!r}")
        self._schema = Schema(tuple(out_cols))

    def _build_groups(self) -> None:
        in_s = self.child.output_schema
        groups: Dict[Tuple[Tuple[str, Any], ...], _GroupAccumulator] = {}
        while True:
            batch = self.child.next_batch()
            if batch is None:
                break
            for row in batch.to_rows():
                key = tuple(canonical_value_key(row[idx], in_s.columns[idx]) for idx in self._group_indices)
                acc = groups.get(key)
                if acc is None:
                    key_vals = [row[idx] for idx in self._group_indices]
                    acc = _GroupAccumulator(key_vals, self._agg_specs)
                    groups[key] = acc
                acc.update(row, self._agg_specs)
        if not groups and len(self._group_indices) == 0:
            groups[()] = _GroupAccumulator([], self._agg_specs)
        self._result_rows = [acc.finalize(self._agg_specs) for acc in groups.values()]
        self._emit_cursor = 0
        self._built = True

    def next_batch(self) -> Optional[DataBatch]:
        assert self._ctx is not None and self._schema is not None
        if self._exhausted:
            return None
        if not self._built:
            self._build_groups()
        if self._emit_cursor >= len(self._result_rows):
            self._exhausted = True
            return None
        end = min(self._emit_cursor + self._ctx.batch_size, len(self._result_rows))
        chunk = self._result_rows[self._emit_cursor:end]
        self._emit_cursor = end
        return DataBatch.from_rows(self._schema, chunk)

    def close(self) -> None:
        self._reset_group_state()
        self.child.close()
        super().close()

    def _reset_group_state(self) -> None:
        self._result_rows.clear()
        self._emit_cursor = 0
        self._built = False
        self._group_indices = []
        self._agg_specs = []


def build_operator(plan: Dict[str, Any]) -> Operator:
    if not isinstance(plan, dict) or "op" not in plan:
        raise InvalidPlanError("INVALID_PLAN", "Plan node must be a dict with 'op'")
    op = plan["op"]
    if op == "Scan":
        return ScanOperator(table=plan["table"])
    if op == "Project":
        return ProjectOperator(build_operator(plan["input"]), plan["columns"], plan.get("aliases"))
    if op == "Filter":
        return FilterOperator(build_operator(plan["input"]), plan["predicate"])
    if op == "Distinct":
        return DistinctOperator(build_operator(plan["input"]))
    if op == "Union":
        return UnionOperator(build_operator(plan["left"]), build_operator(plan["right"]), bool(plan.get("all", False)))
    if op == "Intersect":
        return IntersectOperator(build_operator(plan["left"]), build_operator(plan["right"]), bool(plan.get("all", False)))
    if op == "Except":
        return ExceptOperator(build_operator(plan["left"]), build_operator(plan["right"]), bool(plan.get("all", False)))
    if op == "GroupBy":
        return GroupByOperator(build_operator(plan["input"]), plan.get("group_by", []), plan.get("aggregates", []))
    raise InvalidPlanError("UNKNOWN_OP", f"Unknown operator: {op!r}")


def _drain_operator(
    op: Operator,
    max_batches: Optional[int] = None,
    check_eof_idempotent: bool = False,
) -> Tuple[List[List[Any]], List[int], bool]:
    schema = op.output_schema
    rows: List[List[Any]] = []
    batch_sizes: List[int] = []
    eof = False
    while max_batches is None or len(batch_sizes) < max_batches:
        batch = op.next_batch()
        if batch is None:
            eof = True
            break
        b_rows = batch.to_rows()
        if not b_rows:
            raise InvalidPlanError("EMPTY_BATCH_YIELDED", "Operator yielded an empty DataBatch")
        batch_sizes.append(len(b_rows))
        rows.extend([serialize_row(r, schema) for r in b_rows])
    if check_eof_idempotent and eof:
        if op.next_batch() is not None:
            raise InvalidPlanError("EOF_NOT_IDEMPOTENT", "Operator yielded a batch after EOF")
    return rows, batch_sizes, eof


def run(workload: Dict[str, Any]) -> Dict[str, Any]:
    op: Optional[Operator] = None
    try:
        op = build_operator(workload["plan"])
        base_tables = workload.get("tables", {})
        default_bs = workload.get("batch_size", 64)

        if "runs" in workload:
            runs_out: List[Dict[str, Any]] = []
            last_schema: Optional[List[Dict[str, Any]]] = None
            for step in workload["runs"]:
                action = step.get("action", "open")
                if action == "close":
                    op.close()
                    runs_out.append({"action": "close", "rows": [], "batch_count": 0, "batch_sizes": [], "eof": False})
                    continue
                bs = step.get("batch_size", default_bs)
                step_tables = step.get("tables", base_tables)
                ctx = ExecutionContext(tables=step_tables, batch_size=bs)
                if action == "open":
                    op.open(ctx)
                elif action == "reopen":
                    op.reopen(ctx)
                else:
                    raise InvalidPlanError("UNKNOWN_RUN_ACTION", f"Unknown run action: {action!r}")
                last_schema = op.output_schema.to_list()
                rows, batch_sizes, eof = _drain_operator(
                    op,
                    max_batches=step.get("max_batches"),
                    check_eof_idempotent=bool(step.get("check_eof_idempotent", False)),
                )
                if step.get("close_after", False):
                    op.close()
                runs_out.append(
                    {
                        "action": action,
                        "schema": last_schema,
                        "rows": rows,
                        "batch_count": len(batch_sizes),
                        "batch_sizes": batch_sizes,
                        "eof": eof,
                    }
                )
            op.close()
            return {"status": "ok", "schema": last_schema, "runs": runs_out}

        ctx = ExecutionContext(tables=base_tables, batch_size=default_bs)
        op.open(ctx)
        schema_list = op.output_schema.to_list()
        rows, batch_sizes, _ = _drain_operator(op, max_batches=None, check_eof_idempotent=True)
        op.close()
        return {
            "status": "ok",
            "schema": schema_list,
            "rows": rows,
            "batch_count": len(batch_sizes),
            "batch_sizes": batch_sizes,
        }
    except QueryError as err:
        if op is not None:
            try:
                op.close()
            except Exception:
                pass
        return {"status": "error", "error": err.to_dict()}


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        sys.stderr.write("Usage: python3 engine.py <workload.json>\n")
        return 2
    with open(args[0], "r", encoding="utf-8") as fh:
        sys.stdout.write(json.dumps(run(json.load(fh)), allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
