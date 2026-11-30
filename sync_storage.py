from sqlalchemy import BigInteger, Text, case, column, delete, func, literal_column, or_, select, text, true, update, values
from sqlalchemy.dialects.postgresql import aggregate_order_by, insert

from models import AbstractCustomer, CrmEntity, CrmRelatedEntity

owners = AbstractCustomer.__table__
entities = CrmEntity.__table__
links = CrmRelatedEntity.__table__


def _merge_payload(stored, incoming):
    return func.jsonb_build_object(
        "general", stored["general"].op("||")(incoming["general"]),
        "api_value", stored["api_value"].op("||")(incoming["api_value"]),
    )


def _marked_for_deletion(name):
    return func.translate(name, "УДАЛИТЬ", "удалить").like("%удалить%")


def _links_to_move(mapping, run_id):
    moving = (
        select(mapping.c.target_id, links.c.kind, links.c.crm_id, links.c.payload, links.c.seen_run, links.c.owner_id)
        .select_from(links.join(mapping, links.c.owner_id == mapping.c.source_id))
        .cte("moving_links")
    )
    parts = values(column("part", Text), name="parts").data([("general",), ("api_value",)])
    item = func.jsonb_each(moving.c.payload[parts.c.part]).table_valued("key", "value").lateral("item")
    fresh = moving.c.seen_run.is_not_distinct_from(run_id)
    # Fold every source link. Fresh data wins per key, then the lowest source ID.
    merged_parts = (
        select(
            moving.c.target_id,
            moving.c.kind,
            moving.c.crm_id,
            parts.c.part,
            func.coalesce(
                func.jsonb_object_agg(item.c.key, aggregate_order_by(item.c.value, fresh, moving.c.owner_id.desc()))
                .filter(item.c.key.is_not(None)),
                literal_column("'{}'::jsonb"),
            ).label("data"),
            func.bool_or(fresh).label("seen"),
        )
        .select_from(moving.join(parts, true()).outerjoin(item, true()))
        .group_by(moving.c.target_id, moving.c.kind, moving.c.crm_id, parts.c.part)
        .subquery()
    )
    return select(
        merged_parts.c.target_id,
        merged_parts.c.kind,
        merged_parts.c.crm_id,
        func.jsonb_object_agg(merged_parts.c.part, merged_parts.c.data),
        case((func.bool_or(merged_parts.c.seen), run_id)),
    ).group_by(merged_parts.c.target_id, merged_parts.c.kind, merged_parts.c.crm_id)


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
        mapping = values(
            column("source_id", BigInteger), column("target_id", BigInteger), name="owner_moves",
        ).data(moves)
        columns = links.c
        insert_links = insert(links).from_select(
            ["owner_id", "kind", "crm_id", "payload", "seen_run"], _links_to_move(mapping, self.run_id),
        )
        incoming = insert_links.excluded
        source_seen = incoming.seen_run == self.run_id
        prefer_source = source_seen & columns.seen_run.is_distinct_from(self.run_id)
        self.connection.execute(insert_links.on_conflict_do_update(
            index_elements=["owner_id", "kind", "crm_id"],
            set_={
                "payload": case(
                    (prefer_source, _merge_payload(columns.payload, incoming.payload)),
                    else_=_merge_payload(incoming.payload, columns.payload),
                ),
                "seen_run": case((source_seen, incoming.seen_run), else_=columns.seen_run),
            },
        ))
        self.connection.execute(
            update(entities)
            .where(entities.c.owner_id == mapping.c.source_id)
            .values(owner_id=mapping.c.target_id)
        )
        self.connection.execute(delete(owners).where(owners.c.id.in_([source for source, _ in moves])))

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
        statement = insert(links).values([{**row, "seen_run": self.run_id} for row in rows])
        self.connection.execute(statement.on_conflict_do_update(
            index_elements=["owner_id", "kind", "crm_id"],
            set_={
                "payload": _merge_payload(links.c.payload, statement.excluded.payload),
                "seen_run": statement.excluded.seen_run,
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
