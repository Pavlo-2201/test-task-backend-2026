from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, MetaData, Text, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import mapped_column

db = SQLAlchemy(metadata=MetaData(naming_convention={
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}))


class AbstractCustomer(db.Model):
    __tablename__ = "abstract_customer"

    id = mapped_column(BigInteger, primary_key=True)
    send_methods = mapped_column(JSONB)
    created_at = mapped_column(DateTime, server_default=func.now())
    updated_at = mapped_column(DateTime, onupdate=func.now())


class CrmEntity(db.Model):
    """A CRM customer or lead. A shared owner ID connects the two kinds."""

    __tablename__ = "crm_entity"
    __table_args__ = (
        CheckConstraint("kind IN ('customers', 'leads')", name="kind"),
        Index("ix_crm_entity_login", "kind", "login"),
        Index("ix_crm_entity_name", "kind", "name"),
        Index("ix_crm_entity_owner", "owner_id"),
    )

    kind = mapped_column(Text, primary_key=True)
    crm_id = mapped_column(BigInteger, primary_key=True)
    owner_id = mapped_column(BigInteger, ForeignKey("abstract_customer.id", ondelete="CASCADE"), nullable=False)
    login = mapped_column(Text)
    name = mapped_column(Text)
    payload = mapped_column(JSONB, nullable=False)
    seen_run = mapped_column(Uuid)


class CrmRelatedEntity(db.Model):
    """A contact or company can be linked to multiple owners."""

    __tablename__ = "crm_related_entity"
    __table_args__ = (
        CheckConstraint("kind IN ('contacts', 'companies')", name="kind"),
    )

    owner_id = mapped_column(BigInteger, ForeignKey("abstract_customer.id", ondelete="CASCADE"), primary_key=True)
    kind = mapped_column(Text, primary_key=True)
    crm_id = mapped_column(BigInteger, primary_key=True)
    payload = mapped_column(JSONB, nullable=False)
    seen_run = mapped_column(Uuid)
    merge_order = mapped_column(JSONB)
