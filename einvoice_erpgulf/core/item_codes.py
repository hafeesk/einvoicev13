"""HS code for an invoice line: the row's own HS Code first, else the
Item's HS Code, else ERPNext's standard Customs Tariff Number on the Item."""

import frappe


def hs_code_for(item):
	code = (item.get("custom_hs_code_") or "").strip()
	if code or not item.get("item_code"):
		return code or None
	master = frappe.get_cached_value("Item", item.get("item_code"), ["custom_hs_code_", "customs_tariff_number"]) or (None, None)
	return ((master[0] or master[1]) or "").strip() or None
