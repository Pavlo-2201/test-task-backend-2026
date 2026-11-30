BEGIN;

LOCK TABLE abstract_customer IN ACCESS EXCLUSIVE MODE;

CREATE TABLE crm_entity (
    kind text NOT NULL,
    crm_id bigint NOT NULL,
    owner_id bigint NOT NULL,
    login text,
    name text,
    payload jsonb NOT NULL,
    seen_run uuid,
    CONSTRAINT pk_crm_entity PRIMARY KEY (kind, crm_id),
    CONSTRAINT ck_crm_entity_kind CHECK (kind IN ('customers', 'leads')),
    CONSTRAINT fk_crm_entity_owner_id_abstract_customer
        FOREIGN KEY (owner_id) REFERENCES abstract_customer (id) ON DELETE CASCADE
);

CREATE TABLE crm_related_entity (
    owner_id bigint NOT NULL,
    kind text NOT NULL,
    crm_id bigint NOT NULL,
    payload jsonb NOT NULL,
    seen_run uuid,
    CONSTRAINT pk_crm_related_entity PRIMARY KEY (owner_id, kind, crm_id),
    CONSTRAINT ck_crm_related_entity_kind CHECK (kind IN ('contacts', 'companies')),
    CONSTRAINT fk_crm_related_entity_owner_id_abstract_customer
        FOREIGN KEY (owner_id) REFERENCES abstract_customer (id) ON DELETE CASCADE
);

CREATE TEMP TABLE legacy_crm_entities ON COMMIT DROP AS
SELECT owner.id AS owner_id, bucket.kind, element.position, element.payload,
    CASE
        WHEN element.payload #>> '{general,id}' ~ '^-?[0-9]{1,19}$' THEN
            CAST(element.payload #>> '{general,id}' AS numeric)
    END AS crm_id
FROM abstract_customer AS owner
CROSS JOIN LATERAL (
    VALUES ('customers', owner.amo_customers), ('leads', owner.amo_leads),
           ('contacts', owner.amo_contacts), ('companies', owner.amo_companies)
) AS bucket (kind, payloads)
CROSS JOIN LATERAL jsonb_array_elements(
    CASE WHEN jsonb_typeof(bucket.payloads) = 'array' THEN bucket.payloads ELSE '[]'::jsonb END
) WITH ORDINALITY AS element (payload, position);

INSERT INTO crm_entity (kind, crm_id, owner_id, login, name, payload)
SELECT DISTINCT ON (kind, crm_id)
    kind, crm_id, owner_id, NULLIF(payload #>> '{general,login}', ''),
    payload #>> '{general,name}', payload
FROM legacy_crm_entities
WHERE kind IN ('customers', 'leads') AND crm_id BETWEEN '-9223372036854775808' AND '9223372036854775807'
ORDER BY kind, crm_id, owner_id, position DESC;

INSERT INTO crm_related_entity (owner_id, kind, crm_id, payload)
SELECT DISTINCT ON (owner_id, kind, crm_id)
    owner_id, kind, crm_id,
    jsonb_build_object(
        'general', payload -> 'general',
        'api_value', CASE WHEN jsonb_typeof(payload -> 'api_value') = 'object'
                         THEN payload -> 'api_value' ELSE '{}'::jsonb END
    )
FROM legacy_crm_entities
WHERE kind IN ('contacts', 'companies') AND crm_id BETWEEN '-9223372036854775808' AND '9223372036854775807'
ORDER BY owner_id, kind, crm_id, position DESC;

CREATE INDEX ix_crm_entity_login ON crm_entity (kind, login);
CREATE INDEX ix_crm_entity_name ON crm_entity (kind, name);
CREATE INDEX ix_crm_entity_owner ON crm_entity (owner_id);

ALTER TABLE abstract_customer
    DROP COLUMN amo_customers,
    DROP COLUMN amo_leads,
    DROP COLUMN amo_contacts,
    DROP COLUMN amo_companies;

COMMIT;
