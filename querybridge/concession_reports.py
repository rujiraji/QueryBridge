"""Bound report shapes for the concessions-v1 profile capability."""

import re
from dataclasses import dataclass

from .connector import DatabaseSchema
from .decisions import Clarification, Proposal
from .profiles import QUOTED_ENTITY, split_half_open_interval
from .reports import EntityBinding, Report, ReportPlanError
from .retrieval import Catalog, Relationship


# Remove only standalone event clauses. Everything else must still match a report.
_SCOPE = re.compile(
    r"\b(?:(?:across|at|for|in|during|from)\s+)?(?:the\s+)?"
    r"(?:(?P<all>all|every)\s+events?\b|"
    r"(?P<multiple>events?\s+\d+(?:\s*(?:,|or|and)\s*\d+)+)\b|"
    r"(?:(?P<state>inactive|active)\s+)?event\b"
    r"(?:\s+(?:(?:id\s*)?#?\s*(?P<id>[0-9]+)(?![\w]|\.\d)|"
    r'(?:named\s+)?["](?P<name>[^"]+)["]))?)', re.I,
)
_SCOPE_QUESTION = "Which single event ID, named event, active event, or all-events scope should I use?"
_DATE_QUESTION = "What single UTC interval should I use, with an inclusive start and exclusive end?"
_NAME = r"""(?:"[^"]+"|'[^']+'|[\w][\w ’'-]*?)"""
_SHOW = r"(?:(?:what (?:is|was|were|are)|show(?: me)?|give(?: me)?) (?:the )?)?"
_UNITS = re.compile(
    _SHOW + rf"(?:(?:how many|count|total|sum) (?:the )?)?(?:(?P<paid>paid) )?(?:(?P<before>{_NAME}) )?(?:units|items)"
    rf"(?: only)?(?: (?:of|for) (?:product )?(?P<after>{_NAME}))?(?: (?:were |are )?sold| did we sell)?", re.I,
)
_REVENUE = re.compile(
    _SHOW + rf"(?:how much )?(?:(?:completed|recorded|total) )*revenue(?: in cents)?"
    rf"(?: (?:for|from|of) (?:product )?(?P<product>{_NAME}))?(?: in cents)?", re.I,
)
_REVERSED = re.compile(_SHOW + r"(?:count(?: the)?|how many|(?:total )?number of|(?:total )?count of) "
                       r"(?:reversals|reversed (?:transactions|sales)|(?:transactions|sales) were reversed)"
                       r"(?: were there)?", re.I)
_IDS = re.compile(
    _SHOW + r"(?:(?:list|which) (?:the )?)?completed transaction (?:ids|identifiers)"
    r"(?: (?:ordered|sorted) by transaction id)?", re.I,
)
_PAYMENT = re.compile(
    r",?\s+(?:(?P<free>including|include) free(?: (?:units|sales|items))?"
    r"|(?:excluding|exclude) free(?: (?:units|sales|items))?|paid(?: units| items| sales)? only)"
    r"(?: and excluding waste(?: sales| units)?)?$", re.I,
)


@dataclass(frozen=True)
class Metric:
    kind: str
    product: str | None = None
    free: bool = False


@dataclass(frozen=True)
class EventScope:
    event_id: int | None = None
    name: str | None = None
    active: int | None = None


def _name(value: str | None) -> str | None:
    if value and value[0] in "\"'" and value[-1] == value[0]:
        return value[1:-1]
    return value


def _metric(text: str, dated: bool) -> Metric | Clarification | None:
    text = re.sub(r"\s+", " ", text).strip(" .,?!")
    if _REVERSED.fullmatch(text):
        return Metric("reversals")
    if _IDS.fullmatch(text):
        return Metric("ids")
    paid_scope = _PAYMENT.search(text)
    units = _UNITS.fullmatch(text[:paid_scope.start()].rstrip() if paid_scope else text)
    if paid_scope and not units:
        units = _UNITS.fullmatch(text)
        paid_scope = None
    if units:
        free = bool(paid_scope and paid_scope["free"])
        if (not units["paid"] and not paid_scope) or (units["paid"] and free):
            return Clarification("Should I count paid units only or include free units?")
        if units["before"] and units["after"]:
            return Clarification("Which single product should I count?")
        return Metric("units", _name(units["before"] or units["after"]), free)
    # The status clause belongs to the transaction, even for item revenue.
    text = re.sub(r" (?:in|for) completed (?:transactions|sales)(?: yesterday)?$", "", text, flags=re.I)
    revenue = _REVENUE.fullmatch(text)
    if revenue and (dated or revenue["product"]):
        return Metric("revenue", _name(revenue["product"]))
    return None


def _validate(schema: DatabaseSchema, metric: Metric, scope: EventScope, dated: bool):
    catalog = Catalog(schema)
    needed = {"sale_transactions": {"id": "INTEGER", "status": "TEXT"}}
    edges = []
    transaction = needed["sale_transactions"]
    if dated:
        transaction["created_at"] = "TEXT"
    if scope != EventScope():
        transaction["event_id"] = "INTEGER"
        needed["events"] = {"id": "INTEGER"}
        if scope.active is not None:
            needed["events"]["is_active"] = "INTEGER"
        if scope.name is not None:
            needed["events"]["name"] = "TEXT"
        edges.append(("sale_transactions", "event_id", "events"))
    if metric.kind == "units" or metric.product:
        item = {"transaction_id": "INTEGER"}
        needed["sale_transaction_items"] = item
        edges.append(("sale_transaction_items", "transaction_id", "sale_transactions"))
        if metric.product:
            needed["products"] = {"id": "INTEGER", "name": "TEXT"}
            item["product_id"] = "INTEGER"
            edges.append(("sale_transaction_items", "product_id", "products"))
        if metric.kind == "units":
            transaction["payment_type"] = "TEXT"
            item["quantity"] = "INTEGER"
        else:
            item["revenue_cents"] = "INTEGER"
    elif metric.kind == "revenue":
        transaction["total_revenue_cents"] = "INTEGER"
    for table, columns in needed.items():
        relation = catalog.relations.get(table)
        if relation is None or relation["kind"] != "table":
            raise ReportPlanError(f"The report requires the table {table}.")
        actual = {c["name"]: c["type"].upper() for c in relation["columns"]}
        if not columns.items() <= actual.items() or ("id" in columns and relation["primary_key"] != ("id",)):
            raise ReportPlanError(f"The report requires compatible columns and keys on {table}.")
    for child, column, parent in edges:
        if Relationship(child, (column,), parent, ("id",)) not in catalog.edges:
            raise ReportPlanError(f"The report requires the declared relationship {child}.{column} to {parent}.id.")


def concession_report(question: str, schema: DatabaseSchema):
    names = {}

    def protect(match):
        token = f'"\x00{len(names)}"'
        literal = match[0]
        names[token[1:-1]] = literal[1:-1].replace(literal[0] * 2, literal[0])
        return token

    if "\x00" in question:
        return None
    question = QUOTED_ENTITY.sub(protect, question)
    text, bounds = split_half_open_interval(question.strip())
    # Discard only scaffolding around the parsed interval. Retain other filters.
    if bounds:
        text = re.sub(r"[?.]\s*use the\s*(?=[?.]?$)", "", text, flags=re.I)
    date_hint = re.search(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{4}-\d{2}-\d{2}T", text, re.I)
    if date_hint:
        # Recognize the metric before a malformed or differently bounded range.
        text = re.split(r"\s+(?=(?:use the |from |between |start[:=]|utc (?:interval|range)|\d{4}-))",
                        text, maxsplit=1, flags=re.I)[0]
    scopes = list(_SCOPE.finditer(text))
    parts = []
    previous_end = 0
    for scope in scopes:
        gap = text[previous_end:scope.start()]
        # A conjunction between two event clauses belongs to the scope,
        # wherever those clauses occur relative to the metric and its modifiers.
        if not previous_end or not re.fullmatch(r"\s*,?\s*(?:and|or)\s+", gap, re.I):
            parts.append(gap)
        previous_end = scope.end()
    parts.append(text[previous_end:])
    core = " ".join(parts).strip(" ,.?!")
    core = re.sub(r",\s+(?=(?:sorted|ordered) by\b)", " ", core, flags=re.I)
    metric = _metric(core, bool(bounds or date_hint))
    if metric is None:
        return None
    if len(scopes) > 1:
        return Clarification(_SCOPE_QUESTION)
    if isinstance(metric, Clarification):
        return metric
    if date_hint or (metric.kind == "ids" and not bounds):
        return Clarification(_DATE_QUESTION)
    if not scopes:
        return Clarification(_SCOPE_QUESTION)
    match = scopes[0]
    if match["multiple"] or not any(match.groupdict().values()):
        return Clarification(_SCOPE_QUESTION)
    event_id = int(match["id"]) if match["id"] else None
    if event_id is not None and event_id >= 2**63:
        return Clarification(_SCOPE_QUESTION)
    if bounds and metric.kind == "reversals":
        return Clarification("Should the interval apply to the sale timestamp or the reversal timestamp?")
    product_name = names.get(metric.product, metric.product)
    if metric.product is not None and not product_name.strip():
        return Clarification("Which product should I use?")
    scope = EventScope(event_id, names.get(match["name"], match["name"]),
                       int(match["state"].lower() == "active") if match["state"] else None)
    return _build_report(schema, Metric(metric.kind, product_name, metric.free), scope, bounds)


def _build_report(schema: DatabaseSchema, metric: Metric, scope: EventScope, bounds: tuple[str, str] | None) -> Report:
    _validate(schema, metric, scope, bool(bounds))

    bindings = []
    joins = []
    predicates = ["t.status = :status"]
    params = {"status": "reversed" if metric.kind == "reversals" else "completed"}
    if scope != EventScope():
        criteria = []
        event_params = {}
        if scope.event_id is not None:
            criteria.append("id = :event_id")
            event_params["event_id"] = scope.event_id
        if scope.name is not None:
            criteria.append("name = :event_name COLLATE NOCASE")
            event_params["event_name"] = scope.name
        if scope.active is not None:
            criteria.append("is_active = :active")
            event_params["active"] = scope.active
        lookup = "SELECT id FROM events WHERE " + " AND ".join(criteria) + " LIMIT 2"
        bindings.append(EntityBinding("event", Proposal(lookup, event_params)))
        predicates.append("t.event_id = :event_id")

    if bounds:
        predicates.extend(("qb_utc_us(t.created_at) >= qb_utc_us(:start_utc)",
                           "qb_utc_us(t.created_at) < qb_utc_us(:end_utc)"))
        params["start_utc"], params["end_utc"] = bounds
    if metric.product or metric.kind == "units":
        joins.append("JOIN sale_transaction_items AS i ON i.transaction_id = t.id")
    if metric.product:
        lookup = Proposal("SELECT id FROM products WHERE name = :name COLLATE NOCASE LIMIT 2", {"name": metric.product})
        bindings.append(EntityBinding("product", lookup))
        joins.append("JOIN products AS p ON p.id = i.product_id")
        predicates.append("p.id = :product_id")

    if metric.kind == "units":
        measure = "SUM(i.quantity)"
        payments = "'cash', 'square', 'free'" if metric.free else "'cash', 'square'"
        predicates.append(f"t.payment_type IN ({payments})")
    elif metric.kind == "ids":
        measure = "t.id"
    elif metric.kind == "reversals":
        measure = "COUNT(*)"
    else:
        measure = "SUM(i.revenue_cents)" if metric.product else "SUM(t.total_revenue_cents)"
    sql = " ".join([f"SELECT {measure} FROM sale_transactions AS t", *joins, "WHERE", " AND ".join(predicates)])
    if metric.kind == "ids":
        sql += " ORDER BY t.id"
    return Report(sql, params, tuple(bindings))
