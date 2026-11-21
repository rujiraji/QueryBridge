"""Schema-checked report compilation. Only complete, supported requests produce SQL."""

import re
from dataclasses import dataclass

from .connector import DatabaseSchema, QueryBridgeError
from .decisions import BindValue, Clarification, Proposal
from .profiles import BusinessProfile
from .retrieval import Catalog
from .sqlite import _quote_identifier


class ReportPlanError(QueryBridgeError):
    code = "invalid_report_plan"


@dataclass(frozen=True)
class EntityBinding:
    entity: str
    query: Proposal


@dataclass(frozen=True)
class Report:
    sql: str
    parameters: dict[str, BindValue]
    bindings: tuple[EntityBinding, ...]


def compile_report(question: str, profile: BusinessProfile, schema: DatabaseSchema):
    if profile.report_compiler == "concessions-v1":
        from .concession_reports import concession_report
        return concession_report(question, schema)
    if profile == BusinessProfile():
        return grouped_sum(question, schema)
    return None


def _words(name: str) -> list[str]:
    return re.findall(r"[^\W_]+", name.casefold())


def _field_matches(phrase: str, relation: str, column: str) -> bool:
    """Allow a catalog column alone or qualified by words from its table name."""
    if phrase.casefold() in (column.casefold(), _quote_identifier(column).casefold()):
        return True
    if not re.fullmatch(r'[\w\s"]+', phrase):
        return False
    words = _words(phrase)
    field = _words(column)
    if not field or len(words) < len(field):
        return False
    # A plural label in prose can designate a singular column (label / labels).
    if words[-1] == field[-1] + "s":
        words[-1] = field[-1]
    if words[-len(field):] != field:
        return False
    qualifiers = words[:-len(field)]
    table = _words(relation)
    return all(any(word == part or part in (word + "s", word + "es") for part in table) for word in qualifiers)


def grouped_sum(question: str, schema: DatabaseSchema):
    text = question.strip().rstrip(".?")
    order = re.search(r",?\s+(?:ordered|sorted)(?: alphabetically)? by (.+)$", text, re.I)
    if order:
        text = text[:order.start()]
    match = re.fullmatch(r"(?:show|list|give) (.+?) and (?:their |the )?(total|sum of) (.+)", text, re.I)
    if match:
        dimension, aggregate, measure = match.groups()
    else:
        match = re.fullmatch(r"(?:sum|total|sum of|show total) (.+?) (?:by|per|grouped by) (.+)", text, re.I)
        if not match:
            return None
        measure, dimension = match.groups()
        aggregate = ""

    catalog = Catalog(schema)
    measures = []
    dimensions = []
    for table, relation in catalog.relations.items():
        if relation["kind"] != "table":
            continue
        for column in relation["columns"]:
            if _field_matches(measure, table, column["name"]):
                measures.append((table, column))
            if (_field_matches(dimension, table, column["name"])
                    and (not order or _field_matches(order[1], table, column["name"]))):
                dimensions.append((table, column["name"]))
    # "Their total ..." can also introduce a count or another aggregate.
    # Only claim this form when its measure resolves to a catalog column.
    if not measures or not dimensions:
        if aggregate.lower() == "sum of" or (aggregate and measures):
            return Clarification("Which catalog measure and grouping column should I use?")
        return None
    if len(measures) != 1 or len(dimensions) != 1:
        return Clarification("Which measure and grouping column should I use?")
    (child, metric), = measures
    (parent, dimension), = dimensions
    if child == parent:
        return None
    if metric["type"].upper() not in {"INTEGER", "REAL", "NUMERIC", "INT"}:
        raise ReportPlanError("The grouped sum requires a numeric measure.")
    parent_key = catalog.relations[parent]["primary_key"]
    edges = [edge for edge in catalog.edges if edge.table == child and edge.referenced_table == parent
             and len(edge.referenced_columns) == len(parent_key) and set(edge.referenced_columns) == set(parent_key)]
    if len(edges) != 1:
        raise ReportPlanError("The grouped sum requires one declared relationship to the full parent key.")
    edge = edges[0]
    quote = _quote_identifier
    # SQLite FK equality uses the parent's collation (left operand) and
    # affinity. Unary + removes the child's affinity without changing its value.
    join = " AND ".join(f"p.{quote(parent_col)} = +c.{quote(child_col)}"
                        for child_col, parent_col in zip(edge.columns, edge.referenced_columns))
    label = f"p.{quote(dimension)}"
    sql = (f"SELECT {label}, SUM(c.{quote(metric['name'])}) FROM {quote(edge.table)} AS c "
           f"JOIN {quote(edge.referenced_table)} AS p ON {join} GROUP BY {label}")
    if order:
        sql += f" ORDER BY {label}"
    return Proposal(sql, ())
