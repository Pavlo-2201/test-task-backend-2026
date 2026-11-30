BEGIN;

LOCK TABLE abstract_customer, crm_entity, crm_related_entity IN ACCESS EXCLUSIVE MODE;

ALTER TABLE abstract_customer
    ADD COLUMN amo_customers jsonb,
    ADD COLUMN amo_leads jsonb,
    ADD COLUMN amo_contacts jsonb,
    ADD COLUMN amo_companies jsonb;

WITH grouped AS (
    SELECT owner_id,
        jsonb_agg(payload ORDER BY crm_id) FILTER (WHERE kind = 'customers') AS customers,
        jsonb_agg(payload ORDER BY crm_id) FILTER (WHERE kind = 'leads') AS leads
    FROM crm_entity
    GROUP BY owner_id
)
UPDATE abstract_customer AS owner
SET amo_customers = grouped.customers, amo_leads = grouped.leads
FROM grouped
WHERE owner.id = grouped.owner_id;

WITH grouped AS (
    SELECT owner_id,
        jsonb_agg(payload ORDER BY crm_id) FILTER (WHERE kind = 'contacts') AS contacts,
        jsonb_agg(payload ORDER BY crm_id) FILTER (WHERE kind = 'companies') AS companies
    FROM crm_related_entity
    GROUP BY owner_id
)
UPDATE abstract_customer AS owner
SET amo_contacts = grouped.contacts, amo_companies = grouped.companies
FROM grouped
WHERE owner.id = grouped.owner_id;

DROP TABLE crm_related_entity, crm_entity;

COMMIT;
