import frappe
from erpnext.controllers import sales_and_purchase_return as spr


_original_validate_returned_items = spr.validate_returned_items


def custom_validate_returned_items(doc):
    if (
        doc.doctype == "Sales Invoice"
        and doc.is_return
        and doc.get("custom_skip_validation_for_credit_note")
    ):
        return

    return _original_validate_returned_items(doc)


if not getattr(spr.validate_returned_items, "_einvoice_patched", False):
    custom_validate_returned_items._einvoice_patched = True
    spr.validate_returned_items = custom_validate_returned_items


def ensure_patched(doc=None, method=None):
    """doc_events hook: importing this module applies the patch above."""