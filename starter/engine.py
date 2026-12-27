from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1
VALID_TYPES = ("INT64", "DECIMAL", "FLOAT64", "VARCHAR", "BOOL", "NULL", "UNKNOWN")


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
        cols = [ColumnVector(c.dtype, [r[i] for r in rows], c.scale, c.precision) for i, c in enumerate(schema.columns)]
        return cls(schema=schema, columns=cols)


@dataclass
class ExecutionContext:
    tables: Dict[str, Dict[str, Any]]
    batch_size: int = 64

    def __post_init__(self) -> None:
        if not isinstance(self.batch_size, int) or isinstance(self.batch_size, bool) or self.batch_size <= 0:
            raise InvalidPlanError("INVALID_BATCH_SIZE", f"batch_size must be a positive int, got {self.batch_size!r}")


class Operator:
    """Base pull-based vectorized batch operator."""

    def __init__(self) -> None:
        self._ctx: Optional[ExecutionContext] = None
        self._schema: Optional[Schema] = None
        self._is_open = False

    @property
    def output_schema(self) -> Schema:
        if self._schema is None:
            raise InvalidPlanError("OPERATOR_NOT_OPEN", "Operator schema unavailable before open()")
        return self._schema

    def open(self, ctx: ExecutionContext) -> None:
        self._ctx, self._is_open = ctx, True

    def next_batch(self) -> Optional[DataBatch]:
        raise NotImplementedError

    def close(self) -> None:
        self._is_open = False

    def reopen(self, ctx: Optional[ExecutionContext] = None) -> None:
        # TODO: Cleanly reset operator and child state before reopening.
        target = ctx if ctx is not None else self._ctx
        if target is None:
            raise InvalidPlanError("REOPEN_WITHOUT_CONTEXT", "Cannot reopen operator without ExecutionContext")
        self.open(target)


class ScanOperator(Operator):
    def __init__(self, table: str) -> None:
        super().__init__()
        self.table, self._rows, self._cursor = table, [], 0

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        if self.table not in ctx.tables:
            raise SchemaMismatchError("MISSING_TABLE", f"Table not found: {self.table}")
        tbl = ctx.tables[self.table]
        self._schema = Schema.from_list(tbl["schema"])
        self._rows, self._cursor = [list(r) for r in tbl.get("rows", [])], 0

    def next_batch(self) -> Optional[DataBatch]:
        assert self._ctx is not None and self._schema is not None
        if self._cursor >= len(self._rows):
            return None
        end = min(self._cursor + self._ctx.batch_size, len(self._rows))
        chunk = self._rows[self._cursor:end]
        self._cursor = end
        return DataBatch.from_rows(self._schema, chunk)

    def close(self) -> None:
        self._cursor = 0
        super().close()


class ProjectOperator(Operator):
    def __init__(self, child: Operator, columns: Sequence[str], aliases: Optional[Sequence[str]] = None) -> None:
        super().__init__()
        self.child, self.columns = child, list(columns)
        self.aliases = list(aliases) if aliases is not None else None
        self._indices: List[int] = []

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        self.child.open(ctx)
        in_s = self.child.output_schema
        if self.aliases is not None and len(self.aliases) != len(self.columns):
            raise InvalidPlanError("ALIAS_MISMATCH", "aliases length must match columns length")
        self._indices = [in_s.column_index(name) for name in self.columns]
        self._schema = Schema(tuple(
            ColumnDef(self.aliases[p] if self.aliases else in_s.columns[i].name, in_s.columns[i].dtype, in_s.columns[i].scale, in_s.columns[i].precision)
            for p, i in enumerate(self._indices)
        ))

    def next_batch(self) -> Optional[DataBatch]:
        assert self._schema is not None
        batch = self.child.next_batch()
        if batch is None:
            return None
        cols = [
            ColumnVector(self._schema.columns[p].dtype, list(batch.columns[i].values), self._schema.columns[p].scale, self._schema.columns[p].precision)
            for p, i in enumerate(self._indices)
        ]
        return DataBatch(schema=self._schema, columns=cols)

    def close(self) -> None:
        self.child.close()
        super().close()


class FilterOperator(Operator):
    """Starter filter: 2-valued homogeneous comparisons only (missing 3VL & coercion)."""

    def __init__(self, child: Operator, predicate: Dict[str, Any]) -> None:
        super().__init__()
        self.child, self.predicate = child, predicate

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        self.child.open(ctx)
        self._schema = self.child.output_schema

    def _eval_operand(self, expr: Dict[str, Any], schema: Schema, row: Sequence[Any]) -> Any:
        if "col" in expr:
            return row[schema.column_index(expr["col"])]
        if "lit" in expr:
            return expr["lit"]
        raise InvalidPlanError("INVALID_OPERAND", f"Unsupported operand: {expr!r}")

    def _eval_pred(self, expr: Dict[str, Any], schema: Schema, row: Sequence[Any]) -> bool:
        if "col" in expr and "op" not in expr:
            return bool(row[schema.column_index(expr["col"])])
        if "lit" in expr and "op" not in expr:
            return bool(expr["lit"])
        op = expr.get("op")
        if op == "AND":
            return all(self._eval_pred(a, schema, row) for a in expr["args"])
        if op == "OR":
            return any(self._eval_pred(a, schema, row) for a in expr["args"])
        if op == "NOT":
            return not self._eval_pred(expr["arg"], schema, row)
        if op in ("=", "!=", "<", "<=", ">", ">="):
            lv, rv = self._eval_operand(expr["left"], schema, row), self._eval_operand(expr["right"], schema, row)
            return bool({"=": lv == rv, "!=": lv != rv, "<": lv < rv, "<=": lv <= rv, ">": lv > rv, ">=": lv >= rv}[op])
        raise NotImplementedError(f"Starter FilterOperator does not implement op={op!r}")

    def next_batch(self) -> Optional[DataBatch]:
        assert self._schema is not None
        while True:
            batch = self.child.next_batch()
            if batch is None:
                return None
            kept = [row for row in batch.to_rows() if self._eval_pred(self.predicate, self._schema, row)]
            if kept:
                return DataBatch.from_rows(self._schema, kept)

    def close(self) -> None:
        self.child.close()
        super().close()


class DistinctOperator(Operator):
    """Starter distinct: naive tuple hash without canonical keys or reopen cleanup."""

    def __init__(self, child: Operator) -> None:
        super().__init__()
        self.child, self._seen = child, set()

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        self.child.open(ctx)
        self._schema = self.child.output_schema

    def next_batch(self) -> Optional[DataBatch]:
        assert self._schema is not None
        while True:
            batch = self.child.next_batch()
            if batch is None:
                return None
            out = [r for r in batch.to_rows() if (k := tuple(r)) not in self._seen and not self._seen.add(k)]
            if out:
                return DataBatch.from_rows(self._schema, out)

    def close(self) -> None:
        self.child.close()
        super().close()


class UnionOperator(Operator):
    """Starter union: homogeneous UNION ALL only (missing type alignment & UNION DISTINCT)."""

    def __init__(self, left: Operator, right: Operator, all_rows: bool = False) -> None:
        super().__init__()
        self.left, self.right, self.all_rows, self._reading_right = left, right, all_rows, False

    def open(self, ctx: ExecutionContext) -> None:
        super().open(ctx)
        if not self.all_rows:
            raise NotImplementedError("Starter UnionOperator only supports all=True")
        self.left.open(ctx)
        self.right.open(ctx)
        if [c.dtype for c in self.left.output_schema.columns] != [c.dtype for c in self.right.output_schema.columns]:
            raise NotImplementedError("Starter UnionOperator does not implement mixed-type alignment")
        self._schema, self._reading_right = self.left.output_schema, False

    def next_batch(self) -> Optional[DataBatch]:
        assert self._schema is not None
        if not self._reading_right:
            batch = self.left.next_batch()
            if batch is not None:
                return batch
            self._reading_right = True
        batch = self.right.next_batch()
        return None if batch is None else DataBatch.from_rows(self._schema, batch.to_rows())

    def close(self) -> None:
        self.left.close()
        self.right.close()
        super().close()


class IntersectOperator(Operator):
    def __init__(self, left: Operator, right: Operator, all_rows: bool = False) -> None:
        super().__init__()
        self.left, self.right, self.all_rows = left, right, all_rows

    def open(self, ctx: ExecutionContext) -> None:
        raise NotImplementedError("IntersectOperator not implemented in starter")


class ExceptOperator(Operator):
    def __init__(self, left: Operator, right: Operator, all_rows: bool = False) -> None:
        super().__init__()
        self.left, self.right, self.all_rows = left, right, all_rows

    def open(self, ctx: ExecutionContext) -> None:
        raise NotImplementedError("ExceptOperator not implemented in starter")


class GroupByOperator(Operator):
    def __init__(self, child: Operator, group_by: Sequence[str], aggregates: Sequence[Dict[str, Any]]) -> None:
        super().__init__()
        self.child, self.group_by, self.aggregates = child, list(group_by), list(aggregates)

    def open(self, ctx: ExecutionContext) -> None:
        raise NotImplementedError("GroupByOperator not implemented in starter")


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


def run(workload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        op = build_operator(workload["plan"])
        if "runs" in workload:
            raise NotImplementedError("Multi-run reopen lifecycle not implemented in starter")
        ctx = ExecutionContext(tables=workload.get("tables", {}), batch_size=workload.get("batch_size", 64))
        op.open(ctx)
        schema_list, rows, batch_sizes = op.output_schema.to_list(), [], []
        while (batch := op.next_batch()) is not None:
            batch_rows = batch.to_rows()
            batch_sizes.append(len(batch_rows))
            rows.extend([[format(v, "f") if isinstance(v, Decimal) else v for v in r] for r in batch_rows])
        op.close()
        return {"status": "ok", "schema": schema_list, "rows": rows, "batch_count": len(batch_sizes), "batch_sizes": batch_sizes}
    except QueryError as err:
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
