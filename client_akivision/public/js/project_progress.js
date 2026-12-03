const PROJECT_PROGRESS_REFERENCE_DOCTYPES = [
	"Sales Order", "Purchase Order", "Material Request", "BOM", "Work Order",
	"Delivery Note", "Purchase Receipt", "Sales Invoice", "Purchase Invoice", "Stock Entry",
];

frappe.ui.form.on("Project", {
	onload(frm) {
		frm.__progress_template = frm.doc.custom_progress_template || "";
		frm.__progress_template_request = (frm.__progress_template_request || 0) + 1;
		frm.__progress_template_loading = false;
		frm.__progress_template_prefilled = false;
		invalidate_progress_date_fill(frm);
		frm.__progress_references = new Map();
		if (frm.is_new()) frm.set_value("custom_progress_mode", "业务完成模式");
		frm.set_query("custom_progress_template", () => ({filters: {enabled: 1}}));
		frm.set_query("responsible_user", "custom_project_progress_items", () => ({filters: {enabled: 1, user_type: "System User"}}));
	},
	custom_progress_template(frm) {
		return load_progress_template(frm);
	},
	expected_start_date(frm) {
		return fill_missing_progress_dates(frm);
	},
	expected_end_date(frm) {
		return fill_missing_progress_dates(frm);
	},
	async before_save(frm) {
		if (frm.__progress_template_loading) frappe.throw(__("Wait for the progress template to finish loading before saving."));
		if (!frm.__progress_date_fill) await fill_missing_progress_dates(frm);
		while (frm.__progress_date_fill) await frm.__progress_date_fill;
		if (frm.__progress_template_loading) frappe.throw(__("Wait for the progress template to finish loading before saving."));
	},
	after_save(frm) {
		frm.__progress_template_prefilled = false;
		invalidate_progress_date_fill(frm);
	},
	refresh(frm) {
		if (!frm.fields_dict.custom_project_progress_items) return;
		if (!frm.__progress_template_loading) frm.__progress_template = frm.doc.custom_progress_template || "";
		const hasStarted = progress_has_started(frm);
		frm.set_df_property("custom_progress_sequence_mode", "read_only", hasStarted);
		frm.set_df_property("custom_check_progress_conditions", "read_only", !!(frm.doc.custom_project_progress_items || []).length && !["System Manager", "Projects Manager"].some(role => frappe.user.has_role(role)) && frappe.session.user !== "Administrator");
		const stageLocked = hasStarted && frm.doc.custom_progress_mode === "业务完成模式" && frm.doc.custom_progress_sequence_mode === "Parallel Within Stage";
		frm.fields_dict.custom_project_progress_items.grid.update_docfield_property("progress_category", "read_only", stageLocked);
		frm.set_df_property("custom_project_progress_items", "cannot_add_rows", stageLocked);
		frm.set_df_property("custom_project_progress_items", "cannot_delete_rows", stageLocked);
		expand_progress_grid(frm);
		setup_progress_reference_query(frm);
		render_progress_reference_summary(frm);
		if (!frm.is_new() && frm.doc.docstatus === 0) {
			if (!["进行中", "已完成", "已取消"].includes(frm.doc.custom_project_stage)) {
				const start_button = frm.add_custom_button(__("项目开始"), () => start_project(frm));
				start_button.prependTo(frm.page.inner_toolbar);
			}
			frm.add_custom_button(__("应用进度模板"), () => apply_progress_template(frm), __("进度"));
			frm.add_custom_button(__("保存为进度模板"), () => save_progress_template(frm), __("进度"));
			frm.add_custom_button(__("重新同步进度"), () => invoke_progress(frm, "recalculate_project_progress"), __("进度"));
			if (frm.doc.custom_progress_mode !== "业务完成模式") frm.add_custom_button(__("开始进度节点"), () => start_progress_step(frm), __("进度"));
			frm.add_custom_button(__("项目工作台"), () => frappe.set_route("project-workbench"), __("进度"));
			if (can_complete_project(frm)) {
				frm.add_custom_button(__("完成项目"), () => complete_project(frm), __("进度"));
			}
			if (frm.doc.custom_progress_mode !== "业务完成模式") frm.add_custom_button(__("手工更新节点"), () => update_manual_progress(frm), __("进度"));
			frm.add_custom_button(__("查看节点关联单据"), () => {
				frappe.set_route("List", "Project Progress Reference", { project: frm.doc.name });
			}, __("进度"));
		}
		if (frm.doc.custom_progress_health && frm.doc.custom_progress_health !== "未配置") {
			const color = { 延期: "red", 关注: "orange", 已完成: "green" }[frm.doc.custom_progress_health] || "blue";
			frm.dashboard.add_indicator(__("流程进度 {0}% / 预期 {1}%", [
				flt(frm.doc.custom_actual_process_progress, 2), flt(frm.doc.custom_expected_progress, 2),
			]), color);
		}
		if (frm.doc.custom_project_stage) {
			const stageColor = { 待处理: "orange", 进行中: "blue", 已完成: "green", 已取消: "red", 暂停: "gray" }[frm.doc.custom_project_stage] || "gray";
			frm.page.set_indicator(__(frm.doc.custom_project_stage), stageColor);
			frm.dashboard.add_indicator(__("项目阶段：{0}", [frm.doc.custom_project_stage]), stageColor);
		}
	},
});

function progress_has_started(frm) {
	return (frm.doc.custom_project_progress_items || []).some(row => row.actual_started_on || ![undefined, null, "", "待开始"].includes(row.status));
}

async function progress_template_preview(frm, template) {
	const {message} = await frappe.call({
		method: "client_akivision.utils.project_progress.get_progress_template_preview",
		args: {template, project: frm.is_new() ? null : frm.doc.name,
			expected_start_date: frm.doc.expected_start_date, expected_end_date: frm.doc.expected_end_date},
	});
	return message;
}

async function load_progress_template(frm) {
	const template = frm.doc.custom_progress_template || "";
	const previous = frm.__progress_template || "";
	const project = frm.doc.name;
	const request = frm.__progress_template_request = (frm.__progress_template_request || 0) + 1;
	frm.__progress_template_loading = false;
	invalidate_progress_date_fill(frm);
	if (template === previous) return;
	const current = () => frm.doc.name === project && frm.__progress_template_request === request && (frm.doc.custom_progress_template || "") === template;
	const restore = () => {
		if (!current()) return;
		frm.doc.custom_progress_template = previous;
		frm.refresh_field("custom_progress_template");
	};
	if (!template) {
		frm.__progress_template = "";
		return;
	}
	if (progress_has_started(frm)) {
		restore();
		frappe.msgprint(__("Node selection and dependencies cannot change after nodes have started."));
		return;
	}
	if ((frm.doc.custom_project_progress_items || []).some(row => row.reference_name || frm.__progress_references?.get(row.name)?.length)) {
		restore();
		frappe.msgprint(__("This project has linked documents. Use Apply Progress Template to preserve linked nodes."));
		return;
	}
	frm.__progress_template_loading = true;
	try {
		const preview = await progress_template_preview(frm, template);
		if (!current()) return;
		if (frm.doc.custom_progress_mode !== "业务完成模式" && (preview.sequence_mode === "Parallel Within Stage" || !preview.check_completion_conditions)) {
			restore();
			frappe.msgprint(__("This template requires Business Completion Mode. Switch the project progress mode before applying it."));
			return;
		}
		const currentChecks = frm.doc.custom_check_progress_conditions == null ? 1 : cint(frm.doc.custom_check_progress_conditions);
		if (currentChecks !== preview.check_completion_conditions && preview.can_change_completion_conditions === false) {
			restore();
			frappe.msgprint(__("Only project managers can change completion condition checks."));
			return;
		}
		const hadNodes = !!frm.doc.custom_project_progress_items?.length;
		if (hadNodes) {
			const confirmed = await new Promise(resolve => frappe.confirm(
				__("Replace the current unstarted nodes with all nodes from this template? Unsaved node details will be replaced."),
				() => resolve(true), () => resolve(false)));
			if (!current()) return;
			if (!confirmed) { restore(); return; }
		}
		frm.clear_table("custom_project_progress_items");
		for (const source of preview.items) frm.add_child("custom_project_progress_items", {...source, responsible_user: frappe.session.user});
		await frm.set_value({custom_progress_sequence_mode: preview.sequence_mode,
			custom_check_progress_conditions: preview.check_completion_conditions});
		if (!current()) return;
		frm.__progress_template = template;
		frm.__progress_template_prefilled = true;
		frm.__progress_editing = false;
		frm.__progress_filling = true;
		frm.refresh_field("custom_project_progress_items");
		frm.dirty();
		render_progress_reference_summary(frm, false);
		frappe.show_alert({message: __("All {0} template nodes are ready. Fill in the details and save the project.", [preview.items.length]), indicator: "green"});
	} catch (error) {
		if (!current()) return;
		restore();
		throw error;
	} finally {
		if (frm.__progress_template_request === request) {
			frm.__progress_template_loading = false;
			if (current() && frm.__progress_template === template) await fill_missing_progress_dates(frm);
		}
	}
}

function invalidate_progress_date_fill(frm) {
	frm.__progress_date_request = (frm.__progress_date_request || 0) + 1;
	frm.__progress_date_fill = null;
}

function fill_missing_progress_dates(frm) {
	const template = frm.doc.custom_progress_template;
	if (!template || !frm.__progress_template_prefilled || frm.__progress_template_loading || progress_has_started(frm) || !frm.doc.expected_start_date || !frm.doc.expected_end_date) return;
	const rows = frm.doc.custom_project_progress_items || [];
	if (!rows.some(row => row.source_template_item && (!row.expected_start_date || !row.expected_end_date))) return;
	const project = frm.doc.name, start = frm.doc.expected_start_date, end = frm.doc.expected_end_date;
	const request = frm.__progress_date_request = (frm.__progress_date_request || 0) + 1;
	const current = () => frm.__progress_template_prefilled && frm.__progress_date_request === request &&
		frm.doc.name === project && frm.doc.custom_progress_template === template &&
		frm.doc.expected_start_date === start && frm.doc.expected_end_date === end && !progress_has_started(frm);
	const pending = (async () => {
		const preview = await progress_template_preview(frm, template);
		if (!current()) return;
		const dates = new Map(preview.items.map(row => [row.source_template_item, row]));
		for (const row of frm.doc.custom_project_progress_items || []) {
			const source = dates.get(row.source_template_item);
			if (!source) continue;
			for (const fieldname of ["expected_start_date", "expected_end_date"]) {
				if (!current()) return;
				if (!row[fieldname] && source[fieldname]) await frappe.model.set_value(row.doctype, row.name, fieldname, source[fieldname]);
			}
		}
		if (!current()) return;
		frm.refresh_field("custom_project_progress_items");
		render_progress_reference_summary(frm, false);
	})();
	const tracked = pending.finally(() => {
		if (frm.__progress_date_fill === tracked) frm.__progress_date_fill = null;
	});
	frm.__progress_date_fill = tracked;
	return tracked;
}

function expand_progress_grid(frm) {
	const grid = frm.fields_dict.custom_project_progress_items.wrapper;
	grid.closest(".form-column")?.classList.add("client-project-progress-host-column");
	grid.style.setProperty("width", "100%", "important");
	grid.style.setProperty("max-width", "none", "important");
	const fieldGroup = grid.closest(".form-group");
	if (fieldGroup && fieldGroup !== grid) {
		fieldGroup.style.setProperty("width", "100%", "important");
		fieldGroup.style.setProperty("max-width", "none", "important");
	}
	const container = grid.querySelector(".form-grid-container");
	if (container) {
		container.style.setProperty("overflow-x", "auto", "important");
	}
	bind_progress_grid_settings(frm);
}

function bind_progress_grid_settings(frm) {
	const field = frm.fields_dict.custom_project_progress_items;
	const button = field.wrapper.querySelector(".grid-heading-row .grid-static-col.pointer");
	if (!button || button.dataset.clientProgressSettingsBound) return;
	button.dataset.clientProgressSettingsBound = "1";
	button.addEventListener("click", (event) => {
		event.preventDefault();
		event.stopImmediatePropagation();
		field.grid?.header_row?.configure_dialog_for_columns_selector();
	}, true);
}

function render_progress_reference_summary(frm, fetchReferences = true) {
	const references = frm.__progress_references || new Map();
	const rows = (frm.doc.custom_project_progress_items || []).map(row => ({...row, references: references.get(row.name) || []}));
	const wrapper = get_progress_reference_summary_wrapper(frm);
	if (!wrapper) return;
	const canWrite = frm.has_perm("write") && frm.doc.docstatus === 0;
	const filling = canWrite && !!frm.__progress_filling;
	const checksEnabled = frm.doc.custom_progress_mode !== "业务完成模式" || frm.doc.custom_check_progress_conditions == null || !!cint(frm.doc.custom_check_progress_conditions);
	for (const control of frm.__progress_detail_controls || []) control.datepicker?.destroy();
	frm.__progress_detail_controls = [];
	wrapper.innerHTML = build_progress_reference_summary_html(rows, checksEnabled, filling, canWrite);
	const field = frm.fields_dict.custom_project_progress_items;
	field.wrapper.style.display = canWrite && frm.__progress_editing ? "" : "none";
	if (filling) bind_progress_detail_controls(frm, wrapper);
	wrapper.querySelector("[data-fill-progress]")?.addEventListener("click", () => {
		frm.__progress_filling = !frm.__progress_filling;
		frm.__progress_editing = false;
		render_progress_reference_summary(frm, false);
	});
	wrapper.querySelector("[data-edit-progress]")?.addEventListener("click", () => {
		frm.__progress_editing = !frm.__progress_editing;
		frm.__progress_filling = false;
		render_progress_reference_summary(frm, false);
		if (frm.__progress_editing) field.wrapper.scrollIntoView({block: "nearest", behavior: "smooth"});
	});
	wrapper.querySelectorAll("[data-reference-doctype][data-reference-name]").forEach(link => {
		link.addEventListener("click", event => {
			event.preventDefault();
			frappe.set_route("Form", link.dataset.referenceDoctype, link.dataset.referenceName);
		});
	});
	if (frm.is_new() || !fetchReferences) return;
	const project = frm.doc.name;
	const request = frm.__progress_reference_request = (frm.__progress_reference_request || 0) + 1;
	frappe.call({
		method: "client_akivision.utils.project_progress.get_project_progress_reference_summary",
		args: {project},
		callback(response) {
			if (frm.doc.name !== project || frm.__progress_reference_request !== request) return;
			frm.__progress_references = new Map((response.message || []).map(row => [row.name, row.references || []]));
			// Avoid replacing inputs while the user is filling node details.
			if (!frm.__progress_filling) render_progress_reference_summary(frm, false);
		},
	});
}

function bind_progress_detail_controls(frm, wrapper) {
	for (const parent of wrapper.querySelectorAll("[data-progress-field]")) {
		const row = frm.doc.custom_project_progress_items[Number(parent.dataset.progressIndex)];
		const fieldname = parent.dataset.progressField;
		const df = frappe.meta.get_docfield("Project Progress Item", fieldname, frm.doc.name);
		const control = frappe.ui.form.make_control({
			parent, frm, doctype: row.doctype, docname: row.name, doc: row,
			df: {...df, label: __(df.label)}, only_input: true, render_input: true,
		});
		if (fieldname === "responsible_user") control.get_query = () => ({filters: {enabled: 1, user_type: "System User"}});
		control.$input?.attr("aria-label", `${__(df.label)}: ${row.subject}`);
		frm.__progress_detail_controls.push(control);
	}
}

function get_progress_reference_summary_wrapper(frm) {
	const grid = frm.fields_dict.custom_project_progress_items?.wrapper;
	if (!grid) return null;
	let wrapper = frm.wrapper.querySelector(".client-progress-reference-summary");
	if (!wrapper) {
		wrapper = document.createElement("div");
		wrapper.className = "client-progress-reference-summary";
		grid.insertAdjacentElement("beforebegin", wrapper);
	}
	return wrapper;
}

function build_progress_reference_summary_html(rows, checksEnabled = true, filling = false, canWrite = false) {
	const escape = frappe.utils.escape_html;
	const text = value => escape(String(value || "—"));
	const date = value => value ? escape(frappe.datetime.str_to_user(String(value).slice(0, 10))) : "—";
	const cell = (index, fieldname, value) => filling
		? `<div class="client-progress-input" data-progress-index="${index}" data-progress-field="${fieldname}"></div>` : value;
	const body = rows.map((row, index) => {
		const references = row.references || [];
		const referenceHtml = references.length ? references.map((reference) => {
			return `
				<div class="client-progress-reference-item">
					<a href="#" data-reference-doctype="${escape(reference.reference_doctype)}" data-reference-name="${escape(reference.reference_name)}">
						${escape(reference.doctype_label || reference.reference_doctype)} ${escape(reference.reference_name)}
					</a>
				</div>
			`;
		}).join("") : `<span class="text-muted">—</span>`;
		const category = row.progress_category || "未分类";
		let categoryCell = "";
		if (!index || (rows[index - 1].progress_category || "未分类") !== category) {
			let span = 1;
			while (index + span < rows.length && (rows[index + span].progress_category || "未分类") === category) span++;
			categoryCell = `<td rowspan="${span}" class="client-progress-category">${text(__(category))}</td>`;
		}
		return `
			<tr>
				${categoryCell}
				<td class="client-progress-subject">${text(row.subject)}</td>
				<td class="client-progress-long-text">${text(checksEnabled ? row.business_summary : __("Manual completion; business condition checks are disabled."))}</td>
				<td>${cell(index, "responsible_user", text(row.responsible_user))}</td>
				<td>${cell(index, "weight", escape(String(flt(row.weight, 2))) + "%")}</td>
				<td>${cell(index, "expected_start_date", date(row.expected_start_date))}</td>
				<td>${cell(index, "expected_end_date", date(row.expected_end_date))}</td>
				<td>${date(row.actual_completed_on)}</td>
				<td>${referenceHtml}</td>
				<td>${text(__(row.status || "待开始"))}</td>
				<td class="client-progress-long-text">${cell(index, "remarks", text(row.remarks))}</td>
			</tr>
		`;
	}).join("");
	return `
		<div class="mt-4">
			<div class="form-section-heading">${__("项目节点进度")}</div>
			${canWrite ? `<div class="client-progress-toolbar mb-3">
				${rows.length ? `<button type="button" class="btn btn-default btn-xs" data-fill-progress>${filling ? __("Finish Filling") : __("Fill Node Details")}</button>` : ""}
				<button type="button" class="btn btn-default btn-xs" data-edit-progress>${__("展开/收起节点编辑")}</button>
				<span class="text-muted">${__("Select a template to load all stages and nodes. Save the project after filling in the details.")}</span>
			</div>` : ""}
			<div class="table-responsive">
				<table class="table table-bordered table-sm client-project-progress-overview">
					<colgroup><col style="width:110px"><col style="width:180px"><col style="width:230px"><col style="width:180px"><col style="width:90px"><col style="width:140px"><col style="width:140px"><col style="width:125px"><col style="width:240px"><col style="width:95px"><col style="width:260px"></colgroup>
					<thead>
						<tr>
							<th>${__("Business Stage")}</th>
							<th>${__("节点名称")}</th>
							<th>${__("进度情况")}</th><th>${__("负责人")}</th><th>${__("权重")}</th>
							<th>${__("计划开始日期")}</th><th>${__("计划完成日期")}</th><th>${__("实际完成日期")}</th>
							<th>${__("绑定订单/单据")}</th><th>${__("状态")}</th><th>${__("备注")}</th>
						</tr>
					</thead>
					<tbody>${body || `<tr><td colspan="11" class="text-muted">${__("Select a progress template to load all stages and nodes, or add custom nodes in the node editor.")}</td></tr>`}</tbody>
				</table>
			</div>
		</div>
	`;
}

function setup_progress_reference_query(frm) {
	frm.set_query("reference_name", "custom_project_progress_items", (doc, cdt, cdn) => {
		const row = locals[cdt][cdn];
		if (!row.reference_doctype) return {};
		const meta = frappe.get_meta(row.reference_doctype);
		return meta?.fields?.some((field) => field.fieldname === "project") ? { filters: { project: frm.doc.name } } : {};
	});
}

frappe.ui.form.on("Project Progress Item", {
	subject(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.milestone_code) {
			const number = String(row.idx || (frm.doc.custom_project_progress_items || []).length).padStart(3, "0");
			frappe.model.set_value(cdt, cdn, "milestone_code", `STEP-${number}`);
		}
	},
	reference_doctype(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (row.reference_doctype && !PROJECT_PROGRESS_REFERENCE_DOCTYPES.includes(row.reference_doctype)) {
			frappe.model.set_value(cdt, cdn, "reference_doctype", "");
			frappe.msgprint(__("该表单暂不支持项目进度联动"));
			return;
		}
		frappe.model.set_value(cdt, cdn, "reference_name", "");
	},
	completion_rule(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (row.completion_rule === "Manual") {
			frappe.model.set_value(cdt, cdn, "reference_doctype", "");
			frappe.model.set_value(cdt, cdn, "reference_name", "");
		}
	},
});

function invoke_progress(frm, method, args = {}) {
	return frappe.call({
		method: `client_akivision.utils.project_progress.${method}`,
		args: { project: frm.doc.name, ...args }, freeze: true,
		callback: () => frm.reload_doc(),
	});
}

function start_project(frm) {
	frappe.confirm(__("确认开始该项目吗？开始后项目阶段将变为“进行中”，第一个未完成进度节点也会进入“进行中”。"), () => {
		invoke_progress(frm, "start_project").then(() => {
			frappe.show_alert({ message: __("项目已开始"), indicator: "green" });
		});
	});
}

function start_progress_step(frm) {
	const rows = (frm.doc.custom_project_progress_items || []).filter((row) => row.status !== "已完成");
	if (!rows.length) {
		frappe.msgprint(__("当前项目没有待开始的进度节点"));
		return;
	}
	const active = rows[0];
	const options = [active];
	if (["进行中", "待交接", "延期"].includes(active.status)) {
		const next = rows.find((row) => row.idx > active.idx);
		if (next) options.push(next);
	}
	frappe.prompt([
		{
			fieldname: "row_name",
			fieldtype: "Select",
			label: __("要开始的节点"),
			options: options.map((row) => ({ label: `${row.subject}（${row.status || "待开始"}）`, value: row.name })),
			reqd: 1,
		},
	], (values) => {
		const selected = options.find((row) => row.name === values.row_name);
		const message = selected && selected.name !== active.name
			? __("确认开始【{0}】吗？开始后，上一个节点【{1}】会正式完成。", [selected.subject, active.subject])
			: __("确认开始【{0}】吗？", [selected?.subject || values.row_name]);
		frappe.confirm(message, () => {
			invoke_progress(frm, "start_progress_step", { row_name: values.row_name }).then((response) => {
				const data = response.message || {};
				const completed = data.completed_previous_node ? `，${__("上一节点已完成：")}${data.completed_previous_node}` : "";
				frappe.show_alert({ message: `${__("已开始节点：")}${data.started_node || selected?.subject || ""}${completed}`, indicator: "green" });
			});
		});
	}, __("开始进度节点"));
}

function can_complete_project(frm) {
	if (frm.doc.custom_project_stage !== "进行中") return false;
	const rows = frm.doc.custom_project_progress_items || [];
	if (!rows.length) return false;
	if (frm.doc.custom_progress_mode === "业务完成模式") return rows.every(row => row.status === "已完成" && !row.business_exception);
	const ordered = [...rows].sort((a, b) => (a.idx || 0) - (b.idx || 0));
	const last = ordered[ordered.length - 1];
	return last?.status === "待交接"
		&& rows.slice(0, -1).every((row) => row.status === "已完成");
}

function complete_project(frm) {
	if (frm.doc.custom_progress_mode === "业务完成模式") {
		frappe.confirm("确认全部业务已完成并结项？", () => invoke_progress(frm, "complete_project_from_last_step"));
		return;
	}
	frappe.confirm(__("确认完成最后节点并结束项目吗？"), () => {
		invoke_progress(frm, "complete_project_from_last_step").then((response) => {
			const data = response.message || {};
			frappe.show_alert({
				message: __("项目已完成，最后节点“{0}”已关闭", [data.completed_node || ""]),
				indicator: "green",
			});
		});
	});
}

function apply_progress_template(frm) {
	let request = 0;
	const dialog = new frappe.ui.Dialog({title: __("应用进度模板"), size: "large", fields: [
		{fieldname: "template", fieldtype: "Link", options: "Project Progress Template", label: __("进度模板"), reqd: 1, get_query: () => ({filters: {enabled: 1}}), onchange: async () => {
			const seq = ++request, template = dialog.get_value("template");
			dialog.fields_dict.tasks.df.data = []; dialog.fields_dict.tasks.grid.refresh();
			if (!template) return;
			const {message} = await frappe.call({method: "frappe.client.get", args: {doctype: "Project Progress Template", name: template}});
			if (seq !== request) return;
			dialog.fields_dict.tasks.df.data = message.items.map(r => ({selected: 1, milestone_code: r.milestone_code, subject: r.subject, progress_category: r.progress_category}));
			dialog.fields_dict.tasks.grid.refresh();
		}},
		{fieldname: "mode", fieldtype: "Select", label: __("应用方式"), options: "append\nreplace_unlinked", default: "append", reqd: 1},
		{fieldname: "responsible_user", fieldtype: "Link", options: "User", label: __("Initial Assignee (adjust each node after applying)"), default: frappe.session.user, reqd: frm.doc.custom_progress_mode === "业务完成模式", get_query: () => ({filters: {enabled: 1, user_type: "System User"}})},
		{fieldname: "tasks", fieldtype: "Table", label: __("Selected Tasks"), cannot_add_rows: true, cannot_delete_rows: true, fields: [
			{fieldname: "selected", fieldtype: "Check", label: __("Select"), in_list_view: 1},
			{fieldname: "milestone_code", fieldtype: "Data", label: __("Milestone Code"), read_only: 1, in_list_view: 1},
			{fieldname: "subject", fieldtype: "Data", label: __("Subject"), read_only: 1, in_list_view: 1},
			{fieldname: "progress_category", fieldtype: "Data", label: __("Stage"), read_only: 1, in_list_view: 1}
		]}
	], primary_action_label: __("Apply"), primary_action: async values => {
		const selected_codes = (values.tasks || []).filter(r => r.selected).map(r => r.milestone_code);
		await invoke_progress(frm, "apply_progress_template", {template: values.template, mode: values.mode, responsible_user: values.responsible_user, selected_codes});
		dialog.hide();
	}});
	dialog.show();
}

function save_progress_template(frm) {
	if (!(frm.doc.custom_project_progress_items || []).length) {
		frappe.msgprint(__("请先维护项目进度节点"));
		return;
	}
	frappe.prompt([
		{ fieldname: "template_name", fieldtype: "Data", label: __("模板名称"), reqd: 1 },
	], (values) => invoke_progress(frm, "save_project_progress_as_template", values), __("保存为进度模板"));
}

function update_manual_progress(frm) {
	const rows = (frm.doc.custom_project_progress_items || []).filter((row) => row.completion_rule === "Manual");
	if (!rows.length) {
		frappe.msgprint(__("当前项目没有手工完成节点"));
		return;
	}
	frappe.prompt([
		{ fieldname: "row_name", fieldtype: "Select", label: __("进度节点"), options: rows.map((row) => ({ label: `${row.subject}（${row.status}）`, value: row.name })), reqd: 1 },
		{ fieldname: "completed", fieldtype: "Check", label: __("标记为已完成"), default: 1 },
		{ fieldname: "reason", fieldtype: "Small Text", label: __("撤销原因"), depends_on: "eval:!doc.completed", mandatory_depends_on: "eval:!doc.completed" },
	], (values) => invoke_progress(frm, "set_manual_progress_complete", values), __("手工更新节点"));
}

frappe.ui.form.on("Project", {
	refresh(frm) {
		const nodes = frm.doc.custom_project_progress_items || [];
		if (!frm.has_perm("write") || !nodes.length || nodes.some(r => r.actual_started_on || !["", "待开始"].includes(r.status || ""))) return;
		frm.add_custom_button(__("Configure Task Predecessors"), () => {
			const dialog = new frappe.ui.Dialog({title: __("Configure Task Predecessors"), fields: [
				{fieldname: "node", fieldtype: "Select", label: __("Task"), reqd: 1,
					options: nodes.map(r => ({value: r.name, label: r.subject})), onchange: () => {
						const row = nodes.find(r => r.name === dialog.get_value("node"));
						dialog.set_value("predecessors", (row?.predecessor_codes || "").split(/[,;\n]/).map(x => x.trim()).filter(Boolean));
					}},
				{fieldname: "predecessors", fieldtype: "MultiSelectList", label: __("Predecessor Tasks"), get_data: txt => {
					const selected = nodes.find(r => r.name === dialog.get_value("node"));
					return nodes.filter(r => selected && r.name !== selected.name && r.progress_category === selected.progress_category && `${r.subject} ${r.milestone_code}`.toLowerCase().includes((txt || "").toLowerCase()))
						.map(r => ({value: r.milestone_code, description: r.subject}));
				}}
			], primary_action_label: __("Save"), primary_action: async values => {
				await frappe.model.set_value("Project Progress Item", values.node, "predecessor_codes", (values.predecessors || []).join(","));
				await frm.save(); dialog.hide();
			}});
			dialog.show();
		}, __("进度"));
	}
});
