"""Personal node workbench. Scope is enforced on every backend entry point."""
from datetime import datetime

import frappe
from frappe import _
from frappe.utils import cint, convert_utc_to_system_timezone, getdate, now_datetime, today

from client_akivision.utils.project_business_progress import (
	MANUAL_COMPLETION_SOURCE,
	MODE,
	_refresh_locked_project,
	refresh_project,
)
from client_akivision.utils.project_lifecycle import checks_enabled, node_is_unlocked, validate_sequence, validate_started_sequence
from client_akivision.utils.project_progress_summary import progress_views


def is_admin():
	return frappe.session.user == "Administrator" or "System Manager" in frappe.get_roles()


def can_delegate():
	from client_akivision.utils import access_policy, job_profiles
	return is_admin() or bool(job_profiles.assigned() & job_profiles.MANAGERS and access_policy.can_view_inventory_value())


def _action_audit(row, action, reason):
	delegated = row.responsible_user != frappe.session.user
	if delegated and (not isinstance(reason, str) or not reason.strip()):
		frappe.throw(_("Enter a reason for acting on behalf of the node owner."))
	return {"node": row.name, "action": action, "reason": reason, "user": frappe.session.user,
		"responsible_user": row.responsible_user, "delegated": delegated, "acted_on": now_datetime(),
		"previous_status": row.status}


def require_user():
	if frappe.session.user == "Guest":
		frappe.throw("请先登录", frappe.PermissionError)


def validate_project(doc):
	if doc.is_new() and not doc.flags.get("keep_legacy_progress"):
		doc.custom_progress_mode = MODE
	old = doc.get_doc_before_save()
	if old and old.get("custom_progress_mode") == MODE and doc.get("custom_progress_mode") != MODE:
		frappe.throw("业务完成模式不能直接切回旧模式，以免绕过业务完成条件")
	if doc.get("custom_progress_mode") != MODE:
		return
	validate_sequence(doc.custom_project_progress_items, doc.get("custom_progress_sequence_mode"))
	if old:
		validate_started_sequence(doc, old)
		if old.custom_project_progress_items and checks_enabled(old) != checks_enabled(doc) and not (is_admin() or "Projects Manager" in frappe.get_roles()):
			frappe.throw(_("Only project managers can change completion condition checks."), frappe.PermissionError)
	if old and old.custom_project_stage != doc.custom_project_stage:
		frappe.throw("项目阶段请通过项目操作按钮变更")
	if old and old.get("custom_progress_mode") != MODE and any(r.status != "待开始" for r in old.custom_project_progress_items):
		frappe.throw("已执行的旧模式项目暂不支持直接切换，请先核实历史节点后迁移")
	old_rows = {r.name: r for r in old.custom_project_progress_items} if old else {}
	for row in doc.custom_project_progress_items:
		if row.responsible_user:
			user = frappe.db.get_value("User", row.responsible_user, ["enabled", "user_type"], as_dict=True)
			if not user or not user.enabled or user.user_type != "System User":
				frappe.throw("节点负责人必须是启用的系统用户")
		previous = old_rows.get(row.name)
		if previous:
			# Desk serializes timestamps to strings. Compare the same instant, including
			# microseconds, so an unrelated planning edit cannot move an execution time.
			for field, label in (
				("actual_started_on", _("Actual Start Time")),
				("actual_completed_on", _("Actual Completion Time")),
			):
				if isinstance(row.get(field), str):
					row.set(field, _parse_actual_time(row.get(field), label) if row.get(field) else None)
			for field in ("status", "actual_started_on", "actual_completed_on", "completed_by", "completion_source"):
				if row.get(field) != previous.get(field):
					frappe.throw("节点执行状态请通过工作台操作，不能直接修改")
		elif row.status not in (None, "", "待开始") or row.actual_completed_on:
			frappe.throw("新增节点必须从待开始状态执行")
	if old and old.get("custom_progress_mode") == MODE:
		for previous in old_rows.values():
			if previous.name not in {r.name for r in doc.custom_project_progress_items} and previous.status != "待开始":
				frappe.throw("已执行节点不能直接删除")


def checked_node(node, *, for_update=False):
	require_user()
	row = frappe.get_doc("Project Progress Item", node)
	admin = can_delegate()
	if not admin and row.responsible_user != frappe.session.user:
		frappe.throw("只能查看和处理自己的节点", frappe.PermissionError)
	project = frappe.get_doc("Project", row.parent, for_update=for_update)
	if for_update:
		# Resolve the node from the locked project so validation sees the current rows.
		row = next((item for item in project.custom_project_progress_items if item.name == node), None)
		if row is None:
			frappe.throw(_("The project progress changed. Refresh the workbench and try again."), frappe.TimestampMismatchError)
		if not admin and row.responsible_user != frappe.session.user:
			frappe.throw("节点负责人已变更", frappe.PermissionError)
	if not is_admin():
		project.check_permission("read")
	if project.custom_progress_mode != MODE:
		frappe.throw("该节点使用旧交接模式，请在项目页面处理")
	return row, project


def _workbench_state(project, row):
	"""Compute the bucket before pagination, without reading any source document."""
	unlocked = node_is_unlocked(project, row)
	if row.status == "已完成":
		bucket = "已完成"
	elif project.custom_project_stage in ("暂停", "已取消", "已完成") or project.status in ("Completed", "Cancelled"):
		bucket = "已暂停"
	elif not unlocked or project.custom_project_stage != "进行中":
		bucket = "未来节点"
	else:
		bucket = "待处理" if row.status == "待开始" else "进行中"
	return {"bucket": bucket, "unlocked": unlocked}


def _workbench_summaries(page, projects):
	"""Reuse the loaded project snapshots, and check source access only for the requested page."""
	names = {row.name for row in page}
	parents = {row.parent for row in page if row.check_completion_conditions}
	views = progress_views([
		item for parent in parents
		for item in projects[parent].custom_project_progress_items if item.name in names
	])
	for row in page:
		if not row.check_completion_conditions:
			row.business_summary = _("Manual completion; business condition checks are disabled.")
		else:
			row.business_summary = views[row.name].progress_summary if row.name in views else ""


@frappe.whitelist()
def get_nodes(start=0, page_length=30, responsible_user=None, status=None):
	require_user()
	filters = {"parenttype": "Project"}
	if not can_delegate():
		filters["responsible_user"] = frappe.session.user
	elif responsible_user:
		filters["responsible_user"] = responsible_user
	# Scope and project permission are applied before totals or pagination.
	rows = frappe.get_all("Project Progress Item", filters=filters, fields=[
		"name", "parent", "milestone_code", "predecessor_codes", "subject", "progress_category", "responsible_user",
		"status", "expected_end_date", "actual_started_on", "actual_completed_on",
		"last_synced_on", "idx",
	], order_by="expected_end_date asc, parent asc, idx asc")
	visible = []
	projects = {}
	for row in rows:
		if row.parent not in projects:
			project = frappe.get_doc("Project", row.parent)
			permitted = is_admin() or frappe.has_permission("Project", "read", doc=project)
			projects[row.parent] = project if permitted and project.custom_progress_mode == MODE else None
		project = projects[row.parent]
		if not project:
			continue
		row.project_name = project.project_name
		row.check_completion_conditions = checks_enabled(project)
		row.update(_workbench_state(project, row))
		row.business_exception = 0
		row.project_stage = project.custom_project_stage
		row.overdue = bool(row.status != "已完成" and row.expected_end_date and getdate(row.expected_end_date) < getdate(today()))
		visible.append(row)
	counts = {key: sum(1 for r in visible if r.bucket == key) for key in ("待处理", "进行中", "未来节点", "已完成", "已暂停")}
	counts["已逾期"] = sum(1 for r in visible if r.overdue and r.bucket in ("待处理", "进行中"))
	counts["业务异常"] = 0
	if status:
		visible = [r for r in visible if (False if status == "业务异常" else r.overdue and r.bucket in ("待处理", "进行中") if status == "已逾期" else r.bucket == status)]
	start, length = max(cint(start), 0), min(max(cint(page_length), 1), 100)
	page = visible[start:start+length]
	_workbench_summaries(page, projects)
	return {"rows": page, "total": len(visible), "counts": counts, "is_admin": can_delegate()}


@frappe.whitelist()
def get_node_details(node):
	row, project = checked_node(node)
	if not checks_enabled(project):
		return {"subject": row.subject, "status": row.status, "exception": "", "details": [
			{"summary": _("Manual completion; business condition checks are disabled.")}
		]}
	view = progress_views([row], include_details=True)[row.name]
	return {"subject": row.subject, "status": row.status, "exception": "", "details": view.details}


def _parse_actual_time(value, label):
	try:
		timestamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
		if timestamp.tzinfo is not None:
			timestamp = convert_utc_to_system_timezone(timestamp).replace(tzinfo=None)
		return timestamp
	except (TypeError, ValueError, OverflowError):
		frappe.throw(_("Enter a valid value for {0}.").format(label))


@frappe.whitelist()
def act_on_node(node, action, reason=None, actual_completed_on=None, actual_started_on=None, actual_start_unknown=False):
	try:
		return _act_on_node(node, action, reason, actual_completed_on, actual_started_on, cint(actual_start_unknown))
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		# Propagate a failure so Frappe rolls back the entire request before a retry.
		frappe.throw(_("The project progress changed. Refresh the workbench and try again."), frappe.TimestampMismatchError)


def _act_on_node(node, action, reason, actual_completed_on, actual_started_on, actual_start_unknown):
	row, project = checked_node(node, for_update=True)
	if project.custom_project_stage != "进行中" or project.status in ("Completed", "Cancelled"):
		frappe.throw("项目未启动、已暂停或已结束，不能执行节点")
	audit = _action_audit(row, action, reason)
	if action == "return":
		if not is_admin() or not (reason or "").strip():
			frappe.throw("只有管理员可填写原因退回节点", frappe.PermissionError)
		values = {"status": "进行中", "actual_completed_on": None, "completed_by": None, "completion_source": None}
	else:
		if row.status == "已完成":
			frappe.throw("节点已经完成")
		recorded_start = row.actual_started_on
		if checks_enabled(project):
			# Re-evaluate under the project lock before trusting cached predecessor
			# exceptions, including immediately after condition checks are enabled.
			# This pass must not automatically complete the requested node.
			_refresh_locked_project(project, auto_complete=False)
		if not node_is_unlocked(project, row):
			frappe.throw("前置节点尚未完成或存在异常")
		if action == "complete":
			if not (reason or "").strip():
				frappe.throw("请填写完成说明")
			if checks_enabled(project) and row.completion_rule != "Manual":
				links = frappe.get_all("Project Progress Reference", filters={"project": project.name, "progress_item": node}, fields=["reference_doctype", "reference_name"])
				if not links or any(l.reference_doctype in ("Purchase Order", "Work Order", "Sales Order") or frappe.db.get_value(l.reference_doctype, l.reference_name, "docstatus") != 1 for l in links):
					frappe.throw("业务节点按实际履约自动完成；其他单据须全部提交")
			confirmed_on = now_datetime()
			completion_time_supplied = actual_completed_on not in (None, "")
			completed_on = (
				_parse_actual_time(actual_completed_on, _("Actual Completion Time"))
				if completion_time_supplied else confirmed_on
			)
			start_value = recorded_start if actual_started_on in (None, "") else actual_started_on
			if actual_start_unknown:
				if actual_started_on not in (None, ""):
					frappe.throw(_("Leave the actual start time blank when it is unknown."))
				start_value = None
			elif start_value in (None, "") and not completion_time_supplied:
				start_value = completed_on
			started_on = _parse_actual_time(start_value, _("Actual Start Time")) if start_value not in (None, "") else None
			if completed_on > confirmed_on:
				frappe.throw(_("Actual completion time cannot be in the future."))
			if started_on is not None and started_on > completed_on:
				frappe.throw(_("Actual completion time cannot precede the actual start time. Check both times when recording a historical completion."))
			values = {
				"status": "已完成", "actual_started_on": started_on, "actual_completed_on": completed_on,
				"completed_by": frappe.session.user, "completion_source": MANUAL_COMPLETION_SOURCE, "remarks": reason,
			}
			audit.update(
				actual_started_on=started_on, actual_completed_on=completed_on, confirmed_on=confirmed_on,
				previous_actual_started_on=recorded_start,
			)
		elif action == "start":
			values = {"status": "进行中", "actual_started_on": row.actual_started_on or now_datetime()}
		else:
			frappe.throw("不支持的操作")
		frappe.db.set_value("Project Progress Item", node, values)
	row.update(values)
	_refresh_locked_project(project)
	audit["status"] = row.status
	project.add_comment("Info", frappe.as_json(audit))
	return {"ok": True}


@frappe.whitelist()
def refresh_node(node, reason=None):
	row, project = checked_node(node, for_update=True)
	audit = _action_audit(row, "refresh", reason)
	_refresh_locked_project(project)
	if audit["delegated"]:
		audit["status"] = row.status
		project.add_comment("Info", frappe.as_json(audit))
	# A sync can complete the node and remove it from the current page.
	summary = (
		progress_views([row])[row.name].progress_summary if checks_enabled(project)
		else _("Manual completion; business condition checks are disabled.")
	)
	return {"ok": True, "node": {
		"name": row.name,
		"business_summary": summary,
		"actual_started_on": row.actual_started_on,
		"actual_completed_on": row.actual_completed_on,
		**_workbench_state(project, row),
	}}


@frappe.whitelist()
def close_project(project):
	require_user()
	doc = frappe.get_doc("Project", project)
	doc.check_permission("write")
	if not is_admin() and "Projects Manager" not in frappe.get_roles():
		frappe.throw("只有项目管理人员可确认结项", frappe.PermissionError)
	refresh_project(project)
	doc.reload()
	rows = doc.custom_project_progress_items
	check_conditions = checks_enabled(doc)
	if (
		doc.status == "Cancelled"
		or doc.custom_project_stage != "进行中"
		or not rows
		or any(row.status != "已完成" or (check_conditions and row.business_exception) for row in rows)
	):
		frappe.throw("全部节点完成且无业务异常后才能结项")
	doc.db_set({"custom_project_stage": "已完成", "status": "Completed"})
	doc.add_comment("Info", "项目全部业务节点完成，管理人员确认结项")
	return {"ok": True}
