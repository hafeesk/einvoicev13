"""Amaudit adapter (UAE, PINT-AE).

API: the Amaudit external API ("Postman Collection (OAuth2)"), authenticated
with OrgAppClientAuthentication bearer tokens.

    POST /api/v1/oauth/token/                 client_id + client_secret (form)
    POST /api/v1/oauth/token/refresh/         {"refresh_token"} -> rotated pair
    POST /api/v1/invoices/                    submit (inline PINT-AE JSON)
    GET  /api/v1/invoices/{id}/               detail: status + three checks + paths
    PUT  /api/v1/invoices/{id}/resubmit/      full replacement of a REJECTED/FAILED one
    GET  /api/v1/invoices/?direction=2&after= poll received (supplier) documents
    POST /api/v1/documents/download/          presigned GET for an XML / PDF path

Status codes on the invoice detail:
    status                      1 Processing  2 Completed  3 Rejected  4 Failed
    internal_validation_status  0 N/A  1 Processing  2 Failed  3 Passed
    c3_mls_status (buyer AP)    0 N/A  1 Yet to send  2 Sending  3 Waiting  4 Accepted
                                5 Rejected  6 Unable to deliver
    c5_mls_status (FTA)         0 N/A ... 4 Accepted ... 7 Withdraw accepted

Everything national (VAT codes, emirates, TIN, units, PINT-AE process IDs)
comes from self.profile; only Amaudit's JSON keys and endpoints live here.
"""

from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal

import frappe
import requests
from frappe import _
from frappe.utils import now_datetime, strip_html

from einvoice_erpgulf.core.base import BaseAdapter
from einvoice_erpgulf.core.item_codes import hs_code_for
from einvoice_erpgulf.countries.ae.profile import tin_from_trn

AMAUDIT_PROVIDER_NAME = "Amaudit"
AMAUDIT_TIMEOUT = 60

# Header the Amaudit portal should put the webhook JWT in. Not
# "Authorization": Frappe treats any "Authorization: Bearer" as its own login
# token and answers 401 before the guest listener runs.
AMAUDIT_WEBHOOK_HEADER = "X-TCA-Token"

# Refresh tokens are rotated (single use) on every refresh; their lifetime is
# not documented, so keep one at most a day and fall back to client
# credentials whenever the refresh is refused.
REFRESH_TOKEN_TTL_SEC = 24 * 60 * 60

# summary status -> custom_reporting_status
STATUS_TO_REPORTING = {1: "pending", 2: "reported", 3: "rejected", 4: "failed"}
C5_ACCEPTED = 4

# document types (IBT-003) per the collection's AR / AP tables
CREDIT_NOTE_TYPES = ("381", "81", "261")
DISCREPANCY_REQUIRED_TYPES = ("381", "261")

TWO = Decimal("0.01")

# VAT categories whose tax amount must be 0.00 (N = profit margin scheme)
NO_VAT_CATEGORIES = ("N", "E", "Z", "O", "AE")

# AE (reverse charge): the buyer accounts for the VAT, the invoice shows 0.00
REVERSE_CHARGE_TEXT = "Reverse charge"

# GTIN / EAN barcodes go out as the item standard identifier (IBT-157)
GTIN_SCHEME = "0160"
GTIN_BARCODE_TYPES = ("EAN", "EAN-8", "EAN-12", "EAN-13", "GTIN", "UPC", "UPC-A", "ISBN", "ISBN-13")

# check labels (invoice detail) for the ERP write-back (checklist 2.4 / 2.5)
VALIDATION_LABELS = {0: "N/A", 1: "Processing", 2: "Failed", 3: "Passed"}
C3_LABELS = {0: "N/A", 1: "Yet to send", 2: "Sending", 3: "Waiting", 4: "Accepted", 5: "Rejected", 6: "Unable to deliver"}
C5_LABELS = {0: "N/A", 1: "Yet to send", 2: "Sending", 3: "Waiting", 4: "Accepted", 5: "Rejected", 6: "Unable to deliver", 7: "Withdraw accepted"}

# transient failures retried with exponential backoff (checklist 2.11)
RETRY_STATUS = (429, 500, 502, 503, 504)
RETRY_ATTEMPTS = 3
RETRY_BASE_DELAY = 1  # seconds: 1, 2, 4


class AmauditAdapter(BaseAdapter):
	# The signed XML is produced asynchronously and the PDF only once the
	# invoice is Completed; their paths are on the invoice detail, so
	# get_document_status attaches them itself.
	AUTO_FETCH_DOCUMENTS_ON_SUBMIT = False
	ATTACH_DOCUMENTS_IN_SYNC = False

	# ================================================================ auth
	def get_api_url(self):
		"""Base URL may be entered with or without /api/v1."""
		base = (self.get_base_url() or "").strip().rstrip("/")
		if not base:
			frappe.throw(
				_("Please enter Base URL on E-Invoice Provider Settings {0}.").format(self.settings.name)
			)
		if not base.endswith("/api/v1"):
			base = f"{base}/api/v1"
		return base

	def _credentials(self):
		client_id = (self.settings.client_id or "").strip()
		client_secret = (self.settings.get_password("client_secret", raise_exception=False) or "").strip()
		if not client_id or not client_secret:
			frappe.throw(_("Please enter Client ID and Client Secret on E-Invoice Provider Settings."))
		return {"client_id": client_id, "client_secret": client_secret}

	def _refresh_cache_key(self):
		return f"einvoice_refresh_token:{self.settings.name}"

	def _token_response(self):
		"""POST /oauth/token/ with the client credentials (form-encoded)."""
		response = requests.post(
			f"{self.get_api_url()}/oauth/token/",
			data=self._credentials(),
			headers={"Content-Type": "application/x-www-form-urlencoded"},
			timeout=AMAUDIT_TIMEOUT,
		)
		if not response.ok:
			frappe.throw(
				_("Amaudit token request failed ({0}): {1}").format(
					response.status_code, response.text or _("invalid Client ID / Client Secret")
				)
			)
		return response.json()

	def _refresh_response(self):
		"""POST /oauth/token/refresh/ with the cached refresh token. The token is
		single use, so it is dropped from the cache whatever the answer.
		Returns the JSON body, or None when there is nothing to refresh with or
		Amaudit refuses (expired, reused, client inactive)."""
		cache = frappe.cache()
		refresh_token = cache.get_value(self._refresh_cache_key())
		if not refresh_token:
			return None
		cache.delete_value(self._refresh_cache_key())
		try:
			response = requests.post(
				f"{self.get_api_url()}/oauth/token/refresh/",
				json={"refresh_token": refresh_token},
				timeout=AMAUDIT_TIMEOUT,
			)
		except requests.RequestException:
			return None
		if not response.ok:
			return None
		try:
			return response.json()
		except ValueError:
			return None

	def _store_tokens(self, data):
		access_token = data.get("access_token") if isinstance(data, dict) else None
		if not access_token:
			frappe.throw(_("Access token not found in Amaudit token response: {0}").format(data))

		# access tokens last 600 s; cache them 30 s short of what Amaudit reports
		expires_in = data.get("expires_in")
		if isinstance(expires_in, (int, float)) and expires_in > 60:
			self.set_cached_token(access_token, expires_in_sec=int(expires_in) - 30)
		else:
			self.set_cached_token(access_token, expires_in_sec=570)

		if data.get("refresh_token"):
			frappe.cache().set_value(
				self._refresh_cache_key(), data["refresh_token"], expires_in_sec=REFRESH_TOKEN_TTL_SEC
			)
		return access_token

	def _fetch_token(self):
		"""Rotate with the refresh token when there is one, otherwise (or when
		the refresh is refused) exchange the client credentials again."""
		data = self._refresh_response()
		if not (isinstance(data, dict) and data.get("access_token")):
			data = self._token_response()
		return self._store_tokens(data)

	def get_auth_headers(self, extra=None):
		headers = dict(extra or {})
		headers["Authorization"] = f"Bearer {self.get_valid_token()}"
		return headers

	def _request(self, method, path, retry=None, **kwargs):
		"""Authenticated call. A 401 gets one fresh token and a retry; if that
		fails too an alert is raised (checklist 2.3). Timeouts, 429 and 5xx
		are retried with backoff (2.11) - by default only for GET, since a
		repeated POST could create a duplicate (submit handles that itself)."""
		import time

		url = path if path.startswith("http") else f"{self.get_api_url()}{path}"
		extra = kwargs.pop("headers", None)
		retry = (method.upper() == "GET") if retry is None else retry
		attempts = RETRY_ATTEMPTS if retry else 1

		for attempt in range(1, attempts + 1):
			try:
				response = requests.request(
					method, url, headers=self.get_auth_headers(extra), timeout=AMAUDIT_TIMEOUT, **kwargs
				)
				if response.status_code == 401:
					frappe.cache().delete_value(self._cache_key())
					self._fetch_token()
					response = requests.request(
						method, url, headers=self.get_auth_headers(extra), timeout=AMAUDIT_TIMEOUT, **kwargs
					)
					if response.status_code == 401:
						_alert(
							_("Amaudit login failed"),
							_(
								"Amaudit refused a fresh token for {0}. Check Client ID / Client Secret and that "
								"the API client is active in the Amaudit portal."
							).format(self.settings.name),
						)
			except (requests.Timeout, requests.ConnectionError):
				if attempt == attempts:
					raise
				time.sleep(RETRY_BASE_DELAY * 2 ** (attempt - 1))
				continue
			if response.status_code in RETRY_STATUS and attempt < attempts:
				time.sleep(RETRY_BASE_DELAY * 2 ** (attempt - 1))
				continue
			return response
		return response

	def verify_auth(self):
		"""Always tests the client credentials themselves, not a cached token."""
		settings = self.settings
		try:
			data = self._token_response()
			self._store_tokens(data)
			settings.db_set("last_test_status", "Passed")
			settings.db_set("last_test_on", now_datetime())
			organization = (data.get("organization") or {}).get("name")
			message = _("Token issued successfully")
			if organization:
				message = _("Token issued successfully for {0}").format(organization)
			return {"status": "success", "response": message}
		except Exception as e:
			frappe.log_error(frappe.get_traceback(), "Amaudit Verify Error")
			settings.db_set("last_test_status", "Failed")
			settings.db_set("last_test_on", now_datetime())
			return {"status": "error", "message": str(e)}

	def get_participant_details(self):
		"""No organisation endpoint: the token response names the organisation
		and API client the credentials belong to."""
		data = self._token_response()
		self._store_tokens(data)
		return {
			"status": "success",
			"response": {"organization": data.get("organization"), "client_name": data.get("client_name")},
		}

	def lookup_peppol_id(self, peppol_id):
		frappe.throw(_("Amaudit's API has no Peppol participant lookup."))

	def update_participant(self, company_doc):
		frappe.throw(_("Amaudit organisation details are managed in the Amaudit portal, not via the API."))

	# ============================================================== submit
	def submit_invoice(self, doctype, doc, json_data=None):
		"""POST a new invoice, or - when this ERPNext invoice already has an
		Amaudit id that Amaudit marks as resubmittable (REJECTED / FAILED) -
		PUT the corrected payload to /resubmit/. Returns (status_code, body)."""
		if doctype not in ("Sales Invoice", "Purchase Invoice"):
			frappe.throw(_("Amaudit adapter supports Sales Invoice and Purchase Invoice only."))

		payload = json_data or self._build_payload(doctype, doc)

		existing_id = _real_document_id(doc.get("custom_document_id"))
		if not existing_id:
			# a previous send may have reached Amaudit but timed out before we
			# stored its id: never create the same invoice twice (checklist 2.12)
			found = self._find_existing(doc.name)
			if found:
				existing_id = found.get("id")
				if not found.get("can_resubmit"):
					return 200, found
		if existing_id:
			return self._resubmit(doc, existing_id, payload)

		self.save_outgoing_payload(doc, payload)
		import time

		for attempt in range(1, RETRY_ATTEMPTS + 1):
			try:
				response = self._request(
					"POST", "/invoices/", json=payload, headers={"Content-Type": "application/json"}
				)
			except (requests.Timeout, requests.ConnectionError):
				response = None
			if response is not None and response.status_code not in RETRY_STATUS:
				return response.status_code, _json_or_text(response)
			# transient: it may still have been created - check before sending again
			found = self._find_existing(doc.name)
			if found:
				return 201, found
			if attempt < RETRY_ATTEMPTS:
				time.sleep(RETRY_BASE_DELAY * 2 ** (attempt - 1))
		if response is None:
			frappe.throw(_("Amaudit did not respond after {0} attempts. Try again later.").format(RETRY_ATTEMPTS))
		return response.status_code, _json_or_text(response)

	def _find_existing(self, invoice_number):
		"""Our outbound invoice with this exact number, if Amaudit has it."""
		try:
			response = self._request(
				"GET", "/invoices/", params={"direction": 1, "search": invoice_number, "page_size": 20}
			)
		except (requests.Timeout, requests.ConnectionError):
			return None
		if response.status_code != 200:
			return None
		page = _json_or_text(response)
		rows = page.get("results") if isinstance(page, dict) else page
		for row in rows or []:
			if isinstance(row, dict) and row.get("invoice_number") == invoice_number and row.get("id"):
				detail = self._get_invoice(row["id"])
				return detail.json() if detail.status_code == 200 else row
		return None

	def _resubmit(self, doc, document_id, payload):
		current = self._request("GET", f"/invoices/{document_id}/")
		body = _json_or_text(current)
		if current.status_code != 200 or not isinstance(body, dict):
			frappe.throw(
				_("Could not read Amaudit invoice {0} before resubmitting ({1}): {2}").format(
					document_id, current.status_code, body
				)
			)
		if not body.get("can_resubmit"):
			frappe.throw(
				_(
					"{0} was already sent to Amaudit (id {1}, status {2}) and Amaudit does not allow it to "
					"be resubmitted. Only rejected or failed invoices can be resubmitted; correct a "
					"completed invoice with a Credit Note."
				).format(doc.name, document_id, _status_label(body.get("status")))
			)

		# a resubmission is a full replacement; invoice_number is immutable and
		# must be omitted (sending it returns 400)
		resubmission = {k: v for k, v in payload.items() if k != "invoice_number"}
		self.save_outgoing_payload(doc, resubmission)
		response = self._request(
			"PUT",
			f"/invoices/{document_id}/resubmit/",
			json=resubmission,
			headers={"Content-Type": "application/json"},
		)
		return response.status_code, _json_or_text(response)

	def format_submit_message(self, doctype, doc, status_code, response_data):
		"""Plain-language result for the user instead of the raw JSON."""
		from frappe.utils import escape_html

		from einvoice_erpgulf.core.response_message import rows

		body = response_data if isinstance(response_data, dict) else {}
		type_label = INVOICE_TYPE_LABELS.get(str(body.get("invoice_type_code") or ""), _("Invoice"))

		if status_code in (200, 201) and body.get("id"):
			resent = status_code == 200
			summary = rows(
				[
					(_("Invoice"), body.get("invoice_number") or doc.name),
					(_("Type"), type_label),
					(_("Customer") if doctype == "Sales Invoice" else _("Supplier"), body.get("name")),
					(_("Issue Date"), frappe.utils.formatdate(body.get("issue_date")) if body.get("issue_date") else None),
					(_("Sent At"), _local_time(body.get("created_at"))),
					(_("Amaudit ID"), body.get("id")),
				]
			)
			return {
				"title": _("Resent to Amaudit") if resent else _("Sent to Amaudit"),
				"indicator": "blue",
				"message": (
					f"<p>{escape_html(_('Amaudit has received this {0} and is now validating it and reporting it to the FTA.').format(type_label.lower()))}</p>"
					+ summary
					+ f"<p style='color:var(--text-muted);'>{escape_html(_('The Reporting Status updates automatically within about 5 minutes. Use Get Document Status to check now.'))}</p>"
				),
			}

		if status_code == 401:
			problems = [_("Amaudit refused the login. Check Client ID and Client Secret on E-Invoice Provider Settings.")]
		else:
			problems = _flatten_errors(response_data) or [str(response_data or _("No details returned"))]
		items = "".join(f"<li>{escape_html(p)}</li>" for p in problems)
		return {
			"title": _("Amaudit Did Not Accept {0}").format(doc.name),
			"indicator": "red",
			"message": (
				f"<p>{escape_html(_('Fix the following and send the {0} again:').format(type_label.lower()))}</p>"
				f"<ul style='padding-left:18px;'>{items}</ul>"
				+ rows([(_("HTTP Status"), status_code)])
			),
		}

	def parse_submit_response(self, status_code, response_data):
		"""201 (POST) / 200 (PUT resubmit) echo the fields plus id; that only
		means accepted for processing - validation is asynchronous. A 400 is a
		field-keyed validation error body."""
		body = response_data if isinstance(response_data, dict) else {}
		document_id = body.get("id")
		success = status_code in (200, 201) and bool(document_id)
		return {
			"document_id": document_id,
			"reporting_status": "pending" if success else None,
			"exchange_status": None,
			"success": success,
		}

	# ------------------------------------------------------------ payload
	def _invoice_type_code(self, doctype, doc):
		if doctype == "Purchase Invoice":
			return "261" if doc.is_return else "389"
		out_of_scope = self.profile.tax_category_code(doc.get("custom_vat_category")) == "O"
		if doc.is_return:
			return "81" if out_of_scope else "381"
		return "480" if out_of_scope else "380"

	def _build_payload(self, doctype, doc):
		p = self.profile
		type_code = self._invoice_type_code(doctype, doc)
		is_credit = type_code in CREDIT_NOTE_TYPES

		if doctype == "Purchase Invoice":
			# self-billing: the supplier is the seller, we are the buyer
			seller = self._party_from_supplier(doc)
			buyer = self._party_from_company(doc, is_seller=False)
			process_control = p.process_self_billing
		else:
			seller = self._party_from_company(doc, is_seller=True)
			buyer = self._party_from_customer(doc)
			process_control = p.process_billing

		built = self._build_lines(doc)
		# reverse charge: the buyer self-accounts, so it must be VAT registered
		if any(
			v.get("vat_category_code") == "AE" for line in built["lines"] for v in line["vat_info"]
		) and not buyer.get("vat_identifier"):
			frappe.throw(
				_("{0} has Reverse Charge (AE) lines: the buyer needs a TRN (Tax ID).").format(doc.name)
			)
		currency = (doc.currency or "").upper()
		company_currency = (
			frappe.get_cached_value("Company", doc.company, "default_currency") or p.currency
		).upper()
		conversion_rate = p.dec(doc.conversion_rate or 1)

		detail = {
			"transaction_type_code": p.transaction_type_flags(doc),
			"invoice_currency_code": currency,
			"process_control": dict(process_control),
			"seller": seller,
			"buyer": buyer,
			"totals": self._totals(doc, built, conversion_rate),
			"vat_breakdowns": built["vat_breakdowns"],
			"lines": built["lines"],
		}
		issue_time = self._issue_time(doc)
		if issue_time:
			detail["issue_time"] = issue_time
		if built["allowances"]:
			detail["allowances"] = built["allowances"]
		if built["charges"]:
			detail["charges"] = built["charges"]

		if currency != company_currency:
			detail["tax_currency_code"] = company_currency
			detail["currency_exchange_rate"] = p.qty(conversion_rate)
			detail["totals"]["invoice_total_vat_amount_in_accounting_currency"] = p.money(
				built["vat_total"] * conversion_rate
			)

		# Export invoices (BTAE-02 position 8) need the deliver-to address (IBG-15)
		delivery = self._delivery(doctype, doc, detail["transaction_type_code"][7:8] == "1")
		if delivery:
			detail["delivery"] = delivery

		# optional references straight from the document
		if doc.get("po_no"):
			detail["purchase_order_reference"] = doc.po_no
		if doc.get("project"):
			detail["project_reference"] = doc.project
		if doc.get("cost_center"):
			detail["buyer_accounting_reference"] = doc.cost_center
		note = doc.get("custom_invoice_note") or doc.get("remarks")
		if note:
			detail["invoice_note"] = strip_html(note).strip()

		# Amaudit requires the payment means (IBT-081) except on credit notes
		# and deemed-supply invoices (BTAE-02 position 2).
		payment_instructions = self._payment_instructions(doctype, doc)
		deemed_supply = detail["transaction_type_code"][1:2] == "1"
		if payment_instructions:
			detail["payment_instructions"] = payment_instructions
		elif not is_credit and not deemed_supply:
			frappe.throw(
				_(
					"{0} has no payment means. Amaudit requires one (IBT-081) on every tax invoice: "
					"set Payment Means Code on the invoice, or a Mode of Payment that has a Payment "
					"Means Code on its payments or payment schedule rows."
				).format(doc.name)
			)

		if is_credit:
			detail.update(self._credit_note_fields(doctype, doc, type_code))
		elif doc.get("due_date"):
			detail["payment_due_date"] = str(doc.due_date)

		return {
			# portal display name = the ERPNext document number
			"name": doc.name,
			"invoice_number": doc.name,
			"issue_date": str(doc.posting_date),
			"invoice_type_code": type_code,
			"detail": detail,
		}

	def _delivery(self, doctype, doc, is_export):
		"""Deliver-to address (IBG-15): the invoice's Shipping Address, else the
		customer's billing address. Required on export invoices; sent on others
		only when a Shipping Address is set."""
		if doctype != "Sales Invoice":
			return None
		address_name = doc.get("shipping_address_name")
		if not address_name and not is_export:
			return None
		address_name = address_name or doc.get("customer_address") or frappe.db.get_value(
			"Customer", doc.customer, "customer_primary_address"
		)
		if not address_name:
			frappe.throw(
				_("{0} is an export invoice: set a Shipping Address (deliver-to address).").format(doc.name)
			)
		address = frappe.get_doc("Address", address_name)
		block = self._address_block(address)
		missing = [
			label
			for key, label in (
				("address_line_1", _("Address Line 1")),
				("city", _("City")),
				("country_subdivision", _("State / Emirate")),
				("country_code", _("Country")),
			)
			if not block.get(key)
		]
		if is_export and missing and block.get("country_code") != "AE":
			frappe.throw(
				_("Export invoice {0}: fill {1} on Shipping Address {2}.").format(
					doc.name, ", ".join(missing), address.name
				)
			)
		# Amaudit shape: delivery.party_name + delivery.address{...}
		delivery = {
			"party_name": (address.get("address_title") or doc.get("customer_name") or doc.customer).strip(),
			"address": {
				k: v
				for k, v in block.items()
				if v
				and k
				in ("address_line_1", "address_line_2", "city", "post_code", "country_subdivision", "country_code")
			},
		}
		if doc.get("incoterm"):
			delivery["incoterms"] = doc.incoterm
		return delivery

	def _issue_time(self, doc):
		t = doc.get("posting_time")
		if not t:
			return None
		if hasattr(t, "total_seconds"):
			s = int(t.total_seconds())
			return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"
		return frappe.utils.get_time(t).strftime("%H:%M:%S")

	def _credit_note_fields(self, doctype, doc, type_code):
		"""BTAE-03 reason code (required on 381 / 261) and the preceding
		invoice reference (required unless the reason is VD, which forbids it).
		No vat_point_date on credit notes."""
		fields = {}
		raw = doc.get("custom_credit_note_reason_code")
		code = None
		if raw:
			code, _text = self.profile.split_code(raw)
			if code not in self.profile.discrepancy_codes:
				frappe.throw(
					_("Credit Note Reason Code {0} isn't one Amaudit accepts ({1}).").format(
						code, ", ".join(sorted(self.profile.discrepancy_codes))
					)
				)
			fields["discrepancy_response_code"] = code
		elif type_code in DISCREPANCY_REQUIRED_TYPES:
			frappe.throw(_("Please select a Credit Note Reason Code before submitting this return."))

		if code != "VD":
			if not doc.return_against:
				frappe.throw(_("This return has no Return Against invoice set."))
			original = frappe.get_doc(doctype, doc.return_against)
			fields["preceding_invoice_references"] = [
				{
					"preceding_invoice_reference": original.name,
					"preceding_invoice_issue_date": str(original.posting_date),
				}
			]
		return fields

	# ------------------------------------------------------------ parties
	def _base_party(self, name, tax_id, peppol_id, label):
		# A UAE party not (yet) registered on Peppol is still addressed by its
		# TIN (scheme 0235 = first 10 digits of the TRN); the ASP reports it to
		# the FTA even when it can't be delivered.
		if not peppol_id and tax_id:
			tin = tin_from_trn(tax_id)
			if len(tin) == 10:
				peppol_id = "0235:" + tin
		if not peppol_id:
			frappe.throw(
				_("{0} has no Peppol ID and no 15-digit TRN to derive one from.").format(label)
			)
		value, scheme = self.profile.endpoint(peppol_id)
		party = {
			"name": name,
			"electronic_address": value,
			"electronic_address_scheme": scheme,
		}
		if tax_id:
			party["vat_identifier"] = tax_id
			party["tax_scheme"] = "VAT"
		return party

	def _address_block(self, address):
		country, subdivision = self.profile.resolve_address_codes(address)
		block = {
			"address_line_1": address.address_line1,
			"city": address.city,
			"country_subdivision": subdivision,
			"country_code": country,
		}
		if address.get("address_line2"):
			block["address_line_2"] = address.address_line2
		if address.get("pincode"):
			block["post_code"] = address.pincode
		if address.get("phone"):
			block["contact_telephone_number"] = address.phone
		if address.get("email_id"):
			block["contact_email_address"] = address.email_id
		# Address fields often carry padding ("Dubai          "); trim it
		return {k: (v.strip() if isinstance(v, str) else v) for k, v in block.items()}

	def _party_from_company(self, doc, is_seller):
		from frappe.contacts.doctype.address.address import get_default_address

		company = frappe.get_doc("Company", doc.company)
		address_name = (
			doc.get("company_address") if doc.doctype == "Sales Invoice" else doc.get("billing_address")
		) or get_default_address("Company", company.name)
		if not address_name:
			frappe.throw(_("Company {0} has no Address linked to it.").format(company.name))
		address = frappe.get_doc("Address", address_name)

		# Our electronic address must equal the organisation TIN registered
		# with Amaudit (seller on AR, buyer on self-billing).
		tin, _scheme = self.profile.endpoint(self.settings.participant_id)
		if not (tin.isdigit() and len(tin) == 10):
			frappe.throw(
				_(
					"Participant ID (Peppol) on E-Invoice Provider Settings {0} must be your 10-digit "
					"TIN (e.g. 1354276574), not '{1}'."
				).format(self.settings.name, self.settings.participant_id)
			)

		# A UAE TIN is the first 10 digits of the 15-digit TRN; a mismatch is
		# the usual cause of Amaudit's "seller electronic address must match
		# your organization's TIN".
		trn = "".join(ch for ch in (self.settings.get("trn") or "") if ch.isdigit())
		if len(trn) == 15 and trn[:10] != tin:
			frappe.throw(
				_(
					"Participant ID (Peppol) {0} on E-Invoice Provider Settings {1} doesn't match TRN {2} - "
					"your TIN is the first 10 digits of the TRN ({3}). Amaudit rejects an invoice whose "
					"{4} electronic address isn't the TIN registered for your organisation."
				).format(tin, self.settings.name, trn, trn[:10], _("seller") if is_seller else _("buyer"))
			)

		party = self._base_party(
			company.company_name,
			self.settings.get("trn") or doc.get("company_tax_id") or company.tax_id,
			self.settings.participant_id,
			_("E-Invoice Provider Settings (Participant ID)"),
		)
		# Corporate Tax registration (IBT-032, TAX scheme): the TIN.
		# A seller registered for Corporate Tax only has no TRN, so this is
		# its only tax identifier.
		party["tax_registration_identifier"] = tin
		party["tax_registration_tax_scheme"] = "TAX"
		if not party.get("vat_identifier") and is_seller:
			party.pop("tax_scheme", None)
		party.update(self._address_block(address))
		self._add_legal_registration(party, company, required=is_seller)
		return party

	def _party_from_customer(self, doc):
		customer = frappe.get_doc("Customer", doc.customer)
		address_name = doc.get("customer_address") or customer.get("customer_primary_address")
		if not address_name:
			frappe.throw(_("Customer address not found for {0}").format(doc.customer))
		address = frappe.get_doc("Address", address_name)

		party = self._base_party(
			doc.get("customer_name") or customer.customer_name,
			doc.get("tax_id") or customer.tax_id,
			customer.get("custom_peppol_id"),
			_("Customer {0}").format(doc.customer),
		)
		party.update(self._address_block(address))
		if doc.get("contact_display"):
			party["contact_point"] = doc.contact_display
		self._add_legal_registration(party, customer, required=False)
		if customer.get("custom_fz_beneficiary_id"):
			party["beneficiary_identifier"] = customer.custom_fz_beneficiary_id
		return party

	def _party_from_supplier(self, doc):
		supplier = frappe.get_doc("Supplier", doc.supplier)
		address_name = doc.get("supplier_address") or supplier.get("supplier_primary_address")
		if not address_name:
			frappe.throw(_("Supplier address not found for {0}").format(doc.supplier))
		address = frappe.get_doc("Address", address_name)

		party = self._base_party(
			doc.get("supplier_name") or supplier.supplier_name,
			doc.get("tax_id") or supplier.tax_id,
			supplier.get("custom_peppol_id"),
			_("Supplier {0}").format(doc.supplier),
		)
		party.update(self._address_block(address))
		if doc.get("contact_display"):
			party["contact_point"] = doc.contact_display
		# self-billing: the supplier is the seller, so its registration is required
		self._add_legal_registration(party, supplier, required=True)
		return party

	def _add_legal_registration(self, party, party_doc, required=False):
		"""Legal registration (IBT-030 / IBT-047) from the party's own fields:
		custom_legal_registration_identifier_type, custom_trade_license_number,
		custom_legal_registration_authority. The seller's is required
		(ibr-150-ae); TL needs the authority, PAS the issuing country."""
		number = (party_doc.get("custom_trade_license_number") or "").strip()
		reg_type = party_doc.get("custom_legal_registration_identifier_type")

		if not number:
			if required:
				frappe.throw(
					_(
						"{0} {1} has no Legal Registration Number ({2}) - Amaudit requires the seller's "
						"legal registration identifier (IBT-030, ibr-150-ae)."
					).format(_(party_doc.doctype), party_doc.name, reg_type or _("Commercial/Trade license"))
				)
			return

		type_code = self.profile.legal_registration_types.get(reg_type, "TL")
		party["legal_registration_identifier"] = number
		party["legal_registration_identifier_type"] = type_code
		if party_doc.get("custom_legal_registration_authority"):
			party["authority_name"] = party_doc.custom_legal_registration_authority.strip()
		if type_code == "TL" and not party.get("authority_name"):
			frappe.throw(
				_(
					"{0} {1} has a Trade License but no Legal Registration Authority - Amaudit requires "
					"the issuing authority for trade licences."
				).format(_(party_doc.doctype), party_doc.name)
			)

		if type_code == "PAS":
			issuing_country = party_doc.get("custom_passport_issuing_country")
			if issuing_country:
				code = self.profile.country_code_of(issuing_country)
				if not code:
					frappe.throw(
						_("Passport Issuing Country {0} on {1} {2} isn't a recognised country.").format(
							issuing_country, _(party_doc.doctype), party_doc.name
						)
					)
			else:
				code = party.get("country_code")
			party["passport_issuing_country_code"] = code

	# -------------------------------------------------------------- lines
	def _item_tax(self, doc, item):
		"""VAT category / rate / exemption for one item: Item Tax Template
		first, then the invoice's own VAT category. The rate comes from the
		template, else the row's item-wise tax, else the first tax row that
		has a rate. Standard rated (S) is always 5% in the UAE and the
		no-VAT categories always 0%, whatever the tax rows say."""
		import json as _json

		category = doc.get("custom_vat_category")
		exemption = doc.get("custom_vat_exemption_reason_code")
		rcm_code = doc.get("custom_rcm_nature_code")
		rate = None

		if item.get("item_tax_template"):
			template = frappe.get_cached_doc("Item Tax Template", item.item_tax_template)
			category = template.get("custom_vat_category") or category
			exemption = template.get("custom_vat_exemption_reason_code") or exemption
			rcm_code = template.get("custom_rcm_nature_code") or rcm_code
			if template.taxes:
				rate = template.taxes[0].tax_rate
			if not rate and not template.get("custom_vat_category"):
				frappe.throw(
					_(
						"Item Tax Template {0} (item {1}) charges 0% but has no VAT Category. Open the "
						"template and set VAT Category: Z - Zero rated, E - Exempt (with a reason) or "
						"N - Margin scheme."
					).format(item.item_tax_template, item.item_code),
					title=_("VAT Category Missing"),
				)

		if rate is None and item.get("item_tax_rate"):
			try:
				rates = [float(v) for v in (_json.loads(item.item_tax_rate) or {}).values()]
				rate = max(rates) if rates else None
			except (ValueError, TypeError):
				rate = None

		if rate is None:
			rate = next((t.rate for t in (doc.get("taxes") or []) if t.get("rate")), 0)

		if not category:
			frappe.throw(
				_("Set a VAT Category on {0} or on Item {1}'s Item Tax Template.").format(
					doc.name, item.item_code
				)
			)
		code = self.profile.tax_category_code(category)
		if code == "S" and not rate:
			rate = 5
		elif code in NO_VAT_CATEGORIES:
			rate = 0
		if code != "AE":
			rcm_code = None
		return code, self.profile.dec(rate), exemption, rcm_code

	def _item_codes(self, item):
		"""Item type, HS code and SAC code for one invoice line. The line's own
		values win; a blank line value falls back to the Item master (the line
		only copies them when the item is picked, so older drafts miss later
		edits), and the HS code also to ERPNext's own Customs Tariff Number.
		Checked here so a missing code is a clear ERPNext message, not an
		Amaudit validation error after the invoice is sent."""
		master = {}
		if item.get("item_code"):
			master = (
				frappe.db.get_value(
					"Item",
					item.item_code,
					["custom_item_type_codes", "custom_hs_code_", "custom_sac_code", "customs_tariff_number"],
					as_dict=True,
				)
				or {}
			)

		raw_type = item.get("custom_item_type_codes") or master.get("custom_item_type_codes") or ""
		item_type = raw_type.split(" - ")[0].strip().upper()
		hs_code = hs_code_for(item) or ""  # row, else Item master
		sac_code = (item.get("custom_sac_code") or master.get("custom_sac_code") or "").strip()

		label = item.get("item_code") or item.get("item_name")
		# HS Code is optional: sent as classifications only when it is set
		if item_type in ("S", "B") and not sac_code:
			frappe.throw(
				_(
					"Item {0} (row {1}) is type {2} but has no SAC Code. Amaudit needs a service "
					"accounting code for services: set SAC Code on the Item, or on this invoice row."
				).format(label, item.get("idx"), raw_type)
			)
		return item_type, hs_code, sac_code

	def _gtin(self, item):
		"""GTIN / EAN of the line: the row's barcode, else the Item's first
		barcode of a GTIN-family type (Item Barcode table)."""
		code = (item.get("barcode") or "").strip()
		if not code and item.get("item_code"):
			rows = frappe.get_all(
				"Item Barcode",
				filters={"parent": item.item_code, "parenttype": "Item"},
				fields=["barcode", "barcode_type"],
				order_by="idx asc",
			)
			code = next(
				(
					r.barcode
					for r in rows
					if (r.barcode_type or "").upper() in GTIN_BARCODE_TYPES and r.barcode
				),
				"",
			)
		code = code.strip()
		# GTIN-8/12/13/14 are all digits
		return code if code.isdigit() and len(code) in (8, 12, 13, 14) else ""

	def _doc_charges(self, doc):
		"""Freight / packing etc.: tax rows with charge type "Actual" whose
		account isn't a Tax account. Each is a document-level charge (BG-21)
		in the invoice's VAT category. Include the charge in VAT by putting
		the VAT row after it as "On Previous Row Total"."""
		p = self.profile
		charges, total = [], Decimal("0")
		for row in doc.get("taxes") or []:
			if row.get("charge_type") != "Actual" or not row.get("account_head"):
				continue
			if frappe.get_cached_value("Account", row.account_head, "account_type") == "Tax":
				continue
			amount = abs(p.dec(row.get("tax_amount"))).quantize(TWO, ROUND_HALF_UP)
			if not amount:
				continue
			code = self.profile.tax_category_code(doc.get("custom_vat_category")) or "S"
			if code == "AE":
				code = "S"
			rate = Decimal("0") if code in NO_VAT_CATEGORIES else Decimal("5")
			vat_info = {"vat_category_code": code, "vat_rate": p.money(rate), "tax_scheme": "VAT"}
			if code == "E" and doc.get("custom_vat_exemption_reason_code"):
				ex_code, ex_text = p.split_code(doc.custom_vat_exemption_reason_code)
				vat_info["vat_exemption_reason_code"] = ex_code
				vat_info["vat_exemption_reason_text"] = ex_text
			charges.append(
				{
					"amount": p.money(amount),
					"reason": (strip_html(row.get("description") or "") or _("Charge")).strip()[:100],
					# UNCL7161: FC freight, ABK miscellaneous
					"reason_code": "FC" if "freight" in (row.get("description") or "").lower() else "ABK",
					"vat_category_code": code,
					"tax_scheme_code": "VAT",
					"vat_rate": p.money(rate),
					"_vat_info": vat_info,
				}
			)
			total += amount
		return charges, total

	def _build_lines(self, doc):
		"""Lines carry the item amount before the invoice-level discount; that
		discount (item amount - item net_amount) goes out as document-level
		allowances, one per VAT category. Tax-inclusive prices use net values."""
		p = self.profile
		tax_inclusive = any(t.get("included_in_print_rate") for t in (doc.get("taxes") or []))
		conversion_rate = p.dec(doc.conversion_rate or 1)

		lines, allowances, breakdown = [], {}, {}
		line_total = Decimal("0")

		for idx, item in enumerate(doc.items, 1):
			vat_code, rate, exemption, rcm_code = self._item_tax(doc, item)
			qty = abs(p.dec(item.qty))
			net_amount = abs(p.dec(item.net_amount)).quantize(TWO, ROUND_HALF_UP)
			gross_amount = (
				net_amount if tax_inclusive else abs(p.dec(item.amount)).quantize(TWO, ROUND_HALF_UP)
			)
			price = (gross_amount / qty) if qty else Decimal("0")
			line_total += gross_amount

			vat_info = {"vat_category_code": vat_code, "vat_rate": p.money(rate), "tax_scheme": "VAT"}
			if vat_code == "E":
				if not exemption:
					frappe.throw(
						_("Item {0} is VAT-exempt but has no VAT Exemption Reason Code.").format(
							item.item_code
						)
					)
				ex_code, ex_text = p.split_code(exemption)
				vat_info["vat_exemption_reason_code"] = ex_code
				vat_info["vat_exemption_reason_text"] = ex_text
			elif vat_code == "AE":
				if not rcm_code:
					frappe.throw(
						_(
							"Item {0} (row {1}) is VAT Reverse Charge but has no RCM Nature Code: set it "
							"on its Item Tax Template or on the invoice."
						).format(item.item_code, item.idx)
					)
				vat_info["vat_exemption_reason_text"] = REVERSE_CHARGE_TEXT
				if exemption:
					vat_info["vat_exemption_reason_code"] = p.split_code(exemption)[0]

			line = {
				"line_id": str(item.get("idx") or idx),
				"invoiced_quantity": p.qty(qty),
				"invoiced_quantity_unit_of_measure_code": p.uom_to_unece(item.get("uom")),
				"line_net_amount": p.money(gross_amount),
				"item_net_price": p.qty(price),
				"item_price_base_quantity": p.qty(1),
				"item_name": item.item_name,
				"item_description": strip_html(item.get("description") or "").strip() or item.item_name,
				"line_amount_in_aed": p.money(gross_amount * conversion_rate),
				"vat_line_amount_in_aed": p.money(
					0 if vat_code in NO_VAT_CATEGORIES else gross_amount * rate / 100 * conversion_rate
				),
				"vat_info": [vat_info],
			}
			if item.get("item_code"):
				line["item_sellers_identifier"] = item.item_code

			# line discount (IBT-147 / IBT-148): price list rate -> rate
			list_price = abs(p.dec(item.get("price_list_rate") or 0))
			if not tax_inclusive and qty and list_price > price:
				line["item_gross_price"] = p.qty(list_price)
				line["item_price_discount"] = p.qty(list_price - price)

			gtin = self._gtin(item)
			if gtin:
				line["item_standard_identifier"] = gtin
				line["item_standard_identifier_scheme"] = GTIN_SCHEME

			# reverse charge: RCM nature code (Article 48 goods)
			if rcm_code:
				line["type_of_goods_or_services"] = p.split_code(rcm_code)[0]
			if item.get("purchase_order"):
				line["purchase_order_reference"] = item.purchase_order
			if item.get("cost_center"):
				line["buyer_accounting_reference"] = item.cost_center

			# HS code (IBT-158) is sent when set; S / B need a SAC code
			item_type, hs_code, sac_code = self._item_codes(item)
			# Amaudit requires an HS code whenever item_type G / B is sent
			# (IBT-158): a goods line without one goes out with no item_type
			if item_type in ("G", "S", "B") and not (item_type in ("G", "B") and not hs_code):
				line["item_type"] = item_type
			if hs_code:
				line["classifications"] = [
					{"classification_identifier": hs_code, "classification_identifier_scheme": "HS"}
				]
			if sac_code:
				line["service_accounting_codes"] = [{"code": sac_code, "scheme_identifier": "SAC"}]
			lines.append(line)

			key = (vat_code, rate)
			row = breakdown.setdefault(key, {"taxable": Decimal("0"), "vat_info": vat_info})
			row["taxable"] += net_amount

			discount = gross_amount - net_amount
			if discount:
				allowances[key] = allowances.get(key, Decimal("0")) + discount

		# Document-level charges (freight, packing...): "Actual" tax rows on a
		# non-tax account. They add to the taxable amount of the invoice's VAT
		# category and are not part of the VAT total.
		charges, charge_total = self._doc_charges(doc)
		for charge in charges:
			key = (charge["vat_category_code"], p.dec(charge["vat_rate"]))
			row = breakdown.setdefault(key, {"taxable": Decimal("0"), "vat_info": charge["_vat_info"]})
			row["taxable"] += p.dec(charge["amount"])

		# VAT per category; the last category absorbs any rounding difference
		# so the breakdown adds up to the invoice's own tax total.
		doc_vat = (
			abs(p.dec(doc.get("total_taxes_and_charges"))) - charge_total
		).quantize(TWO, ROUND_HALF_UP)
		vat_breakdowns, vat_total = [], Decimal("0")
		keys = list(breakdown)
		# categories that carry no VAT (margin scheme N, exempt, zero-rated,
		# out of scope) always report 0.00; rounding goes to the last taxed one
		taxed = [k for k in keys if k[0] not in NO_VAT_CATEGORIES]
		for key in keys:
			vat_code, rate = key
			row = breakdown[key]
			tax = Decimal("0")
			if vat_code not in NO_VAT_CATEGORIES:
				tax = (row["taxable"] * rate / 100).quantize(TWO, ROUND_HALF_UP)
				if key == taxed[-1] and doc_vat and abs(doc_vat - (vat_total + tax)) < Decimal("1"):
					tax = doc_vat - vat_total
			vat_total += tax
			entry = {
				"taxable_amount": p.money(row["taxable"]),
				"tax_amount": p.money(tax),
				"vat_category_code": vat_code,
				"vat_category_rate": p.money(rate),
				"tax_scheme_code": "VAT",
			}
			if vat_code in ("E", "AE"):
				for field in ("vat_exemption_reason_code", "vat_exemption_reason_text"):
					if row["vat_info"].get(field):
						entry[field] = row["vat_info"][field]
			vat_breakdowns.append(entry)

		allowance_rows = [
			{
				"amount": p.money(amount),
				"reason": _("Discount"),
				"reason_code": "95",
				"vat_category_code": vat_code,
				"tax_scheme_code": "VAT",
				"vat_rate": p.money(rate),
			}
			for (vat_code, rate), amount in allowances.items()
		]

		for charge in charges:
			charge.pop("_vat_info", None)

		return {
			"lines": lines,
			"allowances": allowance_rows,
			"charges": charges,
			"charge_total": charge_total,
			"vat_breakdowns": vat_breakdowns,
			"line_total": line_total,
			"allowance_total": sum(allowances.values(), Decimal("0")),
			"vat_total": vat_total,
			"tax_inclusive": tax_inclusive,
		}

	def _totals(self, doc, built, conversion_rate):
		p = self.profile
		without_vat = built["line_total"] - built["allowance_total"] + built["charge_total"]
		with_vat = without_vat + built["vat_total"]

		rounding = p.dec(doc.get("rounding_adjustment"))
		if doc.get("is_return"):
			rounding = -rounding
		if doc.get("is_pos"):
			paid = abs(p.dec(doc.get("paid_amount"))) - abs(p.dec(doc.get("change_amount")))
		else:
			paid = abs(p.dec(doc.get("total_advance")))
		due = with_vat + rounding - paid

		return {
			"sum_of_invoice_line_net_amount": p.money(built["line_total"]),
			"sum_of_allowances_on_document_level": p.money(built["allowance_total"]),
			"sum_of_charges_on_document_level": p.money(built["charge_total"]),
			"invoice_total_amount_without_vat": p.money(without_vat),
			"invoice_total_vat_amount": p.money(built["vat_total"]),
			"invoice_total_amount_with_vat": p.money(with_vat),
			"paid_amount": p.money(paid),
			"rounding_amount": p.money(rounding),
			"amount_due_for_payment": p.money(due),
			"invoice_total_amount_with_vat_in_aed": p.money(with_vat * conversion_rate),
			"tax_included_indicator": built["tax_inclusive"],
		}

	def _payment_instructions(self, doctype, doc):
		"""The invoice's own Payment Means Code field first; else the Payment
		Means Code of the first Mode of Payment on its payments rows (POS),
		then on its payment schedule rows (credit sales with payment terms)."""
		raw = doc.get("custom_payment_means_code")
		if not raw:
			for table in ("payments", "payment_schedule"):
				for row in doc.get(table) or []:
					if row.get("mode_of_payment"):
						raw = frappe.get_cached_value(
							"Mode of Payment", row.mode_of_payment, "custom_payment_means_codes"
						)
						if raw:
							break
				if raw:
					break
		if not raw:
			return None

		code, text = self.profile.split_code(raw)
		entry = {"payment_means_type_code": code}
		if text and text != code:
			entry["payment_means_text"] = text

		bank_account = (
			doc.get("company_bank_account")
			if doctype == "Sales Invoice"
			else doc.get("supplier_bank_account")
		)
		if bank_account:
			bank = frappe.get_cached_doc("Bank Account", bank_account)
			account_no = bank.get("iban") or bank.get("bank_account_no")
			if account_no:
				entry["payment_account_identifier"] = account_no
				if bank.get("iban"):
					entry["payment_account_identifier_scheme"] = "IBAN"
				entry["payment_account_name"] = bank.account_name
		return [entry]

	# ===================================================== status / documents
	def _document_id(self, doc):
		document_id = _real_document_id(doc.get("custom_document_id"))
		if not document_id and doc.get("custom_submit_response"):
			try:
				response_data = json.loads(doc.custom_submit_response)
			except Exception:
				response_data = {}
			if isinstance(response_data, dict):
				document_id = response_data.get("id")
		if not document_id:
			frappe.throw(
				_("Amaudit invoice id not found on {0} - it has not been sent yet.").format(doc.name)
			)
		return document_id

	def _get_invoice(self, document_id):
		return self._request("GET", f"/invoices/{document_id}/")

	def get_document_status(self, doctype, doc):
		response = self._get_invoice(self._document_id(doc))
		body = _json_or_text(response)

		result = {"http_status": response.status_code, "response": body}
		reporting_status = self.get_status_from_document_status(body)
		if reporting_status:
			result["reporting_status"] = reporting_status

		_write_checks(doctype, doc.name, body)
		_attach_documents_if_ready(doctype, doc.name, body)
		return result

	def get_status_from_document_status(self, body):
		if not isinstance(body, dict):
			return None
		if body.get("c5_mls_status") == C5_ACCEPTED:
			return "reported"
		status = STATUS_TO_REPORTING.get(body.get("status"))
		# received documents arrive Completed; they are final once the FTA accepts
		if body.get("direction") == 2 and status == "reported":
			return "pending"
		return status

	def _download(self, doc, path_field, label):
		response = self._get_invoice(self._document_id(doc))
		if response.status_code != 200:
			frappe.throw(_("Amaudit API Error: {0}").format(response.text))
		path = response.json().get(path_field)
		if not path:
			frappe.throw(
				_("Amaudit hasn't generated the {0} for this invoice yet - try again later.").format(label)
			)

		link = self._request(
			"POST",
			"/documents/download/",
			json={"s3_uri": path},
			headers={"Content-Type": "application/json"},
		)
		if link.status_code not in (200, 201):
			frappe.throw(_("Amaudit API Error: {0}").format(link.text))

		# presigned URL: plain GET, no Authorization header
		file_response = requests.get(link.json().get("download_url"), timeout=AMAUDIT_TIMEOUT)
		if file_response.status_code != 200:
			frappe.throw(_("Could not download the {0} from Amaudit.").format(label))
		return file_response

	def get_document_xml(self, doctype, doc):
		return self._download(doc, "invoice_xml_location_path", "XML").text

	def get_document_pdf(self, doctype, doc):
		return self._download(doc, "pdf_location_path", "PDF").content

	# ============================================================ webhooks
	def _webhook_portal_message(self):
		return _(
			"Amaudit webhooks are configured in the Amaudit portal, not through the API. Use this row's "
			"Webhook URL as the endpoint there, choose HS256 JWT auth with the header {0}, and put the "
			"same shared secret in this row's Webhook Secret field."
		).format(AMAUDIT_WEBHOOK_HEADER)

	def register_webhook(self):
		frappe.throw(self._webhook_portal_message())

	def get_subscription(self):
		frappe.throw(self._webhook_portal_message())

	def get_webhook_deliveries(self):
		frappe.throw(self._webhook_portal_message())

	def get_webhook_listener_url(self):
		return frappe.utils.get_url(
			"/api/method/einvoice_erpgulf.countries.ae.providers.amaudit.adapter.amaudit_webhook_listener"
		)

	# ===================================================== incoming invoices
	def _incoming_anchor_key(self):
		return f"amaudit_incoming_anchor:{self.settings.name}"

	def pull_incoming_invoices(self):
		"""Backstop for missed webhooks: walk GET /invoices/?direction=2&after=<id>
		(rows are new and at least 60 s old) and keep every received supplier
		document as an E-Invoice Incoming Invoice. Self-billed documents a buyer
		raised for us (389 / 261) are receivables and are skipped. Returns the
		number of records created."""
		anchor = frappe.db.get_default(self._incoming_anchor_key())
		params = {"direction": 2, "invoice_type_code__in": "380,381,480,81", "page_size": 100}
		if anchor:
			params["after"] = anchor

		# the list is newest first, so the first row of the first page is the
		# next anchor
		created, newest, url = 0, None, "/invoices/"
		while url:
			response = self._request("GET", url, params=params)
			if response.status_code != 200:
				frappe.throw(_("Amaudit API Error ({0}): {1}").format(response.status_code, response.text))
			page = response.json()
			rows = page.get("results") if isinstance(page, dict) else page
			for row in rows or []:
				document_id = row.get("id")
				if not document_id:
					continue
				newest = newest or document_id
				if frappe.db.exists("E-Invoice Incoming Invoice", {"document_id": document_id}):
					continue
				detail = self._get_invoice(document_id)
				if detail.status_code == 200 and _store_incoming(document_id, detail.json()):
					created += 1
			# follow the opaque `next` URL as-is; it carries every filter
			url = page.get("next") if isinstance(page, dict) else None
			params = None

		if newest and newest != anchor:
			frappe.db.set_default(self._incoming_anchor_key(), newest)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		return created

	def parse_incoming_invoice(self, invoice_json):
		"""Amaudit's invoice detail (GET /invoices/{id}/), or just its detail
		tree. Seller = the party that billed us."""
		detail = invoice_json.get("detail") if isinstance(invoice_json.get("detail"), dict) else invoice_json
		seller = detail.get("seller") if isinstance(detail.get("seller"), dict) else None
		if not seller or not isinstance(detail.get("lines"), list):
			return {}

		unece_to_uom = {}
		for uom, code in self.profile.uom_table.items():
			unece_to_uom.setdefault(code, uom.title())
		unece_to_uom[self.profile.uom_piece_code] = "Nos"

		lines = []
		for line in detail.get("lines") or []:
			vat = (line.get("vat_info") or [{}])[0]
			qty = float(line.get("invoiced_quantity") or 1)
			base_qty = float(line.get("item_price_base_quantity") or 1)
			rate = float(line.get("item_net_price") or 0) / (base_qty or 1)
			unit = line.get("invoiced_quantity_unit_of_measure_code")
			lines.append(
				{
					"name": line.get("item_name"),
					"description": line.get("item_description"),
					"qty": qty,
					"uom": unece_to_uom.get(unit, unit or "Nos"),
					"rate": rate,
					"amount": float(line.get("line_net_amount") or qty * rate),
					"vat_rate": float(vat.get("vat_rate") or 0),
				}
			)

		payment = (detail.get("payment_instructions") or [{}])[0] or {}
		exchange_rate = detail.get("currency_exchange_rate")
		return {
			"supplier_name": seller.get("name"),
			"vat_number": seller.get("vat_identifier"),
			"posting_date": invoice_json.get("issue_date"),
			"due_date": detail.get("payment_due_date"),
			"currency": detail.get("invoice_currency_code"),
			"document_id": invoice_json.get("id"),
			"conversion_rate": float(exchange_rate) if exchange_rate else None,
			"payment_means_code": payment.get("payment_means_type_code"),
			"lines": lines,
			# supplier's own number, and for credit notes the invoice it credits
			"bill_no": invoice_json.get("invoice_number"),
			"is_return": str(invoice_json.get("invoice_type_code")) in CREDIT_NOTE_TYPES,
			"return_against_bill_no": next(
				(
					r.get("preceding_invoice_reference")
					for r in detail.get("preceding_invoice_references") or []
					if r.get("preceding_invoice_reference")
				),
				None,
			),
		}


# ---------------------------------------------------------------- helpers
# Document ID's field default ("Not Submitted") is a placeholder, not an id.
DOCUMENT_ID_PLACEHOLDERS = ("", "Not Submitted")


def _real_document_id(value):
	value = (value or "").strip()
	return None if value in DOCUMENT_ID_PLACEHOLDERS else value


def _json_or_text(response):
	try:
		return response.json()
	except ValueError:
		return response.text


INVOICE_TYPE_LABELS = {
	"380": "Tax Invoice",
	"381": "Credit Note",
	"480": "Out-of-scope Invoice",
	"81": "Out-of-scope Credit Note",
	"389": "Self-billed Invoice",
	"261": "Self-billed Credit Note",
}


def _local_time(value):
	"""Amaudit's UTC timestamp -> the site's time zone, formatted."""
	if not value:
		return None
	try:
		from frappe.utils import format_datetime, get_datetime

		try:
			from frappe.utils import convert_utc_to_system_timezone as to_local
		except ImportError:  # Frappe v13
			from frappe.utils import convert_utc_to_user_timezone as to_local

		utc = get_datetime(value.replace("Z", "+00:00")).replace(tzinfo=None)
		return format_datetime(to_local(utc))
	except Exception:
		return value


def _humanize(path):
	"""detail.lines.0.vat_info -> Lines › Row 1 › Vat Info"""
	parts = []
	for part in path:
		if part == "detail":
			continue
		if isinstance(part, int) or str(part).isdigit():
			parts.append(_("Row {0}").format(int(part) + 1))
		else:
			parts.append(str(part).replace("_", " ").title())
	return " › ".join(parts)


def _flatten_errors(data, path=()):
	"""Amaudit's field-keyed 400 body -> ["Delivery: Missing deliver-to address ..."]."""
	if isinstance(data, dict):
		out = []
		for key, value in data.items():
			out += _flatten_errors(value, path + (key,))
		return out
	if isinstance(data, list):
		if all(isinstance(x, str) for x in data):
			label = _humanize(path)
			return [f"{label}: {msg}" if label else msg for msg in data]
		out = []
		for i, value in enumerate(data):
			out += _flatten_errors(value, path + (i,))
		return out
	if data in (None, "", {}):
		return []
	label = _humanize(path)
	return [f"{label}: {data}" if label else str(data)]


def _status_label(status):
	return {1: "Processing", 2: "Completed", 3: "Rejected", 4: "Failed"}.get(status, status)


def _store_incoming(document_id, body):
	"""Keep one received supplier document as an E-Invoice Incoming Invoice
	(the "Get FTA Incoming Invoices" import on Purchase Invoice reads these).
	Returns True when a new record was created."""
	if not isinstance(body, dict) or body.get("direction") != 2:
		return False
	if str(body.get("invoice_type_code")) in ("389", "261"):
		return False  # self-billed by our buyer: a receivable, not a purchase
	if frappe.db.exists("E-Invoice Incoming Invoice", {"document_id": document_id}):
		return False

	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"{body.get('invoice_number') or document_id}_amaudit_incoming.json",
			"is_private": 1,
			"content": json.dumps(body, indent=2),
		}
	).insert(ignore_permissions=True)
	frappe.get_doc(
		{
			"doctype": "E-Invoice Incoming Invoice",
			"document_id": document_id,
			"incoming_invoice_file": file_doc.file_url,
			"status": "Not Submitted",
			"submit_response": json.dumps(body),
		}
	).insert(ignore_permissions=True)
	return True


def _attach_documents_if_ready(doctype, invoice_name, body):
	"""Once Amaudit has produced the signed XML / PDF (their paths are on the
	invoice detail - the PDF only once the invoice is Completed), attach
	whichever one the ERPNext invoice doesn't have yet. Failures are logged by
	attach.py and never raised, so a status check or webhook is never broken."""
	if not isinstance(body, dict) or not invoice_name:
		return

	from einvoice_erpgulf.core.attach import get_document_pdf, get_document_xml

	current = (
		frappe.db.get_value(
			doctype, invoice_name, ["custom_document_xml", "custom_document_pdf"], as_dict=True
		)
		or {}
	)

	for path_field, attached_field, fetch_fn in (
		("invoice_xml_location_path", "custom_document_xml", get_document_xml),
		("pdf_location_path", "custom_document_pdf", get_document_pdf),
	):
		if not body.get(path_field) or current.get(attached_field):
			continue
		messages_before = len(frappe.local.message_log)
		try:
			fetch_fn(doctype, invoice_name)
		except Exception:
			del frappe.local.message_log[messages_before:]


def _write_checks(doctype, invoice_name, body):
	"""Platform validation, buyer delivery (C3), FTA (C5) and the failure
	reason onto the ERP invoice (checklist 2.4 - 2.6)."""
	if not isinstance(body, dict) or not invoice_name:
		return
	meta = frappe.get_meta(doctype)
	if not meta.has_field("custom_einvoice_validation_status"):
		return

	def label(table, value):
		return table.get(value, str(value)) if value is not None else None

	reasons = []
	if body.get("internal_validation_error_message"):
		reasons.append(_("Validation: {0}").format(body["internal_validation_error_message"]))
	if body.get("c3_mls_error_message") or body.get("c3_mls_reason_code"):
		reasons.append(
			_("Buyer: {0}").format(
				" - ".join(str(x) for x in (body.get("c3_mls_reason_code"), body.get("c3_mls_error_message")) if x)
			)
		)
	if body.get("c5_mls_error_message") or body.get("c5_mls_reason_code"):
		reasons.append(
			_("FTA: {0}").format(
				" - ".join(str(x) for x in (body.get("c5_mls_reason_code"), body.get("c5_mls_error_message")) if x)
			)
		)
	frappe.db.set_value(
		doctype,
		invoice_name,
		{
			"custom_einvoice_validation_status": label(VALIDATION_LABELS, body.get("internal_validation_status")),
			"custom_einvoice_buyer_status": label(C3_LABELS, body.get("c3_mls_status")),
			"custom_einvoice_fta_status": label(C5_LABELS, body.get("c5_mls_status")),
			"custom_einvoice_error_message": "\n".join(reasons) or None,
		},
		update_modified=False,
	)


def _alert_users():
	return frappe.get_all(
		"Has Role",
		filters={"role": ["in", ["Accounts Manager", "System Manager"]], "parenttype": "User", "parent": ["not in", ["Administrator", "Guest"]]},
		pluck="parent",
		distinct=True,
	)


def _alert(subject, message, document=None, once_per="day"):
	"""Error Log entry plus an in-app notification to Accounts / System
	Managers (checklist 2.3 / 3.9); repeated alerts are sent once a day."""
	key = f"amaudit_alert:{subject}:{document and document[1]}:{frappe.utils.nowdate() if once_per == 'day' else ''}"
	if frappe.cache().get_value(key):
		return
	frappe.cache().set_value(key, 1, expires_in_sec=26 * 3600)
	frappe.log_error(message, f"Amaudit: {subject}")
	for user in _alert_users():
		if not frappe.db.get_value("User", user, "enabled"):
			continue
		log = {
			"doctype": "Notification Log",
			"for_user": user,
			"type": "Alert",
			"subject": f"Amaudit: {subject}",
			"email_content": message,
		}
		if document:
			log["document_type"], log["document_name"] = document
		frappe.get_doc(log).insert(ignore_permissions=True)


def _enabled_settings():
	return [
		frappe.get_doc("E-Invoice Provider Settings", name)
		for name in frappe.get_all(
			"E-Invoice Provider Settings",
			filters={"provider": AMAUDIT_PROVIDER_NAME, "enabled": 1},
			pluck="name",
		)
	]


# ---------------------------------------------------------------- incoming poll
@frappe.whitelist(methods=["POST"])
def pull_incoming_invoices(provider_settings: str | None = None):
	"""Pull received supplier documents for one Amaudit settings row, or for
	every enabled one. Safe to schedule; the `after` anchor is kept per row."""
	frappe.only_for(("System Manager", "Accounts Manager"))
	rows = (
		[frappe.get_doc("E-Invoice Provider Settings", provider_settings)]
		if provider_settings
		else _enabled_settings()
	)
	created = 0
	for settings in rows:
		if settings.provider != AMAUDIT_PROVIDER_NAME:
			frappe.throw(_("{0} is not an Amaudit settings row.").format(settings.name))
		created += AmauditAdapter(settings).pull_incoming_invoices()
	return {"created": created}


# ---------------------------------------------------------------- webhook
def _secret_variants(secret):
	"""The secret as typed, trimmed, and base64-decoded (some portals show
	the HMAC key base64-encoded)."""
	import base64

	out = []
	for s in (secret, (secret or "").strip()):
		if s and s.encode() not in out:
			out.append(s.encode())
	raw = (secret or "").strip()
	for decode in (base64.b64decode, base64.urlsafe_b64decode):
		try:
			key = decode(raw + "=" * (-len(raw) % 4))
			if key and key not in out:
				out.append(key)
		except Exception:
			pass
	return out


def _verify_amaudit_jwt(token, reasons=None):
	"""Try each enabled Amaudit settings row's Webhook Secret (HS256 JWT).
	Returns the matching settings doc, or None; why each try failed is
	appended to reasons."""
	import jwt

	reasons = reasons if reasons is not None else []
	rows = _enabled_settings()
	if not rows:
		reasons.append("no enabled Amaudit E-Invoice Provider Settings")
	for settings in rows:
		secret = settings.get_password("webhook_secret", raise_exception=False)
		if not secret:
			reasons.append(f"{settings.name}: Webhook Secret is empty")
			continue
		for key in _secret_variants(secret):
			try:
				jwt.decode(
					token,
					key,
					algorithms=["HS256", "HS384", "HS512"],
					options={"verify_aud": False, "verify_iss": False},
					leeway=300,  # server clock drift
				)
				return settings
			except Exception as e:
				reasons.append(f"{settings.name}: {type(e).__name__}: {e}")
	return None


def _webhook_token():
	"""Amaudit's JWT: X-TCA-Token, else any Bearer / token header or a
	?token= query value (nginx may drop or rename custom headers)."""
	headers = frappe.request.headers
	for name in (AMAUDIT_WEBHOOK_HEADER, "X-Tca-Token", "X-Webhook-Token", "X-Signature", "Authorization"):
		value = (headers.get(name) or "").strip()
		if value:
			return value[7:].strip() if value.lower().startswith("bearer ") else value
	return (frappe.form_dict.get("token") or "").strip()


@frappe.whitelist(
	allow_guest=True, methods=["POST"]
)  # nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
def amaudit_webhook_listener():
	"""Amaudit webhook (e.g. invoice.updated, invoice.received). The payload is
	treated only as a pointer: after the JWT is verified the invoice is fetched
	from Amaudit and that answer is what gets written."""
	raw_body = frappe.request.get_data(as_text=True)
	try:
		payload = json.loads(raw_body)
	except Exception:
		frappe.local.response["http_status_code"] = 400
		return {"received": False, "error": "invalid JSON"}

	token = _webhook_token()
	reasons = []
	settings = _verify_amaudit_jwt(token, reasons) if token else None
	if not settings:
		header_names = ", ".join(sorted(frappe.request.headers.keys()))
		frappe.log_error(
			"Amaudit webhook rejected - JWT not verified.\n"
			f"Token found: {'yes' if token else 'NO (no X-TCA-Token header)'}\n"
			f"Reasons: {reasons}\nHeaders received: {header_names}\nBody: {raw_body}",
			"Amaudit Webhook Auth Failed",
		)
		frappe.local.response["http_status_code"] = 401
		return {"received": False, "error": "signature verification failed"}

	# answer fast; fetch and write in the background (checklist 3.3)
	frappe.enqueue(
		"einvoice_erpgulf.countries.ae.providers.amaudit.adapter.process_webhook_event",
		queue="short",
		settings_name=settings.name,
		raw_body=raw_body,
		enqueue_after_commit=True,
	)
	return {"received": True}


def process_webhook_event(settings_name, raw_body):
	"""Background part of the webhook: the payload is only a pointer, so the
	invoice is fetched from Amaudit and that answer is written (3.4).
	Running it twice for a repeated event writes the same result."""
	payload = json.loads(raw_body)
	event = payload.get("event")
	invoice_id = payload.get("invoice_id") or (payload.get("invoice") or {}).get("id") or payload.get("id")
	adapter = AmauditAdapter(frappe.get_doc("E-Invoice Provider Settings", settings_name))

	body = {}
	if invoice_id:
		try:
			response = adapter._get_invoice(invoice_id)
			body = response.json() if response.status_code == 200 else {}
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Amaudit Webhook Fetch Error")

	reporting_status = adapter.get_status_from_document_status(body)

	frappe.get_doc(
		{
			"doctype": "E-Invoice Webhook Log",
			"webhook_response": raw_body,
			"document_id": invoice_id,
			"participant_id": payload.get("organization_id"),
			"event_type": event,
			"reporting_status": reporting_status,
			"invoice_number": payload.get("invoice_name") or body.get("invoice_number"),
		}
	).insert(ignore_permissions=True)

	if invoice_id and body.get("direction") == 1:
		for doctype in ("Sales Invoice", "Purchase Invoice"):
			name = frappe.db.get_value(doctype, {"custom_document_id": invoice_id}, "name")
			if name:
				if reporting_status:
					frappe.db.set_value(doctype, name, "custom_reporting_status", reporting_status)
				_write_checks(doctype, name, body)
				_attach_documents_if_ready(doctype, name, body)

	# a supplier invoice delivered to us -> E-Invoice Incoming Invoice
	if invoice_id and body.get("direction") == 2:
		_store_incoming(invoice_id, body)
		# its Purchase Invoice, if already created: follow the FTA (C5) status (3.8)
		name = frappe.db.get_value("Purchase Invoice", {"custom_document_id": invoice_id}, "name")
		if name:
			if reporting_status:
				frappe.db.set_value("Purchase Invoice", name, "custom_reporting_status", reporting_status)
			_write_checks("Purchase Invoice", name, body)

	frappe.db.commit()  # nosemgrep: frappe-manual-commit


# ---------------------------------------------------------------- scheduled jobs
def scheduled_pull_incoming():
	"""Hourly: received supplier documents for every enabled Amaudit row
	(checklist 1.9 / 2.14). Failures are logged, never raised."""
	for settings in _enabled_settings():
		try:
			AmauditAdapter(settings).pull_incoming_invoices()
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"Amaudit incoming pull failed ({settings.name})")


def scheduled_attention_and_alerts():
	"""Hourly: bring rejected / failed documents into the ERP in one list call
	(2.7) and raise alerts (3.9) for invoices that need someone."""
	for settings in _enabled_settings():
		try:
			_sync_needing_attention(AmauditAdapter(settings))
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"Amaudit attention sync failed ({settings.name})")
	try:
		_raise_alerts()
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Amaudit alerts failed")


def _sync_needing_attention(adapter):
	url, params = "/invoices/", {"direction": 1, "status__in": "3,4", "page_size": 100}
	while url:
		response = adapter._request("GET", url, params=params)
		if response.status_code != 200:
			return
		page = response.json()
		for row in (page.get("results") if isinstance(page, dict) else page) or []:
			invoice_id = row.get("id")
			status = adapter.get_status_from_document_status(row)
			for doctype in ("Sales Invoice", "Purchase Invoice"):
				name = invoice_id and frappe.db.get_value(doctype, {"custom_document_id": invoice_id}, "name")
				if name and status:
					frappe.db.set_value(doctype, name, "custom_reporting_status", status, update_modified=False)
					_write_checks(doctype, name, row)
		url = page.get("next") if isinstance(page, dict) else None
		params = None
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


STUCK_PROCESSING_HOURS = 4
DEADLINE_DAYS = 14
DEADLINE_WARN_DAYS = 11


@frappe.whitelist()
def get_documents_needing_attention():
	"""ERP invoices sent to Amaudit that need someone (checklist 2.7 / 3.9)."""
	frappe.only_for(("System Manager", "Accounts Manager", "Accounts User"))
	return _needing_attention_rows()


def _needing_attention_rows():
	"""Rejected / failed, buyer unable to deliver, stuck in processing, or
	near the 14-day transmission deadline."""
	out = []
	now = frappe.utils.now_datetime()
	for doctype in ("Sales Invoice", "Purchase Invoice"):
		has_c3 = frappe.get_meta(doctype).has_field("custom_einvoice_buyer_status")
		fields = ["name", "posting_date", "creation", "custom_reporting_status", "custom_document_id"]
		if has_c3:
			fields.append("custom_einvoice_buyer_status")
		rows = frappe.get_all(
			doctype,
			filters={"docstatus": 1, "custom_document_id": ["not in", ["", "Not Submitted"]]},
			or_filters=[
				[doctype, "custom_reporting_status", "in", ["rejected", "failed", "pending"]],
				[doctype, "custom_reporting_status", "is", "not set"],
			],
			fields=fields,
			limit_page_length=500,
		)
		for r in rows:
			status = (r.custom_reporting_status or "").lower()
			age_days = frappe.utils.date_diff(frappe.utils.nowdate(), r.posting_date)
			reason = None
			if status in ("rejected", "failed"):
				reason = _("Amaudit status: {0}").format(status)
			elif has_c3 and r.get("custom_einvoice_buyer_status") == "Unable to deliver":
				reason = _("Buyer's access point: unable to deliver")
			elif age_days >= DEADLINE_WARN_DAYS:
				reason = _("Not reported after {0} days - the deadline is {1} days").format(age_days, DEADLINE_DAYS)
			elif (now - r.creation).total_seconds() > STUCK_PROCESSING_HOURS * 3600:
				reason = _("Still processing after {0} hours").format(STUCK_PROCESSING_HOURS)
			if reason:
				out.append({"doctype": doctype, "name": r.name, "posting_date": r.posting_date, "reason": reason})
	return out


def _raise_alerts():
	for row in _needing_attention_rows():
		_alert(row["reason"], _("{0} {1}: {2}").format(row["doctype"], row["name"], row["reason"]), (row["doctype"], row["name"]))
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
