import frappe

NAME = "Mode of Payment-custom_payment_means_codes"
OLD, NEW = "custom_payment_means_code", "custom_payment_means_codes"


def execute():
	"""The fixture used to create this field as custom_payment_means_code, while every
	provider adapter reads custom_payment_means_codes. Rename the field and its column."""
	if frappe.db.get_value("Custom Field", NAME, "fieldname") != OLD:
		return
	table = "Mode of Payment"
	if frappe.db.has_column(table, OLD) and not frappe.db.has_column(table, NEW):
		frappe.db.sql_ddl(f"ALTER TABLE `tab{table}` CHANGE `{OLD}` `{NEW}` varchar(140)")
	frappe.db.set_value("Custom Field", NAME, "fieldname", NEW, update_modified=False)
	frappe.clear_cache(doctype=table)
