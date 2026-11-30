import logging
from itertools import count, islice
from uuid import uuid4

from sqlalchemy import func, select

from abstract_customer import get_customer_json, get_lead_json, get_related_json
from amocrm import COMPANIES, CONTACTS, CUSTOMERS, LEADS, Customer, Lead, amocrm_get
from models import db
from sync_storage import SyncStorage

logger = logging.getLogger(__name__)

BATCH_SIZE = 500


def batches(items, size=BATCH_SIZE):
    items = iter(items)
    while batch := list(islice(items, size)):
        yield batch


def _crm_id(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"Invalid CRM ID: {value!r}")
    return int(value)


class Owner:
    __slots__ = ("id", "logins", "parent")

    def __init__(self, owner_id=None):
        self.id = owner_id
        self.logins = {}
        self.parent = self

    def root(self):
        owner = self
        while owner.parent is not owner:
            owner.parent = owner.parent.parent
            owner = owner.parent
        return owner


class OwnerIndex:
    def __init__(self, rows):
        self.by_crm_id = {}
        self.by_login = {}
        owners = {}
        for kind, crm_id, owner_id, login in rows:
            if owner_id not in owners:
                owners[owner_id] = Owner(owner_id)
            self.record(kind, crm_id, owners[owner_id], login)

    def by_id(self, kind, crm_id):
        match = self.by_crm_id.get((kind, crm_id))
        return match[0].root() if match else None

    def by_unique_login(self, kind, login):
        if not login:
            return None
        owners = self.by_login.get((kind, login))
        if owners and len(owners) == 1:
            return next(iter(owners))
        return None

    def record(self, kind, crm_id, owner, login):
        key = (kind, crm_id)
        previous = self.by_crm_id.get(key)
        if previous:
            previous_owner, previous_login = previous
            if previous_login == login and previous_owner.root() is owner:
                return
            if previous_login:
                self._adjust_login(previous_owner.root(), (kind, previous_login), -1)
        self.by_crm_id[key] = (owner, login)
        if login:
            self._adjust_login(owner, (kind, login), 1)

    def merge(self, winner, loser):
        winner_id = winner.id
        # Keep the larger index in memory and the CRM lead's owner ID in PostgreSQL.
        if len(winner.logins) < len(loser.logins):
            winner, loser = loser, winner
        winner.id = winner_id
        loser.parent = winner
        for key, count in loser.logins.items():
            del self.by_login[key][loser]
            self._adjust_login(winner, key, count)
        loser.logins.clear()
        return winner

    def _adjust_login(self, owner, key, change):
        count = owner.logins.get(key, 0) + change
        owners = self.by_login.setdefault(key, {})
        if count:
            owner.logins[key] = count
            owners[owner] = count
        else:
            del owner.logins[key]
            del owners[owner]
            if not owners:
                del self.by_login[key]


def _sync_batch(storage, index, items, kind, serialize, link_positions):
    entities = {}
    related = []
    merges = []
    for item in items:
        raw_login = item.get_field("Логин")
        login = str(raw_login) if raw_login else None
        if kind == CUSTOMERS and login is None:
            continue

        crm_id = _crm_id(item.id)
        owner = index.by_id(kind, crm_id)
        if kind == LEADS:
            match = index.by_unique_login(CUSTOMERS, login)
            if owner is not None and match is not None and owner is not match:
                if match.id is not None:
                    merges.append((match.id, owner))
                owner = index.merge(owner, match)
            elif owner is None:
                owner = match
        elif owner is None:
            owner = index.by_unique_login(LEADS, login)

        if owner is None:
            owner = Owner()
        index.record(kind, crm_id, owner, login)
        entities[crm_id] = (owner, login, item.name, serialize(item))
        for related_kind in (CONTACTS, COMPANIES):
            related.extend(
                (owner, related_kind, get_related_json(link))
                for link in getattr(item, related_kind, ())
            )

    new_owners = dict.fromkeys(
        owner.root() for owner, _, _, _ in entities.values() if owner.root().id is None
    )
    for owner, owner_id in zip(new_owners, storage.create_owners(len(new_owners))):
        owner.id = owner_id

    moves = [(source_id, owner.root().id) for source_id, owner in merges]
    storage.merge_owners(moves)
    storage.upsert_entities([
        dict(kind=kind, crm_id=crm_id, owner_id=owner.root().id, login=login, name=name, payload=payload)
        for crm_id, (owner, login, name, payload) in entities.items()
    ])

    links = {}
    for owner, related_kind, payload in related:
        key = (owner.root().id, related_kind, _crm_id(payload["general"]["id"]))
        data, order = links.setdefault(key, (
            {"general": {}, "api_value": {}},
            {"general": {}, "api_value": {}},
        ))
        position = next(link_positions)
        for part, fields in payload.items():
            data[part].update(fields)
            order[part].update(dict.fromkeys(fields, (position, 0)))
    for chunk in batches(links.items()):
        storage.upsert_links([
            dict(owner_id=owner_id, kind=related_kind, crm_id=crm_id, payload=payload, merge_order=order)
            for (owner_id, related_kind, crm_id), (payload, order) in chunk
        ])
    storage.touch_owners({owner.root().id for owner, _, _, _ in entities.values()})


def collect_leads_customers(is_full=True):
    """Collect both CRM streams in one transaction, then prune a completed full snapshot."""
    with db.engine.begin() as connection:
        connection.execute(select(func.pg_advisory_xact_lock(func.hashtext("collect_leads_customers"))))
        storage = SyncStorage(connection, uuid4())
        with storage.ownership_rows() as rows:
            index = OwnerIndex(rows)

        streams = (
            (Customer, CUSTOMERS, f"{COMPANIES},{CONTACTS}", 111349, get_customer_json),
            (Lead, LEADS, CONTACTS, 143, get_lead_json),
        )
        link_positions = count(1)
        for entity_class, kind, fields, skip_status, serialize in streams:
            logger.info("Collecting CRM %s (full=%s)", kind, is_full)
            stream = amocrm_get(entity_class, _with=fields)
            if not is_full:
                stream = (item for item in stream if item.status_id != skip_status)
            for batch in batches(stream):
                _sync_batch(storage, index, batch, kind, serialize, link_positions)

        if is_full:
            storage.prune()
