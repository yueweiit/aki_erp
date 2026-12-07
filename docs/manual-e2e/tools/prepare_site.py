"""Check AKI manual-exercise metadata; mutate only with an explicit --apply.

Run with the Bench Python interpreter from the sites directory, as documented
in admin-preparation.md. Never prints site configuration or credentials.
"""

import argparse
import ast
import json
from pathlib import Path


def field_definition(source, fieldname):
	functions = [
		node
		for node in ast.parse(source).body
		if isinstance(node, ast.FunctionDef) and node.name == "sync_sales_settlement_custom_fields"
	]
	if len(functions) != 1:
		raise RuntimeError("The settlement metadata installer was not found")
	matches = []
	for node in ast.walk(functions[0]):
		if not (
			isinstance(node, ast.Call)
			and isinstance(node.func, ast.Name)
			and node.func.id == "create_custom_fields"
			and node.args
			and isinstance(node.args[0], ast.Dict)
		):
			continue
		for key, definitions in zip(node.args[0].keys, node.args[0].values, strict=True):
			if isinstance(key, ast.Constant) and key.value == "Sales Order":
				matches.extend(
					value for value in ast.literal_eval(definitions) if value.get("fieldname") == fieldname
				)
	if len(matches) != 1:
		raise RuntimeError(f"Expected one source definition for {fieldname}, got {len(matches)}")
	return matches[0]


def main():
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--apply", action="store_true", help="Apply metadata after a site backup")
	args = parser.parse_args()
	import china_finance
	import frappe

	from client_akivision.utils.project_progress import (
		PROGRESS_REFERENCE_FIELDS,
		SUPPORTED_REFERENCE_DOCTYPES,
	)

	if Path.cwd().resolve() != Path("/workspace/aki/frappe-bench/sites"):
		raise RuntimeError("Run only from /workspace/aki/frappe-bench/sites")
	frappe.init(site="aki.localhost")
	frappe.connect()
	frappe.db.rollback()
	if not args.apply:
		frappe.db.sql("START TRANSACTION READ ONLY")
	try:
		if frappe.local.site != "aki.localhost" or not frappe.db.exists("Company", "测试"):
			raise RuntimeError("The required local site and company were not found")
		source = (Path(china_finance.__file__).parent / "setup" / "install.py").read_text()
		names = ("custom_china_settlement_mode", "custom_china_settlement_mode_source")
		definitions = [field_definition(source, fieldname) for fieldname in names]
		changes = []
		for definition in definitions:
			fieldname = definition["fieldname"]
			current = frappe.db.get_value(
				"Custom Field", {"dt": "Sales Order", "fieldname": fieldname}, list(definition), as_dict=True
			)
			if current is None or any(
				str(current.get(k) or "") != str(v or "") for k, v in definition.items()
			):
				changes.append(
					{"doctype": "Sales Order", "fieldname": fieldname, "action": "sync definition"}
				)
		for dt in SUPPORTED_REFERENCE_DOCTYPES:
			for field in PROGRESS_REFERENCE_FIELDS:
				current = frappe.db.get_value(
					"Custom Field",
					{"dt": dt, "fieldname": field["fieldname"]},
					["name", "no_copy"],
					as_dict=True,
				)
				if not current:
					raise RuntimeError(
						f"Existing project field missing: {dt}.{field['fieldname']}; review the installation"
					)
				if not current.no_copy:
					changes.append({"doctype": dt, "fieldname": field["fieldname"], "action": "no_copy=1"})
				overrides = frappe.get_all(
					"Property Setter",
					filters={"doc_type": dt, "field_name": field["fieldname"], "property": "no_copy"},
					fields=["name", "value"],
				)
				if any(str(row.value) != "1" for row in overrides):
					raise RuntimeError(f"Conflicting Property Setter: {dt}.{field['fieldname']}.no_copy")
		for definition in definitions:
			overrides = frappe.get_all(
				"Property Setter",
				filters={"doc_type": "Sales Order", "field_name": definition["fieldname"]},
				fields=["property", "value"],
			)
			for row in overrides:
				if row.property in definition and str(row.value or "") != str(definition[row.property] or ""):
					raise RuntimeError(
						f"Conflicting Property Setter: Sales Order.{definition['fieldname']}.{row.property}"
					)
		print(
			json.dumps(
				{"site": frappe.local.site, "apply": args.apply, "changes": changes}, ensure_ascii=False
			)
		)
		if args.apply:
			frappe.set_user("Administrator")
			from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

			create_custom_fields({"Sales Order": definitions}, update=True)
			for dt in SUPPORTED_REFERENCE_DOCTYPES:
				for field in PROGRESS_REFERENCE_FIELDS:
					name = frappe.db.get_value(
						"Custom Field", {"dt": dt, "fieldname": field["fieldname"]}, "name"
					)
					frappe.db.set_value("Custom Field", name, "no_copy", 1, update_modified=False)
				frappe.clear_cache(doctype=dt)
			frappe.db.commit()
			frappe.clear_cache(doctype="Sales Order")
			print("METADATA_APPLIED: run the default check again")
		else:
			print("METADATA_PENDING" if changes else "METADATA_READY")
	finally:
		frappe.db.rollback()
		frappe.destroy()


if __name__ == "__main__":
	main()
