from sqlalchemy import BigInteger, case, column, delete, func, or_, select, text, update, values
from sqlalchemy.dialects.postgresql import insert

from models import AbstractCustomer, CrmEntity, CrmRelatedEntity

owners = AbstractCustomer.__table__
entities = CrmEntity.__table__
links = CrmRelatedEntity.__table__

# Rank each field independently so moving a link never changes the priority of its data.
MOVE_LINKS = text("""
    WITH moves AS (
        SELECT * FROM unnest(CAST(:sources AS bigint[]), CAST(:targets AS bigint[]))
            AS pair(source_id, target_id)
    ), moved AS (
        SELECT moves.target_id, link.*
        FROM crm_related_entity AS link JOIN moves ON link.owner_id = moves.source_id
    ), affected AS (
        SELECT DISTINCT target_id, kind, crm_id FROM moved
    ), candidates AS (
        SELECT * FROM moved
        UNION ALL
        SELECT affected.target_id, link.*
        FROM crm_related_entity AS link
        JOIN affected ON (link.owner_id, link.kind, link.crm_id) =
                         (affected.target_id, affected.kind, affected.crm_id)
    ), fields AS (
        SELECT target_id, kind, crm_id, part, field.key, field.value,
            seen_run = CAST(:run_id AS uuid) AS seen,
            COALESCE(
                CASE WHEN merge_order ->> 'run' = CAST(:run_id AS text) THEN merge_order -> part -> field.key END,
                jsonb_build_array(0, owner_id)
            ) AS priority
        FROM candidates
        CROSS JOIN (VALUES ('general'), ('api_value')) AS parts(part)
        LEFT JOIN LATERAL jsonb_each(payload -> part) AS field ON true
    ), merged_parts AS (
        SELECT target_id, kind, crm_id, part,
            COALESCE(jsonb_object_agg(key, value ORDER BY
                (priority ->> 0)::bigint, (priority ->> 1)::bigint DESC
            ) FILTER (WHERE key IS NOT NULL), '{}'::jsonb) AS data,
            COALESCE(jsonb_object_agg(key, priority ORDER BY
                (priority ->> 0)::bigint, (priority ->> 1)::bigint DESC
            ) FILTER (WHERE key IS NOT NULL), '{}'::jsonb) AS ranks,
            bool_or(seen) AS seen
        FROM fields GROUP BY target_id, kind, crm_id, part
    )
    INSERT INTO crm_related_entity (owner_id, kind, crm_id, payload, seen_run, merge_order)
    SELECT target_id, kind, crm_id, jsonb_object_agg(part, data),
        CASE WHEN bool_or(seen) THEN CAST(:run_id AS uuid) END,
        jsonb_object_agg(part, ranks) || jsonb_build_object('run', CAST(:run_id AS text))
    FROM merged_parts GROUP BY target_id, kind, crm_id
    ON CONFLICT (owner_id, kind, crm_id) DO UPDATE SET
        payload = excluded.payload, seen_run = excluded.seen_run, merge_order = excluded.merge_order
""")


def _merge_payload(stored, incoming):
    return func.jsonb_build_object(
        "general", stored["general"].op("||")(incoming["general"]),
        "api_value", stored["api_value"].op("||")(incoming["api_value"]),
    )


def _marked_for_deletion(name):
    return func.translate(name, "УДАЛИТЬ", "удалить").like("%удалить%")


class SyncStorage:
    def __init__(self, connection, run_id):
        self.connection = connection
        self.run_id = run_id

    def ownership_rows(self):
        columns = entities.c
        statement = select(columns.kind, columns.crm_id, columns.owner_id, columns.login)
        return self.connection.execute(statement.execution_options(yield_per=1000))

    def create_owners(self, count):
        if not count:
            return []
        statement = text("""
            INSERT INTO abstract_customer (id)
            SELECT nextval(pg_get_serial_sequence('abstract_customer', 'id'))
            FROM generate_series(1, :count)
            RETURNING id
        """)
        return self.connection.execute(statement, {"count": count}).scalars().all()

    def merge_owners(self, moves):
        if not moves:
            return
        sources = [source for source, _ in moves]
        targets = [target for _, target in moves]
        self.connection.execute(MOVE_LINKS, {"sources": sources, "targets": targets, "run_id": str(self.run_id)})
        mapping = values(
            column("source_id", BigInteger), column("target_id", BigInteger), name="owner_moves",
        ).data(moves)
        self.connection.execute(
            update(entities)
            .where(entities.c.owner_id == mapping.c.source_id)
            .values(owner_id=mapping.c.target_id)
        )
        self.connection.execute(delete(owners).where(owners.c.id.in_(sources)))

    def upsert_entities(self, rows):
        if not rows:
            return
        statement = insert(entities).values([{**row, "seen_run": self.run_id} for row in rows])
        self.connection.execute(statement.on_conflict_do_update(
            index_elements=["kind", "crm_id"],
            set_={
                name: statement.excluded[name]
                for name in ("owner_id", "login", "name", "payload", "seen_run")
            },
        ))

    def upsert_links(self, rows):
        run = str(self.run_id)
        statement = insert(links).values([
            {**row, "seen_run": self.run_id, "merge_order": {**row["merge_order"], "run": run}}
            for row in rows
        ])
        incoming = statement.excluded
        order = _merge_payload(links.c.merge_order, incoming.merge_order).op("||")(
            func.jsonb_build_object("run", run)
        )
        self.connection.execute(statement.on_conflict_do_update(
            index_elements=["owner_id", "kind", "crm_id"],
            set_={
                "payload": _merge_payload(links.c.payload, incoming.payload),
                "seen_run": incoming.seen_run,
                "merge_order": case(
                    (links.c.merge_order["run"].as_string() == run, order),
                    else_=incoming.merge_order,
                ),
            },
        ))

    def touch_owners(self, ids):
        if ids:
            self.connection.execute(
                update(owners).where(owners.c.id.in_(ids)).values(updated_at=func.now())
            )

    def prune(self):
        self.connection.execute(delete(links).where(or_(
            links.c.seen_run.is_distinct_from(self.run_id),
            _marked_for_deletion(links.c.payload["general"]["name"].as_string()),
        )))
        self.connection.execute(delete(entities).where(or_(
            entities.c.seen_run.is_distinct_from(self.run_id),
            _marked_for_deletion(entities.c.name),
        )))
        remaining = select(1).where(entities.c.owner_id == owners.c.id).exists()
        self.connection.execute(delete(owners).where(~remaining))
