"""Read sample identifiers as displayed in Excel, including leading zeroes."""

import re
from contextlib import closing
from io import BytesIO
from zipfile import BadZipFile

import frappe
import xlrd
from frappe import _
from openpyxl import load_workbook

DOCTYPES = ("Sample Loan In", "Sample Loan Out")
HEADERS = ("序列号 / 机身号", "机身号", "序列号", "SN", "Serial No / Sample ID")
NUMBER_COLUMNS = dict.fromkeys(HEADERS, "items.sample_number")


def is_legacy_ledger(headers):
	has_party = headers.intersection({"客户", "供应商"})
	has_model = headers.intersection({"机种", "型号", "对应阿基型号"})
	return bool(has_party and (has_model or ("物料编码" in headers and headers.intersection(HEADERS))))


def read_workbook(content, extension):
	"""Return native cell values alongside styles needed only for identity columns."""
	rows, styles = [], {}
	if extension == "xls":
		with xlrd.open_workbook(file_contents=content, formatting_info=True) as book:
			sheet = book.sheet_by_index(0)
			for i in range(sheet.nrows):
				rows.append(sheet.row_values(i))
				for j, cell in enumerate(sheet.row(i)):
					if cell.ctype in (xlrd.XL_CELL_NUMBER, xlrd.XL_CELL_DATE):
						fmt = book.format_map.get(book.xf_list[cell.xf_index].format_key)
						styles[i, j] = fmt.format_str if fmt else "General"
					elif cell.ctype in (xlrd.XL_CELL_ERROR, xlrd.XL_CELL_BOOLEAN):
						styles[i, j] = "invalid"
		return rows, styles, None

	formulas = set()
	try:
		workbook = load_workbook(BytesIO(content), read_only=True, data_only=False)
	except BadZipFile:
		frappe.throw(
			_("The sample workbook could not be opened. Save an unencrypted XLSX file and upload it again.")
		)
	with closing(workbook) as book:
		properties = book.properties
		for i, cells in enumerate(book.active.rows):
			rows.append([c.value for c in cells])
			for j, cell in enumerate(cells):
				if cell.data_type == "f":
					formulas.add((i, j))
					styles[i, j] = "invalid"
				elif cell.data_type == "e":
					styles[i, j] = "invalid"
				elif cell.value is not None and not isinstance(cell.value, str):
					styles[i, j] = cell.number_format
	if formulas:
		# Other columns use the same cached formula results as Frappe's native reader.
		with closing(load_workbook(BytesIO(content), read_only=True, data_only=True)) as book:
			for i, cells in enumerate(book.active.values):
				for j, value in enumerate(cells):
					if (i, j) in formulas:
						rows[i][j] = value
	return rows, styles, properties


def ledger_rows(content, extension):
	matrix, styles, _ = read_workbook(content, extension)
	columns = None
	for i, row in enumerate(matrix):
		if columns is None:
			if not any(value is not None and str(value).strip() for value in row):
				continue
			columns = [j for j, value in enumerate(row) if str(value or "").strip() in HEADERS]
			if not columns:
				break
			continue
		for j in columns:
			if j < len(row):
				try:
					row[j] = display_number(row[j], styles.get((i, j)), i + 1, j + 1)
				except ValueError as exc:
					frappe.throw(str(exc))
	return matrix


def display_number(value, style, row, column):
	if style != "invalid":
		if value is None or isinstance(value, str):
			return value
		if type(value) in (int, float) and 0 <= value < 10**15 and value == int(value):
			if style in (None, "General", "@"):
				return str(int(value))
			if re.fullmatch(r"0{1,140}", style):
				return str(int(value)).zfill(len(style))
	raise ValueError(
		_("The sample number in Excel row {0}, column {1} cannot be read reliably. Enter it as text.").format(
			row, column
		)
	)
