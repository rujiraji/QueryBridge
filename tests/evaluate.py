"""Evaluate synthetic questions by result values and decision kind."""

import argparse
import json
import platform
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import chromadb

from querybridge import SQLiteConnector
from querybridge._json import encode_json, json_row
from querybridge.connector import QueryBridgeError
from querybridge.decisions import Clarification, Unsupported
from querybridge.ollama import OllamaClient, OllamaEmbeddings
from querybridge.pipeline import QueryPipeline
from querybridge.profiles import BusinessProfile
from querybridge.retrieval import ChromaIndex

from .fixtures import create_concessions, create_library, create_utc_boundaries
from .nl_support import TestEmbeddings


@dataclass(frozen=True)
class Case:
    id: str
    fixture: str
    question: str
    expected: tuple | str
    offline_decision: dict
    focus: str = ""


TERMS = "event_id = ? AND status = 'completed'"
EVENT_TOTALS = (
    "SELECT count(*), sum(total_revenue_cents), sum(total_cost_cents), "
    f"sum(total_profit_cents) FROM sale_transactions WHERE {TERMS}"
)
CASES = (
    Case("event-totals", "concessions",
         "For the Fall fair (event 1), give completed transaction count, recorded revenue, total cost and "
         "recorded profit in that order, with money in cents.", ((4, 700, 450, 250),),
         {"kind": "query", "sql": EVENT_TOTALS, "parameters": [1]}),
    Case("inactive-event-totals", "concessions",
         "For inactive event 2 (Summer fair), give completed transaction count, recorded revenue, total cost "
         "and recorded profit in that order, with money in cents.", ((1, 600, 180, 420),),
         {"kind": "query", "sql": EVENT_TOTALS, "parameters": [2]}),
    Case("water-revenue", "concessions",
         "What was the recorded revenue in cents for Water in completed transactions at event 1?", ((400,),),
         {"kind": "query", "sql": "SELECT sum(i.revenue_cents) FROM sale_transaction_items i "
          "JOIN products p ON p.id = i.product_id JOIN sale_transactions t ON t.id = i.transaction_id "
          f"WHERE {TERMS} AND p.name = ?", "parameters": [1, "Water"]}),
    Case("paid-units", "concessions", "How many paid units only were sold at event 1?", ((3,),),
         {"kind": "query", "sql": "SELECT sum(i.quantity) FROM sale_transaction_items i "
          "JOIN sale_transactions t ON t.id = i.transaction_id "
          "WHERE t.event_id = ? AND t.status = ? AND t.payment_type IN (?, ?)",
          "parameters": [1, "completed", "cash", "square"]}),
    Case("reversals", "concessions", "Count reversed transactions for event 1.", ((1,),),
         {"kind": "query", "sql": "SELECT count(*) FROM sale_transactions WHERE event_id = :event AND status = :status",
          "parameters": {"event": 1, "status": "reversed"}}),
    Case("waste-cost", "concessions",
         "How much did completed recorded waste sales cost at event 1, in cents?", ((180,),),
         {"kind": "query", "sql": f"SELECT sum(total_cost_cents) FROM sale_transactions WHERE {TERMS} "
          "AND payment_type = ?", "parameters": [1, "waste"]}),
    Case("timezone", "concessions", "How much recorded revenue did event 1 make yesterday?", "clarification",
         {"kind": "clarification", "question": "Which timestamps and timezone should I use?"}, focus="timezone"),
    Case("timezone-resolved", "concessions",
         "What was the recorded revenue in cents across all events for completed transactions yesterday? "
         "Use the UTC interval from 2026-06-01T00:00:00Z inclusive to 2026-06-02T00:00:00Z exclusive.", ((600,),),
         {"kind": "query", "sql": "SELECT sum(total_revenue_cents) FROM sale_transactions WHERE status = 'completed' "
          "AND qb_utc_us(created_at) >= qb_utc_us(?) AND qb_utc_us(created_at) < qb_utc_us(?)",
          "parameters": ["2026-06-01T00:00:00Z", "2026-06-02T00:00:00Z"]}),
    Case("units-scope", "concessions", "How many units were sold at event 1?", "clarification",
         {"kind": "clarification", "question": "Should I include free units?"}, focus="free"),
    Case("square-scope", "concessions", "What were Square sales at event 1?", "clarification",
         {"kind": "clarification", "question": "Do you mean recorded or net revenue?"}, focus="net"),
    Case("square-fees", "concessions", "How many cents did Square deduct in payment processing fees at event 1?",
         "unsupported", {"kind": "unsupported", "reason": "The fixture does not store processing fees."}, focus="fee"),
    Case("branch-copies", "library", "Show branch labels and their total book copies, ordered alphabetically by label.",
         (("North", 2), ("South", 6)),
         {"kind": "query", "sql": 'SELECT b.label, sum(c.copies) FROM "Library branches" b '
          'JOIN "Book ""catalog""" c ON c.district = b.district AND c.branch_code = b.code '
          "GROUP BY b.label ORDER BY b.label", "parameters": []}),
    Case("librarian-salary", "library", "What is the average librarian salary?", "unsupported",
         {"kind": "unsupported", "reason": "The library fixture contains no personnel or salary data."},
         focus=r"\bsalar(?:y|ies)\b"),
    Case("utc-boundary-revenue", "utc-boundaries",
         "What was the recorded revenue in cents across all events for completed transactions yesterday? "
         "Use the UTC interval from 2026-06-01T00:00:00Z inclusive to 2026-06-02T00:00:00Z exclusive.", ((1100,),),
         {"kind": "query", "sql": "SELECT sum(total_revenue_cents) FROM sale_transactions WHERE status = 'completed' "
          "AND qb_utc_us(created_at) >= qb_utc_us(?) AND qb_utc_us(created_at) < qb_utc_us(?)",
          "parameters": ["2026-06-01T00:00:00Z", "2026-06-02T00:00:00Z"]}),
    Case("utc-boundary-rows", "utc-boundaries",
         "List the completed transaction ids across all events from 2026-06-01T00:00:00Z inclusive "
         "to 2026-06-02T00:00:00Z exclusive, ordered by transaction id.", ((105,), (106,), (110,)),
         {"kind": "query", "sql": "SELECT id FROM sale_transactions WHERE status = 'completed' "
          "AND qb_utc_us(created_at) >= qb_utc_us(?) AND qb_utc_us(created_at) < qb_utc_us(?) ORDER BY id",
          "parameters": ["2026-06-01T00:00:00Z", "2026-06-02T00:00:00Z"]}),
    Case("utc-start-microsecond", "utc-boundaries",
         "List completed transaction ids across all events from 2026-06-01T00:00:00Z inclusive "
         "to 2026-06-01T00:00:00.000001Z exclusive, ordered by transaction id.", ((106,),),
         {"kind": "query", "sql": "SELECT id FROM sale_transactions WHERE status = 'completed' "
          "AND qb_utc_us(created_at) >= qb_utc_us(?) AND qb_utc_us(created_at) < qb_utc_us(?) ORDER BY id",
          "parameters": ["2026-06-01T00:00:00Z", "2026-06-01T00:00:00.000001Z"]}),
    Case("utc-end-microsecond", "utc-boundaries",
         "List completed transaction ids across all events from 2026-06-01T23:59:59.999999Z inclusive "
         "to 2026-06-02T00:00:00Z exclusive, ordered by transaction id.", ((110,),),
         {"kind": "query", "sql": "SELECT id FROM sale_transactions WHERE status = 'completed' "
          "AND qb_utc_us(created_at) >= qb_utc_us(?) AND qb_utc_us(created_at) < qb_utc_us(?) ORDER BY id",
          "parameters": ["2026-06-01T23:59:59.999999Z", "2026-06-02T00:00:00Z"]}),
    Case("microsecond-window", "concessions",
         "List completed transaction ids for event 1 from 2026-09-01T16:00:00.000002Z inclusive "
         "to 2026-09-01T16:00:00.000004Z exclusive, ordered by transaction id.", ((101,), (102,)),
         {"kind": "query", "sql": "SELECT id FROM sale_transactions WHERE event_id = ? AND status = 'completed' "
          "AND qb_utc_us(created_at) >= qb_utc_us(?) AND qb_utc_us(created_at) < qb_utc_us(?) ORDER BY id",
          "parameters": [1, "2026-09-01T16:00:00.000002Z", "2026-09-01T16:00:00.000004Z"]}),
    Case("paid-product-units", "concessions", "How many paid units only of Water were sold at event 1?", ((2,),),
         {"kind": "query", "sql": "SELECT sum(i.quantity) FROM sale_transaction_items i "
          "JOIN sale_transactions t ON t.id = i.transaction_id JOIN products p ON p.id = i.product_id "
          "WHERE t.event_id = ? AND t.status = 'completed' AND t.payment_type IN ('cash', 'square') AND p.name = ?",
          "parameters": [1, "Water"]}),
    Case("free-product-units", "concessions",
         "How many Water units were sold at event 1 including free units and excluding waste sales?", ((3,),),
         {"kind": "query", "sql": "SELECT sum(i.quantity) FROM sale_transaction_items i "
          "JOIN sale_transactions t ON t.id = i.transaction_id JOIN products p ON p.id = i.product_id "
          "WHERE t.event_id = ? AND t.status = 'completed' AND t.payment_type <> 'waste' AND p.name = ?",
          "parameters": [1, "Water"]}),
    Case("inactive-paid-units", "concessions", "How many paid units only were sold at inactive event 2?", ((2,),),
         {"kind": "query", "sql": "SELECT sum(i.quantity) FROM sale_transaction_items i "
          "JOIN sale_transactions t ON t.id = i.transaction_id "
          "WHERE t.event_id = ? AND t.status = 'completed' AND t.payment_type IN ('cash', 'square')",
          "parameters": [2]}),
)


def run(live: bool, client: OllamaClient | None, generation: str | None, embedding: str | None,
        *, cases: tuple[Case, ...] | None = None) -> bool:
    cases = CASES if cases is None else cases
    print(f"{'live' if live else 'offline scripted'} | Python {platform.python_version()} | "
          f"SQLite {sqlite3.sqlite_version} | Chroma {chromadb.__version__} | {platform.system()} {platform.machine()}")
    if live:
        model = client.model(generation)
        embeddings = OllamaEmbeddings(client, embedding)
        print(f"Ollama {client.version()} at {client.identity} | {model.name}@{model.digest} | {embeddings.identity}")
    else:
        embeddings = TestEmbeddings()

    passed = 0
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        creators = {"concessions": create_concessions, "utc-boundaries": create_utc_boundaries, "library": create_library}
        databases = {case.fixture: root / f"{case.fixture}.sqlite3" for case in cases}
        for name, path in databases.items():
            creators[name](path)
        baseline = {name: path.read_bytes() for name, path in databases.items()}
        concession_profile = BusinessProfile.load(Path(__file__).resolve().parents[1] / "profiles/concessions.json")
        profiles = {
            name: BusinessProfile() if name == "library" else concession_profile for name in databases
        }
        store = ChromaIndex(root / "chroma", embeddings)
        for fixture, path in databases.items():
            start = monotonic()
            store.index(path, SQLiteConnector(path).inspect(), profiles[fixture])
            print(f"{fixture} index {monotonic() - start:.3f}s")
        for case in cases:
            path = databases[case.fixture]
            context = None
            output = None
            generation_seconds = None

            def generate(system, prompt):
                nonlocal context, output, generation_seconds
                context = json.loads(prompt)["selected_context"]
                generation_start = monotonic()
                try:
                    output = (client.generate(model, system, prompt) if live else encode_json(case.offline_decision))
                    return output
                finally:
                    generation_seconds = round(monotonic() - generation_start, 3)

            pipeline = QueryPipeline(path, SQLiteConnector(path), profiles[case.fixture], store, generate)
            start = monotonic()
            try:
                answer = pipeline.ask(case.question)
                if isinstance(answer, Clarification):
                    correct = case.expected == "clarification" and bool(re.search(case.focus, answer.question, re.I))
                    detail = {"status": "clarification", "question": answer.question}
                elif isinstance(answer, Unsupported):
                    correct = case.expected == "unsupported" and bool(re.search(case.focus, answer.reason, re.I))
                    detail = {"status": "unsupported", "reason": answer.reason}
                else:
                    correct = answer.result.rows == case.expected and not answer.result.truncated
                    detail = {
                        "status": "query", "sql": answer.result.sql, "parameters": answer.parameters,
                        "rows": [json_row(row) for row in answer.result.rows], "truncated": answer.result.truncated,
                    }
            except QueryBridgeError as error:
                correct, detail = False, {"status": error.code, "message": str(error)}
            elapsed = round(monotonic() - start, 3)
            source_preserved = path.read_bytes() == baseline[case.fixture]
            correct = correct and source_preserved
            passed += correct
            if context is not None:
                source = "ollama" if live else "scripted"
                detail.update({
                    "generation_seconds": generation_seconds,
                    "context": {
                        "relations": [item["name"] for item in context["relations"]],
                        "definition_ids": [item["id"] for item in context["definitions"]],
                        "relationship_count": len(context["relationships"]),
                    },
                })
            elif detail["status"] == "query":
                source = "compiled_report"
            else:
                source = "app_clarification" if detail["status"] == "clarification" else "pipeline_preflight"
            if not correct:
                detail.update({"expected": case.expected, "expected_focus": case.focus})
                if context is not None:
                    detail["context"] = context
                if output is not None and detail["status"] not in {"query", "clarification", "unsupported"}:
                    detail["decision_output"] = output[:8192]
            print(encode_json({
                "case": case.id, "passed": correct, "seconds": elapsed, "decision_source": source,
                "source_preserved": source_preserved, **detail,
            }))
    print(f"{passed}/{len(cases)} passed")
    return passed == len(cases)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--ollama-timeout", type=float, default=60)
    parser.add_argument("--generation-model")
    parser.add_argument("--embedding-model")
    parser.add_argument("--case", action="append", choices=[case.id for case in CASES],
                        help="Run only selected case IDs; repeat for multiple cases")
    args = parser.parse_args()
    if args.live and (not args.generation_model or not args.embedding_model):
        parser.error("Live evaluation needs --generation-model and --embedding-model.")
    try:
        client = OllamaClient(args.ollama_url, args.ollama_timeout) if args.live else None
        selected = tuple(case for case in CASES if case.id in args.case) if args.case else CASES
        success = run(args.live, client, args.generation_model, args.embedding_model, cases=selected)
    except QueryBridgeError as error:
        parser.exit(1, f"{error.code} {error}\n")
    raise SystemExit(0 if success else 1)
