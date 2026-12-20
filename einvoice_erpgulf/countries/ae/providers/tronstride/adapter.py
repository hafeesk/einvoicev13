"""Tronstride adapter (UAE, PINT-AE) - Aigentrix E-Invoice Entry External API.

Auth: static key in the X-API-KEY header (Auth Type "api_key" -> API Key).
The Aigentrix company id goes in "Provider Company ID" on the settings row.

    POST   /external/api/v1/eInvoiceEntry/createFull   flat camelCase JSON -> entryId
    GET    /external/api/v1/eInvoiceEntry/{id}         status / taxStatus
    GET    /external/api/v1/eInvoiceEntry/{id}/validationErrors
    DELETE /external/api/v1/eInvoiceEntry              [ids] (DRAFT / failed only)
    GET    /external/api/v1/print/xml/{id}?fileName=   PDF (Jasper)
    GET    /external/api/v1/print/orgxml/{id}?fileName= raw Peppol XML
    GET    /external/api/v1/eInvoiceEntry?companyId=&type=INBOUND&page=&perPage=
                                                       received (supplier) invoices, {"content", "totalPages"}
    GET    /external/api/v1/print/orgxml/{id}?fileName=inbound_receive  the received Peppol UBL

    GET    /external/api/v1/eInvoiceEntry/{id}/statusTimeline?type=OUTBOUND|INBOUND
    GET    /external/api/v1/eInvoiceEntry/peppol/lookup/participants/{scheme:value}
    GET    /external/api/v1/companies/{companyId}
    POST   /external/api/v1/webhookSubscriptions          (+ /{id}/verify, /{id}/test)
    GET    /external/api/v1/webhookSubscriptions?companyId=
    DELETE /external/api/v1/webhookSubscriptions/{id}

Environment (SANDBOX / LIVE) for Peppol lookup and webhooks: "Scope" on the
settings row if it says SANDBOX or LIVE, else the row's Environment
(Production -> LIVE, Sandbox / Pre-Production -> SANDBOX), else SANDBOX when
the base URL mentions sandbox / uat / test / localhost, else LIVE.

Entry status: DRAFT -> VALID -> SUBMITTED, or VALIDATION_FAILED / REJECTED.
Everything national (VAT codes, emirates, units) comes from self.profile.
"""

from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal

import frappe
import requests
from frappe import _
from frappe.utils import add_days, now_datetime, nowdate, strip_html

from einvoice_erpgulf.core.base import BaseAdapter

TRONSTRIDE_TIMEOUT = 60
API_PREFIX = "/external/api/v1"

# EInvoiceEntryTaxStatus (FTA reporting, §6.2) - decides once it is final
TAX_STATUS_TO_REPORTING = {
	"REPORTING_CONFIRMED": "reported",
	"ACKNOWLEDGED": "reported",
	"WITHDRAWN": "reported",
	"REJECTED": "rejected",
	"TDD_VALIDATION_FAILED": "rejected",
	"TDD_TRANSMISSION_FAILED": "failed",
}
# EInvoiceEntryStatus (delivery lifecycle, §6.1) - used while the FTA status
# is not final. DELIVERED / ACKNOWLEDGED mean the buyer got it; the FTA
# report follows, so they stay pending until taxStatus confirms.
STATUS_TO_REPORTING = {
	"DRAFT": "pending",
	"SUBMITTED": "pending",
	"PROCESSING": "pending",
	"VALIDATION_PASSED": "pending",
	"SENDING": "pending",
	"DELIVERED": "pending",
	"ACKNOWLEDGED": "pending",
	"CREDIT_NOTE_ISSUED": "pending",
	"VALIDATION_FAILED": "rejected",
	"REJECTED": "rejected",
	"ERROR": "failed",
	"TRANSMISSION_FAILED": "failed",
}
# shown on the invoice (custom_einvoice_validation_status / buyer / fta)
VALIDATION_LABELS = {
	"DRAFT": "Draft",
	"SUBMITTED": "Processing",
	"PROCESSING": "Processing",
	"VALID": "Passed",
	"VALIDATION_PASSED": "Passed",
	"SENDING": "Passed",
	"DELIVERED": "Passed",
	"ACKNOWLEDGED": "Passed",
	"CREDIT_NOTE_ISSUED": "Passed",
	"TRANSMISSION_FAILED": "Passed",
	"REJECTED": "Passed",  # the buyer rejected it: validation had passed
	"VALIDATION_FAILED": "Failed",
}
BUYER_LABELS = {
	"SENDING": "Sending",
	"DELIVERED": "Delivered",
	"ACKNOWLEDGED": "Accepted",
	"CREDIT_NOTE_ISSUED": "Accepted",
	"REJECTED": "Rejected",
	"TRANSMISSION_FAILED": "Unable to deliver",
	"ERROR": "Error",
}
FTA_LABELS = {
	"NOT_INITIATED": "Not started",
	"REPORTING_CONFIRMED": "Reported",
	"ACKNOWLEDGED": "Accepted",
	"WITHDRAWN": "Withdrawn",
	"REJECTED": "Rejected",
	"TDD_VALIDATION_FAILED": "Rejected",
	"TDD_TRANSMISSION_FAILED": "Failed",
}
# outbound entries that need someone (hourly sweep)
ATTENTION_STATUSES = ("VALIDATION_FAILED", "REJECTED", "TRANSMISSION_FAILED", "ERROR")
ATTENTION_DAYS_BACK = 30
STUCK_PROCESSING_HOURS = 4
DEADLINE_DAYS = 14
DEADLINE_WARN_DAYS = 11
INVOICE_TYPE_LABELS = {
	"380": "Tax Invoice",
	"381": "Credit Note",
	"480": "Out-of-scope Invoice",
	"81": "Out-of-scope Credit Note",
	"389": "Self-billed Invoice",
	"261": "Self-billed Credit Note",
}

# statuses that may be overwritten by createFull / submitted again (§4.7)
EDITABLE = ("DRAFT", "VALIDATION_FAILED", "REJECTED", "TRANSMISSION_FAILED")

TWO = Decimal("0.01")

# Get List of Invoices: received supplier documents
INBOUND_PAGE_SIZE = 100
INBOUND_DAYS_BACK = 30  # each pull re-reads this window; entries already kept are skipped
CREDIT_NOTE_TYPES = ("381", "81")
UBL_NS = {
	"cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
	"cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
}
SELF_BILLED_TYPES = ("389", "261")  # raised for us by our buyer: receivables

# categories that carry no VAT: line and breakdown tax 0.00, rate 0
# (AE reverse charge: the buyer accounts for it, ibr-162-ae)
NO_VAT_CATEGORIES = ("N", "E", "Z", "O", "AE")

# GTIN / EAN barcodes -> itemStandardId (IBT-157, required on AE lines)
GTIN_BARCODE_TYPES = ("EAN", "EAN-8", "EAN-12", "EAN-13", "GTIN", "UPC", "UPC-A", "ISBN", "ISBN-13")


def _n(value):
	"""Decimal / numeric string -> float for the JSON body (the API takes numbers)."""
	return float(value) if value not in (None, "") else None


def _s(value):
	value = (value or "").strip() if isinstance(value, str) else value
	return value or None


class TronstrideAdapter(BaseAdapter):
	# XML / PDF exist only after Aigentrix has sent the invoice
	AUTO_FETCH_DOCUMENTS_ON_SUBMIT = False

	# ================================================================ auth
	def get_api_url(self):
		base = (self.get_base_url() or "").strip().rstrip("/")
		if not base:
			frappe.throw(
				_("Please enter Base URL on E-Invoice Provider Settings {0}.").format(self.settings.name)
			)
		if base.endswith(API_PREFIX):
			base = base[: -len(API_PREFIX)]
		return base + API_PREFIX

	def _api_key(self):
		key = (self.settings.get_password("api_key", raise_exception=False) or "").strip()
		if not key:
			frappe.throw(
				_("Set Auth Type to api_key and enter the Tronstride API Key on E-Invoice Provider Settings {0}.").format(
					self.settings.name
				)
			)
		return key

	def _company_id(self):
		company_id = (self.settings.get("provider_company_id") or "").strip()
		if not company_id:
			frappe.throw(
				_("Enter the Tronstride Provider Company ID on E-Invoice Provider Settings {0}.").format(
					self.settings.name
				)
			)
		return int(company_id) if company_id.isdigit() else company_id

	def get_valid_token(self):
		return self._api_key()

	def get_auth_headers(self, extra=None):
		headers = dict(extra or {})
		headers["X-API-KEY"] = self._api_key()
		# a global API key serves several companies: every call names ours
		headers["X-Company-Id"] = str(self._company_id())
		return headers

	def _request(self, method, path, **kwargs):
		extra = kwargs.pop("headers", None)
		return requests.request(
			method,
			f"{self.get_api_url()}{path}",
			headers=self.get_auth_headers(extra),
			timeout=TRONSTRIDE_TIMEOUT,
			**kwargs,
		)

	def verify_auth(self):
		"""No auth endpoint: list one entry for our company."""
		settings = self.settings
		try:
			response = self._request(
				"GET", "/eInvoiceEntry", params={"companyId": self._company_id(), "page": 0, "perPage": 1}
			)
			ok = response.status_code == 200
			settings.db_set("last_test_status", "Passed" if ok else "Failed")
			settings.db_set("last_test_on", now_datetime())
			settings.db_set("last_test_response", response.text[:5000])
			if ok:
				return {"status": "success", "response": _("API key accepted")}
			return {"status": "error", "message": f"{response.status_code}: {response.text}"}
		except Exception as e:
			frappe.log_error(frappe.get_traceback(), "Tronstride Verify Error")
			settings.db_set("last_test_status", "Failed")
			settings.db_set("last_test_on", now_datetime())
			return {"status": "error", "message": str(e)}

	def get_participant_details(self):
		"""GET /companies/{companyId}: the Aigentrix company this API key sends for."""
		response = self._request("GET", f"/companies/{self._company_id()}")
		body = _json_or_text(response)
		self.settings.db_set("last_participant_response", json.dumps(body, indent=2, default=str)[:100000])
		if response.status_code != 200:
			return {"status": "error", "message": f"{response.status_code}: {response.text}"}
		return {"status": "success", "response": body}

	def environment(self):
		scope = (self.settings.get("scope") or "").strip().upper()
		if scope in ("SANDBOX", "LIVE"):
			return scope
		env = (self.settings.get("custom_environment") or "").strip().lower()
		if env == "production":
			return "LIVE"
		if env in ("sandbox", "pre-production"):
			return "SANDBOX"
		url = self.get_base_url().lower()
		return "SANDBOX" if any(k in url for k in ("sandbox", "uat", "test", "localhost")) else "LIVE"

	def lookup_peppol_id(self, peppol_id):
		"""8.5 Lookup Participant: is this scheme:value registered on Peppol?"""
		from urllib.parse import quote

		peppol_id = (peppol_id or "").strip()
		if ":" not in peppol_id:
			peppol_id = self._participant(peppol_id) or peppol_id
		response = self._request(
			"GET",
			f"/eInvoiceEntry/peppol/lookup/participants/{quote(peppol_id, safe='')}",
			params={"environment": self.environment(), "smlEnvironment": "AUTO"},
		)
		body = _json_or_text(response)
		if response.status_code != 200:
			frappe.throw(_("Tronstride API Error ({0}): {1}").format(response.status_code, response.text))
		result = ((body.get("results") or [{}])[0] or {}) if isinstance(body, dict) else {}
		card = result.get("businessCard") or {}
		return {
			"participant_id": result.get("participantId") or peppol_id,
			"registered": bool(result.get("registered")),
			"names": card.get("names") or [],
			"document_types": result.get("documentTypes") or [],
			"error": result.get("smpError"),
			"response": body,
		}

	def get_status_timeline(self, doc, direction="OUTBOUND"):
		"""4.3 Status Timeline: every status change of this entry."""
		entry_id = self._document_id(doc)
		response = self._request("GET", f"/eInvoiceEntry/{entry_id}/statusTimeline", params={"type": direction})
		if response.status_code != 200:
			frappe.throw(_("Tronstride API Error ({0}): {1}").format(response.status_code, response.text))
		body = _json_or_text(response)
		timeline = body.get("statusTimeline") if isinstance(body, dict) else None
		return (timeline or {}).get("timeline") or []

	# ============================================================== submit
	def submit_invoice(self, doctype, doc, json_data=None):
		"""createFull stores the entry as DRAFT (§4.1); PUT status SUBMITTED
		sends it for validation, Peppol delivery and FTA reporting (§4.7).
		A resend reuses the same documentId, which overwrites a draft or
		failed entry."""
		if doctype not in ("Sales Invoice", "Purchase Invoice"):
			frappe.throw(_("Tronstride adapter supports Sales Invoice and Purchase Invoice only."))

		payload = json_data or self._build_payload(doctype, doc)

		existing_id = _real_entry_id(doc.get("custom_document_id"))
		if existing_id:
			self._check_editable(doc, existing_id)

		self.save_outgoing_payload(doc, payload)
		created = self._request(
			"POST", "/eInvoiceEntry/createFull", json=payload, headers={"Content-Type": "application/json"}
		)
		body = _json_or_text(created)
		entry_id = body.get("entryId") if isinstance(body, dict) else None
		if created.status_code not in (200, 201) or not entry_id or body.get("success") is False:
			return created.status_code, body

		submitted = self._request(
			"PUT",
			f"/eInvoiceEntry/{entry_id}",
			json={"id": _entry_id_value(entry_id), "status": "SUBMITTED"},
			headers={"Content-Type": "application/json"},
		)
		submit_body = _json_or_text(submitted)
		body["submit"] = submit_body
		if submitted.status_code not in (200, 201) or (
			isinstance(submit_body, dict) and submit_body.get("success") is False
		):
			# keep the entry id so a resend overwrites this draft
			body["success"] = False
			body["error"] = (
				submit_body.get("error") or submit_body.get("errorKey")
				if isinstance(submit_body, dict)
				else submit_body
			) or _("Submit failed")
			return submitted.status_code, body
		return 200, body

	def _check_editable(self, doc, entry_id):
		"""Only draft / failed / rejected entries can be sent again (§4.7)."""
		current = self._request("GET", f"/eInvoiceEntry/{entry_id}")
		if current.status_code == 404:
			return
		body = _json_or_text(current)
		status = ((body.get("status") if isinstance(body, dict) else "") or "").upper()
		if status and status not in EDITABLE:
			frappe.throw(
				_(
					"{0} was already sent to TronStride (entry {1}, status {2}). Only draft, failed or "
					"rejected entries can be sent again; correct a submitted invoice with a Credit Note."
				).format(doc.name, entry_id, status)
			)

	def format_submit_message(self, doctype, doc, status_code, response_data):
		"""Plain-language result for the user instead of the raw JSON."""
		from frappe.utils import escape_html

		from einvoice_erpgulf.core.response_message import rows

		body = response_data if isinstance(response_data, dict) else {}
		type_label = INVOICE_TYPE_LABELS.get(self._invoice_type_code(doctype, doc), _("Invoice"))
		entry_id = body.get("entryId")

		if self.parse_submit_response(status_code, response_data)["success"]:
			summary = rows(
				[
					(_("Invoice"), body.get("documentId") or doc.name),
					(_("Type"), type_label),
					(
						_("Customer") if doctype == "Sales Invoice" else _("Supplier"),
						doc.get("customer_name") or doc.get("supplier_name"),
					),
					(_("Lines"), body.get("linesCreated")),
					(_("TronStride Entry"), entry_id),
				]
			)
			return {
				"title": _("Sent to TronStride"),
				"indicator": "blue",
				"message": (
					f"<p>{escape_html(_('TronStride has received this {0} and is now validating it, delivering it over Peppol and reporting it to the FTA.').format(type_label.lower()))}</p>"
					+ summary
					+ f"<p style='color:var(--text-muted);'>{escape_html(_('The Reporting Status updates automatically within about 5 minutes. Use Get Document Status to check now.'))}</p>"
				),
			}

		if status_code == 401:
			problems = [_("TronStride refused the API key. Check API Key and Provider Company ID on E-Invoice Provider Settings.")]
		else:
			problems = _error_lines(body.get("submit") if isinstance(body.get("submit"), dict) else body)
			if entry_id and not problems:
				problems = self._validation_errors(entry_id)
			problems = problems or [str(response_data or _("No details returned"))]
		items = "".join(f"<li>{escape_html(p)}</li>" for p in problems)
		return {
			"title": _("TronStride Did Not Accept {0}").format(doc.name),
			"indicator": "red",
			"message": (
				f"<p>{escape_html(_('Fix the following and send the {0} again:').format(type_label.lower()))}</p>"
				f"<ul style='padding-left:18px;'>{items}</ul>"
				+ rows([(_("HTTP Status"), status_code), (_("TronStride Entry"), entry_id)])
			),
		}

	def _validation_errors(self, entry_id):
		response = self._request("GET", f"/eInvoiceEntry/{entry_id}/validationErrors")
		body = _json_or_text(response) if response.status_code == 200 else {}
		return [str(e) for e in (body.get("errors") or [])] if isinstance(body, dict) else []

	def parse_submit_response(self, status_code, response_data):
		body = response_data if isinstance(response_data, dict) else {}
		entry_id = body.get("entryId")
		success = status_code in (200, 201) and body.get("success") is not False and bool(entry_id)
		return {
			# kept even on a failed submit, so a resend overwrites the same entry
			"document_id": str(entry_id) if entry_id else None,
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
		is_return = bool(doc.is_return)

		if doctype == "Purchase Invoice":
			seller = self._party_from_supplier(doc)
			buyer = self._party_from_company(doc)
		else:
			seller = self._party_from_company(doc)
			buyer = self._party_from_customer(doc)

		built = self._build_lines(doc)
		if any(line.get("taxCategory") == "AE" for line in built["lines"]) and not buyer.get("VatTrn"):
			frappe.throw(
				_("{0} has Reverse Charge (AE) lines: the buyer needs a TRN (Tax ID).").format(doc.name)
			)
		currency = (doc.currency or "").upper()
		company_currency = (
			frappe.get_cached_value("Company", doc.company, "default_currency") or p.currency
		).upper()
		conversion_rate = p.dec(doc.conversion_rate or 1)

		without_vat = built["line_total"] - built["allowance_total"] + built["charge_total"]
		with_vat = without_vat + built["vat_total"]
		rounding = p.dec(doc.get("rounding_adjustment"))
		if is_return:
			rounding = -rounding
		if doc.get("is_pos"):
			paid = abs(p.dec(doc.get("paid_amount"))) - abs(p.dec(doc.get("change_amount")))
		else:
			paid = abs(p.dec(doc.get("total_advance")))
		payable = with_vat + rounding - paid

		payload = {
			"companyId": self._company_id(),
			"invoiceRef": doc.name,
			"documentId": doc.name,
			"issueDate": str(doc.posting_date),
			"invoiceTypeCode": type_code,
			# BTAE-02 (ibr-154-ae): 8 flags of 0/1, e.g. "00000000", "00000001" (export)
			"invoiceTransactionType": p.transaction_type_flags(doc),
			"documentCurrencyCode": currency,
			"noteEN": _s(strip_html(doc.get("custom_invoice_note") or doc.get("remarks") or "")),
			# no taxPointDate: ibr-141-ae needs it strictly before the issue date,
			# and IBR-124-AE forbids it on credit notes
			"paymentDueDate": str(doc.due_date) if doc.get("due_date") and not is_return else None,
			"orderReference": _s(doc.get("po_no")),
			"buyerReference": _s(doc.get("po_no")) or doc.name,
			"projectDocRef": _s(doc.get("project")),
			"accountingCost": _s(doc.get("cost_center")),
			"supplierParticipantId": seller.pop("ParticipantId", None),
			"customerParticipantId": buyer.pop("ParticipantId", None),
			"lineExtensionTotal": _n(p.money(built["line_total"])),
			"docLevelDiscount": _n(p.money(built["allowance_total"])),
			"docLevelCharges": _n(p.money(built["charge_total"])),
			"taxAmount": _n(p.money(built["vat_total"])),
			"totalIncludingTax": _n(p.money(with_vat)),
			"prepaidAmount": _n(p.money(paid)) if paid else None,
			"roundingAmount": _n(p.money(rounding)),
			"payableAmount": _n(p.money(payable)),
			"lines": built["lines"],
			"allowances": built["allowances"],
			# ibr-191-ae: none on credit notes or deemed supply (BTAE-02 position 2)
			"payments": None
			if is_return or p.transaction_type_flags(doc)[1:2] == "1"
			else self._payments(doctype, doc),
		}
		payload.update({f"seller{k}": v for k, v in seller.items()})
		payload.update({f"buyer{k}": v for k, v in buyer.items()})

		if currency != company_currency:
			payload["taxCurrencyCode"] = company_currency
			payload["exchangeRate"] = _n(p.qty(conversion_rate))
			payload["vatInAccountingCurrency"] = _n(p.money(built["vat_total"] * conversion_rate))
			payload["totalInLocalCurrency"] = _n(p.money(with_vat * conversion_rate))

		if is_return:
			payload.update(self._original_invoice(doctype, doc, type_code))

		payload.update(self._delivery(doctype, doc))

		if doc.get("payment_terms_template") or doc.get("payment_schedule"):
			payload["terms"] = [
				{
					"termId": f"TERM-{row.idx}",
					"termNote": _s(row.get("description") or row.get("payment_term")),
					"termAmount": _n(p.money(abs(p.dec(row.payment_amount)))),
					"termCurrency": currency,
					"termInstallDate": str(row.due_date) if row.get("due_date") else None,
				}
				for row in doc.get("payment_schedule") or []
			]

		return {k: v for k, v in payload.items() if v is not None}

	def _original_invoice(self, doctype, doc, type_code):
		"""Credit notes: the invoice being credited (IBT-025/026) and the
		reason code (BTAE-03, ibr-158-ae)."""
		fields = {}
		if doc.get("return_against"):
			original = frappe.db.get_value(doctype, doc.return_against, ["name", "posting_date"], as_dict=True)
			fields["originalInvoiceReference"] = original.name
			fields["originalInvoiceReferenceDate"] = str(original.posting_date)
		elif type_code in ("381", "261"):
			frappe.throw(_("This return has no Return Against invoice set."))
		reason = doc.get("custom_credit_note_reason_code")
		if reason:
			fields["creditNoteReasonCode"] = self.profile.split_code(reason)[0]
		elif type_code == "381":
			frappe.throw(_("Please select a Credit Note Reason Code before submitting this return."))
		return fields

	# ------------------------------------------------------------ parties
	def _address_fields(self, address):
		country, subdivision = self.profile.resolve_address_codes(address)
		return {
			"AddressLine1": _s(address.address_line1),
			"AddressLine2": _s(address.get("address_line2")),
			"City": _s(address.city),
			"PostalZone": _s(address.get("pincode")),
			"CountrySubdivision": _s(subdivision),
			"CountryCode": country,
			"Telephone": _s(address.get("phone")),
			"Email": _s(address.get("email_id")),
		}

	def _legal_registration(self, party_doc):
		"""Legal registration ID (IBT-030 / IBT-047), type (BTAE-15 / 16:
		TL, EID, PAS, CD) and authority (BTAE-12 / 11): the issuing authority
		for TL (ibr-172-ae), the ISO issuing country for PAS (ibr-012-ae)."""
		number = _s(party_doc.get("custom_trade_license_number"))
		reg_type = party_doc.get("custom_legal_registration_identifier_type")
		missing = [
			label
			for label, value in (
				(_("Trade License Number"), number),
				(_("Legal Registration Identifier Type"), reg_type),
			)
			if not value
		]
		code = self.profile.legal_registration_types.get(reg_type, reg_type) if reg_type else None
		authority = None
		if code == "TL":
			authority = _s(party_doc.get("custom_legal_registration_authority"))
			if not authority:
				missing.append(_("Legal Registration Authority"))
		elif code == "PAS":
			country = party_doc.get("custom_passport_issuing_country")
			authority = self.profile.country_code_of(country) if country else None
			if not authority:
				missing.append(_("Passport Issuing Country"))
		if missing:
			frappe.throw(
				_("{0} {1}: fill {2} - TronStride requires the legal registration details.").format(
					_(party_doc.doctype), party_doc.name, ", ".join(missing)
				),
				title=_("Legal Registration Missing"),
			)
		return {
			"LegalRegistrationId": number,
			"LegalRegistrationType": code,
			"LegalRegistrationAuthority": authority,
		}

	def _participant(self, peppol_id):
		if not peppol_id:
			return None
		value, scheme = self.profile.endpoint(peppol_id)
		return f"{scheme}:{value}"

	def _party_from_company(self, doc):
		from frappe.contacts.doctype.address.address import get_default_address

		company = frappe.get_doc("Company", doc.company)
		address_name = (
			doc.get("company_address") if doc.doctype == "Sales Invoice" else doc.get("billing_address")
		) or get_default_address("Company", company.name)
		if not address_name:
			frappe.throw(_("Company {0} has no Address linked to it.").format(company.name))
		party = {
			# sellerName = seller trading name (IBT-028)
			"Name": company.company_name,
			"RegisteredName": company.company_name,
			"VatTrn": _s(self.settings.get("trn") or doc.get("company_tax_id") or company.tax_id),
			# TIN (IBT-032): from the TRN, else the Participant ID - a seller
			# registered for Corporate Tax only has a TIN and no TRN (480)
			"OtherId": _tin(self.settings.get("trn") or doc.get("company_tax_id") or company.tax_id)
			or _tin_from_participant(self.settings.get("participant_id")),
			"VatScheme": "VAT",
			"ParticipantId": self._participant(self.settings.get("participant_id")),
		}
		party.update(self._legal_registration(company))
		party.update(self._address_fields(frappe.get_doc("Address", address_name)))
		return party

	def _party_from_customer(self, doc):
		customer = frappe.get_doc("Customer", doc.customer)
		address_name = doc.get("customer_address") or customer.get("customer_primary_address")
		if not address_name:
			frappe.throw(_("Customer address not found for {0}").format(doc.customer))
		name = doc.get("customer_name") or customer.customer_name
		party = {
			# buyerName = buyer trading name (IBT-045)
			"Name": name,
			"RegisteredName": name,
			"VatTrn": _s(doc.get("tax_id") or customer.tax_id),
			"OtherId": _tin(doc.get("tax_id") or customer.tax_id),
			"VatScheme": "VAT",
			"Contact": _s(doc.get("contact_display")),
			"ParticipantId": self._participant(
				customer.get("custom_peppol_id") or _tin_endpoint(doc.get("tax_id") or customer.tax_id)
			),
		}
		party.update(self._legal_registration(customer))
		party.update(self._address_fields(frappe.get_doc("Address", address_name)))
		return party

	def _party_from_supplier(self, doc):
		supplier = frappe.get_doc("Supplier", doc.supplier)
		address_name = doc.get("supplier_address") or supplier.get("supplier_primary_address")
		if not address_name:
			frappe.throw(_("Supplier address not found for {0}").format(doc.supplier))
		name = doc.get("supplier_name") or supplier.supplier_name
		party = {
			# self-billing: the supplier is the seller -> sellerName (IBT-028)
			"Name": name,
			"RegisteredName": name,
			"VatTrn": _s(doc.get("tax_id") or supplier.tax_id),
			"OtherId": _tin(doc.get("tax_id") or supplier.tax_id),
			"VatScheme": "VAT",
			"ParticipantId": self._participant(
				supplier.get("custom_peppol_id") or _tin_endpoint(doc.get("tax_id") or supplier.tax_id)
			),
		}
		party.update(self._legal_registration(supplier))
		party.update(self._address_fields(frappe.get_doc("Address", address_name)))
		return party

	def _delivery(self, doctype, doc):
		"""Deliver-to (IBG-15): Shipping Address; required on export invoices
		(transaction type flag 8), else sent only when a Shipping Address is set."""
		if doctype != "Sales Invoice":
			return {}
		is_export = self.profile.transaction_type_flags(doc)[7:8] == "1"
		address_name = doc.get("shipping_address_name")
		if not address_name and not is_export:
			return {}
		address_name = address_name or doc.get("customer_address")
		if not address_name:
			frappe.throw(_("{0} is an export invoice: set a Shipping Address.").format(doc.name))
		address = frappe.get_doc("Address", address_name)
		fields = self._address_fields(address)
		if is_export and fields["CountryCode"] != "AE":
			missing = [k for k in ("AddressLine1", "City", "CountrySubdivision") if not fields.get(k)]
			if missing:
				frappe.throw(
					_("Export invoice {0}: fill Address Line 1, City and State on Shipping Address {1}.").format(
						doc.name, address.name
					)
				)
		return {
			"deliveryPartyName": _s(address.get("address_title") or doc.get("customer_name")),
			"deliveryAddressLine1": fields["AddressLine1"],
			"deliveryAddressLine2": fields["AddressLine2"],
			"deliveryCity": fields["City"],
			"deliveryPostalZone": fields["PostalZone"],
			"deliveryCountrySubdivision": fields["CountrySubdivision"],
			"deliveryCountryCode": fields["CountryCode"],
			"deliveryIncoterms": _s(doc.get("incoterm")),
		}

	# -------------------------------------------------------------- lines
	def _item_tax(self, doc, item):
		"""VAT category / rate / exemption / RCM code for one item: Item Tax
		Template first, then the invoice. The rate comes from the template,
		else the row's item-wise tax, else the first tax row with a rate.
		S is always 5%; the no-VAT categories (Z E O N AE) always 0%."""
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
						"template and set VAT Category: Z - Zero rated, E - Exempt (with a reason), "
						"AE - Reverse charge or N - Margin scheme."
					).format(item.item_tax_template, item.item_code),
					title=_("VAT Category Missing"),
				)
		if rate is None and item.get("item_tax_rate"):
			try:
				rates = [float(v) for v in (json.loads(item.item_tax_rate) or {}).values()]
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

	def _gtin(self, item):
		"""GTIN / EAN: the row's barcode, else the Item's first GTIN-type barcode."""
		code = (item.get("barcode") or "").strip()
		if not code and item.get("item_code"):
			rows = frappe.get_all(
				"Item Barcode",
				filters={"parent": item.item_code, "parenttype": "Item"},
				fields=["barcode", "barcode_type"],
				order_by="idx asc",
			)
			code = next(
				(r.barcode for r in rows if (r.barcode_type or "").upper() in GTIN_BARCODE_TYPES and r.barcode),
				"",
			)
		code = (code or "").strip()
		return code if code.isdigit() and len(code) in (8, 12, 13, 14) else None

	def _doc_charges(self, doc):
		"""Freight / packing etc.: "Actual" tax rows on a non-Tax account, sent
		as document-level charges (isCharge true) in the invoice's VAT
		category. For VAT on them, put the VAT row after them as
		"On Previous Row Total"."""
		p = self.profile
		rows, total = [], Decimal("0")
		for row in doc.get("taxes") or []:
			if row.get("charge_type") != "Actual" or not row.get("account_head"):
				continue
			if frappe.get_cached_value("Account", row.account_head, "account_type") == "Tax":
				continue
			amount = abs(p.dec(row.get("tax_amount"))).quantize(TWO, ROUND_HALF_UP)
			if not amount:
				continue
			code = p.tax_category_code(doc.get("custom_vat_category")) or "S"
			if code == "AE":
				code = "S"
			rate = Decimal("0") if code in NO_VAT_CATEGORIES else Decimal("5")
			description = strip_html(row.get("description") or "").strip()
			charge = {
				"level": "document",
				"isCharge": True,
				# UNCL7161: FC freight, ABK miscellaneous
				"reasonCode": "FC" if "freight" in description.lower() else "ABK",
				"reason": (description or _("Charge"))[:100],
				"amount": _n(p.money(amount)),
				"taxCategory": code,
				"taxPercent": _n(p.money(rate)),
				"taxScheme": "VAT",
			}
			if code == "E" and doc.get("custom_vat_exemption_reason_code"):
				charge["taxExemptReasonCode"], charge["taxExemptReason"] = p.split_code(
					doc.custom_vat_exemption_reason_code
				)
			rows.append((charge, code, rate, amount))
			total += amount
		return rows, total

	def _item_type(self, item):
		raw = item.get("custom_item_type_codes") or (
			frappe.db.get_value("Item", item.item_code, "custom_item_type_codes") if item.get("item_code") else ""
		)
		code = (raw or "").split(" - ")[0].strip().upper()
		return code if code in ("G", "S", "B") else None

	def _build_lines(self, doc):
		"""Lines carry the item amount before the invoice-level discount; that
		discount goes out as header allowances, one per VAT category."""
		p = self.profile
		tax_inclusive = any(t.get("included_in_print_rate") for t in (doc.get("taxes") or []))
		lines, allowances, breakdown = [], {}, {}
		line_total = Decimal("0")

		for idx, item in enumerate(doc.items, 1):
			vat_code, rate, exemption, rcm_code = self._item_tax(doc, item)
			qty = abs(p.dec(item.qty))
			net_amount = abs(p.dec(item.net_amount)).quantize(TWO, ROUND_HALF_UP)
			gross = net_amount if tax_inclusive else abs(p.dec(item.amount)).quantize(TWO, ROUND_HALF_UP)
			price = (gross / qty) if qty else Decimal("0")
			line_tax = (
				Decimal("0") if vat_code in NO_VAT_CATEGORIES else (gross * rate / 100).quantize(TWO, ROUND_HALF_UP)
			)
			# line discount (IBT-136): unitPrice is the price before discount
			# (price list rate); lineNetAmount = qty x unitPrice - discount
			unit_price, line_discount = price, Decimal("0")
			list_price = abs(p.dec(item.get("price_list_rate") or 0))
			if not tax_inclusive and qty and list_price > price:
				unit_price = list_price
				line_discount = (list_price * qty - gross).quantize(TWO, ROUND_HALF_UP)
			line_total += gross
			uom = p.uom_to_unece(item.get("uom"))

			line = {
				"lineNumber": item.get("idx") or idx,
				"itemName": item.item_name,
				"itemDescription": _s(strip_html(item.get("description") or "")) or item.item_name,
				"sellerItemId": _s(item.get("item_code")),
				"itemTypeGoodsServices": self._item_type(item),
				"quantity": _n(p.qty(qty)),
				"quantityUom": uom,
				"unitPrice": _n(p.qty(unit_price)),
				"priceBaseQty": 1,
				"priceBaseQtyUom": uom,
				"lineDiscountAmount": _n(p.money(line_discount)),
				"lineChargeAmount": 0,
				"lineNetAmount": _n(p.money(gross)),
				"taxCategory": vat_code,
				"taxRatePercent": _n(p.money(rate)),
				"taxScheme": "VAT",
				"lineTaxAmount": _n(p.money(line_tax)),
				"inclVatAmount": _n(p.money(gross + line_tax)),
				"accountingCost": _s(item.get("cost_center")),
				"orderLineRef": _s(item.get("purchase_order") or item.get("sales_order")),
			}
			if vat_code == "E":
				if not exemption:
					frappe.throw(
						_("Item {0} is VAT-exempt but has no VAT Exemption Reason Code.").format(item.item_code)
					)
				line["vatExemptReasonCode"], line["vatExemptReasonText"] = p.split_code(exemption)
			gtin = self._gtin(item)
			if gtin:
				line["itemStandardId"] = gtin
			if vat_code == "AE":
				# reverse charge: rcmCode (BTAE-09) and GTIN required (ibr-162/166/174-ae)
				if not rcm_code:
					frappe.throw(
						_(
							"Item {0} (row {1}) is VAT Reverse Charge but has no RCM Nature Code: set it "
							"on its Item Tax Template or on the invoice."
						).format(item.item_code, item.idx)
					)
				if not gtin:
					frappe.throw(
						_(
							"Item {0} (row {1}) is VAT Reverse Charge: TronStride needs its GTIN. Add an "
							"EAN / GTIN barcode on the Item (Barcodes table)."
						).format(item.item_code, item.idx)
					)
				line["rcmCode"] = p.split_code(rcm_code)[0]
			lines.append({k: v for k, v in line.items() if v is not None})

			key = (vat_code, rate)
			row = breakdown.setdefault(key, {"taxable": Decimal("0"), "exemption": exemption})
			row["taxable"] += net_amount
			if gross - net_amount:
				allowances[key] = allowances.get(key, Decimal("0")) + (gross - net_amount)

		# document-level charges add to their category's taxable amount and
		# are not part of the VAT total
		charges, charge_total = self._doc_charges(doc)
		for _charge, code, rate, amount in charges:
			row = breakdown.setdefault((code, rate), {"taxable": Decimal("0"), "exemption": None})
			row["taxable"] += amount

		# VAT per category; the last taxed one absorbs rounding so it matches
		# the invoice. No-VAT categories always 0.00.
		doc_vat = (abs(p.dec(doc.get("total_taxes_and_charges"))) - charge_total).quantize(
			TWO, ROUND_HALF_UP
		)
		vat_total = Decimal("0")
		taxed = [k for k in breakdown if k[0] not in NO_VAT_CATEGORIES]
		for key in taxed:
			tax = (breakdown[key]["taxable"] * key[1] / 100).quantize(TWO, ROUND_HALF_UP)
			if key == taxed[-1] and doc_vat and abs(doc_vat - (vat_total + tax)) < Decimal("1"):
				tax = doc_vat - vat_total
			vat_total += tax

		allowance_rows = []
		for (vat_code, rate), amount in allowances.items():
			row = {
				"level": "document",
				"isCharge": False,
				"reasonCode": "95",
				"reason": _("Discount"),
				"amount": _n(p.money(amount)),
				"taxCategory": vat_code,
				"taxPercent": _n(p.money(rate)),
				"taxScheme": "VAT",
			}
			if vat_code == "E" and breakdown[(vat_code, rate)]["exemption"]:
				row["taxExemptReasonCode"], row["taxExemptReason"] = p.split_code(
					breakdown[(vat_code, rate)]["exemption"]
				)
			allowance_rows.append(row)

		allowance_rows.extend(c[0] for c in charges)

		return {
			"lines": lines,
			"allowances": allowance_rows,
			"charge_total": charge_total,
			"line_total": line_total,
			"allowance_total": sum(allowances.values(), Decimal("0")),
			"vat_total": vat_total,
		}

	def _payments(self, doctype, doc):
		"""Payment Means Code on the invoice, else from the first Mode of
		Payment on its payments / payment schedule rows; bank details from
		the company (sales) or supplier (purchase) Bank Account."""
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

		code, _text = self.profile.split_code(raw)
		entry = {"paymentMeansCode": code, "paymentId": doc.name}
		bank_account = (
			doc.get("company_bank_account") if doctype == "Sales Invoice" else doc.get("supplier_bank_account")
		)
		if bank_account:
			bank = frappe.get_cached_doc("Bank Account", bank_account)
			account_no = bank.get("iban") or bank.get("bank_account_no")
			if account_no:
				entry["creditAccountIban"] = account_no
				entry["creditAccountScheme"] = "IBAN" if bank.get("iban") else None
				entry["creditAccountName"] = bank.account_name
			if bank.get("bank"):
				entry["bankBicSwift"] = _s(frappe.db.get_value("Bank", bank.bank, "swift_number"))
		return [{k: v for k, v in entry.items() if v is not None}]

	# ===================================================== status / documents
	def _document_id(self, doc):
		entry_id = _real_entry_id(doc.get("custom_document_id"))
		if not entry_id:
			frappe.throw(_("Tronstride entry id not found on {0} - it has not been sent yet.").format(doc.name))
		return entry_id

	def get_document_status(self, doctype, doc):
		entry_id = self._document_id(doc)
		response = self._request("GET", f"/eInvoiceEntry/{entry_id}")
		body = _json_or_text(response)
		result = {"http_status": response.status_code, "response": body}

		reporting_status = self.get_status_from_document_status(body)
		if reporting_status:
			result["reporting_status"] = reporting_status
		# failed validation: bring the schematron errors back with the status
		errors = []
		if reporting_status == "rejected":
			response = self._request("GET", f"/eInvoiceEntry/{entry_id}/validationErrors")
			if response.status_code == 200:
				result["validation_errors"] = _json_or_text(response)
				if isinstance(result["validation_errors"], dict):
					errors = [str(e) for e in result["validation_errors"].get("errors") or []]
		_write_checks(doctype, doc.name, body, errors)
		return result

	def get_status_from_document_status(self, body):
		"""FTA tax status first (§6.2) once it is final, else the delivery
		status (§6.1)."""
		if not isinstance(body, dict):
			return None
		tax_status = str(body.get("taxStatus") or "").upper()
		if tax_status in TAX_STATUS_TO_REPORTING:
			return TAX_STATUS_TO_REPORTING[tax_status]
		return STATUS_TO_REPORTING.get(str(body.get("status") or "").upper())

	def _download(self, doc, kind):
		entry_id = self._document_id(doc)
		response = self._request("GET", f"/print/{kind}/{entry_id}", params={"fileName": "outbound_sent"})
		if response.status_code == 404:
			frappe.throw(_("Tronstride hasn't produced this document yet - try again later."))
		if response.status_code != 200:
			frappe.throw(_("Tronstride API Error ({0}): {1}").format(response.status_code, response.text))
		return response

	def get_document_xml(self, doctype, doc):
		return self._download(doc, "orgxml").text

	def get_document_pdf(self, doctype, doc):
		return self._download(doc, "xml").content

	# ============================================================ webhooks
	def register_webhook(self):
		"""9.2 Create Subscription for every event, keep its one-time secret
		and id on this row, then 9.3 Verify (our listener answers the
		challenge) so it turns ACTIVE."""
		settings = self.settings
		listener = self.get_webhook_listener_url()
		for old in self._subscriptions():
			if old.get("url") == listener and old.get("environment") == self.environment():
				self._request("DELETE", f"/webhookSubscriptions/{old.get('id')}")
		response = self._request(
			"POST",
			"/webhookSubscriptions",
			json={
				"companyId": self._company_id(),
				"environment": self.environment(),
				"url": listener,
				"eventTypes": ["*"],
				"description": f"ERPNext {frappe.local.site}",
			},
			headers={"Content-Type": "application/json"},
		)
		body = _json_or_text(response)
		if response.status_code not in (200, 201) or not isinstance(body, dict) or body.get("success") is False:
			frappe.throw(_("TronStride webhook subscription failed ({0}): {1}").format(response.status_code, response.text))
		subscription = body.get("subscription") or {}
		settings.webhook_url = listener
		settings.webhook_uuid = str(subscription.get("id") or "")
		if body.get("secret"):
			settings.webhook_secret = body["secret"]
		settings.save(ignore_permissions=True)
		# the verify call reaches our listener in another request: it must see the secret
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

		verify = self._request("POST", f"/webhookSubscriptions/{settings.webhook_uuid}/verify")
		body["verify"] = _json_or_text(verify)
		body.pop("secret", None)  # stored above; never echoed into a log field
		return body

	def _subscriptions(self):
		response = self._request("GET", "/webhookSubscriptions", params={"companyId": self._company_id()})
		body = _json_or_text(response) if response.status_code == 200 else []
		if isinstance(body, dict):
			body = body.get("subscriptions") or body.get("content") or body.get("data") or []
		return [r for r in body or [] if isinstance(r, dict)]

	def get_subscription(self):
		"""9.5 List Subscriptions for this company (SANDBOX and LIVE)."""
		return {"subscriptions": self._subscriptions(), "this_row": self.settings.get("webhook_uuid")}

	def delete_webhook(self, uuid=None):
		"""9.6 Delete Subscription: this row's own, or the given id."""
		subscription_id = uuid or self.settings.get("webhook_uuid")
		if not subscription_id:
			frappe.throw(_("No TronStride webhook subscription on {0}.").format(self.settings.name))
		response = self._request("DELETE", f"/webhookSubscriptions/{subscription_id}")
		if response.status_code not in (200, 204):
			frappe.throw(_("Tronstride API Error ({0}): {1}").format(response.status_code, response.text))
		if str(subscription_id) == str(self.settings.get("webhook_uuid") or ""):
			self.settings.db_set("webhook_uuid", None)
		return {"deleted": subscription_id}

	def send_test_webhook(self):
		"""9.4 Send Test Event to this row's (ACTIVE) subscription."""
		if not self.settings.get("webhook_uuid"):
			frappe.throw(_("Register the TronStride webhook first."))
		response = self._request("POST", f"/webhookSubscriptions/{self.settings.webhook_uuid}/test")
		return {"http_status": response.status_code, "response": _json_or_text(response)}

	def get_webhook_deliveries(self):
		"""TronStride has no delivery-log endpoint; what arrived is in E-Invoice
		Webhook Log. Called every minute for rows with a subscription, so it
		must not raise or call the API."""
		return {
			"message": _("TronStride keeps no delivery log in its API; see E-Invoice Webhook Log."),
			"deliveries": frappe.get_all(
				"E-Invoice Webhook Log",
				fields=["name", "creation", "event_type", "document_id", "invoice_number"],
				order_by="creation desc",
				limit=20,
			),
		}

	def get_webhook_listener_url(self):
		return frappe.utils.get_url(
			"/api/method/einvoice_erpgulf.countries.ae.providers.tronstride.adapter.tronstride_webhook_listener"
		)


	# ===================================================== incoming invoices
	def pull_incoming_invoices(self, days_back=INBOUND_DAYS_BACK):
		"""4.2 List E-Invoice Entries with type=INBOUND over the last
		`days_back` days: keep every received supplier invoice as an E-Invoice
		Incoming Invoice (the "Get FTA Incoming Invoices" import on Purchase
		Invoice reads these). Returns the number of records created."""
		created, page = 0, 0
		params = {
			"companyId": self._company_id(),
			"type": "INBOUND",
			"startDate": str(add_days(nowdate(), -int(days_back))),
			"endDate": nowdate(),
			"perPage": INBOUND_PAGE_SIZE,
			"sortBy": "createdAt",
			"orderBy": "desc",
		}
		while True:
			params["page"] = page
			response = self._request("GET", "/eInvoiceEntry", params=params)
			if response.status_code != 200:
				frappe.throw(_("Tronstride API Error ({0}): {1}").format(response.status_code, response.text))
			body = _json_or_text(response)
			rows = body.get("content") if isinstance(body, dict) else body
			rows = [r for r in rows or [] if isinstance(r, dict)]
			for row in rows:
				if self.store_incoming(row.get("id")):
					created += 1
			total_pages = body.get("totalPages") if isinstance(body, dict) else None
			if not rows or (isinstance(total_pages, int) and page + 1 >= total_pages):
				break
			page += 1

		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		return created

	def store_incoming(self, entry_id):
		"""Fetch one INBOUND entry (4.1) and its received UBL (5.2,
		fileName=inbound_receive) and keep both as an E-Invoice Incoming
		Invoice. Returns True when a new record was created."""
		entry_id = _real_entry_id(entry_id)
		if not entry_id or frappe.db.exists("E-Invoice Incoming Invoice", {"document_id": entry_id}):
			return False
		response = self._request("GET", f"/eInvoiceEntry/{entry_id}")
		if response.status_code != 200:
			frappe.log_error(response.text[:2000], f"TronStride incoming entry {entry_id} ({response.status_code})")
			return False
		entry = _json_or_text(response)
		if not isinstance(entry, dict):
			return False
		if str(entry.get("invoiceTypeCode")) in SELF_BILLED_TYPES:
			return False  # raised for us by our buyer: a receivable, not a purchase

		xml = self._request("GET", f"/print/orgxml/{entry_id}", params={"fileName": "inbound_receive"})
		if xml.status_code != 200:
			# UBL not stored yet: try again on the next pull
			return False

		body = {"tronstride_entry_id": entry_id, "entry": entry, "ubl_xml": xml.text}
		number = entry.get("documentIdEN") or entry_id
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": f"{number}_tronstride_incoming.json",
				"is_private": 1,
				"content": json.dumps(body, indent=2),
			}
		).insert(ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "E-Invoice Incoming Invoice",
				"document_id": entry_id,
				"incoming_invoice_file": file_doc.file_url,
				"status": "Not Submitted",
				"submit_response": json.dumps(entry)[:100000],
			}
		).insert(ignore_permissions=True)
		return True

	def parse_incoming_invoice(self, invoice_json):
		"""The file we store is {"tronstride_entry_id", "entry", "ubl_xml"}:
		lines come from the received Peppol UBL, header gaps from the entry
		(supplyPartyNameEN, supplyVatIdEN, documentIdEN, issueDateEN...)."""
		if not isinstance(invoice_json, dict) or not invoice_json.get("ubl_xml"):
			return {}
		from lxml import etree

		entry = invoice_json.get("entry") or {}
		parser = etree.XMLParser(resolve_entities=False, no_network=True)
		root = etree.fromstring(invoice_json["ubl_xml"].encode("utf-8"), parser)

		def text(node, path):
			found = node.find(path, UBL_NS)
			return found.text.strip() if found is not None and found.text else None

		unece_to_uom = {}
		for uom, code in self.profile.uom_table.items():
			unece_to_uom.setdefault(code, uom.title())
		unece_to_uom[self.profile.uom_piece_code] = "Nos"

		lines = []
		for line in root.findall("cac:InvoiceLine", UBL_NS) + root.findall("cac:CreditNoteLine", UBL_NS):
			qty_node = line.find("cbc:InvoicedQuantity", UBL_NS)
			if qty_node is None:
				qty_node = line.find("cbc:CreditedQuantity", UBL_NS)
			qty = abs(float(qty_node.text)) if qty_node is not None and qty_node.text else 1.0
			unit = qty_node.get("unitCode") if qty_node is not None else None
			amount = abs(float(text(line, "cbc:LineExtensionAmount") or 0))
			name = text(line, "cac:Item/cbc:Name")
			vat = text(line, "cac:Item/cac:ClassifiedTaxCategory/cbc:Percent")
			lines.append(
				{
					"name": name,
					"description": text(line, "cac:Item/cbc:Description") or name,
					"qty": qty,
					"uom": unece_to_uom.get(unit, unit or "Nos"),
					# net of line discounts, so the Purchase Invoice totals match
					"rate": amount / qty if qty else amount,
					"amount": amount,
					"vat_rate": float(vat) if vat else 0.0,
				}
			)

		party = root.find("cac:AccountingSupplierParty/cac:Party", UBL_NS)
		supplier_name = vat_number = None
		if party is not None:
			supplier_name = text(party, "cac:PartyLegalEntity/cbc:RegistrationName") or text(
				party, "cac:PartyName/cbc:Name"
			)
			vat_number = text(party, "cac:PartyTaxScheme/cbc:CompanyID")

		type_code = text(root, "cbc:InvoiceTypeCode") or text(root, "cbc:CreditNoteTypeCode") or entry.get(
			"invoiceTypeCode"
		)
		rate = entry.get("exchangeRate")
		return {
			"supplier_name": supplier_name or entry.get("supplyPartyNameEN"),
			"vat_number": vat_number or entry.get("supplyVatIdEN"),
			"posting_date": text(root, "cbc:IssueDate") or _date_part(entry.get("issueDateEN")),
			"due_date": text(root, "cbc:DueDate")
			or text(root, "cac:PaymentMeans/cbc:PaymentDueDate")
			or _date_part(entry.get("paymentDueDate")),
			"currency": text(root, "cbc:DocumentCurrencyCode") or entry.get("documentCurrencyCode"),
			"document_id": str(invoice_json.get("tronstride_entry_id") or entry.get("id")),
			"conversion_rate": float(rate) if rate else None,
			"payment_means_code": text(root, "cac:PaymentMeans/cbc:PaymentMeansCode"),
			"lines": lines,
			"bill_no": text(root, "cbc:ID") or entry.get("documentIdEN"),
			"is_return": str(type_code) in CREDIT_NOTE_TYPES or root.tag.endswith("CreditNote"),
			"return_against_bill_no": text(root, "cac:BillingReference/cac:InvoiceDocumentReference/cbc:ID"),
		}

# ---------------------------------------------------------------- helpers
DOCUMENT_ID_PLACEHOLDERS = ("", "Not Submitted")


def _real_entry_id(value):
	value = (str(value) if value is not None else "").strip()
	return None if value in DOCUMENT_ID_PLACEHOLDERS else value


def _tin(trn):
	"""UAE TRN (15 digits) -> TIN, its first 10 digits."""
	digits = "".join(ch for ch in (trn or "") if ch.isdigit())
	return digits[:10] if len(digits) == 15 and digits[0] == "1" else None


def _tin_from_participant(participant_id):
	"""'0235:1234567890' -> '1234567890' (a 10-digit TIN starting with 1)."""
	value = (participant_id or "").split(":")[-1].strip()
	return value if value.isdigit() and len(value) == 10 and value[0] == "1" else None


def _tin_endpoint(trn):
	"""UAE TRN (15 digits) -> Peppol ID "0235:<TIN>", the TIN being its first
	10 digits. A buyer whose electronic address is its TIN (1XXXXXXXXX) needs
	no legal registration identifier (ibr-149-ae)."""
	digits = "".join(ch for ch in (trn or "") if ch.isdigit())
	if len(digits) == 15 and digits[0] == "1":
		return f"0235:{digits[:10]}"
	return None


def _entry_id_value(entry_id):
	return int(entry_id) if str(entry_id).isdigit() else entry_id


def _json_or_text(response):
	try:
		return response.json()
	except ValueError:
		return response.text


# ---------------------------------------------------------------- webhook
TRONSTRIDE_PROVIDER_NAMES = ("TronStride FZC", "Tronstride", "TronStride")


def _find_entry_id(payload):
	"""Entry id from the webhook body, wherever TronStride puts it."""
	if not isinstance(payload, dict):
		return None
	for key in ("entryId", "entry_id", "id", "eInvoiceEntryId"):
		value = payload.get(key)
		if value not in (None, ""):
			return str(value)
	for key in ("data", "entry", "payload", "invoice"):
		found = _find_entry_id(payload.get(key))
		if found:
			return found
	return None


def _webhook_secrets():
	rows = frappe.get_all(
		"E-Invoice Provider Settings",
		filters={"provider": ["in", TRONSTRIDE_PROVIDER_NAMES], "enabled": 1},
		pluck="name",
	)
	secrets = []
	for name in rows:
		secret = frappe.get_doc("E-Invoice Provider Settings", name).get_password(
			"webhook_secret", raise_exception=False
		)
		# as stored and trimmed (a pasted secret often carries a space / newline)
		for value in (secret, (secret or "").strip()):
			if value and value not in secrets:
				secrets.append(value)
	return secrets


def _signature_header():
	"""X-Aigentrix-Signature, under the spellings proxies sometimes produce."""
	headers = frappe.request.headers
	for name in ("X-Aigentrix-Signature", "X-Aigentrix-Signature-256", "X-Signature", "X-Webhook-Signature"):
		value = (headers.get(name) or "").strip()
		if value:
			return value
	return ""


def _signature_ok(raw_body, header, secrets, max_age=600, reasons=None):
	"""X-Aigentrix-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, t + "." + body)> (§10.8).
	Also accepts a bare hex HMAC of the body. Why it failed goes to reasons."""
	import hashlib
	import hmac
	import time

	reasons = reasons if reasons is not None else []
	if not header:
		reasons.append("no X-Aigentrix-Signature header")
		return False
	parts = dict(p.strip().split("=", 1) for p in header.split(",") if "=" in p)
	t, v1 = parts.get("t"), parts.get("v1") or parts.get("sha256")

	def digest(secret, message):
		return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()

	if not v1:
		# bare signature: HMAC of the body alone
		bare = header.split("=", 1)[-1].strip().lower()
		if any(hmac.compare_digest(digest(s, raw_body.encode()), bare) for s in secrets):
			return True
		reasons.append("header has no t= / v1= parts and is not an HMAC of the body")
		return False
	if t and t.isdigit():
		age = abs(time.time() - int(t))
		if age > max_age:
			reasons.append(f"timestamp {t} is {int(age)} s from server time (check the server clock)")
			return False
		messages = [f"{t}.{raw_body}".encode()]
	else:
		messages = [raw_body.encode()]
	if any(hmac.compare_digest(digest(s, m), v1.lower()) for s in secrets for m in messages):
		return True
	reasons.append(f"HMAC mismatch with {len(secrets)} secret variant(s): Webhook Secret differs from the subscription's")
	return False


@frappe.whitelist(
	allow_guest=True, methods=["POST"]
)  # nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
def tronstride_webhook_listener():
	"""TronStride / Aigentrix webhook. The body is used only to find the entry
	id: the status written to the invoice is fetched from the TronStride API
	with our own API key, so a forged call can at most trigger a refresh."""
	raw_body = frappe.request.get_data(as_text=True)
	try:
		payload = json.loads(raw_body or "{}")
	except ValueError:
		frappe.local.response["http_status_code"] = 400
		return {"received": False, "error": "invalid JSON"}

	secrets = _webhook_secrets()
	if not secrets:
		frappe.log_error("Set Webhook Secret on the TronStride provider settings.", "TronStride Webhook")
		frappe.local.response["http_status_code"] = 503
		return {"received": False, "error": "webhook secret not configured"}

	event_type = payload.get("eventType") if isinstance(payload, dict) else None

	# §10.5 handshake: answer {challenge, signature} at the top level
	if event_type == "webhook.verification":
		import hashlib
		import hmac

		challenge = str(((payload.get("data") or {}).get("challenge")) or "")
		frappe.local.response.update(
			{
				"challenge": challenge,
				"signature": hmac.new(secrets[0].encode(), challenge.encode(), hashlib.sha256).hexdigest(),
			}
		)
		return None

	reasons = []
	if not _signature_ok(raw_body, _signature_header(), secrets, reasons=reasons):
		frappe.log_error(
			"Signature not verified.\n"
			f"Reasons: {reasons}\n"
			f"Headers received: {', '.join(sorted(frappe.request.headers.keys()))}\n"
			f"Body: {raw_body[:2000]}",
			"TronStride Webhook Auth Failed",
		)
		frappe.local.response["http_status_code"] = 401
		return {"received": False, "error": "signature verification failed"}

	if event_type == "webhook.test" or str(payload.get("entryId")) == "0":
		return {"received": True, "test": True}

	entry_id = _find_entry_id(payload)
	if str(payload.get("type") or "").upper() == "INBOUND":
		return _receive_inbound(payload, entry_id, raw_body)
	event = event_type
	if payload.get("changedField"):
		event = f"{event_type}: {payload.get('changedField')} {payload.get('previousValue')} -> {payload.get('newValue')}"

	invoice = None
	for doctype in ("Sales Invoice", "Purchase Invoice"):
		name = entry_id and frappe.db.get_value(doctype, {"custom_document_id": entry_id}, "name")
		if name:
			invoice = (doctype, name)
			break

	reporting_status = None
	if invoice:
		doctype, name = invoice
		doc = frappe.get_doc(doctype, name)
		settings_names = frappe.get_all(
			"E-Invoice Provider Settings",
			filters={"provider": ["in", TRONSTRIDE_PROVIDER_NAMES], "enabled": 1, "company": doc.company},
			pluck="name",
		) or frappe.get_all(
			"E-Invoice Provider Settings",
			filters={"provider": ["in", TRONSTRIDE_PROVIDER_NAMES], "enabled": 1},
			pluck="name",
		)
		if settings_names:
			try:
				adapter = TronstrideAdapter(frappe.get_doc("E-Invoice Provider Settings", settings_names[0]))
				result = adapter.get_document_status(doctype, doc)
				reporting_status = result.get("reporting_status")
				if reporting_status:
					frappe.db.set_value(doctype, name, "custom_reporting_status", reporting_status)
				if payload.get("rejectionReason"):
					_append_error(doctype, name, payload["rejectionReason"])
				if event_type == "invoice.document_ready" or (
					reporting_status == "reported" and payload.get("documents")
				):
					from einvoice_erpgulf.core.status_sync import attach_missing_documents

					attach_missing_documents(doctype, name)
			except Exception:
				frappe.log_error(frappe.get_traceback(), "TronStride Webhook Status Error")

	frappe.get_doc(
		{
			"doctype": "E-Invoice Webhook Log",
			"webhook_response": raw_body[:100000],
			"document_id": entry_id,
			"event_type": str(event)[:140] if event else None,
			"reporting_status": reporting_status,
			"invoice_number": invoice[1] if invoice else None,
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	return {"received": True}


# ---------------------------------------------------------------- incoming
def _date_part(value):
	"""'2024-01-15T00:00:00' -> '2024-01-15'."""
	return str(value)[:10] if value else None


def _enabled_settings():
	return [
		frappe.get_doc("E-Invoice Provider Settings", name)
		for name in frappe.get_all(
			"E-Invoice Provider Settings",
			filters={"provider": ["in", TRONSTRIDE_PROVIDER_NAMES], "enabled": 1},
			pluck="name",
		)
	]


@frappe.whitelist(methods=["POST"])
def pull_incoming_invoices(provider_settings: str | None = None):
	"""Pull received supplier invoices for one TronStride settings row, or
	for every enabled one."""
	frappe.only_for(("System Manager", "Accounts Manager"))
	rows = (
		[frappe.get_doc("E-Invoice Provider Settings", provider_settings)]
		if provider_settings
		else _enabled_settings()
	)
	created = 0
	for settings in rows:
		if settings.provider not in TRONSTRIDE_PROVIDER_NAMES:
			frappe.throw(_("{0} is not a TronStride settings row.").format(settings.name))
		created += TronstrideAdapter(settings).pull_incoming_invoices()
	return {"created": created}


def scheduled_pull_incoming():
	"""Hourly: received supplier invoices for every enabled TronStride row.
	Failures are logged, never raised."""
	for settings in _enabled_settings():
		try:
			TronstrideAdapter(settings).pull_incoming_invoices()
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"TronStride incoming pull failed ({settings.name})")


def _receive_inbound(payload, entry_id, raw_body):
	"""invoice.received (9.11): a supplier invoice reached us - keep it as an
	E-Invoice Incoming Invoice. Failures are logged; the hourly pull retries."""
	created = False
	rows = _enabled_settings()
	company_id = str(payload.get("companyId") or "")
	rows = [r for r in rows if str(r.get("provider_company_id") or "").strip() == company_id] or rows
	if entry_id and rows:
		try:
			created = TronstrideAdapter(rows[0]).store_incoming(entry_id)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "TronStride Inbound Webhook Error")
	frappe.get_doc(
		{
			"doctype": "E-Invoice Webhook Log",
			"webhook_response": raw_body[:100000],
			"document_id": entry_id,
			"event_type": str(payload.get("eventType") or "")[:140] or None,
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	return {"received": True, "imported": bool(created)}


# ---------------------------------------------------------------- checks
def _error_lines(body):
	"""createFull / PUT error body -> ["[ibr-167-ae] Line 1: ..."]."""
	if not isinstance(body, dict):
		return [str(body)] if body else []
	out = []
	for key in ("error", "errorKey", "message"):
		value = body.get(key)
		if isinstance(value, str) and value.strip():
			out.append(value.strip())
		elif isinstance(value, list):
			out += [str(v) for v in value if v]
	out += [str(e) for e in body.get("errors") or [] if e]
	return list(dict.fromkeys(out))


def _write_checks(doctype, invoice_name, entry, errors=None):
	"""Validation, buyer delivery and FTA status plus the failure reason onto
	the ERP invoice (same fields Amaudit fills)."""
	if not isinstance(entry, dict) or not invoice_name:
		return
	if not frappe.get_meta(doctype).has_field("custom_einvoice_validation_status"):
		return
	status = str(entry.get("status") or "").upper()
	tax_status = str(entry.get("taxStatus") or "").upper()
	reasons = [_("Validation: {0}").format(e) for e in errors or []]
	for key in ("rejectionReason", "errorMessage", "failureReason"):
		if entry.get(key):
			reasons.append(str(entry[key]))
	values = {
		"custom_einvoice_validation_status": VALIDATION_LABELS.get(status),
		"custom_einvoice_buyer_status": BUYER_LABELS.get(status),
		"custom_einvoice_fta_status": FTA_LABELS.get(tax_status, tax_status.title() or None),
		"custom_einvoice_error_message": "\n".join(reasons) or None,
	}
	frappe.db.set_value(doctype, invoice_name, values, update_modified=False)


def _append_error(doctype, invoice_name, reason):
	if not frappe.get_meta(doctype).has_field("custom_einvoice_error_message"):
		return
	current = frappe.db.get_value(doctype, invoice_name, "custom_einvoice_error_message") or ""
	if reason not in current:
		frappe.db.set_value(
			doctype,
			invoice_name,
			"custom_einvoice_error_message",
			"\n".join(x for x in (current, str(reason)) if x),
			update_modified=False,
		)


# ---------------------------------------------------------------- buttons / API
def _settings_for(company=None, provider_settings=None):
	if provider_settings:
		settings = frappe.get_doc("E-Invoice Provider Settings", provider_settings)
	else:
		rows = [r for r in _enabled_settings() if not company or r.company == company] or _enabled_settings()
		if not rows:
			frappe.throw(_("No enabled TronStride E-Invoice Provider Settings."))
		settings = rows[0]
	if settings.provider not in TRONSTRIDE_PROVIDER_NAMES:
		frappe.throw(_("{0} is not a TronStride settings row.").format(settings.name))
	return settings


@frappe.whitelist()
def lookup_peppol_participant(peppol_id: str, company: str | None = None, provider_settings: str | None = None):
	"""Is a customer's / supplier's Peppol ID (or TRN) registered?"""
	frappe.only_for(("System Manager", "Accounts Manager", "Accounts User"))
	return TronstrideAdapter(_settings_for(company, provider_settings)).lookup_peppol_id(peppol_id)


@frappe.whitelist()
def get_status_timeline(doctype: str, name: str):
	"""Every status change TronStride recorded for this invoice."""
	if doctype not in ("Sales Invoice", "Purchase Invoice"):
		frappe.throw(_("Sales Invoice or Purchase Invoice only."))
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("read")
	return TronstrideAdapter(_settings_for(doc.company)).get_status_timeline(doc)


@frappe.whitelist(methods=["POST"])
def send_test_webhook(company: str | None = None, provider_settings: str | None = None):
	frappe.only_for(("System Manager", "Accounts Manager"))
	return TronstrideAdapter(_settings_for(company, provider_settings)).send_test_webhook()


# ---------------------------------------------------------------- attention / alerts
def scheduled_attention_and_alerts():
	"""Hourly: bring failed / rejected entries into the ERP in a few list
	calls and alert Accounts / System Managers about invoices that need
	someone. Failures are logged, never raised."""
	for settings in _enabled_settings():
		try:
			_sync_needing_attention(TronstrideAdapter(settings))
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"TronStride attention sync failed ({settings.name})")
	try:
		_raise_alerts()
	except Exception:
		frappe.log_error(frappe.get_traceback(), "TronStride alerts failed")


def _sync_needing_attention(adapter):
	for status in ATTENTION_STATUSES:
		page = 0
		while True:
			response = adapter._request(
				"GET",
				"/eInvoiceEntry",
				params={
					"companyId": adapter._company_id(),
					"type": "OUTBOUND",
					"status": status,
					"startDate": str(add_days(nowdate(), -ATTENTION_DAYS_BACK)),
					"endDate": nowdate(),
					"page": page,
					"perPage": INBOUND_PAGE_SIZE,
				},
			)
			if response.status_code != 200:
				break
			body = _json_or_text(response)
			rows = body.get("content") if isinstance(body, dict) else body
			rows = [r for r in rows or [] if isinstance(r, dict)]
			for row in rows:
				entry_id = str(row.get("id") or "")
				reporting = adapter.get_status_from_document_status(row) or "rejected"
				for doctype in ("Sales Invoice", "Purchase Invoice"):
					name = entry_id and frappe.db.get_value(doctype, {"custom_document_id": entry_id}, "name")
					if not name:
						continue
					frappe.db.set_value(doctype, name, "custom_reporting_status", reporting, update_modified=False)
					errors = adapter._validation_errors(entry_id) if status == "VALIDATION_FAILED" else []
					_write_checks(doctype, name, row, errors)
			total_pages = body.get("totalPages") if isinstance(body, dict) else None
			if not rows or not isinstance(total_pages, int) or page + 1 >= total_pages:
				break
			page += 1
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


@frappe.whitelist()
def get_documents_needing_attention():
	"""ERP invoices sent through TronStride that need someone."""
	frappe.only_for(("System Manager", "Accounts Manager", "Accounts User"))
	return _needing_attention_rows()


def _needing_attention_rows():
	"""Rejected / failed, buyer unable to deliver, stuck in processing, or
	near the 14-day reporting deadline - for companies that use TronStride."""
	companies = list({s.company for s in _enabled_settings() if s.get("company")})
	if not companies:
		return []
	out = []
	now = now_datetime()
	for doctype in ("Sales Invoice", "Purchase Invoice"):
		has_buyer = frappe.get_meta(doctype).has_field("custom_einvoice_buyer_status")
		fields = ["name", "posting_date", "creation", "custom_reporting_status"]
		if has_buyer:
			fields.append("custom_einvoice_buyer_status")
		rows = frappe.get_all(
			doctype,
			filters={
				"docstatus": 1,
				"company": ["in", companies],
				"custom_document_id": ["not in", ["", "Not Submitted"]],
			},
			or_filters=[
				[doctype, "custom_reporting_status", "in", ["rejected", "failed", "pending"]],
				[doctype, "custom_reporting_status", "is", "not set"],
			],
			fields=fields,
			limit_page_length=500,
		)
		for r in rows:
			status = (r.custom_reporting_status or "").lower()
			age_days = frappe.utils.date_diff(nowdate(), r.posting_date)
			reason = None
			if status in ("rejected", "failed"):
				reason = _("TronStride status: {0}").format(status)
			elif has_buyer and r.get("custom_einvoice_buyer_status") == "Unable to deliver":
				reason = _("Buyer's access point: unable to deliver")
			elif age_days >= DEADLINE_WARN_DAYS:
				reason = _("Not reported after {0} days - the deadline is {1} days").format(age_days, DEADLINE_DAYS)
			elif (now - r.creation).total_seconds() > STUCK_PROCESSING_HOURS * 3600:
				reason = _("Still processing after {0} hours").format(STUCK_PROCESSING_HOURS)
			if reason:
				out.append({"doctype": doctype, "name": r.name, "posting_date": r.posting_date, "reason": reason})
	return out


def _alert_users():
	return frappe.get_all(
		"Has Role",
		filters={
			"role": ["in", ["Accounts Manager", "System Manager"]],
			"parenttype": "User",
			"parent": ["not in", ["Administrator", "Guest"]],
		},
		pluck="parent",
		distinct=True,
	)


def _alert(subject, message, document=None):
	"""Error Log entry plus an in-app notification, once a day per invoice."""
	key = f"tronstride_alert:{subject}:{document and document[1]}:{nowdate()}"
	if frappe.cache().get_value(key):
		return
	frappe.cache().set_value(key, 1, expires_in_sec=26 * 3600)
	frappe.log_error(message, f"TronStride: {subject}"[:140])
	for user in _alert_users():
		if not frappe.db.get_value("User", user, "enabled"):
			continue
		log = {
			"doctype": "Notification Log",
			"for_user": user,
			"type": "Alert",
			"subject": f"TronStride: {subject}",
			"email_content": message,
		}
		if document:
			log["document_type"], log["document_name"] = document
		frappe.get_doc(log).insert(ignore_permissions=True)


def _raise_alerts():
	for row in _needing_attention_rows():
		_alert(
			row["reason"],
			_("{0} {1}: {2}").format(row["doctype"], row["name"], row["reason"]),
			(row["doctype"], row["name"]),
		)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
