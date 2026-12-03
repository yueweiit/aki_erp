"""Shared project stage sequencing and the reusable full-lifecycle template."""

from decimal import Decimal, ROUND_DOWN
import re

import frappe
from frappe import _
from frappe.utils import add_days, cint, date_diff, getdate, today


SEQUENTIAL = "Sequential Nodes"
STAGE_PARALLEL = "Parallel Within Stage"
DEFAULT_TEMPLATE = "项目全流程（8阶段38事项）"

# Stage values are stable identifiers; the supplied activity names are business data.
STAGES = (
	("Project Initiation", ("需求确认", "产品规格评审", "立项审批", "预算排期")),
	("R&D Design", ("光学设计", "结构设计", "光源设计", "硬件电路设计", "软件/固件开发", "方案验证")),
	("PE Engineering", ("BOM 编制评审", "全套工程图纸", "工装治具制作", "工艺规划", "失效风险分析")),
	("Material Procurement", ("供应商开发", "物料寻样认证", "采购下单", "物料齐套", "来料检验 IQC")),
	("Pilot Validation", ("小批量试产", "工艺调试", "问题收集改善", "试产评审")),
	("Mass Production", ("生产排程", "装配加工", "产线巡检", "生产异常跟进")),
	("Quality Testing", ("过程巡检", "成品检验", "精度标定", "可靠性测试", "客户送样确认")),
	("Project Closure", ("成品交付", "全套资料归档", "项目复盘", "版本冻结", "结项审批")),
)


def checks_enabled(project):
	value = project.get("custom_check_progress_conditions")
	# Missing values, including old documents and API payloads, retain old checks.
	return value is None or bool(cint(value))


def parallel_stages(project):
	return project.get("custom_progress_sequence_mode") == STAGE_PARALLEL


def stage_order(rows):
	return list(dict.fromkeys(row.progress_category for row in sorted(rows, key=lambda item: item.idx or 0)))


def has_started_nodes(project):
	return any(row.status not in (None, "", "待开始") or row.actual_started_on
		for row in project.custom_project_progress_items)


def validate_started_sequence(project, previous):
	if not has_started_nodes(previous):
		return
	if (previous.get("custom_progress_sequence_mode") or SEQUENTIAL) != (project.get("custom_progress_sequence_mode") or SEQUENTIAL):
		frappe.throw(_("Project sequencing cannot change after nodes have started."))
	old_graph = {r.name: (r.milestone_code, tuple(predecessor_codes(r))) for r in previous.custom_project_progress_items}
	new_graph = {r.name: (r.milestone_code, tuple(predecessor_codes(r))) for r in project.custom_project_progress_items}
	if old_graph != new_graph:
		frappe.throw(_("Node selection and dependencies cannot change after nodes have started."))
	if parallel_stages(previous):
		# Keep the stage graph stable, while allowing reordering within one stage
		# and changes to owners, dates, weights, or other planning details.
		old_members = {row.name: row.progress_category for row in previous.custom_project_progress_items}
		new_members = {row.name: row.progress_category for row in project.custom_project_progress_items}
		if old_members != new_members or stage_order(previous.custom_project_progress_items) != stage_order(project.custom_project_progress_items):
			frappe.throw(_("Stage membership and stage order cannot change after nodes have started."))
	elif [r.name for r in previous.custom_project_progress_items] != [r.name for r in project.custom_project_progress_items]:
		frappe.throw(_("Sequential node order cannot change after nodes have started."))


def predecessor_codes(row):
	return sorted(set(code.strip() for code in re.split(r"[,;\n]", row.get("predecessor_codes") or "") if code.strip()))


def validate_dependencies(rows, mode):
	by_code = {r.get("milestone_code"): r for r in rows if r.get("milestone_code")}
	graph = {code: predecessor_codes(row) for code, row in by_code.items()}
	for code, dependencies in graph.items():
		for dependency in dependencies:
			if dependency == code or dependency not in by_code:
				frappe.throw(_("Predecessors must reference other selected milestone codes."))
			if by_code[dependency].progress_category != by_code[code].progress_category:
				frappe.throw(_("Explicit predecessors must belong to the same business stage."))
			if mode != STAGE_PARALLEL and (by_code[dependency].idx or 0) >= (by_code[code].idx or 0):
				frappe.throw(_("Sequential projects require predecessors to appear earlier."))
	visiting, visited = set(), set()
	def visit(code):
		if code in visiting: frappe.throw(_("Project dependencies contain a cycle."))
		if code in visited: return
		visiting.add(code)
		for dep in graph[code]: visit(dep)
		visiting.remove(code); visited.add(code)
	for code in graph: visit(code)


def validate_sequence(rows, mode):
	validate_dependencies(rows, mode)
	if mode not in (None, "", SEQUENTIAL, STAGE_PARALLEL):
		frappe.throw(_("Invalid project sequencing mode."))
	if mode != STAGE_PARALLEL:
		return
	seen = set()
	previous = None
	for row in sorted(rows, key=lambda item: item.idx or 0):
		if not row.progress_category:
			frappe.throw(_("Select a business stage for node {0}.").format(row.subject))
		if row.progress_category != previous:
			if row.progress_category in seen:
				frappe.throw(_("Keep nodes from the same business stage together."))
			seen.add(row.progress_category)
			previous = row.progress_category


def node_is_unlocked(project, row):
	rows = sorted(project.custom_project_progress_items, key=lambda item: item.idx or 0)
	if parallel_stages(project):
		order = stage_order(rows)
		if not row.progress_category or row.progress_category not in order:
			return False
		preceding = set(order[:order.index(row.progress_category)])
		predecessors = [item for item in rows if item.progress_category in preceding]
	else:
		predecessors = [item for item in rows if (item.idx or 0) < (row.idx or 0)]
	dependencies = set(predecessor_codes(row))
	predecessors.extend(item for item in rows if item.get("milestone_code") in dependencies)
	if len({item.get("milestone_code") for item in rows} & dependencies) != len(dependencies):
		return False
	return all(item.status == "已完成" and (not checks_enabled(project) or not item.business_exception)
		for item in predecessors)


def template_dates(template, project):
	"""Return dates keyed by stable template codes; old offset templates are unchanged."""
	items = template.get("items") or []
	if not template.get("schedule_from_project_dates"):
		start = getdate(project.expected_start_date or today())
		return {row.milestone_code: (add_days(start, row.start_day_offset), add_days(start, row.end_day_offset))
			for row in items}
	if not project.expected_start_date or not project.expected_end_date:
		frappe.throw(_("Set the project planned start and end dates before applying this template."))
	start, end = getdate(project.expected_start_date), getdate(project.expected_end_date)
	if end < start:
		frappe.throw(_("Project planned end date cannot precede its start date."))
	order = stage_order(items)
	days = date_diff(end, start) + 1
	result = {}
	for row in items:
		index = order.index(row.progress_category)
		first = days * index // len(order)
		last = max(first, days * (index + 1) // len(order) - 1)
		result[row.milestone_code] = (add_days(start, first), add_days(start, last))
	return result


def lifecycle_template_items():
	items = []
	stage_weight = Decimal("12.5")
	for stage_index, (stage, subjects) in enumerate(STAGES, 1):
		share = (stage_weight / len(subjects)).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
		for node_index, subject in enumerate(subjects, 1):
			weight = share if node_index < len(subjects) else stage_weight - share * (len(subjects) - 1)
			items.append({"progress_category": stage, "milestone_code": f"LIFE-{stage_index:02}-{node_index:02}",
				"subject": subject, "weight": float(weight), "completion_rule": "Manual",
				"start_day_offset": 0, "end_day_offset": 0})
	return items


def ensure_default_template():
	# Never overwrite an administrator's later edits or existing projects.
	if frappe.db.exists("Project Progress Template", DEFAULT_TEMPLATE):
		return
	frappe.get_doc({
		"doctype": "Project Progress Template", "template_name": DEFAULT_TEMPLATE,
		"enabled": 1, "version": 1, "sequence_mode": STAGE_PARALLEL,
		"check_completion_conditions": 0, "schedule_from_project_dates": 1,
		"description": _("Eight business stages and 38 activities. Stages have equal weights and use the project planned dates. Activities are manually completed; configure evidence rules before enabling condition checks.", lang=frappe.get_system_settings("language") or "en"),
		"items": lifecycle_template_items(),
	}).insert(ignore_permissions=True)


def normalize_selected_weights(rows):
	if not rows or any(Decimal(str(r.weight or 0)) <= 0 for r in rows):
		frappe.throw(_("Select tasks with positive weights."))
	total = sum(Decimal(str(r.weight)) for r in rows)
	assigned = Decimal(0)
	for index, row in enumerate(rows):
		weight = (Decimal(str(row.weight)) * 100 / total).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
		if index == len(rows) - 1: weight = Decimal(100) - assigned
		row.weight = float(weight); assigned += weight
