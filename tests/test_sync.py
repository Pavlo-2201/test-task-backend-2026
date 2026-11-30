import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from flask import Flask
from sqlalchemy import create_engine, delete, event, func, insert, select, text
from sqlalchemy.schema import CreateSchema, DropSchema

from amocrm import COMPANIES, CONTACTS, CUSTOMERS, LEADS, AmoCrmError, Customer, Lead
from main import batches, collect_leads_customers
from models import AbstractCustomer, CrmEntity, CrmRelatedEntity, db


def customer(crm_id, login=None, name="Customer", contacts=(), companies=(), status_id=1):
    return Customer(
        id=crm_id, name=name, status_id=status_id, next_price=None, next_date=None,
        responsible_user_id=None, periodicity=None, created_by=None, updated_by=None,
        created_at=None, updated_at=None, closest_task_at=None, is_deleted=False, ltv=None,
        purchases_count=None, average_check=None, account_id=None,
        custom_fields_values={"Логин": {"value": login}} if login else None,
        _embedded={CONTACTS: list(contacts), COMPANIES: list(companies)},
    )


def lead(crm_id, login=None, name="Lead", contacts=(), status_id=1):
    return Lead(
        id=crm_id, name=name, status_id=status_id,
        custom_fields_values={"Логин": {"value": login}} if login else None,
        _embedded={CONTACTS: list(contacts)},
    )


def crm_response(status, payload=None):
    return Mock(status_code=status, json=Mock(return_value=payload),
                url="https://crm.example.test/leads", request=Mock(method="GET"))


class PostgresCase(unittest.TestCase):
    def setUp(self):
        url = os.environ.get("TEST_DATABASE_URL")
        if not url:
            self.skipTest("Set TEST_DATABASE_URL to a PostgreSQL database")

        schema = f"crm_test_{uuid4().hex}"
        admin = create_engine(url)
        self.addCleanup(admin.dispose)
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        self.addCleanup(self.drop_schema, admin, schema)

        app = Flask(__name__)
        app.config.update(
            SQLALCHEMY_DATABASE_URI=url,
            SQLALCHEMY_ENGINE_OPTIONS={"connect_args": {"options": f"-csearch_path={schema}"}},
        )
        db.init_app(app)
        context = app.app_context()
        context.push()
        self.addCleanup(context.pop)
        self.addCleanup(db.engine.dispose)
        self.assertEqual(self.scalar(select(func.current_schema())), schema)

    @staticmethod
    def drop_schema(engine, schema):
        with engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))

    @staticmethod
    def scalar(statement):
        with db.engine.connect() as connection:
            return connection.execute(statement).scalar_one_or_none()


class SyncTests(PostgresCase):
    def setUp(self):
        super().setUp()
        db.create_all()

    def seed_owner(self, entities, contacts=(), send_methods=None):
        with db.engine.begin() as connection:
            owner_id = connection.execute(
                insert(AbstractCustomer).values(send_methods=send_methods).returning(AbstractCustomer.id)
            ).scalar_one()
            connection.execute(insert(CrmEntity), [
                dict(owner_id=owner_id, kind=kind, crm_id=crm_id, login=login, name="old",
                     payload={"general": {"id": crm_id, "login": login, "name": "old"}, "api_value": {}})
                for kind, crm_id, login in entities
            ])
            if contacts:
                connection.execute(insert(CrmRelatedEntity), [
                    dict(owner_id=owner_id, kind=CONTACTS, crm_id=item["id"],
                         payload={"general": item, "api_value": item})
                    for item in contacts
                ])
        return owner_id

    @staticmethod
    def sync(customers=(), leads=(), full=True):
        with patch("main.amocrm_get", side_effect=lambda cls, **_: iter(customers if cls is Customer else leads)):
            collect_leads_customers(is_full=full)

    def owner_of(self, kind, crm_id):
        return self.scalar(select(CrmEntity.owner_id).where(CrmEntity.kind == kind, CrmEntity.crm_id == crm_id))

    def test_customer_crm_id_has_priority_and_customer_without_login_is_skipped(self):
        existing = self.seed_owner([(CUSTOMERS, 1, "old-login")])
        self.seed_owner([(LEADS, 3, "shared")])

        self.sync([customer(1, "shared"), customer(2)], [lead(3)], full=False)

        self.assertEqual(self.owner_of(CUSTOMERS, 1), existing)
        self.assertIsNone(self.owner_of(CUSTOMERS, 2))
        login = self.scalar(select(CrmEntity.login).where(CrmEntity.kind == CUSTOMERS, CrmEntity.crm_id == 1))
        self.assertEqual(login, "shared")

    def test_customer_login_is_ambiguous_only_across_distinct_owners(self):
        same = self.seed_owner([(LEADS, 1, "same"), (LEADS, 2, "same")])
        left = self.seed_owner([(LEADS, 3, "ambiguous")])
        right = self.seed_owner([(LEADS, 4, "ambiguous")])

        self.sync([customer(10, "same"), customer(20, "ambiguous")], full=False)

        self.assertEqual(self.owner_of(CUSTOMERS, 10), same)
        self.assertIsNotNone(self.owner_of(CUSTOMERS, 20))
        self.assertNotIn(self.owner_of(CUSTOMERS, 20), {left, right})

    def test_lead_falls_back_to_unique_customer_login_or_creates_an_owner(self):
        with patch("main.batches", side_effect=lambda items: batches(items, size=1)):
            self.sync(
                [customer(1, "one"), customer(2, "two"), customer(3, "two")],
                [lead(10, "one"), lead(20, "two"), lead(30)],
            )

        self.assertEqual(self.owner_of(LEADS, 10), self.owner_of(CUSTOMERS, 1))
        self.assertNotIn(self.owner_of(LEADS, 20), {self.owner_of(CUSTOMERS, 2), self.owner_of(CUSTOMERS, 3)})
        self.assertIsNotNone(self.owner_of(LEADS, 30))

    def test_same_batch_merges_keep_lead_owner_and_all_link_details(self):
        send_methods = [{"type": "mail", "value": "winner@example.test"}]
        left = self.seed_owner([(CUSTOMERS, 1, "left")], contacts=[{"id": 9, "name": "Contact"}])
        right = self.seed_owner([(CUSTOMERS, 2, "right")], contacts=[{"id": 9, "phone": "123"}])
        winner = self.seed_owner([(LEADS, 10, None), (LEADS, 20, None)], send_methods=send_methods)

        self.sync(
            [customer(1, "left", contacts=[{"id": 9}]), customer(2, "right", contacts=[{"id": "9"}])],
            [lead("10", "left", "new lead", contacts=[{"id": "9"}, {"id": 9}]), lead(20, "right")],
        )

        for kind, crm_id in ((CUSTOMERS, 1), (CUSTOMERS, 2), (LEADS, 10), (LEADS, 20)):
            self.assertEqual(self.owner_of(kind, crm_id), winner)
        self.assertIsNone(self.scalar(select(AbstractCustomer.id).where(AbstractCustomer.id.in_([left, right]))))
        self.assertEqual(self.scalar(select(AbstractCustomer.send_methods)), send_methods)
        self.assertEqual(self.scalar(select(CrmEntity.name).where(CrmEntity.kind == LEADS, CrmEntity.crm_id == 10)),
                         "new lead")
        payload = self.scalar(select(CrmRelatedEntity.payload))
        self.assertEqual(payload["general"]["name"], "Contact")
        self.assertEqual(payload["general"]["phone"], "123")

    def test_conflicting_link_fields_have_the_same_result_at_different_batch_sizes(self):
        outcomes = []
        for size in (1, 500):
            with self.subTest(batch_size=size):
                left = self.seed_owner([(CUSTOMERS, 1, "left")], contacts=[
                    {"id": 9, "name": "Удалить"}, {"id": 10, "phone": "123"},
                ])
                right = self.seed_owner([(CUSTOMERS, 2, "right")], contacts=[
                    {"id": 9, "name": "Active"}, {"id": 10, "phone": "456"},
                ])
                self.assertLess(left, right)
                winner = self.seed_owner([(LEADS, 10, None), (LEADS, 20, None)])

                with patch("main.batches", side_effect=lambda items: batches(items, size=size)):
                    self.sync(
                        [customer(1, "left", contacts=[{"id": 9}, {"id": 10, "name": "Удалить"}]),
                         customer(2, "right", contacts=[{"id": 9}, {"id": 10, "name": "Active"}])],
                        [lead(10, "right", contacts=[{"id": 10, "phone": "789"}]), lead(20, "left")],
                    )

                self.assertEqual(self.scalar(select(CrmRelatedEntity.owner_id)), winner)
                self.assertEqual(self.scalar(select(CrmRelatedEntity.crm_id)), 10)
                payload = self.scalar(select(CrmRelatedEntity.payload))
                self.assertEqual(payload["general"], {"id": 10, "name": "Active", "phone": "789"})
                outcomes.append(payload)
                with db.engine.begin() as connection:
                    connection.execute(delete(AbstractCustomer))
        self.assertEqual(outcomes[0], outcomes[1])

    def test_chained_merges_move_into_final_lead_owner(self):
        first = self.seed_owner([(CUSTOMERS, 1, "A")])
        second = self.seed_owner([(CUSTOMERS, 2, "B"), (LEADS, 10, "old")])
        third = self.seed_owner([(LEADS, 20, "older")])

        self.sync([customer(1, "A"), customer(2, "B")], [lead(10, "A"), lead(20, "B")])

        self.assertEqual(self.owner_of(CUSTOMERS, 1), third)
        self.assertEqual(self.owner_of(CUSTOMERS, 2), third)
        self.assertEqual(self.owner_of(LEADS, 10), third)
        self.assertIsNone(self.scalar(select(AbstractCustomer.id).where(AbstractCustomer.id.in_([first, second]))))

    def test_full_cleanup_by_presence_and_marker(self):
        kept = self.seed_owner([
            (CUSTOMERS, 1, "keep"), (CUSTOMERS, 2, "missing"), (LEADS, 10, "keep"),
        ], contacts=[{"id": 7, "name": "old contact"}])
        self.seed_owner([(CUSTOMERS, 3, "missing owner")])

        self.sync(
            [customer(1, "keep", None, contacts=[{"id": 8, "name": "Надо УдАлИтЬ"}],
                      companies=[{"id": 9, "name": "Company"}]),
             customer(4, "marked owner", "УДАЛИТЬ")],
            [lead(10, "keep", contacts=[{"id": 12}]), lead(11, "keep", "Удалить сделку")],
        )

        self.assertEqual(self.scalar(select(AbstractCustomer.id)), kept)
        self.assertEqual(self.scalar(select(func.count()).select_from(CrmEntity)), 2)
        self.assertEqual(self.owner_of(CUSTOMERS, 1), kept)
        self.assertEqual(self.owner_of(LEADS, 10), kept)
        with db.engine.connect() as connection:
            links = connection.execute(select(CrmRelatedEntity.kind, CrmRelatedEntity.crm_id)).all()
        self.assertCountEqual(links, [(COMPANIES, 9), (CONTACTS, 12)])

        self.sync()
        self.assertEqual(self.scalar(select(func.count()).select_from(AbstractCustomer)), 0)

    def test_interrupted_full_snapshot_rolls_back_partial_writes(self):
        existing = self.seed_owner([(CUSTOMERS, 1, "old")], contacts=[{"id": 7, "name": "old contact"}])

        def broken_stream(item):
            yield item
            raise RuntimeError("CRM connection interrupted")

        for customer_stream, lead_stream in (
            (broken_stream(customer(1, "changed")), ()),
            ([customer(1, "changed")], broken_stream(lead(2))),
        ):
            with patch("main.batches", side_effect=lambda items: batches(items, size=1)):
                with self.assertRaisesRegex(RuntimeError, "CRM connection interrupted"):
                    self.sync(customer_stream, lead_stream)
            self.assertEqual(self.owner_of(CUSTOMERS, 1), existing)
            self.assertEqual(self.scalar(select(CrmEntity.login)), "old")
            self.assertEqual(self.scalar(select(CrmRelatedEntity.crm_id)), 7)

    def test_204_after_next_rolls_back_instead_of_pruning(self):
        existing = self.seed_owner([(LEADS, 1, None), (LEADS, 2, None)])
        next_url = "https://crm.example.test/leads?page=2"
        responses = [
            crm_response(204),
            crm_response(200, {"_embedded": {LEADS: [{"id": 1, "name": "changed"}]},
                               "_links": {"next": {"href": next_url}}}),
            crm_response(204),
        ]
        with patch("amocrm.requests.get", side_effect=responses) as get, patch("amocrm.time.sleep"):
            with patch("main.batches", side_effect=lambda items: batches(items, size=1)):
                with self.assertRaisesRegex(AmoCrmError, "HTTP 204 for a promised next page"):
                    collect_leads_customers()

        self.assertEqual(get.call_args.args[0], next_url)
        self.assertEqual(self.owner_of(LEADS, 2), existing)
        self.assertEqual(self.scalar(select(CrmEntity.name).where(CrmEntity.crm_id == 1)), "old")

    def test_first_page_204_and_last_page_without_next_allow_pruning(self):
        self.seed_owner([(LEADS, 1, None), (LEADS, 2, None), (LEADS, 3, None)])
        responses = [
            crm_response(204),
            crm_response(200, {"_embedded": {LEADS: [{"id": 1}]},
                               "_links": {"next": {"href": "https://crm.example.test/leads?page=2"}}}),
            crm_response(200, {"_embedded": {LEADS: [{"id": 2}]}}),
        ]
        with patch("amocrm.requests.get", side_effect=responses), patch("amocrm.time.sleep"):
            collect_leads_customers()

        self.assertIsNotNone(self.owner_of(LEADS, 1))
        self.assertIsNotNone(self.owner_of(LEADS, 2))
        self.assertIsNone(self.owner_of(LEADS, 3))

    def test_partial_sync_skips_closed_statuses_and_preserves_absent_or_marked_data(self):
        existing = self.seed_owner([(CUSTOMERS, 1, "existing")])
        self.sync(
            [customer(2, "skip", status_id=111349), customer(3, "keep")],
            [lead(10, "skip", status_id=143), lead(20, "keep", "УДАЛИТЬ")],
            full=False,
        )

        self.assertEqual(self.owner_of(CUSTOMERS, 1), existing)
        self.assertIsNone(self.owner_of(CUSTOMERS, 2))
        self.assertIsNone(self.owner_of(LEADS, 10))
        self.assertEqual(self.owner_of(LEADS, 20), self.owner_of(CUSTOMERS, 3))

    def test_database_statements_scale_with_batches(self):
        statements = []

        def count_statement(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement.split(maxsplit=1)[0])

        event.listen(db.engine, "before_cursor_execute", count_statement)
        try:
            self.sync(leads=(lead(index, contacts=[{"id": index}]) for index in range(1, 1102)))
        finally:
            event.remove(db.engine, "before_cursor_execute", count_statement)

        self.assertLessEqual(len(statements), 25, statements)
        self.assertEqual(self.scalar(select(func.count()).select_from(CrmEntity)), 1101)
        self.assertEqual(self.scalar(select(func.count()).select_from(CrmRelatedEntity)), 1101)


class MigrationTests(PostgresCase):
    def migrate(self, filename):
        script = Path(__file__).resolve().parent.parent / "migrations" / filename
        with db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(script.read_text(encoding="utf-8"))

    def test_migration_imports_legacy_arrays_and_rollback_restores_current_payloads(self):
        with db.engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE TABLE abstract_customer (
                    id bigserial PRIMARY KEY, amo_customers jsonb, amo_leads jsonb,
                    amo_contacts jsonb, amo_companies jsonb, send_methods jsonb,
                    created_at timestamp DEFAULT now(), updated_at timestamp
                )
            """)
            connection.exec_driver_sql("""
                INSERT INTO abstract_customer (amo_customers, amo_leads, amo_contacts, amo_companies, send_methods)
                VALUES (
                    '[{"general":{"id":1,"login":"first","name":"old"}},
                      {"general":{"id":"1","login":"new","name":"customer"}}, {"general":{}}]',
                    '[{"general":{"id":2,"login":"new","name":"lead"}}]',
                    '[{"general":{"id":3,"name":"contact"}}]', 'null', '[{"type":"mail"}]'
                ), ('[{"general":{"id":1,"login":"duplicate"}}]', NULL, NULL, NULL, NULL)
            """)

        self.migrate("001_crm_entities.sql")
        self.migrate("002_crm_link_merge_order.sql")

        self.assertEqual(self.scalar(select(func.count()).select_from(CrmEntity)), 2)
        self.assertEqual(self.scalar(select(CrmEntity.name).where(CrmEntity.kind == CUSTOMERS)), "customer")
        self.assertEqual(self.scalar(select(CrmEntity.owner_id).where(CrmEntity.kind == LEADS)), 1)
        self.assertEqual(self.scalar(select(CrmRelatedEntity.payload))["general"]["name"], "contact")
        self.assertIsNone(self.scalar(select(CrmRelatedEntity.merge_order)))
        self.assertEqual(self.scalar(select(AbstractCustomer.send_methods).where(AbstractCustomer.id == 1)),
                         [{"type": "mail"}])

        self.migrate("001_crm_entities.down.sql")

        payloads = self.scalar(text("SELECT amo_customers FROM abstract_customer WHERE id = 1"))
        self.assertEqual([item["general"]["name"] for item in payloads], ["customer"])
        self.assertEqual(self.scalar(text("SELECT to_regclass('crm_entity')")), None)
