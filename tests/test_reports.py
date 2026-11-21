import json
import sqlite3
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from querybridge import SQLiteConnector
from querybridge.connector import SchemaChangedError
from querybridge.decisions import Clarification, Unsupported
from querybridge.pipeline import QueryPipeline
from querybridge.profiles import BusinessProfile
from querybridge.reports import ReportPlanError

from .fixtures import create_concessions, create_library


class CompiledReportTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "report.sqlite"
        create_concessions(self.db)
        self.write("""
            UPDATE events SET id = 17 WHERE id = 1;
            UPDATE events SET id = 83 WHERE id = 2;
            UPDATE sale_transactions SET event_id = CASE event_id WHEN 1 THEN 17 ELSE 83 END;
            UPDATE products SET name = 'Lemon Ice' WHERE id = 10;
            UPDATE sale_transaction_items SET quantity = 7, revenue_cents = 1301 WHERE id = 1;
            UPDATE sale_transaction_items SET quantity = 5 WHERE id = 3;
        """)
        profile = BusinessProfile.load(Path(__file__).resolve().parents[1] / "profiles/concessions.json")
        self.connector = SQLiteConnector(self.db)
        self.pipeline = QueryPipeline(self.db, self.connector, profile, Mock(), Mock())

    def write(self, sql):
        with closing(sqlite3.connect(self.db)) as writer:
            writer.executescript(sql)
            writer.commit()

    def check(self, question, expected):
        before = self.db.read_bytes()
        answer = self.pipeline.ask(question)
        self.pipeline.generate.assert_not_called()
        self.assertEqual(before, self.db.read_bytes())
        self.assertEqual(answer.result.rows, expected, question)
        return answer

    def test_units_and_revenue_resolve_event_and_product_independently(self):
        for question, expected in (
            ("At event 17, show paid items of Lemon Ice", 7),
            ("How many paid Lemon Ice units were sold for the active event?", 7),
            ('Show Lemon Ice units for event named "Fall fair" including free sales', 12),
            ("Give me total recorded revenue for Lemon Ice at the active event", 1301),
            ("Give me paid units at inactive event 83", 2),
            ("Sum paid units across all events", 10),
            ("For the active event, how many units of Lemon Ice did we sell, paid only?", 7),
            ("How many reversed sales were there at event #17?", 1),
        ):
            with self.subTest(question=question):
                answer = self.check(question, ((expected,),))
                if "Lemon Ice" in question:
                    self.assertEqual(answer.parameters["product_id"], 10)
                    self.assertEqual(answer.parameters["event_id"], 17)
                    self.assertIn("p.id = :product_id", answer.result.sql)
                    self.assertNotIn("Lemon Ice", answer.result.sql)

    def test_quoted_product_name_is_not_an_event_clause(self):
        self.write("""UPDATE products SET name = 'Tea, "event 83"' WHERE id = 10""")
        self.check('Show paid units of "Tea, ""event 83""" at event 17', ((7,),))
        self.check('How many paid "Tea, ""event 83""" units were sold at event 17?', ((7,),))

    def test_quoted_entity_names_do_not_trigger_or_suppress_clarification(self):
        db = self.db.with_name("quoted.sqlite")
        create_concessions(db)
        with closing(sqlite3.connect(db)) as writer:
            writer.execute("UPDATE products SET name = 'Yesterday' WHERE name = 'Water'")
            writer.execute("UPDATE events SET name = 'Waste' WHERE id = 1")
            writer.commit()
        pipeline = QueryPipeline(db, SQLiteConnector(db), self.pipeline.profile, Mock(), Mock())
        before = db.read_bytes()
        question = 'How many paid "Yesterday" units were sold at event named "Waste"?'
        answer = pipeline.ask(question)
        self.assertEqual(answer.result.rows, ((2,),))
        self.assertEqual((answer.parameters["event_id"], answer.parameters["product_id"]), (1, 10))
        for request, topic in (
            (question.rstrip("?") + " yesterday?", "timezone"),
            ('How much waste was there at event named "Waste"?', "manual"),
            ('How much waste was there for product "recorded waste"?', "manual"),
            ('How much "waste" was recorded at event named "Waste"?', "manual"),
            ('How much recorded revenue did event 1 make "yesterday"?', "timezone"),
        ):
            with self.subTest(request=request):
                clarification = pipeline.ask(request)
                self.assertIsInstance(clarification, Clarification)
                self.assertIn(topic, clarification.question)
        pipeline.generate.assert_not_called()
        self.assertEqual(db.read_bytes(), before)

    def test_event_alternatives_clarify_in_either_position(self):
        self.pipeline.connector = Mock(wraps=self.connector)
        self.pipeline.index.retrieve.return_value = {}
        self.pipeline.generate.return_value = '{"kind":"unsupported","reason":"Reached fallback."}'
        for question in (
            "Show paid units for event 1 or event 2",
            "For event 1 or event 2, show paid units",
            "Show units for event 1 or event 2 including free units",
            "Show units for event 1 or event 2, including free units",
            "For event 1 or event 2, show units including free units",
        ):
            with self.subTest(question=question):
                answer = self.pipeline.ask(question)
                self.assertIsInstance(answer, Clarification)
                self.assertIn("event", answer.question)
        self.pipeline.index.retrieve.assert_not_called()
        self.pipeline.generate.assert_not_called()
        self.pipeline.connector.read_queries.assert_not_called()
        self.pipeline.connector.execute.assert_not_called()

    def test_changed_boundaries_are_half_open_across_event_states(self):
        self.write("""
            UPDATE sale_transactions SET created_at = '2028-03-01T10:00:00.000000Z';
            UPDATE sale_transactions SET created_at = '2028-03-01T10:00:00.000001+00:00' WHERE id = 100;
            UPDATE sale_transactions SET created_at = '2028-03-01T10:00:00.000002Z' WHERE id = 105;
            UPDATE sale_transactions SET created_at = '2028-03-01T10:00:00.000003+00:00' WHERE id = 101;
        """)
        window = "from 2028-03-01 10:00:00.000001 UTC inclusive to 2028-03-01 10:00:00.000003 UTC exclusive"
        answer = self.check(f"Across all events, show completed transaction identifiers {window}", ((100,), (105,)))
        self.assertEqual(answer.parameters["start_utc"], "2028-03-01T10:00:00.000001Z")
        self.assertEqual(answer.parameters["end_utc"], "2028-03-01T10:00:00.000003Z")
        self.check(f"Give me completed revenue for every event {window}", ((1000,),))
        self.check(f"Give me completed revenue for event ID 83 {window}", ((600,),))
        before_end = window.replace(" to ", " to before ").removesuffix(" exclusive")
        self.check(f"Give me completed revenue for event ID 83 {before_end}", ((600,),))

    def test_missing_conflicting_and_ambiguous_inputs_clarify_before_report(self):
        self.write("""UPDATE products SET name = 'Lemon Ice' WHERE id = 20""")
        for question in (
            "Show paid units",
            "Show paid units for event 17 or the active event",
            "Show paid units for events 17 and 83",
            "Show paid units for active event 83",
            "Show paid units for event 99999",
            "Show paid units of Lemon Ice for event 17",
            "Show recorded revenue for Missing Product at event 17",
            "Show paid units at event 17 including free units",
            "List completed transaction ids for all events from 2028-01-01 00:00 UTC",
        ):
            with self.subTest(question=question):
                self.assertIsInstance(self.pipeline.ask(question), Clarification)
        self.pipeline.generate.assert_not_called()

    def test_schema_mismatch_before_entity_lookups(self):
        self.write("ALTER TABLE sale_transaction_items RENAME COLUMN product_id TO old_product")
        self.pipeline.connector = Mock(wraps=self.connector)
        with self.assertRaises(ReportPlanError):
            self.pipeline.ask("Give me paid units of Lemon Ice for event 17")
        self.pipeline.connector.read_queries.assert_not_called()
        self.pipeline.generate.assert_not_called()

    def test_compiled_execution_checks_inspected_fingerprint(self):
        schema = self.connector.inspect()
        self.write("ALTER TABLE products ADD COLUMN new_price INTEGER")
        self.pipeline.connector = Mock(wraps=self.connector)
        self.pipeline.connector.inspect.return_value = schema
        with self.assertRaises(SchemaChangedError):
            self.pipeline.ask("Count reversed sales for event 17")

    def test_product_resolution_and_sum_share_one_snapshot(self):
        self.write("PRAGMA journal_mode=WAL")

        @contextmanager
        def change_sales_after_lookup(**kwargs):
            with self.connector.read_queries(**kwargs) as query:
                def read(sql, params):
                    result = query(sql, params)
                    if sql.startswith("SELECT id FROM products"):
                        self.write("UPDATE sale_transaction_items SET quantity = 40 WHERE id = 1")
                    return result
                yield read

        self.pipeline.connector = Mock(wraps=self.connector)
        self.pipeline.connector.read_queries.side_effect = change_sales_after_lookup
        question = "Show paid units of Lemon Ice at event 17"
        self.assertEqual(self.pipeline.ask(question).result.rows, ((7,),))
        self.pipeline.connector = self.connector
        self.check(question, ((40,),))

    def test_other_profile_and_other_shapes_still_generate(self):
        self.pipeline.index.retrieve.return_value = {"relations": [], "relationships": [], "definitions": []}
        self.pipeline.generate.return_value = '{"kind":"unsupported","reason":"No forecast data."}'
        self.assertIsInstance(self.pipeline.ask("Predict concession sales for next quarter"), Unsupported)
        self.pipeline.profile = BusinessProfile()
        self.assertIsInstance(self.pipeline.ask("Show paid units for event 17"), Unsupported)
        self.assertEqual(self.pipeline.generate.call_count, 2)

    def test_grouped_sum_uses_only_catalog_names_and_the_complete_key(self):
        self.write('''
            CREATE TABLE "Store ""directory""" (district, code, "area ""label""" TEXT, PRIMARY KEY(district, code));
            CREATE TABLE "Toy ""stock""" (district, store, pieces INTEGER,
                FOREIGN KEY(district, store) REFERENCES "Store ""directory""");
            INSERT INTO "Store ""directory""" VALUES ('N', 'A', 'Alpine'), ('S', 'A', 'Beach'), ('S', 'B', 'City');
            INSERT INTO "Toy ""stock""" VALUES ('N', 'A', 31), ('S', 'A', 5), ('S', 'A', 8), ('S', 'B', 2);
        ''')
        self.pipeline.profile = BusinessProfile()
        answer = self.check("Sum toy pieces by store area label, sorted by area label",
                            (("Alpine", 31), ("Beach", 13), ("City", 2)))
        self.assertIn('p."area ""label"""', answer.result.sql)
        self.write('ALTER TABLE "Toy ""stock""" RENAME TO old_stock; CREATE TABLE toy (pieces INTEGER)')
        with self.assertRaises(ReportPlanError):
            self.pipeline.ask("Sum toy pieces by store area label")

    def test_grouped_sum_uses_parent_collation_and_affinity(self):
        self.write("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE branches (district TEXT COLLATE NOCASE, code TEXT, label TEXT,
                                   PRIMARY KEY(district, code));
            CREATE TABLE books (district TEXT, code INTEGER, copies INTEGER,
                                FOREIGN KEY(district, code) REFERENCES branches);
            INSERT INTO branches VALUES ('North', '01', 'North 01'), ('North', '1', 'North 1'),
                                        ('South', '01', 'South 01'), ('South', '1', 'South 1');
            INSERT INTO books VALUES ('north', 1, 7), ('South', 1, 3);
        """)
        with closing(sqlite3.connect(self.db)) as reader:
            self.assertEqual(reader.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.pipeline.profile = BusinessProfile()
        self.check("Sum copies by label, ordered by label", (("North 1", 7), ("South 1", 3)))

    def test_grouped_title_count_reaches_scripted_generator(self):
        db = self.db.with_name("library.sqlite")
        create_library(db)
        sql = ('SELECT p.label, COUNT(c.title) FROM "Book ""catalog""" AS c '
               'JOIN "Library branches" AS p ON p.district = c.district AND p.code = c.branch_code '
               'GROUP BY p.label ORDER BY p.label')
        generate = Mock(return_value=json.dumps({"kind": "query", "sql": sql, "parameters": []}))
        self.pipeline.index.retrieve.return_value = {}
        pipeline = QueryPipeline(db, SQLiteConnector(db), BusinessProfile(), self.pipeline.index, generate)
        before = db.read_bytes()
        question = "Show branch labels and their total number of book titles, ordered alphabetically by label"
        answer = pipeline.ask(question)
        generate.assert_called_once()
        self.assertEqual(json.loads(generate.call_args.args[1])["question"], question)
        self.assertEqual(answer.result.rows, (("North", 2), ("South", 2)))
        self.assertEqual(db.read_bytes(), before)
