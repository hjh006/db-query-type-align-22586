from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
import math
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1
VALID_TYPES = ("INT64", "DECIMAL", "FLOAT64", "VARCHAR", "BOOL", "NULL", "UNKNOWN")
_COMPARISON_OPS = ("=", "!=", "<>", "<", "<=", ">", ">=")
_DISTINCT_OPS = ("IS_DISTINCT_FROM", "IS DISTINCT FROM", "IS_NOT_DISTINCT_FROM", "IS NOT DISTINCT FROM")
_NULL_CHECK_OPS = ("IS_NULL", "IS NULL", "IS_NOT_NULL", "IS NOT NULL")


class QueryError(Exception):
    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code, self.message, self.details = code, message, details or {}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": self.__class__.__name__,
            "code": self.code,
            "message": self.message,
            "details": self.details,
        }


class TypeAlignmentError(QueryError):
    pass


class Int64OverflowError(QueryError):
    pass


class SchemaMismatchError(QueryError):
    pass


class InvalidPlanError(QueryError):
    pass


def _validate_scale_precision(scale: Optional[int], precision: Optional[int]) -> None:
    if scale is not None and (not isinstance(scale, int) or isinstance(scale, bool) or scale < 0):
        raise InvalidPlanError("INVALID_SCALE", f"scale must be a non-negative int, got {scale!r}")
    if precision is not None and (not isinstance(precision, int) or isinstance(precision, bool) or precision <= 0):
        raise InvalidPlanError("INVALID_PRECISION", f"precision must be a positive int, got {precision!r}")


@dataclass(frozen=True)
class ColumnDef:
    name: str
    dtype: str
    scale: Optional[int] = None
    precision: Optional[int] = None

    def __post_init__(self) -> None:
        if self.dtype not in VALID_TYPES:
            raise InvalidPlanError("UNKNOWN_TYPE", f"Unsupported column type: {self.dtype}")
        _validate_scale_precision(self.scale, self.precision)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"name": self.name, "type": self.dtype}
        if self.scale is not None:
            out["scale"] = self.scale
        if self.precision is not None:
            out["precision"] = self.precision
        return out

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ColumnDef:
        if not isinstance(data, dict) or "name" not in data or "type" not in data:
            raise InvalidPlanError("INVALID_COLUMN_DEF", f"Invalid column definition: {data!r}")
        dtype = str(data["type"]).upper()
        if dtype not in VALID_TYPES:
            raise InvalidPlanError("UNKNOWN_TYPE", f"Unsupported column type: {dtype}")
        return cls(str(data["name"]), dtype, data.get("scale"), data.get("precision"))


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
        cols = [
            ColumnVector(c.dtype, [r[i] for r in rows], c.scale, c.precision)
            for i, c in enumerate(schema.columns)
        ]
        return cls(schema=schema, columns=cols)


@dataclass
class ExecutionContext:
    tables: Dict[str, Dict[str, Any]]
    batch_size: int = 64

    def __post_init__(self) -> None:
        if not isinstance(self.batch_size, int) or isinstance(self.batch_size, bool) or self.batch_size <= 0:
            raise InvalidPlanError("INVALID_BATCH_SIZE", f"batch_size must be a positive int, got {self.batch_size!r}")


# ---------------------------------------------------------------------------
# Type Alignment, Coercion, and Canonical Key Helpers
# ---------------------------------------------------------------------------

def _check_int64_bounds(value: int, context: str = "INT64") -> int:
    if value < INT64_MIN or value > INT64_MAX:
        raise Int64OverflowError(
            "INT64_OVERFLOW",
            f"{context} value out of signed 64-bit bounds: {value}",
            {"value": str(value), "min": INT64_MIN, "max": INT64_MAX},
        )
    return value


def _decimal_to_int_and_scale(d: Decimal) -> Tuple[int, int]:
    """Convert any finite Decimal to exact (signed_int, non_negative_scale) with val = signed_int * 10^(-scale)."""
    if d.is_zero():
        return (0, 0)
    sign, digits, exp = d.as_tuple()
    assert isinstance(exp, int)
    first = 0
    while first < len(digits) and digits[first] == 0:
        first += 1
    digits = digits[first:]
    if not digits:
        return (0, 0)
    mag = int("".join(str(x) for x in digits))
    val = -mag if sign else mag
    if exp >= 0:
        return (val * (10 ** exp), 0)
    return (val, -exp)


def _int_and_scale_to_decimal(val: int, scale: int) -> Decimal:
    """Construct an exact Decimal from (val, scale) without context precision rounding."""
    if scale < 0:
        val = val * (10 ** (-scale))
        scale = 0
    if val == 0:
        if scale > 0:
            return Decimal("0." + "0" * scale)
        return Decimal(0)
    neg = val < 0
    digits = str(-val if neg else val)
    if scale == 0:
        text = digits
    elif len(digits) <= scale:
        text = "0." + ("0" * (scale - len(digits))) + digits
    else:
        text = digits[:-scale] + "." + digits[-scale:]
    return Decimal(("-" if neg else "") + text)


def _normalize_decimal(d: Decimal, scale: Optional[int] = None) -> Decimal:
    """Normalize negative zero and align scale without rounding away nonzero digits."""
    if not d.is_finite():
        raise TypeAlignmentError("INVALID_DECIMAL", f"Non-finite Decimal value: {d!r}")
    if d.is_zero():
        if scale is not None and scale > 0:
            return Decimal("0." + "0" * scale)
        return Decimal(0)
    val, val_scale = _decimal_to_int_and_scale(d)
    if scale is None:
        return _int_and_scale_to_decimal(val, val_scale)
    if val_scale < scale:
        return _int_and_scale_to_decimal(val * (10 ** (scale - val_scale)), scale)
    if val_scale > scale:
        # Only strip trailing zeros; never silently drop nonzero digits.
        while val_scale > scale and val % 10 == 0:
            val //= 10
            val_scale -= 1
        return _int_and_scale_to_decimal(val, val_scale)
    return _int_and_scale_to_decimal(val, scale)


def _parse_decimal(value: Any, scale: Optional[int] = None) -> Decimal:
    if isinstance(value, bool):
        raise TypeAlignmentError("TYPE_MISMATCH", f"Cannot coerce BOOL value {value!r} to DECIMAL")
    if isinstance(value, Decimal):
        return _normalize_decimal(value, scale)
    if isinstance(value, int):
        return _normalize_decimal(Decimal(value), scale)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise TypeAlignmentError("INVALID_DECIMAL", f"Cannot coerce non-finite float {value!r} to DECIMAL")
        return _normalize_decimal(Decimal(str(value)), scale)
    if isinstance(value, str):
        text = value.strip()
        if not text or "_" in text:
            raise TypeAlignmentError("INVALID_DECIMAL", f"Invalid DECIMAL literal: {value!r}")
        try:
            d = Decimal(text)
        except InvalidOperation as exc:
            raise TypeAlignmentError("INVALID_DECIMAL", f"Invalid DECIMAL literal: {value!r}") from exc
        if not d.is_finite():
            raise TypeAlignmentError("INVALID_DECIMAL", f"Non-finite DECIMAL literal: {value!r}")
        return _normalize_decimal(d, scale)
    raise TypeAlignmentError("TYPE_MISMATCH", f"Cannot coerce {type(value).__name__} ({value!r}) to DECIMAL")


def _canonical_float(value: float) -> float:
    if math.isnan(value):
        return float("nan")
    if value == 0.0:
        return 0.0
    return float(value)


def _parse_float64(value: Any) -> float:
    if isinstance(value, bool):
        raise TypeAlignmentError("TYPE_MISMATCH", f"Cannot coerce BOOL value {value!r} to FLOAT64")
    if isinstance(value, float):
        return _canonical_float(value)
    if isinstance(value, int):
        try:
            return _canonical_float(float(value))
        except OverflowError as exc:
            raise TypeAlignmentError("FLOAT64_OVERFLOW", f"Integer too large for FLOAT64: {value}") from exc
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise TypeAlignmentError("INVALID_FLOAT64", f"Non-finite Decimal value: {value!r}")
        try:
            return _canonical_float(float(value))
        except OverflowError as exc:
            raise TypeAlignmentError("FLOAT64_OVERFLOW", f"Decimal too large for FLOAT64: {value}") from exc
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("nan", "+nan", "-nan"):
            return float("nan")
        if low in ("inf", "+inf", "infinity", "+infinity"):
            return float("inf")
        if low in ("-inf", "-infinity"):
            return float("-inf")
        raise TypeAlignmentError("TYPE_MISMATCH", f"Cannot coerce VARCHAR value {value!r} to FLOAT64")
    raise TypeAlignmentError("TYPE_MISMATCH", f"Cannot coerce {type(value).__name__} ({value!r}) to FLOAT64")


def _coerce_value(value: Any, col: ColumnDef) -> Any:
    if value is None:
        return None
    dtype = col.dtype
    if dtype in ("NULL", "UNKNOWN"):
        raise TypeAlignmentError(
            "TYPE_MISMATCH",
            f"Non-NULL value {value!r} found in {dtype} column {col.name!r}",
            {"column": col.name, "expected": dtype, "value_type": type(value).__name__},
        )
    if dtype == "BOOL":
        if not isinstance(value, bool):
            raise TypeAlignmentError(
                "TYPE_MISMATCH",
                f"Expected BOOL for column {col.name!r}, got {type(value).__name__} ({value!r})",
                {"column": col.name, "expected": "BOOL", "value_type": type(value).__name__},
            )
        return value
    if dtype == "VARCHAR":
        if not isinstance(value, str):
            raise TypeAlignmentError(
                "TYPE_MISMATCH",
                f"Expected VARCHAR for column {col.name!r}, got {type(value).__name__} ({value!r})",
                {"column": col.name, "expected": "VARCHAR", "value_type": type(value).__name__},
            )
        return value
    if dtype == "INT64":
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeAlignmentError(
                "TYPE_MISMATCH",
                f"Expected INT64 for column {col.name!r}, got {type(value).__name__} ({value!r})",
                {"column": col.name, "expected": "INT64", "value_type": type(value).__name__},
            )
        return _check_int64_bounds(value, context=f"Column {col.name!r} INT64")
    if dtype == "DECIMAL":
        return _parse_decimal(value, scale=col.scale)
    if dtype == "FLOAT64":
        return _parse_float64(value)
    raise InvalidPlanError("UNKNOWN_TYPE", f"Unsupported column type: {dtype}")


def _align_column_defs(left: ColumnDef, right: ColumnDef, out_name: Optional[str] = None) -> ColumnDef:
    name = left.name if out_name is None else out_name
    lt, rt = left.dtype, right.dtype

    # Untyped NULL / UNKNOWN handling
    if lt in ("NULL", "UNKNOWN") and rt in ("NULL", "UNKNOWN"):
        return ColumnDef(name, "UNKNOWN")
    if lt in ("NULL", "UNKNOWN"):
        return ColumnDef(name, rt, right.scale, right.precision)
    if rt in ("NULL", "UNKNOWN"):
        return ColumnDef(name, lt, left.scale, left.precision)

    # Identical concrete types
    if lt == rt:
        if lt != "DECIMAL":
            return ColumnDef(name, lt)
        ls, rs = left.scale, right.scale
        lp, rp = left.precision, right.precision
        if ls is not None and rs is not None:
            out_scale: Optional[int] = max(ls, rs)
        elif ls is not None:
            out_scale = ls
        else:
            out_scale = rs
        if lp is not None and rp is not None:
            l_int = max(0, lp - (ls or 0))
            r_int = max(0, rp - (rs or 0))
            out_prec: Optional[int] = max(l_int, r_int) + (out_scale or 0)
            if out_prec <= 0:
                out_prec = None
        else:
            out_prec = None
        return ColumnDef(name, "DECIMAL", scale=out_scale, precision=out_prec)

    # Numeric coercion lattice: INT64 -> DECIMAL -> FLOAT64
    pair = {lt, rt}
    if pair == {"INT64", "DECIMAL"}:
        dec = left if lt == "DECIMAL" else right
        out_scale = dec.scale
        if dec.precision is not None:
            dec_scale = dec.scale or 0
            dec_int = max(0, dec.precision - dec_scale)
            # INT64 requires up to 19 decimal digits
            out_prec = max(19, dec_int) + dec_scale
        else:
            out_prec = None
        return ColumnDef(name, "DECIMAL", scale=out_scale, precision=out_prec)

    if pair in ({"INT64", "FLOAT64"}, {"DECIMAL", "FLOAT64"}):
        return ColumnDef(name, "FLOAT64")

    raise TypeAlignmentError(
        "INCOMPATIBLE_TYPES",
        f"Cannot align incompatible types {lt} and {rt} for column {name!r}",
        {"column": name, "left_type": lt, "right_type": rt},
    )


def _align_schemas(left: Schema, right: Schema) -> Schema:
    if len(left.columns) != len(right.columns):
        raise TypeAlignmentError(
            "ARITY_MISMATCH",
            f"Input arity mismatch: left has {len(left.columns)} columns, right has {len(right.columns)}",
            {"left_arity": len(left.columns), "right_arity": len(right.columns)},
        )
    aligned = tuple(_align_column_defs(lc, rc, out_name=lc.name) for lc, rc in zip(left.columns, right.columns))
    return Schema(aligned)


def _canonical_decimal_key(d: Decimal) -> Tuple[int, Tuple[int, ...], int]:
    if d.is_zero():
        return (0, (), 0)
    sign, digits, exp = d.as_tuple()
    assert isinstance(exp, int)
    first = 0
    while first < len(digits) and digits[first] == 0:
        first += 1
    last = len(digits)
    while last > first and digits[last - 1] == 0:
        exp += 1
        last -= 1
    if first == last:
        return (0, (), 0)
    return (sign, digits[first:last], exp)


def _canonical_value_key(col: ColumnDef, value: Any) -> Tuple[Any, ...]:
    if value is None:
        return ("NULL",)
    dtype = col.dtype
    if dtype == "BOOL":
        return ("BOOL", bool(value))
    if dtype == "INT64":
        return ("INT64", int(value))
    if dtype == "DECIMAL":
        return ("DECIMAL", _canonical_decimal_key(value))
    if dtype == "FLOAT64":
        if math.isnan(value):
            return ("FLOAT64", "NAN")
        if value == 0.0:
            return ("FLOAT64", 0.0)
        return ("FLOAT64", float(value))
    if dtype == "VARCHAR":
        return ("VARCHAR", value)
    raise InvalidPlanError("UNKNOWN_TYPE", f"Unsupported column type: {dtype}")


def _canonical_row_key(schema: Schema, row: Sequence[Any]) -> Tuple[Tuple[Any, ...], ...]:
    return tuple(_canonical_value_key(col, row[idx]) for idx, col in enumerate(schema.columns))


def _infer_literal_col(expr: Dict[str, Any]) -> Tuple[ColumnDef, Any]:
    val = expr["lit"]
    if "type" in expr and expr["type"] is not None:
        dtype = str(expr["type"]).upper()
        if dtype not in VALID_TYPES:
            raise InvalidPlanError("UNKNOWN_TYPE", f"Unsupported literal type: {dtype}")
        col = ColumnDef("<lit>", dtype, expr.get("scale"), expr.get("precision"))
        return col, _coerce_value(val, col)
    if val is None:
        return ColumnDef("<lit>", "NULL"), None
    if isinstance(val, bool):
        return ColumnDef("<lit>", "BOOL"), val
    if isinstance(val, int):
        return ColumnDef("<lit>", "INT64"), _check_int64_bounds(val, context="Literal INT64")
    if isinstance(val, Decimal):
        return ColumnDef("<lit>", "DECIMAL"), _normalize_decimal(val)
    if isinstance(val, float):
        return ColumnDef("<lit>", "FLOAT64"), _canonical_float(val)
    if isinstance(val, str):
        return ColumnDef("<lit>", "VARCHAR"), val
    raise TypeAlignmentError("TYPE_MISMATCH", f"Unsupported literal value type: {type(val).__name__}")


def _serialize_value(v: Any) -> Any:
    if isinstance(v, Decimal):
        return format(v, "f")
    if isinstance(v, float) and v == 0.0:
        return 0.0
    return v


def _serialize_row(row: Sequence[Any]) -> List[Any]:
    return [_serialize_value(v) for v in row]


def _sanitize_json_nonfinite(obj: Any) -> Any:
    if isinstance(obj, float):
        if math.isnan(obj):
            return "NaN"
        if math.isinf(obj):
            return "Infinity" if obj > 0 else "-Infinity"
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, list):
        return [_sanitize_json_nonfinite(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _sanitize_json_nonfinite(v) for k, v in obj.items()}
    return obj


# ---------------------------------------------------------------------------
# Vectorized Pull-Based Operators
# ---------------------------------------------------------------------------

class Operator:
    """Base pull-based vectorized batch operator."""

    def __init__(self) -> None:
        self._ctx: Optional[ExecutionContext] = None
        self._schema: Optional[Schema] = None
        self._is_open = False

    @property
    def output_schema(self) -> Schema:
        if not self._is_open or self._schema is None:
            raise InvalidPlanError("OPERATOR_NOT_OPEN", "Operator schema unavailable before open()")
        return self._schema

    def _require_open(self) -> Tuple[ExecutionContext, Schema]:
        if not self._is_open or self._ctx is None or self._schema is None:
            raise InvalidPlanError("OPERATOR_NOT_OPEN", f"{self.__class__.__name__} is not open")
        return self._ctx, self._schema

    def open(self, ctx: ExecutionContext) -> None:
        self._ctx = ctx
        self._is_open = True

    def next_batch(self) -> Optional[DataBatch]:
        raise NotImplementedError

    def close(self) -> None:
        self._is_open = False
        self._schema = None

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
        self._rows: List[List[Any]] = []
        self._cursor = 0

    def open(self, ctx: ExecutionContext) -> None:
        self.close()
        self._ctx = ctx
        try:
            if self.table not in ctx.tables:
                raise SchemaMismatchError("MISSING_TABLE", f"Table not found: {self.table}")
            tbl = ctx.tables[self.table]
            if not isinstance(tbl, dict) or "schema" not in tbl:
                raise InvalidPlanError("INVALID_TABLE", f"Invalid table definition for {self.table!r}")
            schema = Schema.from_list(tbl["schema"])
            if not schema.columns:
                raise InvalidPlanError("EMPTY_SCHEMA", f"Table {self.table!r} must have at least one column")
            raw_rows = tbl.get("rows", [])
            validated_rows: List[List[Any]] = []
            ncols = len(schema.columns)
            for row_idx, raw_row in enumerate(raw_rows):
                if len(raw_row) != ncols:
                    raise SchemaMismatchError(
                        "ROW_ARITY_MISMATCH",
                        f"Table {self.table!r} row {row_idx} has {len(raw_row)} values, expected {ncols}",
                    )
                validated_rows.append([_coerce_value(raw_row[c], schema.columns[c]) for c in range(ncols)])
            self._schema = schema
            self._rows = validated_rows
            self._cursor = 0
            self._is_open = True
        except Exception:
            self.close()
            raise

    def next_batch(self) -> Optional[DataBatch]:
        ctx, schema = self._require_open()
        if self._cursor >= len(self._rows):
            return None
        end = min(self._cursor + ctx.batch_size, len(self._rows))
        chunk = self._rows[self._cursor:end]
        self._cursor = end
        return DataBatch.from_rows(schema, chunk)

    def close(self) -> None:
        self._rows = []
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
        self.close()
        self._ctx = ctx
        try:
            if not self.columns:
                raise InvalidPlanError("EMPTY_PROJECTION", "Project columns must be non-empty")
            if self.aliases is not None and len(self.aliases) != len(self.columns):
                raise InvalidPlanError("ALIAS_MISMATCH", "aliases length must match columns length")
            self.child.open(ctx)
            in_s = self.child.output_schema
            self._indices = [in_s.column_index(name) for name in self.columns]
            self._schema = Schema(tuple(
                ColumnDef(
                    self.aliases[p] if self.aliases else in_s.columns[i].name,
                    in_s.columns[i].dtype,
                    in_s.columns[i].scale,
                    in_s.columns[i].precision,
                )
                for p, i in enumerate(self._indices)
            ))
            self._is_open = True
        except Exception:
            self.close()
            raise

    def next_batch(self) -> Optional[DataBatch]:
        _, schema = self._require_open()
        batch = self.child.next_batch()
        if batch is None:
            return None
        cols = [
            ColumnVector(
                schema.columns[p].dtype,
                list(batch.columns[i].values),
                schema.columns[p].scale,
                schema.columns[p].precision,
            )
            for p, i in enumerate(self._indices)
        ]
        return DataBatch(schema=schema, columns=cols)

    def close(self) -> None:
        self._indices = []
        self.child.close()
        super().close()


class FilterOperator(Operator):
    """Vectorized filter implementing strict Kleene 3-valued logic and safe type alignment."""

    def __init__(self, child: Operator, predicate: Dict[str, Any]) -> None:
        super().__init__()
        self.child = child
        self.predicate = predicate
        self._compiled_pred: Optional[Callable[[Sequence[Any]], Optional[bool]]] = None

    def open(self, ctx: ExecutionContext) -> None:
        self.close()
        self._ctx = ctx
        try:
            self.child.open(ctx)
            schema = self.child.output_schema
            self._compiled_pred = self._compile_pred(self.predicate, schema)
            self._schema = schema
            self._is_open = True
        except Exception:
            self.close()
            raise

    def _compile_operand(self, expr: Dict[str, Any], schema: Schema) -> Tuple[ColumnDef, Callable[[Sequence[Any]], Any]]:
        if not isinstance(expr, dict):
            raise InvalidPlanError("INVALID_OPERAND", f"Operand must be a dict, got {expr!r}")
        if "col" in expr:
            idx = schema.column_index(str(expr["col"]))
            col_def = schema.columns[idx]
            return col_def, (lambda row, i=idx: row[i])
        if "lit" in expr:
            col_def, coerced_val = _infer_literal_col(expr)
            return col_def, (lambda _row, v=coerced_val: v)
        raise InvalidPlanError("INVALID_OPERAND", f"Unsupported operand: {expr!r}")

    def _compile_pred(self, expr: Dict[str, Any], schema: Schema) -> Callable[[Sequence[Any]], Optional[bool]]:
        if not isinstance(expr, dict):
            raise InvalidPlanError("INVALID_PREDICATE", f"Predicate must be a dict, got {expr!r}")

        # Leaf boolean column or boolean literal
        if "op" not in expr:
            if "col" in expr:
                idx = schema.column_index(str(expr["col"]))
                col_def = schema.columns[idx]
                if col_def.dtype not in ("BOOL", "NULL", "UNKNOWN"):
                    raise TypeAlignmentError(
                        "NON_BOOLEAN_PREDICATE",
                        f"Column {col_def.name!r} of type {col_def.dtype} cannot be used as a boolean predicate",
                    )
                return lambda row, i=idx: row[i]
            if "lit" in expr:
                col_def, val = _infer_literal_col(expr)
                if col_def.dtype not in ("BOOL", "NULL", "UNKNOWN"):
                    raise TypeAlignmentError(
                        "NON_BOOLEAN_PREDICATE",
                        f"Literal of type {col_def.dtype} cannot be used as a boolean predicate",
                    )
                return lambda _row, v=val: v
            raise InvalidPlanError("INVALID_PREDICATE", f"Predicate missing 'op': {expr!r}")

        op = str(expr["op"]).upper()

        if op == "AND":
            args = expr.get("args")
            if not isinstance(args, list):
                raise InvalidPlanError("INVALID_PREDICATE", "AND predicate requires list 'args'")
            compiled_args = [self._compile_pred(a, schema) for a in args]

            def eval_and(row: Sequence[Any], fns=compiled_args) -> Optional[bool]:
                saw_unknown = False
                for fn in fns:
                    res = fn(row)
                    if res is False:
                        return False
                    if res is None:
                        saw_unknown = True
                return None if saw_unknown else True

            return eval_and

        if op == "OR":
            args = expr.get("args")
            if not isinstance(args, list):
                raise InvalidPlanError("INVALID_PREDICATE", "OR predicate requires list 'args'")
            compiled_args = [self._compile_pred(a, schema) for a in args]

            def eval_or(row: Sequence[Any], fns=compiled_args) -> Optional[bool]:
                saw_unknown = False
                for fn in fns:
                    res = fn(row)
                    if res is True:
                        return True
                    if res is None:
                        saw_unknown = True
                return None if saw_unknown else False

            return eval_or

        if op == "NOT":
            if "arg" not in expr:
                raise InvalidPlanError("INVALID_PREDICATE", "NOT predicate requires 'arg'")
            inner = self._compile_pred(expr["arg"], schema)

            def eval_not(row: Sequence[Any], fn=inner) -> Optional[bool]:
                res = fn(row)
                return None if res is None else (not res)

            return eval_not

        if op in _NULL_CHECK_OPS:
            target_expr = expr["arg"] if "arg" in expr else expr.get("left")
            if target_expr is None:
                raise InvalidPlanError("INVALID_PREDICATE", f"{op} predicate requires 'arg'")
            _, eval_op = self._compile_operand(target_expr, schema)
            want_null = op in ("IS_NULL", "IS NULL")
            return lambda row, fn=eval_op, wn=want_null: (fn(row) is None) if wn else (fn(row) is not None)

        if op in _DISTINCT_OPS:
            if "left" not in expr or "right" not in expr:
                raise InvalidPlanError("INVALID_PREDICATE", f"{op} predicate requires 'left' and 'right'")
            lcol, leval = self._compile_operand(expr["left"], schema)
            rcol, reval = self._compile_operand(expr["right"], schema)
            aligned = _align_column_defs(lcol, rcol, out_name="<cmp>")
            negate = op in ("IS_DISTINCT_FROM", "IS DISTINCT FROM")

            def eval_distinct(row: Sequence[Any], lf=leval, rf=reval, ac=aligned, neg=negate) -> bool:
                lv = _coerce_value(lf(row), ac)
                rv = _coerce_value(rf(row), ac)
                eq = _canonical_value_key(ac, lv) == _canonical_value_key(ac, rv)
                return (not eq) if neg else eq

            return eval_distinct

        if op in _COMPARISON_OPS:
            if "left" not in expr or "right" not in expr:
                raise InvalidPlanError("INVALID_PREDICATE", f"{op} predicate requires 'left' and 'right'")
            lcol, leval = self._compile_operand(expr["left"], schema)
            rcol, reval = self._compile_operand(expr["right"], schema)
            aligned = _align_column_defs(lcol, rcol, out_name="<cmp>")
            norm_op = "!=" if op == "<>" else op

            def eval_cmp(row: Sequence[Any], lf=leval, rf=reval, ac=aligned, cop=norm_op) -> Optional[bool]:
                lv = _coerce_value(lf(row), ac)
                rv = _coerce_value(rf(row), ac)
                if lv is None or rv is None:
                    return None
                if cop == "=":
                    return bool(lv == rv)
                if cop == "!=":
                    return bool(lv != rv)
                if cop == "<":
                    return bool(lv < rv)
                if cop == "<=":
                    return bool(lv <= rv)
                if cop == ">":
                    return bool(lv > rv)
                return bool(lv >= rv)

            return eval_cmp

        raise InvalidPlanError("UNKNOWN_PREDICATE_OP", f"Unsupported FilterOperator predicate op={op!r}")

    def next_batch(self) -> Optional[DataBatch]:
        _, schema = self._require_open()
        assert self._compiled_pred is not None
        pred = self._compiled_pred
        while True:
            batch = self.child.next_batch()
            if batch is None:
                return None
            kept = [row for row in batch.to_rows() if pred(row) is True]
            if kept:
                return DataBatch.from_rows(schema, kept)

    def close(self) -> None:
        self._compiled_pred = None
        self.child.close()
        super().close()


class DistinctOperator(Operator):
    """Cross-batch distinct using canonical type-tagged NULL/NaN-safe keys."""

    def __init__(self, child: Operator) -> None:
        super().__init__()
        self.child = child
        self._seen: Set[Tuple[Tuple[Any, ...], ...]] = set()
        self._out_buf: List[List[Any]] = []
        self._child_done = False

    def open(self, ctx: ExecutionContext) -> None:
        self.close()
        self._ctx = ctx
        try:
            self.child.open(ctx)
            self._schema = self.child.output_schema
            self._seen = set()
            self._out_buf = []
            self._child_done = False
            self._is_open = True
        except Exception:
            self.close()
            raise

    def next_batch(self) -> Optional[DataBatch]:
        ctx, schema = self._require_open()
        bsize = ctx.batch_size
        while len(self._out_buf) < bsize and not self._child_done:
            batch = self.child.next_batch()
            if batch is None:
                self._child_done = True
                break
            for row in batch.to_rows():
                key = _canonical_row_key(schema, row)
                if key not in self._seen:
                    self._seen.add(key)
                    self._out_buf.append(row)
        if not self._out_buf:
            return None
        chunk = self._out_buf[:bsize]
        self._out_buf = self._out_buf[bsize:]
        return DataBatch.from_rows(schema, chunk)

    def close(self) -> None:
        self._seen.clear()
        self._out_buf.clear()
        self._child_done = False
        self.child.close()
        super().close()


class _SetOperator(Operator):
    """Shared base for aligned binary set/bag operators (UNION, INTERSECT, EXCEPT)."""

    def __init__(self, left: Operator, right: Operator, all_rows: bool = False) -> None:
        super().__init__()
        self.left = left
        self.right = right
        self.all_rows = bool(all_rows)
        self._out_buf: List[List[Any]] = []
        self._left_done = False

    def open(self, ctx: ExecutionContext) -> None:
        self.close()
        self._ctx = ctx
        try:
            self.left.open(ctx)
            self.right.open(ctx)
            self._schema = _align_schemas(self.left.output_schema, self.right.output_schema)
            self._out_buf = []
            self._left_done = False
            self._reset_state()
            self._is_open = True
        except Exception:
            self.close()
            raise

    def _reset_state(self) -> None:
        pass

    def _coerce_row(self, schema: Schema, row: Sequence[Any]) -> List[Any]:
        return [_coerce_value(row[i], schema.columns[i]) for i in range(len(schema.columns))]

    def _flush_batch(self, schema: Schema, bsize: int) -> Optional[DataBatch]:
        if not self._out_buf:
            return None
        chunk = self._out_buf[:bsize]
        self._out_buf = self._out_buf[bsize:]
        return DataBatch.from_rows(schema, chunk)

    def close(self) -> None:
        self._out_buf.clear()
        self._left_done = False
        self._reset_state()
        self.left.close()
        self.right.close()
        super().close()


class UnionOperator(_SetOperator):
    """Aligned UNION and UNION ALL with canonical NULL/NaN-safe deduplication."""

    def __init__(self, left: Operator, right: Operator, all_rows: bool = False) -> None:
        self._reading_right = False
        self._right_done = False
        self._seen: Set[Tuple[Tuple[Any, ...], ...]] = set()
        super().__init__(left, right, all_rows)

    def _reset_state(self) -> None:
        self._reading_right = False
        self._right_done = False
        self._seen.clear()

    def next_batch(self) -> Optional[DataBatch]:
        ctx, schema = self._require_open()
        bsize = ctx.batch_size
        while len(self._out_buf) < bsize and not self._right_done:
            if not self._reading_right:
                batch = self.left.next_batch()
                if batch is None:
                    self._reading_right = True
                    continue
            else:
                batch = self.right.next_batch()
                if batch is None:
                    self._right_done = True
                    break
            for raw_row in batch.to_rows():
                row = self._coerce_row(schema, raw_row)
                if self.all_rows:
                    self._out_buf.append(row)
                else:
                    key = _canonical_row_key(schema, row)
                    if key not in self._seen:
                        self._seen.add(key)
                        self._out_buf.append(row)
        return self._flush_batch(schema, bsize)


class IntersectOperator(_SetOperator):
    """Aligned INTERSECT (distinct) and INTERSECT ALL (min multiplicity)."""

    def __init__(self, left: Operator, right: Operator, all_rows: bool = False) -> None:
        self._built = False
        self._right_keys: Set[Tuple[Tuple[Any, ...], ...]] = set()
        self._emitted: Set[Tuple[Tuple[Any, ...], ...]] = set()
        self._right_counts: Dict[Tuple[Tuple[Any, ...], ...], int] = {}
        super().__init__(left, right, all_rows)

    def _reset_state(self) -> None:
        self._built = False
        self._right_keys.clear()
        self._emitted.clear()
        self._right_counts.clear()

    def _build_right(self, schema: Schema) -> None:
        while True:
            batch = self.right.next_batch()
            if batch is None:
                break
            for raw_row in batch.to_rows():
                row = self._coerce_row(schema, raw_row)
                key = _canonical_row_key(schema, row)
                if self.all_rows:
                    self._right_counts[key] = self._right_counts.get(key, 0) + 1
                else:
                    self._right_keys.add(key)
        self._built = True

    def next_batch(self) -> Optional[DataBatch]:
        ctx, schema = self._require_open()
        if not self._built:
            self._build_right(schema)
        bsize = ctx.batch_size
        while len(self._out_buf) < bsize and not self._left_done:
            batch = self.left.next_batch()
            if batch is None:
                self._left_done = True
                break
            for raw_row in batch.to_rows():
                row = self._coerce_row(schema, raw_row)
                key = _canonical_row_key(schema, row)
                if self.all_rows:
                    remaining = self._right_counts.get(key, 0)
                    if remaining > 0:
                        if remaining == 1:
                            del self._right_counts[key]
                        else:
                            self._right_counts[key] = remaining - 1
                        self._out_buf.append(row)
                else:
                    if key in self._right_keys and key not in self._emitted:
                        self._emitted.add(key)
                        self._out_buf.append(row)
        return self._flush_batch(schema, bsize)


class ExceptOperator(_SetOperator):
    """Aligned EXCEPT (distinct) and EXCEPT ALL (max(0, left - right) multiplicity)."""

    def __init__(self, left: Operator, right: Operator, all_rows: bool = False) -> None:
        self._built = False
        self._right_keys: Set[Tuple[Tuple[Any, ...], ...]] = set()
        self._emitted: Set[Tuple[Tuple[Any, ...], ...]] = set()
        self._right_counts: Dict[Tuple[Tuple[Any, ...], ...], int] = {}
        super().__init__(left, right, all_rows)

    def _reset_state(self) -> None:
        self._built = False
        self._right_keys.clear()
        self._emitted.clear()
        self._right_counts.clear()

    def _build_right(self, schema: Schema) -> None:
        while True:
            batch = self.right.next_batch()
            if batch is None:
                break
            for raw_row in batch.to_rows():
                row = self._coerce_row(schema, raw_row)
                key = _canonical_row_key(schema, row)
                if self.all_rows:
                    self._right_counts[key] = self._right_counts.get(key, 0) + 1
                else:
                    self._right_keys.add(key)
        self._built = True

    def next_batch(self) -> Optional[DataBatch]:
        ctx, schema = self._require_open()
        if not self._built:
            self._build_right(schema)
        bsize = ctx.batch_size
        while len(self._out_buf) < bsize and not self._left_done:
            batch = self.left.next_batch()
            if batch is None:
                self._left_done = True
                break
            for raw_row in batch.to_rows():
                row = self._coerce_row(schema, raw_row)
                key = _canonical_row_key(schema, row)
                if self.all_rows:
                    remaining = self._right_counts.get(key, 0)
                    if remaining > 0:
                        if remaining == 1:
                            del self._right_counts[key]
                        else:
                            self._right_counts[key] = remaining - 1
                    else:
                        self._out_buf.append(row)
                else:
                    if key not in self._right_keys and key not in self._emitted:
                        self._emitted.add(key)
                        self._out_buf.append(row)
        return self._flush_batch(schema, bsize)


@dataclass
class _AggSpec:
    fn: str
    col_idx: Optional[int]
    col_def: Optional[ColumnDef]
    out_def: ColumnDef


class _AggState:
    __slots__ = (
        "count",
        "seen",
        "int_sum",
        "dec_int",
        "dec_scale",
        "float_vals",
        "has_pos_inf",
        "has_neg_inf",
        "has_nan",
        "has_non_null",
    )

    def __init__(self, spec: _AggSpec) -> None:
        self.count = 0
        self.seen: Optional[Set[Tuple[Any, ...]]] = set() if spec.fn == "COUNT_DISTINCT" else None
        self.int_sum = 0
        self.dec_int = 0
        self.dec_scale = (spec.col_def.scale or 0) if (spec.col_def is not None and spec.col_def.dtype == "DECIMAL") else 0
        self.float_vals: Optional[List[float]] = [] if (
            spec.fn == "SUM" and spec.col_def is not None and spec.col_def.dtype == "FLOAT64"
        ) else None
        self.has_pos_inf = False
        self.has_neg_inf = False
        self.has_nan = False
        self.has_non_null = False

    def update(self, spec: _AggSpec, value: Any) -> None:
        fn = spec.fn
        if fn == "COUNT_STAR":
            self.count += 1
            return
        if value is None:
            return
        if fn == "COUNT":
            self.count += 1
            return
        if fn == "COUNT_DISTINCT":
            assert spec.col_def is not None and self.seen is not None
            self.seen.add(_canonical_value_key(spec.col_def, value))
            return
        # SUM
        assert spec.col_def is not None
        self.has_non_null = True
        dtype = spec.col_def.dtype
        if dtype == "INT64":
            self.int_sum += value
        elif dtype == "DECIMAL":
            v_int, v_scale = _decimal_to_int_and_scale(value)
            if v_scale > self.dec_scale:
                self.dec_int *= 10 ** (v_scale - self.dec_scale)
                self.dec_scale = v_scale
            elif self.dec_scale > v_scale:
                v_int *= 10 ** (self.dec_scale - v_scale)
            self.dec_int += v_int
        elif dtype == "FLOAT64":
            if math.isnan(value):
                self.has_nan = True
            elif math.isinf(value):
                if value > 0:
                    self.has_pos_inf = True
                else:
                    self.has_neg_inf = True
            else:
                assert self.float_vals is not None
                self.float_vals.append(value)

    def finalize(self, spec: _AggSpec) -> Any:
        fn = spec.fn
        if fn in ("COUNT_STAR", "COUNT"):
            return _check_int64_bounds(self.count, context=fn)
        if fn == "COUNT_DISTINCT":
            assert self.seen is not None
            return _check_int64_bounds(len(self.seen), context=fn)
        # SUM
        assert spec.col_def is not None
        dtype = spec.col_def.dtype
        if not self.has_non_null or dtype in ("NULL", "UNKNOWN"):
            return None
        if dtype == "INT64":
            return _check_int64_bounds(self.int_sum, context=f"SUM({spec.col_def.name})")
        if dtype == "DECIMAL":
            return _normalize_decimal(_int_and_scale_to_decimal(self.dec_int, self.dec_scale), scale=spec.col_def.scale)
        if dtype == "FLOAT64":
            if self.has_nan or (self.has_pos_inf and self.has_neg_inf):
                return float("nan")
            if self.has_pos_inf:
                return float("inf")
            if self.has_neg_inf:
                return float("-inf")
            assert self.float_vals is not None
            try:
                total = math.fsum(self.float_vals)
            except OverflowError:
                exact = sum((Fraction(v) for v in self.float_vals), Fraction(0))
                try:
                    total = float(exact)
                except OverflowError:
                    return float("inf") if exact > 0 else float("-inf")
            return _canonical_float(total)
        raise TypeAlignmentError("INVALID_AGG_TYPE", f"SUM is not supported for type {dtype}")


class GroupByOperator(Operator):
    """Hash GroupBy supporting COUNT_STAR, COUNT, COUNT_DISTINCT, and exact order-independent SUM."""

    def __init__(self, child: Operator, group_by: Sequence[str], aggregates: Sequence[Dict[str, Any]]) -> None:
        super().__init__()
        self.child = child
        self.group_by = list(group_by)
        self.aggregates = list(aggregates)
        self._group_indices: List[int] = []
        self._group_defs: List[ColumnDef] = []
        self._agg_specs: List[_AggSpec] = []
        self._result_rows: List[List[Any]] = []
        self._cursor = 0
        self._materialized = False

    def _compile_agg(self, agg: Dict[str, Any], in_schema: Schema) -> _AggSpec:
        if not isinstance(agg, dict):
            raise InvalidPlanError("INVALID_AGGREGATE", f"Aggregate spec must be a dict, got {agg!r}")
        raw_fn = agg.get("fn") if "fn" in agg else (agg.get("func") if "func" in agg else agg.get("op"))
        if not raw_fn:
            raise InvalidPlanError("INVALID_AGGREGATE", f"Aggregate spec missing 'fn': {agg!r}")
        fn = str(raw_fn).upper()
        if fn == "COUNT(*)":
            fn = "COUNT_STAR"
        col_name = agg.get("col") if "col" in agg else agg.get("column")
        if fn == "COUNT" and agg.get("distinct", False):
            fn = "COUNT_DISTINCT"
        if fn == "COUNT" and (col_name is None or col_name == "*"):
            fn = "COUNT_STAR"

        alias = agg.get("alias") or agg.get("as") or agg.get("name")
        if fn == "COUNT_STAR":
            out_name = str(alias) if alias is not None else "count_star"
            return _AggSpec(fn="COUNT_STAR", col_idx=None, col_def=None, out_def=ColumnDef(out_name, "INT64"))

        if fn not in ("COUNT", "COUNT_DISTINCT", "SUM"):
            raise InvalidPlanError("UNKNOWN_AGGREGATE", f"Unsupported aggregate function: {raw_fn!r}")
        if col_name is None:
            raise InvalidPlanError("INVALID_AGGREGATE", f"Aggregate {fn} requires 'col'")
        col_idx = in_schema.column_index(str(col_name))
        col_def = in_schema.columns[col_idx]
        out_name = str(alias) if alias is not None else f"{fn.lower()}_{col_def.name}"

        if fn in ("COUNT", "COUNT_DISTINCT"):
            return _AggSpec(fn=fn, col_idx=col_idx, col_def=col_def, out_def=ColumnDef(out_name, "INT64"))

        # SUM
        if col_def.dtype == "INT64":
            out_def = ColumnDef(out_name, "INT64")
        elif col_def.dtype == "DECIMAL":
            out_def = ColumnDef(out_name, "DECIMAL", scale=col_def.scale, precision=None)
        elif col_def.dtype == "FLOAT64":
            out_def = ColumnDef(out_name, "FLOAT64")
        elif col_def.dtype in ("NULL", "UNKNOWN"):
            out_def = ColumnDef(out_name, "UNKNOWN")
        else:
            raise TypeAlignmentError(
                "INVALID_AGG_TYPE",
                f"SUM is not supported for column {col_def.name!r} of type {col_def.dtype}",
                {"column": col_def.name, "type": col_def.dtype},
            )
        return _AggSpec(fn="SUM", col_idx=col_idx, col_def=col_def, out_def=out_def)

    def open(self, ctx: ExecutionContext) -> None:
        self.close()
        self._ctx = ctx
        try:
            if not self.group_by and not self.aggregates:
                raise InvalidPlanError("EMPTY_GROUP_BY", "GroupBy requires at least one group_by column or aggregate")
            self.child.open(ctx)
            in_schema = self.child.output_schema
            self._group_indices = [in_schema.column_index(name) for name in self.group_by]
            self._group_defs = [in_schema.columns[idx] for idx in self._group_indices]
            self._agg_specs = [self._compile_agg(agg, in_schema) for agg in self.aggregates]
            self._schema = Schema(tuple(self._group_defs + [s.out_def for s in self._agg_specs]))
            self._result_rows = []
            self._cursor = 0
            self._materialized = False
            self._is_open = True
        except Exception:
            self.close()
            raise

    def _materialize(self) -> None:
        groups: Dict[Tuple[Tuple[Any, ...], ...], Tuple[List[Any], List[_AggState]]] = {}
        while True:
            batch = self.child.next_batch()
            if batch is None:
                break
            for row in batch.to_rows():
                key = tuple(
                    _canonical_value_key(col_def, row[idx])
                    for col_def, idx in zip(self._group_defs, self._group_indices)
                )
                entry = groups.get(key)
                if entry is None:
                    key_vals = [row[idx] for idx in self._group_indices]
                    states = [_AggState(spec) for spec in self._agg_specs]
                    entry = (key_vals, states)
                    groups[key] = entry
                states = entry[1]
                for spec, state in zip(self._agg_specs, states):
                    val = None if spec.col_idx is None else row[spec.col_idx]
                    state.update(spec, val)

        results: List[List[Any]] = []
        if not groups and not self._group_indices:
            # Global aggregation on empty input yields exactly one row.
            states = [_AggState(spec) for spec in self._agg_specs]
            results.append([state.finalize(spec) for spec, state in zip(self._agg_specs, states)])
        else:
            for key_vals, states in groups.values():
                results.append(key_vals + [state.finalize(spec) for spec, state in zip(self._agg_specs, states)])
        self._result_rows = results
        self._cursor = 0
        self._materialized = True

    def next_batch(self) -> Optional[DataBatch]:
        ctx, schema = self._require_open()
        if not self._materialized:
            self._materialize()
        if self._cursor >= len(self._result_rows):
            return None
        end = min(self._cursor + ctx.batch_size, len(self._result_rows))
        chunk = self._result_rows[self._cursor:end]
        self._cursor = end
        return DataBatch.from_rows(schema, chunk)

    def close(self) -> None:
        self._group_indices = []
        self._group_defs = []
        self._agg_specs = []
        self._result_rows = []
        self._cursor = 0
        self._materialized = False
        self.child.close()
        super().close()


# ---------------------------------------------------------------------------
# Plan Builder, Runner, and CLI
# ---------------------------------------------------------------------------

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


def _execute_run(
    op: Operator,
    ctx: ExecutionContext,
    use_reopen: bool,
    max_batches: Optional[int] = None,
    close_after: bool = True,
) -> Dict[str, Any]:
    if use_reopen:
        op.reopen(ctx)
    else:
        op.open(ctx)
    schema_list = op.output_schema.to_list()
    rows: List[List[Any]] = []
    batch_sizes: List[int] = []
    while max_batches is None or len(batch_sizes) < max_batches:
        batch = op.next_batch()
        if batch is None:
            break
        batch_rows = batch.to_rows()
        batch_sizes.append(len(batch_rows))
        rows.extend(_serialize_row(r) for r in batch_rows)
    if close_after:
        op.close()
    return {
        "schema": schema_list,
        "rows": rows,
        "batch_count": len(batch_sizes),
        "batch_sizes": batch_sizes,
    }


def run(workload: Dict[str, Any]) -> Dict[str, Any]:
    op: Optional[Operator] = None
    try:
        if not isinstance(workload, dict) or "plan" not in workload:
            raise InvalidPlanError("INVALID_WORKLOAD", "Workload must be a dict with 'plan'")
        op = build_operator(workload["plan"])
        if "runs" in workload:
            runs_spec = workload["runs"]
            if not isinstance(runs_spec, list):
                raise InvalidPlanError("INVALID_RUNS", "'runs' must be a list")
            base_tables = workload.get("tables", {})
            base_batch_size = workload.get("batch_size", 64)
            results: List[Dict[str, Any]] = []
            opened_once = False
            for run_spec in runs_spec:
                if not isinstance(run_spec, dict):
                    raise InvalidPlanError("INVALID_RUN", "Each entry in 'runs' must be a dict")
                max_batches = run_spec.get("max_batches")
                if max_batches is not None and (
                    not isinstance(max_batches, int) or isinstance(max_batches, bool) or max_batches < 0
                ):
                    raise InvalidPlanError("INVALID_MAX_BATCHES", f"max_batches must be a non-negative int, got {max_batches!r}")
                ctx = ExecutionContext(
                    tables=run_spec.get("tables", base_tables),
                    batch_size=run_spec.get("batch_size", base_batch_size),
                )
                close_after = bool(run_spec.get("close", max_batches is None))
                res = _execute_run(op, ctx, use_reopen=opened_once, max_batches=max_batches, close_after=close_after)
                opened_once = True
                results.append(res)
            op.close()
            return {"status": "ok", "runs": results}

        ctx = ExecutionContext(tables=workload.get("tables", {}), batch_size=workload.get("batch_size", 64))
        res = _execute_run(op, ctx, use_reopen=False, max_batches=None, close_after=True)
        return {"status": "ok", **res}
    except QueryError as err:
        if op is not None:
            op.close()
        return {"status": "error", "error": err.to_dict()}


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        sys.stderr.write("Usage: python3 engine.py <workload.json>\n")
        return 2
    with open(args[0], "r", encoding="utf-8") as fh:
        payload = _sanitize_json_nonfinite(run(json.load(fh)))
        sys.stdout.write(json.dumps(payload, allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
