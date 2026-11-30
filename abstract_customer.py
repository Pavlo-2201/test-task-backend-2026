from amocrm import Customer, Lead


def get_customer_json(customer: Customer) -> dict:
    return {
        "general": {
            "id": customer.id,
            "login": customer.get_field("Логин"),
            "billing_type": customer.get_field("Вид оплаты"),
            "is_robot": bool((customer.custom_fields_values or {}).get("Робот")),
            "is_nds": bool((customer.custom_fields_values or {}).get("Оплата с НДС")),
            "system": customer.get_field("Система"),
            "host": customer.get_field("Хост"),
            "name": customer.name,
        },
        "api_value": customer.as_dict(),
    }


def get_lead_json(lead: Lead) -> dict:
    return {
        "general": {"id": lead.id, "login": lead.get_field("Логин"), "name": lead.name},
        "api_value": lead.as_dict(),
    }


def get_related_json(item: dict) -> dict:
    if "general" in item:
        return {"general": item["general"], "api_value": item.get("api_value") or {}}
    general = {key: item[key] for key in ("id", "name", "phone", "inn") if key in item}
    return {"general": general, "api_value": item}
