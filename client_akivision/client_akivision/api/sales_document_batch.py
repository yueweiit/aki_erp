"""Document-level preflight, approval and correction files for new sales documents."""

import json
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from functools import cache
from html import unescape
from io import BytesIO
from typing import NamedTuple

import frappe
from frappe import _
from frappe.core.doctype.data_import.importer import Column, create_import_log
from frappe.utils import cint, escape_html, flt, now, strip_html, update_progress_bar
from openpyxl import Workbook
from pymysql.constants import ER

from client_akivision.client_akivision.api import data_import as api
from client_akivision.client_akivision.api import sales_import_checks as checks
from client_akivision.utils import import_pacing

BATCH = "sales_document_batch_v1"
DECISIONS = "sales_document_review_decisions"
CORRECTION = "AKI Sales Import Corrections v1"
NUMBERED_SOURCE = "AKI Sales Import Numbered Source"


class ItemLookup(NamedTuple):
	model: str | None
	code: str | None
	names: frozenset[str] = frozenset()
	legacy_names: frozenset[str] = frozenset()


def applies(doc):
	if not (
		doc.import_file
		and doc.reference_doctype in ("Sales Order", "Delivery Note")
		and doc.import_type == "Insert New Records"
		and not doc.google_sheets_url
	):
		return False
	options = frappe.parse_json(doc.template_options or "{}")
	# Tasks that already wrote documents before this feature must keep their old grouping.
	return BATCH in options or bool(api.staging.state_of(doc)) or not api._inline_import_has_success(doc)


def source_file(doc, *, attached_only=False):
	filters = {"file_url": doc.import_file}
	if attached_only:
		filters.update(attached_to_doctype=doc.doctype, attached_to_name=doc.name)
	try:
		attachment = frappe.get_doc("File", filters)
	except frappe.DoesNotExistError:
		if attached_only:
			frappe.throw(_("The original workbook is not attached to this import task."), frappe.PermissionError)
		frappe.throw(_("The import attachment could not be found. Upload the file again."))
	attachment.check_permission("read")
	return attachment


def correction_mapping(properties, doctype, headers):
	if properties.category != CORRECTION or properties.subject != doctype:
		return {}
	try:
		config = json.loads(properties.description or "{}")
	except (ValueError, TypeError):
		return {}
	if not isinstance(config, dict) or config.get("headers") != api._import_fingerprint(list(headers)):
		return {}
	mapping = config.get("mapping")
	if not isinstance(mapping, dict):
		return {}
	fields = api.build_fields_dict_for_column_matching(doctype)
	return {
		str(i): value
		for i in range(len(headers))
		if isinstance(value := mapping.get(str(i)), str) and (value == "Don't Import" or value in fields)
	}


def _item_matches(inputs, doctype, *, lock=False, stock_units=None, match_models=True,
	archived=False, issues=None):
	"""Count candidates before permissions and use the same resolver under the save lock."""
	model_values = {key.model or key.code for key in inputs if key.model or key.code}
	if archived:
		# Old product-code columns can contain short internal models even when a second model was supplied.
		model_values.update(key.code for key in inputs if key.code and key.model)
	models = {}
	if match_models and frappe.get_meta("Item").has_field("custom_internal_model"):
		models = api._find_sales_import_items(
			sorted(model_values), "custom_internal_model", for_update=lock, finished_model=True
		)
	# An explicit code is evidence even when a separate model matched.
	values = sorted({key.code for key in inputs if key.code and (key.model or not models.get(key.code))})
	primary, alternate = ("item_code", "name") if archived or doctype == "Sales Order" else ("name", "item_code")
	by_code = api._find_sales_import_items(values, primary, for_update=lock)
	by_code.update(
		api._find_sales_import_items([v for v in values if v not in by_code], alternate, for_update=lock)
	)
	by_name = {}
	if doctype == "Delivery Note":
		by_name = api._find_sales_import_items(
			[v for v in values if v not in by_code], "item_name", for_update=lock
		)
	names = sorted(
		{
			record.name
			for catalog in (models, by_code, by_name)
			for candidates in catalog.values()
			for record in candidates
		}
	)
	readable = set()
	if names and frappe.has_permission("Item", "read"):
		for batch in api.create_batch(names, 500):
			if lock:
				items = frappe.qb.get_query(
					"Item",
					fields=["name"],
					filters={"name": ["in", batch]},
					order_by="name asc",
					ignore_permissions=False,
					for_update=True,
				).run(pluck=True)
			else:
				items = frappe.get_list(
					"Item", filters={"name": ["in", batch]}, pluck="name", limit_page_length=0
				)
			readable.update(items)
	results = {}

	def reject(key, message, reason, evidence=()):
		results[key] = (None, message)
		if issues is not None:
			# The archive may explain conflicts between readable items without disclosing other candidates.
			issues[key] = reason if all(item.name in readable for item in evidence) else "unmatched_product"

	for key in inputs:
		model, code = key.model, key.code
		candidates = models.get(model or code, [])
		exact = by_code.get(code, [])
		explicit = exact if model else []
		chosen = None
		if candidates:
			if archived and model and not exact and (aliases := models.get(code)):
				compatible = {item.name for item in aliases}
				common = [item for item in candidates if item.name in compatible]
				if not common:
					reject(key, _("The internal model and product code identify different items."),
						"product_conflict", [*candidates, *aliases])
					continue
				candidates = common
			if explicit:
				if len(explicit) == 1:
					chosen = next((c for c in candidates if c.name == explicit[0].name), None)
				if not chosen:
					reject(key, _("The internal model and product code identify different items."),
						"product_conflict", [*candidates, *explicit])
					continue
			elif len(candidates) == 1:
				chosen = candidates[0]
			if len(candidates) > 1 and (key.names or key.legacy_names):
				candidate_labels = {(c.item_name or "").strip() for c in candidates}
				matching_labels = candidate_labels & (key.names | key.legacy_names)
				if len(matching_labels) > 1 or (
					chosen and matching_labels and (chosen.item_name or "").strip() not in matching_labels
				):
					reject(
						key,
						_(
							"The names or item code in this row identify different finished goods for this model. Check the item details."
						),
						"product_conflict", candidates,
					)
					continue
				labels = key.names or key.legacy_names
				named = [c for c in candidates if (c.item_name or "").strip() in labels]
				if not chosen and len(named) == 1:
					chosen = named[0]
		elif code:
			direct = exact or by_name.get(code) or []
			if len(direct) == 1:
				chosen = direct[0]
		if (
			chosen
			and chosen.name in readable
			and (
				(archived and not candidates and bool(exact))
				or (not chosen.disabled
					and (doctype == "Delivery Note" or chosen.item_group == api.FINISHED_GOODS_ITEM_GROUP))
			)
		):
			results[key] = (chosen.name, None)
			if stock_units is not None:
				stock_units[chosen.name] = chosen.stock_uom
		elif not model and not code:
			reject(key, _("Enter an internal model or a product code."), "missing_product")
		elif len(candidates) > 1:
			reject(
				key,
				_(
					"Several finished goods match this model. Enter the exact item name or a separate complete item code."
				),
				"ambiguous_product", candidates,
			)
		else:
			reject(
				key,
				_("No enabled item you can access matches this value under the sales document's item rules."),
				"unmatched_product",
			)
	return results


def _identifier(row, col, source):
	if not col:
		return None
	value = row.get(col.index)
	fmt = (source.delivery_number_formats or {}).get((row.index, col.index), "")
	if (
		isinstance(value, (int, float))
		and not isinstance(value, bool)
		and re.fullmatch(r"0+", fmt)
		and int(value) == value
	):
		return format(int(value), f"0{len(fmt)}d")
	return api._excel_text(value)


def _resolve_rows(importer, models):
	source = importer.import_file
	child = frappe.get_meta(importer.doctype).get_field("items").options
	item_columns = source.header.get_columns(source.header.get_column_indexes(child))
	codes = [c for c in item_columns if c.df.fieldname == "item_code"]
	if len(models) > 1 or len(codes) > 1 or not (codes or models):
		source.warnings.append(
			api._sales_import_warning(
				_("Map one product code column, one internal model column, or one of each.")
			)
		)
		return
	model_col = models[0] if models else None
	if codes:
		code_col = codes[0]
	else:
		code_col = Column(
			len(source.columns), _("Resolved Item Code"), importer.doctype, [], "items.item_code"
		)
		source.columns.append(code_col)
		source.derived_item_code_column = code_col
		table = (child, code_col.df.child_table_df)
		if table not in source.header.doctypes:
			source.header.doctypes.append(table)
		for row in source.data:
			row.data.append(None)
	names = [col for col in item_columns if col.df.fieldname == "item_name"]
	legacy_names = [
		col
		for col in item_columns
		if col.df.fieldname in ("custom_excel_goods_name", "custom_excel_item_name")
	]

	def cell_names(row, columns):
		return frozenset(text for col in columns if (text := api._excel_text(row.get(col.index))))

	values = {}
	for row in source.data:
		model = _identifier(row, model_col, source)
		code = _identifier(row, code_col, source)
		if not (model or code or any(api._excel_text(row.get(col.index)) for col in item_columns)):
			continue  # A row of sales-team details may legitimately have no item.
		values[row] = ItemLookup(model, code, cell_names(row, names), cell_names(row, legacy_names))
	stock_units = {}
	matches = _item_matches(set(values.values()), importer.doctype, stock_units=stock_units)
	for row, key in values.items():
		code, error = matches[key]
		row.sales_item_input = key
		row.resolved_item_code = code
		row.sales_stock_unit = stock_units.get(code)
		if error:
			column = model_col if model_col and (key.model or not codes) else code_col
			row.warnings.append(
				api._sales_import_warning(error, row=row.row_number, col=column.column_number)
			)
		row.data[code_col.index] = code


def _validate_cells(source):
	item_type = frappe.get_meta(source.doctype).get_field("items").options
	quantity_columns = []
	line_values = {}
	for col in source.columns:
		if col.skip_import or not col.df:
			continue
		# Row.parse_doc validates the individual Link and Select cells with their row locations.
		col.warnings = [w for w in col.warnings if w.get("type") == "info"]
		if col.df.fieldtype == "Time":
			col.date_format = "%H:%M:%S"
		if source.doctype == "Sales Order" and col.df.fieldname == "custom_is_high_tech_revenue":
			for row in source.data:
				value = api._excel_text(row.get(col.index))
				if not value:
					row.data[col.index] = None
				elif value.lower() in ("1", "是", "true", "t", "yes", "y"):
					row.data[col.index] = 1
				elif value.lower() in ("0", "否", "false", "f", "no", "n"):
					row.data[col.index] = 0
				else:
					row.warnings.append(
						api._sales_import_warning(
							_("Enter Yes or No, or 1 or 0, for high-tech revenue."),
							row=row.row_number,
							col=col.column_number,
						)
					)
		if col.df.fieldtype not in ("Float", "Currency", "Int", "Percent"):
			continue
		line_field = col.df.fieldname if col.df.parent == item_type else None
		if line_field == "qty":
			quantity_columns.append(col)
		for row in source.data:
			value = row.get(col.index)
			if line_field in ("qty", "rate") and isinstance(value, str) and not value.strip():
				row.data[col.index] = None
				continue
			if value in ("", None):
				continue
			try:
				text = str(value).strip()
				if re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", text):
					text = text.replace(",", "")
				number = Decimal(text)
				if not number.is_finite() or (
					col.df.fieldtype == "Int" and number != number.to_integral_value()
				):
					raise ValueError
				if col.df.fieldname == "qty" and not number:
					raise ValueError
				if line_field in ("qty", "rate"):
					prior, first_col = line_values.setdefault((row, line_field), (number, col.column_number))
					if line_field == "rate":
						row.sales_rate = (prior, first_col)
					if number != prior:
						message = (
							_(
								"The item quantities in columns {0} and {1} differ. Correct the values or map only one quantity column."
							).format(first_col, col.column_number)
							if line_field == "qty"
							else _(
								"Column {0} ({1}) has unit price {2}, but column {3} ({4}) has {5}. Correct them or map only one price column."
							).format(
								first_col,
								escape_html(str(source.columns[first_col - 1].header_title)),
								escape_html(str(row.get(first_col - 1))),
								col.column_number,
								escape_html(str(col.header_title)),
								escape_html(str(value)),
							)
						)
						row.warnings.append(
							api._sales_import_warning(
								message,
								row=row.row_number,
								col=col.column_number,
							)
						)
			except (InvalidOperation, ValueError):
				row.warnings.append(
					api._sales_import_warning(
						_("Enter a valid number for {0}.").format(_(col.df.label)),
						row=row.row_number,
						col=col.column_number,
					)
				)

	if not quantity_columns:
		source.warnings.append(api._sales_import_warning(_("Map a quantity column for the item rows.")))
		return
	discount_cols = [
		c.index
		for c in source.columns
		if not c.skip_import
		and c.df
		and c.df.parent == item_type
		and c.df.fieldname in ("discount_percentage", "discount_amount")
	]
	for row in source.data:
		row.has_sales_discount = any(api._excel_text(row.get(i)) for i in discount_cols)
		if hasattr(row, "sales_item_input") and not any(
			api._excel_text(row.get(c.index)) for c in quantity_columns
		):
			row.warnings.append(
				api._sales_import_warning(
					_("Enter a quantity for this item row."),
					row=row.row_number,
					col=quantity_columns[0].column_number,
				)
			)


def _customer_match(field, value, *, lock=False):
	from client_akivision.utils import temporary_customer

	customer = frappe.qb.DocType("Customer")
	if field == "custom_excel_customer_name":
		fields = ("customer_name", "name", "custom_customer_code")
	elif field == "custom_excel_customer_code":
		fields = ("custom_customer_code", "name")
	else:
		fields = ("name", "custom_customer_code", "customer_name")
	if frappe.get_meta("Customer").has_field(temporary_customer.NUMBER):
		if temporary_customer.reserved(value):
			fields = (temporary_customer.NUMBER, *fields)
	for key in fields:
		if key == "customer_name":
			names = temporary_customer.customers_named(value, lock=lock)
		else:
			query = frappe.qb.from_(customer).select(customer.name).where(customer[key] == value).orderby(customer.name).limit(2)
			names = (query.for_update() if lock else query).run(pluck=True)
		if names:
			if len(names) != 1 or not frappe.has_permission("Customer", "read", doc=names[0]):
				return None
			return names[0]
	return None


def _only_available_company(*, lock=False):
	if not frappe.has_permission("Company", "read"):
		return None
	companies = frappe.qb.get_query(
		"Company",
		fields=["name"],
		order_by="name asc",
		limit=2,
		ignore_permissions=False,
		for_update=lock,
	).run(pluck=True)
	return companies[0] if len(companies) == 1 else None


def _group_rows(source, doctype, columns, number_field, legacy_rows=None):
	"""Use native header/continuations, then merge numbered headers across the file."""
	is_order = doctype == "Sales Order"
	company_name = cache(lambda value: frappe.db.get_value("Company", value, "name"))
	resolve_customer = cache(_customer_match)
	customer_columns = [
		col for field in api.DELIVERY_NOTE_CUSTOMER_FIELDS for col in columns if col.df.fieldname == field
	]
	blocks = []
	scopes = defaultdict(set)
	ambiguous = defaultdict(list)
	for row in source.data:
		supplied = [col for col in columns if api._excel_text(row.get(col.index))]
		if not supplied:
			if not blocks:
				frappe.throw(
					_(
						"Row {0} needs a value in a document header column before its item rows. Check the column headings and the first data row."
					).format(row.row_number)
				)
			blocks[-1].rows.append(row)
			continue

		fields = {col.df.fieldname: col for col in supplied}

		def value(field):
			return api._excel_text(row.get(fields[field].index)) if field in fields else None

		number = value(number_field)
		company = company_name(value("company")) if value("company") else None
		customers = {}
		party_inputs = set()
		for col in customer_columns:
			if raw := api._excel_text(row.get(col.index)):
				field = col.df.fieldname
				party_inputs.add((field, raw))
				party = resolve_customer(field, raw)
				if party:
					customers.setdefault(party, col)
					if field == "customer":
						row.data[col.index] = party
		customer = next(iter(customers), None)
		if is_order and number and len(customers) > 1:
			# Keep the original row once for export. Header validation blocks its own group,
			# and the other customers it identifies cannot safely import the same order yet.
			for other, col in customers.items():
				if other != customer:
					other_scope = (company, other)
					scopes[number].add(other_scope)
					warning = api._sales_import_warning(
						_(
							"The customer fields for sales order {0} refer to different customers in Excel row {1}."
						).format(escape_html(number), row.row_number),
						row=row.row_number,
						col=col.column_number,
					)
					ambiguous[number].append((other_scope, warning))
		doc = row.parse_doc(doctype)
		scope = (company, customer if is_order else None)
		block = frappe._dict(
			doc=doc,
			rows=[row],
			columns=supplied,
			number=number,
			scope=scope,
			customer=customer,
			party_inputs=party_inputs,
		)
		blocks.append(block)
		if number:
			scopes[number].add(scope)

	groups = {}
	original = {row: group[0] for group in legacy_rows or [] for row in group}
	if legacy_rows and set(original) != {r.row_number for r in source.data}:
		frappe.throw(api._sales_import_retry_file_message())
	for block in blocks:
		number, scope = block.number, block.scope
		if number:
			compatible = [
				s
				for s in scopes[number]
				if all(not a or not b or a == b for a, b in zip(scope, s, strict=True))
			]
			choices = [set(s[i] for s in compatible if s[i]) for i in range(2)]
			if any(len(values) > 1 for values in choices):
				warning = api._sales_import_warning(
					_(
						"Document {0} occurs in multiple companies or customers. Fill in the missing company or customer in Excel row {1}."
					).format(escape_html(number), block.rows[0].row_number),
					row=block.rows[0].row_number,
				)
				ambiguous[number].append((scope, warning))
			scope = tuple(
				v or (next(iter(c)) if len(c) == 1 else None) for v, c in zip(scope, choices, strict=True)
			)
		key = (number, scope if number else block.rows[0].row_number, original.get(block.rows[0].row_number))
		groups.setdefault(key, []).append(block)

	payloads = []
	only_company = cache(_only_available_company)
	company_col = next((c.column_number for c in columns if c.df.fieldname == "company"), None)
	number_col = next((c.column_number for c in columns if c.df.fieldname == number_field), None)
	for (number, scope, _original), members in groups.items():
		first = members[0]
		doc = first.doc
		# Native handles defaults and child field types. Merge only supplied parent cells.
		api._merge_delivery_note_headers(
			number or str(first.rows[0].row_number), [(b, b.columns) for b in members], resolve_customer
		)
		if number:
			doc[number_field] = number
			doc.company = scope[0] or doc.get("company")
			for missing, warning in ambiguous[number]:
				if all(not a or not b or a == b for a, b in zip(scope, missing, strict=True)):
					first.rows[0].warnings.append(warning)
		needs_company = not doc.get("company")
		if needs_company:
			doc.company = only_company()
			if not doc.company:
				first.rows[0].warnings.append(
					api._sales_import_warning(
						_(
							"Enter a company in Excel row {0}. The company cannot be determined uniquely."
						).format(first.rows[0].row_number),
						row=first.rows[0].row_number,
						col=company_col,
					)
				)
		party = next((b.customer for b in members if b.customer), None)
		if party:
			doc.customer = party
		elif not doc.get("customer"):
			col = next(
				(c.column_number for c in columns if c.df.fieldname in api.DELIVERY_NOTE_CUSTOMER_FIELDS),
				None,
			)
			first.rows[0].warnings.append(
				api._sales_import_warning(
					_("Enter a customer in row {0}.").format(first.rows[0].row_number),
					row=first.rows[0].row_number,
					col=col,
				)
			)
		rows = [row for b in members for row in b.rows]
		item_rows = []
		for child, df in source.header.doctypes:
			if df:
				children = []
				for row in rows:
					item = row.parse_doc(child, doc, df)
					if item is not None:
						children.append(item)
						if df.fieldname == "items":
							item_rows.append(row)
				if children:
					doc[df.fieldname] = children
		if not doc.get("items") and not any(row.warnings for row in rows):
			first.rows[0].warnings.append(
				api._sales_import_warning(_("This document has no item rows."), row=first.rows[0].row_number)
			)
		payloads.append(
			frappe._dict(
				doc=doc,
				rows=rows,
				number=number,
				number_col=number_col,
				item_rows=item_rows,
				explicit_companies={b.scope[0] for b in members if b.scope[0]},
				explicit_customers={
					p for b in members for field, raw in b.party_inputs if (p := resolve_customer(field, raw))
				},
				uses_only_company=needs_company,
				party_inputs=set().union(*(block.party_inputs for block in members)),
			)
		)
	if legacy_rows and {tuple(r.row_number for r in p.rows) for p in payloads} != {
		tuple(rows) for rows in legacy_rows
	}:
		frappe.throw(api._sales_import_retry_file_message())
	return payloads


def _issues(payload, source):
	issues = {}
	for row in payload.rows:
		for warning in row.warnings:
			if warning.get("type") == "info":
				continue
			field = warning.get("field") or {}
			col = warning.get("col") or next(
				(
					c.column_number
					for c in source.columns
					if c.df
					and c.df.fieldname == field.get("fieldname")
					and c.df.parent == field.get("parent")
				),
				None,
			)
			message = warning["message"]
			issue = api._sales_import_warning(message, row=warning.get("row") or row.row_number, col=col)
			issues[(issue["row"], col, message)] = issue
	return list(issues.values())


def prepare(doc, importer=None):
	if importer is None:
		source_file(doc)
		doc.set_delimiters_flag()
		importer = doc.get_importer()
	source = importer.import_file
	raw = {row.row_number: list(row.data) for row in source.data}
	if uneven := next((r for r in source.data if len(r.data) != len(source.columns)), None):
		frappe.throw(
			_(
				"Row {0} has a different number of cells than the header. Check the file and upload it again."
			).format(uneven.row_number)
		)
	headers = list(source.header.data)
	signature = api._import_fingerprint(
		[
			doc.reference_doctype,
			doc.import_file,
			doc.import_type,
			doc.submit_after_import,
			doc.mute_emails,
			doc.delimiter_options,
			doc.use_csv_sniffer,
			source.column_to_field_map,
			source.excel_epoch,
			headers,
			list(raw.items()),
			sorted((source.delivery_number_formats or {}).items()),
		]
	)
	if source.review_unnumbered:
		signature = api._import_fingerprint([signature, NUMBERED_SOURCE])
	# Frappe skips identical headings. Restore each explicitly mapped quantity, price or
	# warehouse before collecting columns, so every supplied cell participates in validation.
	for index, col in enumerate(source.columns):
		if col.skip_import and col.map_to_field in (
			"items.qty",
			"items.rate",
			"items.warehouse",
			"set_warehouse",
		):
			source.columns[index] = Column(
				index, col.header_title, doc.reference_doctype, col.column_values, col.map_to_field
			)
	parents = source.header.get_columns(source.header.get_column_indexes(doc.reference_doctype))
	is_order = doc.reference_doctype == "Sales Order"
	number_field = "po_no" if is_order else "custom_excel_delivery_no"
	api._apply_delivery_number_formats(source, parents, number_field)
	if is_order:
		api._normalize_sales_order_type(parents, source.data)
	models = api._sales_order_model_columns(source, sales_insert=True)
	_resolve_rows(importer, models)
	_validate_cells(source)
	options = frappe.parse_json(doc.template_options or "{}")
	legacy_rows = (options.get(BATCH) or {}).get("legacy_rows")
	payloads = _group_rows(source, doc.reference_doctype, parents, number_field, legacy_rows)
	if not is_order:
		api._normalize_delivery_notes(importer, payloads, parents, use_legacy_company_default=False)
	api._normalize_import_payloads(
		doc.reference_doctype, payloads, doc.import_file, resolve_sales_warehouses=False
	)
	checks.prepare_warehouses(source, payloads)
	reviews = checks.document_reviews(doc, payloads, signature, review_unnumbered=source.review_unnumbered)
	if not is_order:
		api._check_repeated_delivery_items(source, payloads)
	global_errors = list(source.warnings)
	manifest = {"source": signature, "groups": [], "checks_version": 2}
	if legacy_rows:
		manifest["legacy_rows"] = legacy_rows
	warnings = {(w.get("row"), w.get("col"), w["message"]): w for w in global_errors}
	for payload in payloads:
		errors = _issues(payload, source)
		rows = [row.row_number for row in payload.rows]
		items = [
			(item.get("item_code"), item.get("uom"), item.get("warehouse"))
			for item in payload.doc.get("items") or []
		]
		digest = (
			None
			if errors or global_errors
			else api._import_fingerprint(
				[
					rows,
					payload.doc.company,
					payload.doc.customer,
					payload.number,
					items,
					[getattr(row, "sales_stock_unit", None) for row in payload.rows],
				]
			)
		)
		group = {"rows": rows, "number": payload.number, "digest": digest, "errors": errors}
		if payload.collision:
			group["collision"] = payload.collision.evidence
		manifest["groups"].append(group)
		warnings.update({(w.get("row"), w.get("col"), w["message"]): w for w in errors})
	decisions = options.get(DECISIONS) or {}
	eligible = sum(
		bool(g["digest"]) and not p.identity_errors and all(key in decisions for key in p.required_reviews)
		for g, p in zip(manifest["groups"], payloads, strict=True)
	)
	count = len(payloads)
	summary = {"total": count, "eligible": eligible, "blocked": count - eligible, "successful": 0}
	return frappe._dict(
		importer=importer,
		payloads=payloads,
		model_columns=models,
		reviews=reviews,
		decisions=decisions,
		globals=global_errors,
		raw=raw,
		headers=headers,
		manifest=manifest,
		sales_summary=summary,
		warnings=list(warnings.values()),
		revision=api._import_fingerprint(
			[manifest, sorted(reviews), sorted(decisions.keys() & reviews.keys())]
		)
		if eligible
		else None,
		delivery_note_summary=(
			{"document_count": count, "item_count": sum(len(p.doc.get("items") or []) for p in payloads)}
			if not is_order and eligible
			else None
		),
	)


def successes(doc):
	if api.staging.state_of(doc):
		return set(api.staging.completed_documents(doc, lock=True))
	return {
		tuple(frappe.parse_json(log.row_indexes)) for log in api._sales_import_logs(doc, success_only=True)
	}


def preserve_legacy_choices(plan, legacy, done):
	"""A successful legacy revision certified the resolved lines as well as their row numbers."""
	plan.manifest["legacy_choices_checked"] = True
	by_rows = {tuple(r.row_number for r in p.rows): p.doc for p in legacy.payloads}
	for group, payload in zip(plan.manifest["groups"], plan.payloads, strict=True):
		key = tuple(group["rows"])
		if key in done:
			continue
		old = by_rows[key]
		items = payload.doc.get("items") or []
		old_items = old.get("items") or []
		row = key[0]
		if (old.company, old.customer) == (payload.doc.company, payload.doc.customer) and len(
			old_items
		) == len(items):
			for source, before, after in zip(payload.item_rows, old_items, items, strict=True):
				if any(before.get(f) != after.get(f) for f in ("item_code", "uom", "warehouse")):
					row = source.row_number
					break
			else:
				continue
		group["digest"] = None
		group["errors"].append(
			api._sales_import_warning(
				_(
					"The customer, company, item, unit or warehouse differs from the approved legacy import. Download this document, verify its lines and preview it in a new task."
				),
				row=row,
			)
		)


def compare(plan, approved, succeeded):
	if not approved or approved.get("source") != plan.manifest["source"]:
		frappe.throw(api._sales_import_changed_message())
	current = {tuple(g["rows"]): (g, p) for g, p in zip(plan.manifest["groups"], plan.payloads, strict=True)}
	result = []
	for group in approved["groups"]:
		rows = tuple(group["rows"])
		current_group, payload = current.get(rows, ({}, None))
		errors = list(
			{
				(w.get("row"), w.get("col"), w["message"]): w
				for w in [*group["errors"], *(current_group.get("errors") or ())]
			}.values()
		)
		if approved.get("legacy_rows") and not approved.get("legacy_choices_checked"):
			errors.append(
				api._sales_import_warning(
					_(
						"This legacy task has no verified item and warehouse snapshot. Verify the remaining documents in a new import."
					),
					row=rows[0],
				)
			)
		if (
			not errors
			and not plan.globals
			and (not group["digest"] or group["digest"] != current_group.get("digest"))
		):
			errors = [api._sales_import_warning(api._sales_import_changed_message(), row=rows[0])]
		if payload:
			if group.get("collision") and not payload.collision:
				errors.append(api._sales_import_warning(api._sales_import_changed_message(), row=rows[0]))
			errors.extend(payload.identity_errors)
			for key in payload.required_reviews:
				if key not in plan.decisions:
					review = plan.reviews[key]
					errors.append(
						api._sales_import_warning(
							review["message"], row=review["row"], col=review["col"], sales_review_id=key
						)
					)
		result.append((group, payload, [] if rows in succeeded else errors))
	return result


def record_preview(doc, options, plan, *, replacing=False):
	previous = options.get(BATCH)
	done = successes(doc)
	plan.decisions = {k: v for k, v in plan.decisions.items() if k in plan.reviews}
	options[DECISIONS] = plan.decisions
	if done:
		if not previous or replacing:
			frappe.throw(api._sales_import_retry_file_message())
		if previous.get("source") != plan.manifest["source"]:
			frappe.throw(api._sales_import_retry_file_message())
		current = {tuple(g["rows"]): g for g in plan.manifest["groups"]}
		# Preserve the approved item and warehouse digests on historical partial imports, too.
		previous["checks_version"] = plan.manifest["checks_version"]
		for old in previous["groups"]:
			current_group = current.get(tuple(old["rows"]))
			if current_group and not current_group.get("collision"):
				old.pop("collision", None)
	else:
		if not previous or replacing or previous != plan.manifest:
			options[api.SALES_LOG_FROM_KEY] = now()
		options[BATCH] = plan.manifest
		options[api.SALES_PREVIEW_KEY] = plan.revision
	doc.template_options = json.dumps(options, ensure_ascii=False)
	doc.payload_count = len(options[BATCH]["groups"])
	doc.template_warnings = ""
	return apply_approval(doc, plan, done)


def apply_approval(doc, plan, done=None):
	options = frappe.parse_json(doc.template_options or "{}")
	approved = options.get(BATCH) or plan.manifest
	done = successes(doc) if done is None else done
	groups = compare(plan, approved, done)
	warnings = {(w.get("row"), w.get("col"), w["message"]): w for w in plan.globals}
	eligible = blocked = review_count = 0
	pending = set()
	for group, _payload, errors in groups:
		if tuple(group["rows"]) in done:
			continue
		if errors or plan.globals:
			blocked += 1
			pending.update(w["sales_review_id"] for w in errors if w.get("sales_review_id"))
			if not plan.globals and all(w.get("sales_review_id") for w in errors):
				review_count += 1
			warnings.update({(w.get("row"), w.get("col"), w["message"]): w for w in errors})
		else:
			eligible += 1
	plan.warnings = list(warnings.values())
	plan.sales_summary = {
		"total": len(groups),
		"eligible": eligible,
		"blocked": blocked,
		"successful": len(done),
	}
	plan.review_count = review_count
	plan.completed_rows = {row for rows in done for row in rows}
	plan.pending_reviews = [{"id": key, **review} for key, review in plan.reviews.items() if key in pending]
	plan.review_revision = api._import_fingerprint(
		[doc.name, plan.manifest, sorted(pending), sorted(plan.decisions), sorted(done)]
	)
	if options.get(BATCH):
		plan.revision = options.get(api.SALES_PREVIEW_KEY)
	return plan


def check_start(doc, revision):
	options = frappe.parse_json(doc.template_options or "{}")
	approved_revision = options.get(api.SALES_PREVIEW_KEY)
	if revision and revision != approved_revision:
		frappe.throw(api._sales_import_changed_message())
	plan = apply_approval(doc, prepare(doc))
	if not approved_revision or not options.get(BATCH) or not plan.sales_summary["eligible"]:
		frappe.throw(plan.warnings[0]["message"] if plan.warnings else api._sales_import_changed_message())
	return approved_revision


def _check_locked_document(doctype, payload):
	initial = payload.collision
	checks.collisions(doctype, [payload], lock=True)
	if payload.collision != initial:
		frappe.throw(_("The existing documents for this number have changed. Review this group again."))
	lines, errors = checks.WarehouseChoices([payload], lock=True).resolve(payload, doctype)
	if errors or lines != payload.warehouse_lines:
		frappe.throw(_("The warehouse selection has changed. Reload the import preview."))
	_check_locked_matches(doctype, payload)


def _check_locked_matches(doctype, payload):
	if payload.uses_only_company and _only_available_company(lock=True) != payload.doc.company:
		frappe.throw(api._sales_import_changed_message())
	for field, raw in sorted(payload.party_inputs):
		if _customer_match(field, raw, lock=True) != payload.doc.customer:
			frappe.throw(api._sales_import_changed_message())
	rows = [r for r in payload.rows if hasattr(r, "sales_item_input")]
	stock_units = {}
	matches = _item_matches({r.sales_item_input for r in rows}, doctype, lock=True, stock_units=stock_units)
	for row in rows:
		if (
			matches[row.sales_item_input][0] != row.resolved_item_code
			or stock_units.get(row.resolved_item_code) != row.sales_stock_unit
		):
			frappe.throw(
				_("The item match in Excel row {0} has changed. Reload the import preview.").format(
					row.row_number
				)
			)


def _lock_same_task(doc, options):
	locked = api._get_inline_import_task(doc.name, for_update=True)
	snapshot = api.staging.approval_snapshot(locked) if isinstance(options, dict) else locked.template_options
	if snapshot != options or locked.import_file != doc.import_file:
		frappe.throw(api._sales_import_changed_message())
	return locked


def _save_document(importer, payload):
	prices = []
	for index, (source, item) in enumerate(
		zip(payload.item_rows, payload.doc.get("items") or [], strict=True)
	):
		if not hasattr(source, "sales_rate"):
			continue
		rate, col = source.sales_rate
		prices.append((index, source.row_number, col, item.item_code, rate))
		if rate == 0 and not source.has_sales_discount:
			# ERPNext represents a zero selling rate against a price list as a full discount.
			item.discount_percentage = 100
	if not prices:
		return importer.process_doc(payload.doc)

	def check_prices(created):
		items = created.get("items") or []
		for index, row, col, code, rate in prices:
			actual = items[index] if index < len(items) else None
			if actual and actual.item_code == code and actual.rate == flt(rate, actual.precision("rate")):
				continue
			message = _(
				"The saved unit price differs from the price in Excel row {0}, column {1}. Check the price and discount."
			).format(row, col)
			error = frappe.ValidationError(message)
			error.sales_import_warning = api._sales_import_warning(message, row=row, col=col)
			raise error

	# Keep native insert and submit validations. Check pricing before submit hooks can run.
	submit = importer.data_import.submit_after_import
	importer.data_import.submit_after_import = 0
	try:
		created = importer.process_doc(payload.doc)
	finally:
		importer.data_import.submit_after_import = submit
	check_prices(created)
	if cint(submit):
		created.submit()
		check_prices(created)
	return created


def run_console(importer):
	"""Run the native local-file reader/writer with a journal belonging only to this command."""
	# Frappe's normal retry query uses data_import.name. For an unsaved console task it
	# would skip rows from unrelated files whose logs also have a NULL task name.
	try:
		importer.before_import()
		source = importer.import_file
		mapping = api.map_import_headers(importer.doctype, source.header.data, sales_insert=True)
		mapping.update(getattr(source, "correction_columns", {}))
		mapping.update(source.column_to_field_map or {})
		source.column_to_field_map = mapping
		source.parse_data_from_template()
		plan = prepare(importer.data_import, importer)
		groups = compare(plan, plan.manifest, set())
		importer.data_import.payload_count = len(groups)
		if plan.globals:
			importer.print_grouped_warnings(plan.globals)
			return
		logs = []
		for index, (_group, payload, errors) in enumerate(groups):
			log = frappe._dict(row_indexes=[r.row_number for r in payload.rows], success=False)
			try:
				if errors:
					frappe.throw("\n".join(_plain(e["message"]) for e in errors))
				_check_locked_document(importer.doctype, payload)
				created = _save_document(importer, payload)
				frappe.db.commit()
			except (frappe.QueryDeadlockError, frappe.QueryTimeoutError, frappe.RetryBackgroundJobError):
				frappe.db.rollback()
				raise
			except Exception as exc:
				log.exception = frappe.get_traceback()
				log.messages = [
					str(entry.get("message") or "") if isinstance(entry, dict) else str(entry)
					for entry in frappe.local.message_log
				] or [str(exc)]
				frappe.clear_messages()
				frappe.db.rollback()
			else:
				log.update(success=True, docname=created.name)
			logs.append(log)
			update_progress_bar(
				_("Importing {0}: {1} records").format(_(importer.doctype), len(groups)),
				index,
				len(groups),
			)
		importer.print_import_log(logs)
	finally:
		importer.after_import()


def _publish_staged_success(task, index, rows, name):
	# Both normal completion and recovery hold the task lock here.
	filters = {"data_import": task, "row_indexes": json.dumps(rows), "docname": name, "success": 1}
	if not frappe.db.get_value("Data Import Log", filters, "name", for_update=True):
		create_import_log(task, index, {"success": True, "docname": name, "row_indexes": rows})


def run(doc, revision):
	options = frappe.parse_json(doc.template_options or "{}")
	try:
		if revision and revision != options.get(api.SALES_PREVIEW_KEY):
			frappe.throw(api._sales_import_changed_message())
		plan = prepare(doc)
		groups = compare(plan, options.get(BATCH), successes(doc))
	except (frappe.ValidationError, api.BadZipFile, FileNotFoundError) as exc:
		return api._fail_sales_import(doc, [api._sales_import_warning(str(exc))])
	if plan.globals:
		return api._fail_sales_import(doc, plan.globals)
	if not options.get(api.SALES_PREVIEW_KEY):
		return api._fail_sales_import(
			doc, plan.warnings or [api._sales_import_warning(api._sales_import_changed_message())]
		)
	staged = bool(api.staging.state_of(doc))
	initial = api.staging.approval_snapshot(doc) if staged else doc.template_options
	previously_completed = set(options[BATCH].get("completed_before_run", ())) if staged else set()
	pacing = import_pacing.for_job(sum(len(group["rows"]) for group, _, _ in groups))
	for index, (group, payload, errors) in enumerate(groups):
		rows = group["rows"]
		# Release master-data locks after each document. Re-lock this task before
		# each write so a duplicate worker cannot insert the same source group.
		locked = _lock_same_task(doc, initial)
		if staged:
			already_saved = api.staging.group_completed(locked, rows)
		else:
			log_key = {"data_import": doc.name, "row_indexes": json.dumps(rows), "success": 1}
			already_saved = frappe.db.get_value("Data Import Log", log_key, "name", for_update=True)
		if already_saved:
			if staged:
				_publish_staged_success(doc.name, index, rows, already_saved)
			continue
		if rows[0] in previously_completed:
			errors = [api._sales_import_warning(api._sales_import_changed_message(), row=rows[0])]
		traceback = None
		save_attempted = False
		if not errors:
			try:
				_check_locked_document(doc.reference_doctype, payload)
				save_attempted = True
				created = _save_document(plan.importer, payload)
				success_log = {"success": True, "docname": created.name, "row_indexes": rows}
				if staged:
					# This marker and the draft commit (or roll back) in the same transaction.
					api.staging.record_document(locked, rows, created.name)
				else:
					create_import_log(doc.name, index, success_log)
				frappe.db.commit()
			except Exception as exc:
				traceback = frappe.get_traceback()
				frappe.db.rollback()
				if isinstance(
					exc, (frappe.QueryDeadlockError, frappe.QueryTimeoutError, frappe.RetryBackgroundJobError)
				):
					if getattr(exc.__cause__, "args", ())[:1] != (ER.CHECKREAD,):
						raise
					message = api._sales_import_changed_message()
				elif isinstance(exc, frappe.ValidationError):
					message = str(exc)
				else:
					message = _("The document could not be saved. See the data import log for details.")
				errors = [
					getattr(exc, "sales_import_warning", None)
					or api._sales_import_warning(message, row=rows[0])
				]
				_lock_same_task(doc, initial)
			else:
				if pacing:
					pacing.after_commit()
				if staged:
					# The native log can be MyISAM. Publish it only after the draft is durable.
					_lock_same_task(doc, initial)
					_publish_staged_success(doc.name, index, rows, created.name)
				continue
		messages = [
			{
				**w,
				"sales_document_error": True,
				"sales_save_attempted": save_attempted,
				"message": escape_html(_plain(w["message"])),
			}
			for w in errors
		]
		create_import_log(
			doc.name,
			index,
			{"success": False, "row_indexes": rows, "exception": traceback, "messages": messages},
		)
		frappe.clear_messages()
		frappe.db.commit()
		if pacing:
			pacing.after_commit()
	locked = _lock_same_task(doc, initial)
	done = successes(locked)
	status = "Success" if len(done) == len(groups) else ("Partial Success" if done else "Error")
	doc.db_set({"status": status, "payload_count": len(groups), "template_warnings": ""})
	api._publish_inline_delivery_note_result(doc)
	return {"name": doc.name, "status": status}


def _plain(message):
	return unescape(strip_html(re.sub(r"<br\s*/?>", " ", str(message), flags=re.I)))


def save_failures(doc):
	"""Preflight reasons are reproducible. Retain only the latest actual save failures."""
	latest = {}
	for log in api._sales_import_logs(doc, include_messages=True, include_failure_origin=True):
		rows = tuple(frappe.parse_json(log.row_indexes or "[]") or ())
		if log.success:
			latest.pop(rows, None)
			continue
		reasons = [
			w
			for w in frappe.parse_json(log.messages or "[]")
			if isinstance(w, dict)
			and w.get("sales_document_error")
			and w.get("sales_save_attempted", log.had_exception)
			and not w.get("sales_review_id")
		]
		if reasons:
			latest[rows] = reasons
	return latest


def export(doc):
	doc.check_permission("read")
	plan = prepare(doc)
	options = frappe.parse_json(doc.template_options or "{}")
	done = successes(doc)
	groups = compare(plan, options.get(BATCH), done)
	latest = save_failures(doc)
	failed = set()
	book = Workbook()
	book.epoch = plan.importer.import_file.excel_epoch
	data = book.active
	data.title = _("Failed documents")
	reasons = book.create_sheet(_("Failure reasons"))
	book.properties.category = CORRECTION
	book.properties.subject = doc.reference_doctype
	if plan.importer.import_file.review_unnumbered or any(p.number for p in plan.payloads):
		# The numbered groups may all have succeeded and be absent from this correction file.
		book.properties.keywords = NUMBERED_SOURCE
	book.properties.description = json.dumps(
		{
			"headers": api._import_fingerprint(plan.headers),
			"mapping": options.get("column_to_field_map") or {},
		},
		ensure_ascii=False,
	)

	positions = {data: 0, reasons: 0}

	def append(sheet, values):
		positions[sheet] += 1
		for index, value in enumerate(values, 1):
			cell = sheet.cell(positions[sheet], index, value)
			if cell.data_type == "f" or isinstance(cell.value, str):
				cell.data_type = "s"

	append(data, plan.headers)
	append(reasons, [_("Document Number"), _("Excel row"), _("Field"), _("Source value"), _("Reason")])
	for group, _payload, errors in groups:
		rows = tuple(group["rows"])
		if rows in done:
			continue
		issues = {
			(w.get("row"), w.get("col"), _plain(w["message"])): w
			for w in [
				*plan.globals,
				*errors,
				*latest.get(rows, ()),
			]
		}
		if not issues:
			continue
		failed.update(rows)
		for issue in issues.values():
			n = issue.get("row") or rows[0]
			col = cint(issue.get("col")) - 1
			has_col = 0 <= col < len(plan.headers)
			append(
				reasons,
				[
					group["number"],
					n,
					plan.headers[col] if has_col else None,
					plan.raw[n][col] if has_col and n in plan.raw else None,
					_plain(issue["message"]),
				],
			)
	if not failed:
		frappe.throw(_("There are no failed documents to download."))
	formats = plan.importer.import_file.delivery_number_formats or {}
	for number in sorted(failed):
		append(data, plan.raw[number])
		for col in range(len(plan.headers)):
			if fmt := formats.get((number - 1, col)):
				data.cell(positions[data], col + 1).number_format = fmt
	data.freeze_panes = reasons.freeze_panes = "A2"
	reasons.column_dimensions["E"].width = 80
	output = BytesIO()
	book.save(output)
	frappe.response.update(
		{
			"filename": f"{doc.name}-{_('Failed documents')}.xlsx",
			"filecontent": output.getvalue(),
			"type": "binary",
		}
	)
