"""Message shown to the user after an invoice is sent to the ASP.

An adapter may define format_submit_message(doctype, doc, status_code,
response_data) returning {"title", "message", "indicator"} (message is HTML,
already escaped). Otherwise a generic summary is shown. The raw response is
always kept in a collapsed "Technical details" block.
"""

import json

import frappe
from frappe import _
from frappe.utils import escape_html


def raw_details(response_data):
	text = (
		json.dumps(response_data, indent=2, ensure_ascii=False)
		if isinstance(response_data, (dict, list))
		else str(response_data)
	)
	return (
		'<details style="margin-top:12px;"><summary style="cursor:pointer;color:var(--text-muted);">'
		f"{_('Technical details')}</summary>"
		'<pre style="white-space:pre-wrap;background:var(--subtle-fg,#f6f8fa);padding:12px;'
		'border-radius:6px;max-height:300px;overflow:auto;font-size:12px;margin-top:8px;">'
		f"{escape_html(text)}</pre></details>"
	)


def rows(pairs):
	"""[(label, value)] -> a two-column summary table; empty values skipped."""
	body = "".join(
		f'<tr><td style="color:var(--text-muted);padding:4px 16px 4px 0;white-space:nowrap;">{escape_html(label)}</td>'
		f'<td style="padding:4px 0;"><b>{escape_html(str(value))}</b></td></tr>'
		for label, value in pairs
		if value not in (None, "")
	)
	return f'<table style="margin-bottom:8px;">{body}</table>'


def show_submit_message(adapter, doctype, doc, status_code, response_data):
	formatter = getattr(adapter, "format_submit_message", None)
	result = None
	if formatter:
		try:
			result = formatter(doctype, doc, status_code, response_data)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "E-Invoice Message Format Error")
	if not result:
		ok = status_code in (200, 201, 202)
		result = {
			"title": _("E-Invoice Sent") if ok else _("E-Invoice Not Accepted"),
			"indicator": "green" if ok else "red",
			"message": rows([(_("Invoice"), doc.name), (_("HTTP Status"), status_code)]),
		}
	frappe.msgprint(
		result["message"] + raw_details(response_data),
		title=result["title"],
		indicator=result.get("indicator"),
		wide=True,
	)
