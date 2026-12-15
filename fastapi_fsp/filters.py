"""Filter engine with strategy pattern for operator handling."""

import re
import warnings
from datetime import date, datetime, time
from typing import Any, Callable, Dict, List, Optional

from dateutil.parser import parse
from fastapi import HTTPException, status
from sqlalchemy import (
    ColumnCollection,
    ColumnElement,
    Enum,
    Select,
    String,
    cast,
    func,
    literal,
    or_,
    text,
)
from sqlalchemy.sql.type_api import TypeDecorator
from sqlmodel import not_

from fastapi_fsp.models import Filter, FilterOperator, OrFilterGroup

# Type alias for filter strategy functions
FilterStrategyFn = Callable[[ColumnElement[Any], str, Optional[type]], Optional[Any]]


UNKNOWN_FIELD_WARNING = (
    "fastapi-fsp ignored an unknown {kind} field. In fastapi-fsp 1.0 unknown fields "
    "will be rejected with HTTP 400 by default. Set strict_mode=True to opt in now, "
    "or strict_mode=False to keep ignoring them and silence this warning."
)


def handle_unknown_field(
    strict_mode: Optional[bool],
    kind: str,
    field_name: str,
    available: Any,
) -> None:
    """
    React to a field name that matches no column.

    ``strict_mode=True`` raises HTTP 400. ``None`` (not configured) skips the field
    and emits a ``FutureWarning``, because the default becomes strict in 1.0.
    ``False`` skips the field silently.

    The warning text never contains the field name: it comes from the client, and
    Python's warning registry keeps one entry per distinct message.
    """
    if strict_mode:
        label = "sort field" if kind == "sort" else "field"
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unknown {label} '{field_name}'. Available fields: {', '.join(sorted(available))}"
            ),
        )
    if strict_mode is None:
        warnings.warn(UNKNOWN_FIELD_WARNING.format(kind=kind), FutureWarning, stacklevel=2)


def _coerce_value(column: ColumnElement[Any], raw: str, pytype: Optional[type] = None) -> Any:
    """
    Coerce raw string value to column's Python type.

    Args:
        column: SQLAlchemy column element
        raw: Raw string value
        pytype: Optional pre-fetched python type (for performance)

    Returns:
        Any: Coerced value
    """
    if pytype is None:
        try:
            pytype = getattr(column.type, "python_type", None)
        except Exception:
            pytype = None
    if pytype is None or isinstance(raw, pytype):
        return raw
    if pytype is bool:
        val = raw.strip().lower()
        if val in {"true", "1", "t", "yes", "y"}:
            return True
        if val in {"false", "0", "f", "no", "n"}:
            return False
    if pytype is int:
        try:
            return int(raw)
        except ValueError:
            try:
                return int(float(raw))
            except ValueError:
                return raw
    if pytype is datetime:
        try:
            return datetime.fromisoformat(raw)
        except (ValueError, AttributeError):
            try:
                return parse(raw)
            except ValueError:
                return raw
    if pytype is date or pytype is time:
        try:
            return pytype.fromisoformat(raw)
        except ValueError:
            return raw
    try:
        return pytype(raw)
    except Exception:
        return raw


def _split_values(raw: str) -> List[str]:
    """
    Split comma-separated values.

    Args:
        raw: Raw string of comma-separated values

    Returns:
        List[str]: List of stripped values
    """
    return [item.strip() for item in raw.split(",")]


def _is_string_column(col: ColumnElement[Any]) -> bool:
    """
    Check if a column has a string type in the database.

    Non-string columns (integer, float, datetime, etc.) need to be cast
    to text before ILIKE/LIKE pattern matching can be applied.

    Handles SQLModel's AutoString (a TypeDecorator wrapping String) which
    raises NotImplementedError for python_type.

    Args:
        col: SQLAlchemy column element

    Returns:
        bool: True if the column is a string/text type
    """
    col_type = col.type
    # Enum inherits from String in SQLAlchemy but PostgreSQL enums
    # don't support ILIKE, so they must be cast to text
    if isinstance(col_type, Enum):
        return False
    # SQLModel AutoString and similar TypeDecorators that wrap String
    if isinstance(col_type, TypeDecorator):
        impl = col_type.impl
        # impl can be a class or instance
        if isinstance(impl, type):
            return issubclass(impl, String)
        return isinstance(impl, String)
    # Direct SQLAlchemy string types
    if isinstance(col_type, String):
        return True
    # Fallback: check python_type
    try:
        return getattr(col_type, "python_type", None) is str
    except (AttributeError, NotImplementedError):
        return False


def _as_text(col: ColumnElement[Any]) -> ColumnElement[Any]:
    """
    Return the column as-is if it's a string type, otherwise cast to text.

    Args:
        col: SQLAlchemy column element

    Returns:
        ColumnElement: The column, possibly cast to String
    """
    if _is_string_column(col):
        return col
    return cast(col, String)


# --- Strategy functions for each filter operator ---


def _strategy_eq(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return column == _coerce_value(column, raw, pytype)


def _strategy_ne(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return column != _coerce_value(column, raw, pytype)


def _strategy_gt(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return column > _coerce_value(column, raw, pytype)


def _strategy_gte(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return column >= _coerce_value(column, raw, pytype)


def _strategy_lt(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return column < _coerce_value(column, raw, pytype)


def _strategy_lte(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return column <= _coerce_value(column, raw, pytype)


def _strategy_like(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return _as_text(column).like(raw)


def _strategy_not_like(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return not_(_as_text(column).like(raw))


def _strategy_ilike(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return _as_text(column).ilike(raw)


def _strategy_not_ilike(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return not_(_as_text(column).ilike(raw))


def _strategy_in(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    vals = [_coerce_value(column, v, pytype) for v in _split_values(raw)]
    return column.in_(vals)


def _strategy_not_in(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    vals = [_coerce_value(column, v, pytype) for v in _split_values(raw)]
    return not_(column.in_(vals))


def _strategy_between(
    column: ColumnElement[Any], raw: str, pytype: Optional[type]
) -> Optional[Any]:
    vals = _split_values(raw)
    if len(vals) == 2:
        low = _coerce_value(column, vals[0], pytype)
        high = _coerce_value(column, vals[1], pytype)
        return column.between(low, high)
    return None


def _strategy_is_null(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return column.is_(None)


def _strategy_is_not_null(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    return column.is_not(None)


def _strategy_starts_with(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    pattern = f"{raw}%"
    return _as_text(column).ilike(pattern)


def _strategy_ends_with(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    pattern = f"%{raw}"
    return _as_text(column).ilike(pattern)


def _strategy_contains(column: ColumnElement[Any], raw: str, pytype: Optional[type]) -> Any:
    pattern = f"%{raw}%"
    return _as_text(column).ilike(pattern)


# Strategy registry: maps FilterOperator -> handler function
FILTER_STRATEGIES: Dict[FilterOperator, FilterStrategyFn] = {
    FilterOperator.EQ: _strategy_eq,
    FilterOperator.NE: _strategy_ne,
    FilterOperator.GT: _strategy_gt,
    FilterOperator.GTE: _strategy_gte,
    FilterOperator.LT: _strategy_lt,
    FilterOperator.LTE: _strategy_lte,
    FilterOperator.LIKE: _strategy_like,
    FilterOperator.NOT_LIKE: _strategy_not_like,
    FilterOperator.ILIKE: _strategy_ilike,
    FilterOperator.NOT_ILIKE: _strategy_not_ilike,
    FilterOperator.IN: _strategy_in,
    FilterOperator.NOT_IN: _strategy_not_in,
    FilterOperator.BETWEEN: _strategy_between,
    FilterOperator.IS_NULL: _strategy_is_null,
    FilterOperator.IS_NOT_NULL: _strategy_is_not_null,
    FilterOperator.STARTS_WITH: _strategy_starts_with,
    FilterOperator.ENDS_WITH: _strategy_ends_with,
    FilterOperator.CONTAINS: _strategy_contains,
}


def _sanitize_tsquery_token(token: str) -> str:
    """Remove tsquery syntax characters from a search token."""
    return re.sub(r"[&|!():*'\\]", "", token).strip()


def _is_search_optimizable(or_groups: List[OrFilterGroup]) -> bool:
    """
    Check if OR groups represent a tokenized search pattern that can be optimized.

    Returns True when all groups have CONTAINS filters on the same field set
    with single-word values (no spaces).
    """
    if not or_groups:
        return False

    first_fields = None
    for group in or_groups:
        if not group.filters:
            return False
        fields = set()
        for f in group.filters:
            if f.operator != FilterOperator.CONTAINS:
                return False
            if " " in f.value:
                return False
            fields.add(f.field)
        if first_fields is None:
            first_fields = fields
        elif fields != first_fields:
            return False

    # All filters in a group must share the same value (one token per group)
    for group in or_groups:
        values = {f.value for f in group.filters}
        if len(values) != 1:
            return False

    return True


def _build_concat_expr(columns: List[ColumnElement[Any]]) -> ColumnElement[Any]:
    """
    Build a concatenation expression using || and coalesce for cross-DB compatibility.

    Produces: coalesce(col1::text, '') || ' ' || coalesce(col2::text, '') || ...
    """
    parts = []
    for col in columns:
        parts.append(func.coalesce(_as_text(col), literal("")))

    expr = parts[0]
    for part in parts[1:]:
        expr = expr.concat(literal(" ")).concat(part)
    return expr


class FilterEngine:
    """
    Engine for building and applying SQL filter conditions.

    Uses the strategy pattern to dispatch filter operations by operator type,
    replacing monolithic if/elif chains with a registry of handler functions.

    Custom strategies can be registered to extend or override operators.
    """

    def __init__(self, strict_mode: Optional[bool] = None):
        """
        Initialize FilterEngine.

        Args:
            strict_mode: True raises HTTP 400 for unknown fields, False skips them,
                None (default) skips them with a FutureWarning
        """
        self.strict_mode = strict_mode
        self.search_backend: str = "ilike"
        self._type_cache: dict[int, Optional[type]] = {}

    def get_column_type(self, column: ColumnElement[Any]) -> Optional[type]:
        """
        Get the Python type of a column with caching.

        Args:
            column: SQLAlchemy column element

        Returns:
            Optional[type]: Python type of the column or None
        """
        col_id = id(column)
        if col_id not in self._type_cache:
            try:
                self._type_cache[col_id] = getattr(column.type, "python_type", None)
            except (AttributeError, NotImplementedError):
                self._type_cache[col_id] = None
        return self._type_cache[col_id]

    @staticmethod
    def get_entity_attribute(query: Select, field: str) -> Optional[ColumnElement[Any]]:
        """
        Try to get a column-like attribute from the query's entity.

        This enables filtering/sorting on computed fields like hybrid_property
        that have SQL expressions defined.

        Args:
            query: SQLAlchemy Select query
            field: Name of the field/attribute to get

        Returns:
            Optional[ColumnElement]: The SQL expression if available, None otherwise
        """
        try:
            column_descriptions = query.column_descriptions
            if not column_descriptions:
                return None

            entity = column_descriptions[0].get("entity")
            if entity is None:
                return None

            attr = getattr(entity, field, None)
            if attr is None:
                return None

            if isinstance(attr, ColumnElement):
                return attr

            if hasattr(attr, "__clause_element__"):
                return attr.__clause_element__()

            return None
        except Exception:
            return None

    @staticmethod
    def build_filter_condition(
        column: ColumnElement[Any], f: Filter, pytype: Optional[type] = None
    ) -> Optional[Any]:
        """
        Build a filter condition using strategy pattern dispatch.

        Args:
            column: Column to apply filter to
            f: Filter to apply
            pytype: Optional pre-fetched python type (for performance)

        Returns:
            Optional[Any]: SQLAlchemy condition or None if invalid/unknown operator
        """
        strategy = FILTER_STRATEGIES.get(f.operator)
        if strategy is None:
            return None
        return strategy(column, f.value, pytype)

    def apply_filters(
        self,
        query: Select,
        columns_map: ColumnCollection[str, ColumnElement[Any]],
        filters: Optional[List[Filter]],
    ) -> Select:
        """
        Apply filters to a query.

        Args:
            query: Base SQLAlchemy Select query
            columns_map: Map of column names to column elements
            filters: List of filters to apply

        Returns:
            Select: Query with filters applied

        Raises:
            HTTPException: If strict_mode is True and unknown field is encountered
        """
        if not filters:
            return query

        conditions = []
        for f in filters:
            column = columns_map.get(f.field)

            if column is None:
                column = self.get_entity_attribute(query, f.field)

            if column is None:
                handle_unknown_field(self.strict_mode, "filter", f.field, columns_map.keys())
                continue

            pytype = self.get_column_type(column)
            condition = self.build_filter_condition(column, f, pytype)
            if condition is not None:
                conditions.append(condition)

        if conditions:
            query = query.where(*conditions)

        return query

    def apply_or_filter_groups(
        self,
        query: Select,
        columns_map: ColumnCollection[str, ColumnElement[Any]],
        or_groups: Optional[List[OrFilterGroup]],
    ) -> Select:
        """
        Apply OR filter groups to a query.

        Each OrFilterGroup's filters are OR'd together into a single condition.
        Multiple groups are AND'd with each other and with the rest of the query.

        Args:
            query: Base SQLAlchemy Select query
            columns_map: Map of column names to column elements
            or_groups: List of OR filter groups to apply

        Returns:
            Select: Query with OR filter groups applied

        Raises:
            HTTPException: If strict_mode is True and unknown field is encountered
        """
        if not or_groups:
            return query

        for group in or_groups:
            conditions = []
            for f in group.filters:
                column = columns_map.get(f.field)

                if column is None:
                    column = self.get_entity_attribute(query, f.field)

                if column is None:
                    handle_unknown_field(self.strict_mode, "search", f.field, columns_map.keys())
                    continue

                pytype = self.get_column_type(column)
                condition = self.build_filter_condition(column, f, pytype)
                if condition is not None:
                    conditions.append(condition)

            if conditions:
                query = query.where(or_(*conditions))

        return query

    def _resolve_search_columns(
        self,
        query: Select,
        columns_map: ColumnCollection[str, ColumnElement[Any]],
        or_groups: List[OrFilterGroup],
    ) -> List[ColumnElement[Any]]:
        """
        Resolve the unique set of columns from the first group's filters.

        All groups share the same fields in an optimizable search pattern.
        """
        seen = set()
        columns = []
        for f in or_groups[0].filters:
            if f.field in seen:
                continue
            seen.add(f.field)
            col = columns_map.get(f.field)
            if col is None:
                col = self.get_entity_attribute(query, f.field)
            if col is None:
                handle_unknown_field(self.strict_mode, "search", f.field, columns_map.keys())
                continue
            columns.append(col)
        return columns

    def apply_search_optimized(
        self,
        query: Select,
        columns_map: ColumnCollection[str, ColumnElement[Any]],
        or_groups: Optional[List[OrFilterGroup]],
        search_backend: str,
    ) -> Select:
        """
        Apply optimized search if the OR groups match the tokenized search pattern.

        Falls back to standard apply_or_filter_groups if groups are not optimizable.
        """
        if not or_groups:
            return query
        if not _is_search_optimizable(or_groups):
            return self.apply_or_filter_groups(query, columns_map, or_groups)

        columns = self._resolve_search_columns(query, columns_map, or_groups)
        if not columns:
            return query

        if search_backend == "tsvector":
            return self._apply_tsvector(query, columns, or_groups)
        elif search_backend == "trigram":
            return self._apply_trigram(query, columns, or_groups)

        return self.apply_or_filter_groups(query, columns_map, or_groups)

    def _apply_tsvector(
        self,
        query: Select,
        columns: List[ColumnElement[Any]],
        or_groups: List[OrFilterGroup],
    ) -> Select:
        """
        Collapse all tokens into a single tsvector @@ tsquery expression.

        Uses 'simple' config (no stemming, preserves numbers) with prefix matching (:*).
        """
        text_cols = [_as_text(col) for col in columns]
        concat_expr = func.concat_ws(literal(" "), *text_cols)
        ts_vector = func.to_tsvector(text("'simple'::regconfig"), concat_expr)

        tokens = [g.filters[0].value for g in or_groups]
        sanitized = [_sanitize_tsquery_token(t) for t in tokens if t.strip()]
        if not sanitized:
            return query
        tsquery_str = " & ".join(f"{t}:*" for t in sanitized)
        ts_query = func.to_tsquery(text("'simple'::regconfig"), literal(tsquery_str))

        return query.where(ts_vector.op("@@")(ts_query))

    def _apply_trigram(
        self,
        query: Select,
        columns: List[ColumnElement[Any]],
        or_groups: List[OrFilterGroup],
    ) -> Select:
        """
        Apply one ILIKE per token on a concatenated column expression.

        Reduces N*M -> N ILIKEs. With pg_trgm GIN index, these become index-scannable.
        """
        concat_expr = _build_concat_expr(columns)
        for group in or_groups:
            token = group.filters[0].value
            query = query.where(concat_expr.ilike(f"%{token}%"))
        return query

    @staticmethod
    def register_strategy(operator: FilterOperator, strategy: FilterStrategyFn) -> None:
        """
        Register a custom filter strategy for an operator.

        This allows extending or overriding the built-in filter strategies.

        Args:
            operator: The FilterOperator to register for
            strategy: A callable with signature (column, raw_value, pytype) -> condition

        Example:
            def my_custom_eq(column, raw, pytype):
                return column == raw  # Skip type coercion

            FilterEngine.register_strategy(FilterOperator.EQ, my_custom_eq)
        """
        FILTER_STRATEGIES[operator] = strategy
