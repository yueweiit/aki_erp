"""Read source worksheet metadata and preserve Excel's cached formula results."""

from contextlib import closing
from io import BytesIO
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.utils.cell import get_column_letter, range_boundaries
from openpyxl.xml.constants import SHEET_MAIN_NS
from openpyxl.xml.functions import SubElement, fromstring, iterparse, tostring

NS = "{" + SHEET_MAIN_NS + "}"


def merged_ranges(sheet):
	"""Yield merge bounds from a read-only worksheet."""
	with sheet._get_source() as source:
		parents = []
		for event, element in iterparse(source, events=("start", "end")):
			if event == "start":
				parents.append(element)
				continue
			if element.tag == NS + "mergeCell":
				bounds = range_boundaries(element.attrib["ref"])
				if None in bounds:
					raise ValueError("Invalid merged cell range")
				yield bounds
			parents.pop()
			if parents:
				parents[-1].remove(element)


def formula_cells(sheet):
	"""Include shared and array result cells even when their cached value is empty."""
	cells = set()
	for row in sheet.iter_rows():
		for cell in row:
			if cell.data_type != "f":
				continue
			cells.add(cell.coordinate)
			if ref := getattr(cell.value, "ref", None):
				left, top, right, bottom = range_boundaries(ref)
				cells.update(
					f"{get_column_letter(col)}{n}"
					for n in range(top, min(bottom, sheet.max_row or bottom) + 1)
					for col in range(left, min(right, sheet.max_column or right) + 1)
				)
	return sorted(cells)


def _restore_results(previous_xml, saved_xml, shared_strings):
	# openpyxl writes formulas correctly, but clears their cached <v>. Keep those values
	# available to the data-only importer; staging separately requires confirmation after edits.
	saved = fromstring(saved_xml)
	formulas = {c.get("r"): c for c in saved.iter(NS + "c") if c.find(NS + "f") is not None}
	if not formulas:
		return saved_xml
	for cell in fromstring(previous_xml).iter(NS + "c"):
		target = formulas.get(cell.get("r"))
		value = cell.findtext(NS + "v")
		if target is None or value in (None, ""):
			continue
		kind = cell.get("t", "n")
		if kind == "s":
			value, kind = shared_strings[int(value)], "str"
		target.set("t", kind)
		cached = target.find(NS + "v")
		if cached is None:
			cached = SubElement(target, NS + "v")
		cached.text = value
	return tostring(saved)


def save_workbook(book, previous):
	output = BytesIO()
	book.save(output)
	result = BytesIO()
	with (
		closing(load_workbook(BytesIO(previous), read_only=True)) as original,
		ZipFile(BytesIO(previous)) as before,
		ZipFile(output) as after,
		ZipFile(result, "w") as archive,
	):
		sheets = {s.path.lstrip("/"): original[s.title] for s in book.worksheets}
		for entry in after.infolist():
			data = after.read(entry)
			if entry.filename in sheets:
				sheet = sheets[entry.filename]
				data = _restore_results(before.read(sheet._worksheet_path), data, sheet._shared_strings)
			archive.writestr(entry, data)
	return result.getvalue()
