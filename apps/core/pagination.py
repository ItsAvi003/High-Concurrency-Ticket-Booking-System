"""
Keyset ("seek") pagination: "the 20 rows after the last one you saw", not "skip N rows".

OFFSET 1980 makes Postgres produce 1,980 rows and throw them away, including any
per-row subqueries. perf_report measured page 100 of the event list at 1.6s with OFFSET and
16ms with a keyset. Keysets also stay correct while rows are inserted (with OFFSET, a new
event on page 1 pushes a row from page 1 onto page 2, so you see it twice), and they need
no COUNT(*).

Why not DRF's CursorPagination? Its cursor stores only the FIRST ordering field plus an
offset among rows that share that value. Many events start at the same hour, so
"starts_at > X, then skip k" still scans every tie. Here the cursor holds the whole sort key
and the query uses a row comparison, (starts_at, id) > (X, 42), which an index on
(starts_at, id) answers directly.

The cost: no page numbers, no total count, and forward-only "next" links. That suits
infinite scroll and APIs; it doesn't suit "jump to page 37".
"""

import base64
import json

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import BooleanField
from django.db.models.expressions import RawSQL
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import BasePagination
from rest_framework.response import Response
from rest_framework.utils.urls import replace_query_param


def _exact(value):
    """
    JSON-safe without losing precision. Not DjangoJSONEncoder: it cuts datetimes to
    milliseconds, while Postgres keeps microseconds. A cursor a few microseconds before the
    last row matches that row again, so it reappears on the next page; with many rows at the
    same instant, "next" returned the same page forever.
    """
    if hasattr(value, "isoformat"):
        return value.isoformat()  # full microseconds and the UTC offset
    return value


class KeysetPagination(BasePagination):
    """
    Subclass and set `ordering`: model fields, all ascending or all descending, ending in
    a unique field (usually "id" or "-id") so the sort order has no ties.
    """

    ordering: tuple[str, ...] = ()
    page_size = 20
    max_page_size = 100
    page_size_query_param = "page_size"
    cursor_query_param = "cursor"

    def paginate_queryset(self, queryset, request, view=None):
        self.request = request
        descending = self._direction()
        queryset = queryset.order_by(*self.ordering)

        raw_cursor = request.query_params.get(self.cursor_query_param)
        if raw_cursor:
            queryset = queryset.filter(self._after(queryset.model, raw_cursor, descending))

        size = self._page_size()
        # One extra row tells us whether there's a next page, without a COUNT(*).
        rows = list(queryset[: size + 1])
        self.next_cursor = self._encode(rows[size - 1]) if len(rows) > size else None
        return rows[:size]

    def get_paginated_response(self, data):
        return Response({"next": self._next_link(), "results": data})

    def get_paginated_response_schema(self, schema):
        return {
            "type": "object",
            "properties": {
                "next": {"type": "string", "nullable": True, "format": "uri"},
                "results": schema,
            },
        }

    # --- internals -----------------------------------------------------------------------

    def _fields(self) -> list[str]:
        return [name.lstrip("-") for name in self.ordering]

    def _direction(self) -> bool:
        descending = {name.startswith("-") for name in self.ordering}
        if len(descending) != 1:
            # (a, b) > (x, y) compares both columns the same way; mixed directions can't be
            # written as one row comparison.
            raise ValueError("KeysetPagination needs all ordering fields in one direction.")
        return descending.pop()

    def _page_size(self) -> int:
        try:
            requested = int(self.request.query_params.get(self.page_size_query_param, ""))
        except ValueError:
            return self.page_size
        return max(1, min(requested, self.max_page_size))

    def _encode(self, row) -> str:
        values = [_exact(getattr(row, field)) for field in self._fields()]
        raw = json.dumps(values).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    def _decode(self, model, cursor: str) -> list:
        try:
            padded = cursor + "=" * (-len(cursor) % 4)
            values = json.loads(base64.urlsafe_b64decode(padded))
            if not isinstance(values, list) or len(values) != len(self.ordering):
                raise ValueError
            # Turn JSON strings back into datetimes, ints, ... using each field's own parser.
            return [
                model._meta.get_field(field).to_python(value)
                for field, value in zip(self._fields(), values, strict=True)
            ]
        # to_python raises Django's own ValidationError for values like "not-a-date".
        except (ValueError, TypeError, json.JSONDecodeError, DjangoValidationError) as exc:
            # A tampered cursor can only filter differently, never reveal more data, but it
            # deserves a clear 400 rather than a 500.
            raise ValidationError({self.cursor_query_param: ["Invalid cursor."]}) from exc

    def _after(self, model, cursor: str, descending: bool):
        values = self._decode(model, cursor)
        table = model._meta.db_table
        columns = ", ".join(
            f'"{table}"."{model._meta.get_field(field).column}"' for field in self._fields()
        )
        placeholders = ", ".join(["%s"] * len(values))
        operator = "<" if descending else ">"
        # Django has no public lookup for row comparison, so this is raw SQL. It's safe: the
        # column names come from model metadata, and the values are passed as parameters.
        return RawSQL(
            f"({columns}) {operator} ({placeholders})", values, output_field=BooleanField()
        )

    def _next_link(self):
        if self.next_cursor is None:
            return None
        url = self.request.build_absolute_uri()
        return replace_query_param(url, self.cursor_query_param, self.next_cursor)


class EventListPagination(KeysetPagination):
    ordering = ("starts_at", "id")


class NewestFirstPagination(KeysetPagination):
    ordering = ("-created_at", "-id")
