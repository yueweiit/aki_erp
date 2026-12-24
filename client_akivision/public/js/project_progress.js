const PROJECT_PROGRESS_REFERENCE_DOCTYPES = [
	"Sales Order", "Purchase Order", "Material Request", "BOM", "Work Order",
	"Delivery Note", "Purchase Receipt", "Sales Invoice", "Purchase Invoice", "Stock Entry",
];

frappe.ui.form.on("Project", {
	setup(frm) {
		const scroll_to_field = frm.scroll_to_field.bind(frm);
		frm.scroll_to_field = (fieldname, focus = true) => {
			const field = frm.get_field(fieldname)?.wrapper;
			const settings = field?.closest(".client-progress-settings");
			if (settings?.hidden) {
				// A folded control has no position when Frappe calculates the scroll target.
				frm.__progress_settings_open = true;
				set_progress_settings_open(settings.closest(".client-progress-panel"), true);
			}
			const found = scroll_to_field(fieldname, focus);
			if (found && settings) scroll_progress_setting(frm, field, focus);
			return found;
		};
	},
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
	custom_check_progress_conditions: refresh_progress_conditions,
	custom_progress_mode: refresh_progress_conditions,
	expected_start_date(frm) {
		return fill_missing_progress_dates(frm);
	},
	expected_end_date(frm) {
		return fill_missing_progress_dates(frm);
	},
	async before_save(frm) {
		const project = frm.doc;
		if (frm.__progress_template_loading) frappe.throw(__("Wait for the progress template to finish loading before saving."));
		if (!frm.__progress_date_fill) await fill_missing_progress_dates(frm);
		while (frm.__progress_date_fill) await frm.__progress_date_fill;
		let pending = pending_progress_assignees(frm);
		while (pending.length) {
			const results = await Promise.all(pending);
			if (results.includes(false)) {
				frappe.validated = false;
				return;
			}
			pending = pending_progress_assignees(frm);
		}
		if (frm.doc !== project) {
			frappe.validated = false;
			return;
		}
		if (frm.__progress_template_loading) frappe.throw(__("Wait for the progress template to finish loading before saving."));
		if (can_edit_progress_nodes(frm)) {
			const error = progress_weight_error(project.custom_project_progress_items);
			if (error) {
				frm.__progress_editing = true;
				frm.__progress_filling = false;
				render_progress_reference_summary(frm, false);
				frm.scroll_to_field("custom_project_progress_items", false);
				frappe.throw(error);
			}
		}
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
		// Read-only Select fields use a context-free formatter by default.
		frm.set_df_property("custom_project_stage", "formatter", format_progress_status);
		frm.set_df_property("custom_progress_health", "formatter", format_progress_status);
		frm.fields_dict.custom_project_progress_items.grid.update_docfield_property("status", "formatter", format_progress_status);
		frm.fields_dict.custom_project_progress_items.grid.update_docfield_property("progress_category", "read_only", stageLocked);
		frm.set_df_property("custom_project_progress_items", "cannot_add_rows", stageLocked);
		frm.set_df_property("custom_project_progress_items", "cannot_delete_rows", stageLocked);
		expand_progress_grid(frm);
		setup_progress_reference_query(frm);
		render_progress_reference_summary(frm);
		if (!frm.is_new() && frm.doc.docstatus === 0 && !frappe.boot?.aki_amount_protection?.enabled) {
			add_project_progress_actions(frm);
		}
		const health = frm.doc.custom_progress_health;
		const color = { 延期: "red", 关注: "orange", 已完成: "green" }[health] || "blue";
		const healthField = frm.fields_dict.custom_progress_health;
		if (healthField) {
			healthField.wrapper.dataset.progressColor = {未配置: "gray", 正常: "green"}[health] || (health ? color : "gray");
		}
		if (health && health !== "未配置") {
			frm.dashboard.add_indicator(__("流程进度 {0}% / 预期 {1}%", [
				flt(frm.doc.custom_actual_process_progress, 2), flt(frm.doc.custom_expected_progress, 2),
			]), color);
		}
		if (frm.doc.custom_project_stage) {
			const stageColor = { 待处理: "orange", 进行中: "blue", 已完成: "green", 已取消: "red", 暂停: "gray" }[frm.doc.custom_project_stage] || "gray";
			const stage = __(frm.doc.custom_project_stage, null, "Project");
			frm.page.set_indicator(stage, stageColor);
			frm.dashboard.add_indicator(__("项目阶段：{0}", [stage], "Project"), stageColor);
		}
		return restore_saved_progress_template(frm);
	},
});

function format_progress_status(value, df) {
	return frappe.utils.escape_html(__(value || "", null, df.parent));
}

function can_edit_progress_nodes(frm) {
	return frm.fields_dict?.custom_project_progress_items?.get_status() === "Write" &&
		!frm.read_only && !frappe.boot?.read_only && frm.has_perm("write") && frm.doc.docstatus === 0;
}

function progress_weight_error(rows) {
	if (!rows?.length) return;
	let total = 0;
	for (const [index, row] of rows.entries()) {
		const weight = Number(row.weight);
		if (!Number.isFinite(weight) || weight <= 0) {
			return __("The weight in row {0} must be greater than zero.", [index + 1]);
		}
		total += weight;
	}
	// Compare the total deviation at the stored Percent precision, as on the server.
	const deviation = Number((total - 100).toFixed(9));
	if (Math.abs(deviation) > 0.01) return __("The node weights must total 100%. Check the weights in Configure Nodes.");
}

function add_project_progress_actions(frm) {
	if (!frm.read_only && !frappe.boot.read_only && frm.has_perm("write")) {
		if (!["进行中", "已完成", "已取消"].includes(frm.doc.custom_project_stage)) {
			const start_button = frm.add_custom_button(__("项目开始"), () => start_project(frm));
			start_button.prependTo(frm.page.inner_toolbar);
		}
		if (frappe.model.can_read("Project Progress Template")) {
			frm.add_custom_button(__("应用进度模板"), () => apply_progress_template(frm), __("进度"));
		}
		if (frappe.model.can_create("Project Progress Template") &&
			(frappe.session.user === "Administrator" || ["System Manager", "Projects Manager"].some(role => frappe.user.has_role(role)))) {
			frm.add_custom_button(__("保存为进度模板"), () => save_progress_template(frm), __("进度"));
		}
		frm.add_custom_button(__("重新同步进度"), () => invoke_progress(frm, "recalculate_project_progress"), __("进度"));
		if (frm.doc.custom_progress_mode !== "业务完成模式") frm.add_custom_button(__("开始进度节点"), () => start_progress_step(frm), __("进度"));
		if (can_complete_project(frm)) {
			frm.add_custom_button(__("完成项目"), () => complete_project(frm), __("进度"));
		}
		if (frm.doc.custom_progress_mode !== "业务完成模式") frm.add_custom_button(__("手工更新节点"), () => update_manual_progress(frm), __("进度"));
	}
	if (frappe.boot.page_info?.["project-workbench"]) {
		frm.add_custom_button(__("项目工作台"), () => frappe.set_route("project-workbench"), __("进度"));
	}
	if (frappe.model.can_read("Project Progress Reference")) {
		frm.add_custom_button(__("查看节点关联单据"), () => {
			frappe.set_route("List", "Project Progress Reference", { project: frm.doc.name });
		}, __("进度"));
	}
}

function progress_has_started(frm) {
	return (frm.doc.custom_project_progress_items || []).some(row => row.actual_started_on || ![undefined, null, "", "待开始"].includes(row.status));
}

function restore_saved_progress_template(frm) {
	const doc = frm.doc;
	if (frm.__progress_template_checked_doc === doc) return;
	frm.__progress_template_checked_doc = doc;
	if (
		frm.is_new() || frm.is_dirty() || frm.read_only || frappe.boot?.read_only ||
		frappe.boot?.aki_amount_protection?.enabled || !frappe.model.can_read("Project Progress Template") ||
		doc.docstatus !== 0 || ["Completed", "Cancelled"].includes(doc.status) ||
		(doc.custom_project_stage && doc.custom_project_stage !== "待处理") ||
		!doc.custom_progress_template || doc.custom_project_progress_items?.length || !frm.has_perm("write")
	) return;
	return load_progress_template(frm, {restoreSavedTemplate: true}).catch(error => {
		console.error("Unable to load the saved project progress template", error);
	});
}

function progress_template_plan(doc, preserveProjectSettings = false) {
	const plan = {expected_start_date: doc.expected_start_date, expected_end_date: doc.expected_end_date};
	if (preserveProjectSettings && doc.custom_progress_mode === "业务完成模式") {
		plan.project_sequence_mode = doc.custom_progress_sequence_mode || "Sequential Nodes";
	}
	return plan;
}

function same_progress_template_plan(left, right) {
	return left.expected_start_date === right.expected_start_date && left.expected_end_date === right.expected_end_date &&
		left.project_sequence_mode === right.project_sequence_mode;
}

async function progress_template_preview(frm, template, plan = progress_template_plan(frm.doc)) {
	const {message} = await frappe.call({
		method: "client_akivision.utils.project_progress.get_progress_template_preview",
		args: {template, project: frm.is_new() ? null : frm.doc.name, ...plan},
	});
	return message;
}

async function load_progress_template(frm, {restoreSavedTemplate = false} = {}) {
	const doc = frm.doc;
	const template = doc.custom_progress_template || "";
	const previous = restoreSavedTemplate ? template : frm.__progress_template || "";
	const preserveProjectSettings = restoreSavedTemplate || (template === previous && !!template && !doc.custom_project_progress_items?.length);
	const request = frm.__progress_template_request = (frm.__progress_template_request || 0) + 1;
	frm.__progress_template_loading = false;
	invalidate_progress_date_fill(frm);
	if (!preserveProjectSettings && template === previous) return;
	const current = () => frm.doc === doc && frm.__progress_template_request === request && (doc.custom_progress_template || "") === template;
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
	if ((frm.doc.custom_project_progress_items || []).some(row => row.reference_name || frm.__progress_references?.get(row.name)?.references.length)) {
		restore();
		frappe.msgprint(__("This project has linked documents. Use Apply Progress Template to preserve linked nodes."));
		return;
	}
	frm.__progress_template_loading = true;
	try {
		let preview, confirmedReplacement = false;
		const get_plan = () => progress_template_plan(doc, preserveProjectSettings);
		while (true) {
			const plan = get_plan();
			try {
				preview = await progress_template_preview(frm, template, plan);
			} catch (error) {
				if (current() && !same_progress_template_plan(plan, get_plan())) continue;
				throw error;
			}
			if (!current() || (preserveProjectSettings && doc.custom_project_progress_items?.length)) return;
			if (!same_progress_template_plan(plan, get_plan())) continue;
			if (preview.sequence_error) {
				restore();
				frappe.msgprint(__("Review the project sequencing or select a compatible template. {0}", [preview.sequence_error]));
				return;
			}
			if (doc.custom_progress_mode !== "业务完成模式" && (preview.sequence_mode === "Parallel Within Stage" || !preview.check_completion_conditions)) {
				restore();
				frappe.msgprint(__("This template requires Business Completion Mode. Switch the project progress mode before applying it."));
				return;
			}
			const currentChecks = doc.custom_check_progress_conditions == null ? 1 : cint(doc.custom_check_progress_conditions);
			if (!preserveProjectSettings && currentChecks !== preview.check_completion_conditions && preview.can_change_completion_conditions === false) {
				restore();
				frappe.msgprint(__("Only project managers can change completion condition checks."));
				return;
			}
			if (doc.custom_project_progress_items?.length && !confirmedReplacement) {
				confirmedReplacement = await new Promise(resolve => frappe.confirm(
					__("Replace the current unstarted nodes with all nodes from this template? Unsaved node details will be replaced."),
					() => resolve(true), () => resolve(false)));
				if (!current()) return;
				if (!confirmedReplacement) { restore(); return; }
				if (!same_progress_template_plan(plan, get_plan())) continue;
			}
			break;
		}
		frm.clear_table("custom_project_progress_items");
		for (const source of preview.items) frm.add_child("custom_project_progress_items", source);
		if (!preserveProjectSettings) {
			await frm.set_value({custom_progress_sequence_mode: preview.sequence_mode,
				custom_check_progress_conditions: preview.check_completion_conditions});
		}
		if (!current()) return;
		frm.__progress_template = template;
		frm.__progress_template_prefilled = true;
		frm.__progress_stage_filter = undefined;
		frm.__progress_expanded = new Set();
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

function progress_checks_enabled(doc) {
	return doc.custom_progress_mode !== "业务完成模式" || doc.custom_check_progress_conditions == null ||
		!!cint(doc.custom_check_progress_conditions);
}

function progress_manual_hint() {
	return `<div class="client-progress-manual text-muted">${frappe.utils.escape_html(__("Manual completion; business condition checks are disabled."))}</div>`;
}

function progress_business_summary(summary) {
	if (!summary) return "";
	const escape = frappe.utils.escape_html;
	return `<div class="client-progress-business text-muted"><span class="sr-only">${escape(__("Progress Details"))} </span>${escape(summary)}</div>`;
}

function refresh_progress_conditions(frm) {
	if (frm.__progress_stage_project !== frm.doc.name || frm.__progress_template_loading) return;
	// The toggle only changes explanatory text. Keep the live Link and date controls.
	const wrapper = frm.wrapper.querySelector(".client-progress-reference-summary");
	if (!wrapper?.querySelector("table") || !frm.doc.custom_project_progress_items?.length) return;
	const enabled = progress_checks_enabled(frm.doc);
	wrapper.querySelector(".client-progress-manual")?.remove();
	if (!enabled) wrapper.querySelector("table").insertAdjacentHTML("beforebegin", progress_manual_hint());
	for (const text of wrapper.querySelectorAll(".client-progress-link-summary")) text.hidden = !enabled;
	for (const tr of wrapper.querySelectorAll("[data-progress-row]")) {
		const subject = tr.querySelector('[data-column="subject"]');
		subject.querySelector(".client-progress-business")?.remove();
		const latest = frm.__progress_references?.get(tr.dataset.progressName);
		if (enabled && latest) subject.insertAdjacentHTML("beforeend", progress_business_summary(latest.progress_summary));
	}
}

// Keep the native controls (including permissions, dependencies and help) mounted
// outside the table, which is rebuilt when a user switches stage or edit mode.
function setup_progress_panel(frm, summary) {
	const panel = document.createElement("div");
	panel.className = "client-progress-panel";
	panel.innerHTML = `
		<div class="client-progress-heading">
			<span class="client-progress-pending text-muted">${frappe.utils.escape_html(__("Save the project to update progress."))}</span>
			<button type="button" class="btn btn-default btn-xs" data-progress-settings
				aria-controls="client-progress-settings">${frappe.utils.escape_html(__("Progress Settings"))}</button>
		</div>
		<div class="client-progress-stats"></div>
		<div id="client-progress-settings" class="client-progress-settings"></div>`;
	summary.before(panel);
	const heading = panel.querySelector(".client-progress-heading");
	const button = panel.querySelector("[data-progress-settings]");
	const stats = panel.querySelector(".client-progress-stats");
	const settings = panel.querySelector(".client-progress-settings");
	const group = (parent, names) => {
		for (const name of names) {
			const control = frm.fields_dict[name]?.wrapper;
			if (control && control.closest(".form-section") === summary.closest(".form-section")) parent.append(control);
		}
	};
	group(heading, ["custom_project_stage", "custom_progress_health", "custom_progress_last_synced_on"]);
	heading.append(heading.querySelector(".client-progress-pending"), button);
	group(stats, ["custom_actual_process_progress", "custom_expected_progress", "custom_progress_variance",
		"custom_current_progress_step", "custom_current_progress_duration"]);
	group(settings, ["custom_progress_template", "custom_progress_mode", "custom_progress_sequence_mode",
		"custom_check_progress_conditions", "collect_progress", "holiday_list", "frequency", "from_time", "to_time",
		"first_email", "second_email", "daily_time_to_send", "day_to_send", "weekly_time_to_send", "subject", "message"]);
	button.addEventListener("click", () => {
		frm.__progress_settings_open = settings.hidden;
		update_progress_panel(frm, summary);
	});
	// Frappe highlights a missing mandatory field even if it is in a folded group.
	new MutationObserver(() => {
		if (settings.hidden && settings.querySelector('.frappe-control:not(.hide-control):is(.has-error, .highlight), [aria-invalid="true"]')) {
			frm.__progress_settings_open = true;
			update_progress_panel(frm, summary);
		}
	}).observe(settings, {subtree: true, attributes: true, attributeFilter: ["class", "aria-invalid"]});
	return panel;
}

function update_progress_panel(frm, summary) {
	const panel = summary.parentElement.querySelector(".client-progress-panel") || setup_progress_panel(frm, summary);
	const empty = !frm.doc.custom_project_progress_items?.length;
	const open = frm.__progress_settings_open ?? empty;
	panel.classList.toggle("is-empty", empty);
	panel.classList.toggle("is-pending", !empty && (frm.is_new() || !!frm.__progress_template_prefilled));
	set_progress_settings_open(panel, open);
	const actual = Math.max(0, Math.min(100, flt(frm.doc.custom_actual_process_progress)));
	panel.style.setProperty("--progress-actual", actual + "%");
}

function set_progress_settings_open(panel, open) {
	panel.querySelector(".client-progress-settings").hidden = !open;
	panel.querySelector("[data-progress-settings]").setAttribute("aria-expanded", String(open));
}

function scroll_progress_setting(frm, field, focus) {
	const doc = frm.doc;
	const center = () => {
		if (frm === window.cur_frm && frm.doc === doc && !frappe.flags.disable_auto_scroll &&
			field.getClientRects().length) field.scrollIntoView({block: "center", inline: "nearest", behavior: "instant"});
	};
	// Scroll the inner Desk container and keep the target after the dialog restores focus.
	center();
	if (!focus) {
		queueMicrotask(() => {
			// Frappe marks the message as open before Bootstrap attaches it to the DOM.
			const dialog = frappe.msg_dialog;
			if (dialog?.is_visible) dialog.$wrapper.one("hidden.bs.modal", () => requestAnimationFrame(center));
		});
	}
}

function sync_progress_view(frm) {
	// Frappe replaces the temporary name on first save. Keep this project's
	// chosen stage and settings, but never carry either into a different project.
	const previous = frm.__progress_stage_project;
	const changedProject = previous !== frm.doc.name && frappe.model.new_names?.[previous] !== frm.doc.name;
	frm.__progress_stage_project = frm.doc.name;
	if (changedProject) {
		frm.__progress_settings_open = undefined;
		frm.__progress_filling = false;
		frm.__progress_editing = false;
	}
	if (changedProject || frm.__progress_stage_template !== frm.doc.custom_progress_template) {
		frm.__progress_stage_template = frm.doc.custom_progress_template;
		frm.__progress_stage_filter = undefined;
		frm.__progress_expanded = new Set();
	}
}

function render_progress_reference_summary(frm, fetchReferences = true) {
	// A Link validates on blur, just before the click that replaces the inputs.
	const pending = pending_progress_assignees(frm);
	if (pending.length) {
		const doc = frm.doc;
		return Promise.all(pending).then(() => {
			if (frm.doc === doc) return render_progress_reference_summary(frm, fetchReferences);
		});
	}
	const wrapper = get_progress_reference_summary_wrapper(frm);
	if (!wrapper) return;
	sync_progress_view(frm);
	update_progress_panel(frm, wrapper);
	// Only show documents from the permission-filtered response for this refresh.
	if (fetchReferences || frappe.boot?.aki_amount_protection?.enabled) frm.__progress_references = new Map();
	const rows = progress_view_rows(frm);
	const canWrite = can_edit_progress_nodes(frm);
	const filling = canWrite && !!frm.__progress_filling;
	const editing = canWrite && !!frm.__progress_editing;
	const checksEnabled = progress_checks_enabled(frm.doc);
	for (const control of frm.__progress_detail_controls || []) control.datepicker?.destroy();
	frm.__progress_detail_controls = [];
	wrapper.innerHTML = build_progress_reference_summary_html(rows, checksEnabled, filling, canWrite,
		frm.__progress_stage_filter, editing, frm.__progress_expanded);
	const field = frm.fields_dict.custom_project_progress_items;
	field.wrapper.style.display = editing ? "" : "none";
	if (filling) bind_progress_detail_controls(frm, wrapper);
	bind_progress_navigation(frm, wrapper);
	wrapper.querySelectorAll("[data-progress-stage], [data-progress-all-stages]").forEach(button => {
		button.addEventListener("click", async () => {
			if (button.getAttribute("aria-pressed") === "true") return;
			frm.__progress_stage_filter = button.dataset.progressStage ?? null;
			await render_progress_reference_summary(frm, false);
			wrapper.querySelector(".client-progress-stages [aria-pressed='true']")?.focus({preventScroll: true});
		});
	});
	wrapper.querySelector("[data-fill-progress]")?.addEventListener("click", () => {
		frm.__progress_filling = !frm.__progress_filling;
		frm.__progress_editing = false;
		render_progress_reference_summary(frm, false);
	});
	wrapper.querySelector("[data-edit-progress]")?.addEventListener("click", async () => {
		frm.__progress_editing = !frm.__progress_editing;
		frm.__progress_filling = false;
		await render_progress_reference_summary(frm, false);
		if (frm.__progress_editing) field.wrapper.scrollIntoView({block: "nearest", behavior: "smooth"});
	});
	if (frm.is_new() || !fetchReferences || frappe.boot?.aki_amount_protection?.enabled) return;
	const project = frm.doc;
	const request = frm.__progress_reference_request = (frm.__progress_reference_request || 0) + 1;
	frappe.call({
		method: "client_akivision.utils.project_progress.get_project_progress_reference_summary",
		args: {project: project.name},
		callback(response) {
			if (frm.doc !== project || frm.__progress_reference_request !== request || frappe.boot?.aki_amount_protection?.enabled) return;
			frm.__progress_references = new Map((response.message || []).map(row => [row.name, progress_reference_state(row)]));
			for (const name of frm.__progress_expanded) {
				if (!frm.__progress_references.get(name)?.references.length) frm.__progress_expanded.delete(name);
			}
			// Follow the latest execution state only in automatic view mode.
			// In fill mode, keep the live inputs until the user finishes filling.
			const active = wrapper.querySelector(".client-progress-stages [aria-pressed='true']");
			if (frm.__progress_stage_filter === undefined && !frm.__progress_filling && active &&
				(active.dataset.progressStage ?? null) !== first_incomplete_progress_stage(progress_view_rows(frm))) {
				return render_progress_reference_summary(frm, false);
			}
			// Requests can finish after a stage switch or while a field is being edited.
			const enabled = progress_checks_enabled(project);
			for (const tr of wrapper.querySelectorAll("[data-progress-row]")) {
				const index = Number(tr.dataset.progressRow);
				const row = project.custom_project_progress_items[index];
				const latest = frm.__progress_references.get(tr.dataset.progressName);
				if (!latest || row?.name !== tr.dataset.progressName) continue;
				tr.querySelector('[data-column="status"]').textContent = progress_node_status(latest);
				for (const key of ["actual_started_on", "actual_completed_on"]) {
					if (key in latest) tr.querySelector(`[data-column="${key}"]`).textContent = format_project_completion_time(latest[key]);
				}
				const open = frm.__progress_expanded.has(row.name);
				const subject = tr.querySelector('[data-column="subject"]');
				subject.innerHTML = progress_subject_html({...row, ...latest}, index, enabled, open);
				if (tr.nextElementSibling?.classList.contains("client-progress-detail")) tr.nextElementSibling.remove();
				if (latest.references.length) tr.insertAdjacentHTML("afterend",
					progress_detail_html(latest.references, index, open, tr.cells.length, enabled));
			}
		},
	});
}

function progress_view_rows(frm) {
	return (frm.doc.custom_project_progress_items || []).map(row => ({
		...row, references: [], progress_summary: "", ...frm.__progress_references?.get(row.name),
	}));
}

function progress_reference_state(row) {
	const state = {references: row.references || [], status: row.status, progress_summary: row.progress_summary};
	// An older response can omit the start time. An explicit null clears an old timestamp.
	for (const key of ["actual_started_on", "actual_completed_on"]) {
		if (row[key] !== undefined) state[key] = row[key];
	}
	return state;
}

function bind_progress_navigation(frm, wrapper) {
	const head = wrapper.querySelector("thead");
	const pageHead = frm.wrapper.querySelector(".page-head");
	const tabs = frm.wrapper.querySelector(".form-tabs-list");
	// Allow for a wrapped Desk toolbar and translated headings in the shared page scroller.
	frm.__progress_head_observer?.disconnect();
	if (!head) return;
	frm.__progress_head_observer = new ResizeObserver(() => {
		const pageBottom = pageHead ? (parseFloat(getComputedStyle(pageHead).top) || 0) + pageHead.offsetHeight : 0;
		// Frappe applies the sticky tab offset only after the first page scroll.
		const tabStyle = tabs && getComputedStyle(tabs);
		const tabTop = parseFloat(tabStyle?.top) || parseFloat(tabStyle?.getPropertyValue("--navbar-height")) || 0;
		const tabBottom = tabStyle?.position === "sticky" ? tabTop + tabs.offsetHeight : 0;
		wrapper.style.setProperty("--progress-top", Math.max(pageBottom, tabBottom) + "px");
		wrapper.style.setProperty("--progress-head", head.offsetHeight + "px");
	});
	if (pageHead) frm.__progress_head_observer.observe(pageHead);
	if (tabs) frm.__progress_head_observer.observe(tabs);
	frm.__progress_head_observer.observe(head);
	wrapper.querySelector("tbody").addEventListener("focusin", ({target}) => {
		if (target.getBoundingClientRect().top < head.getBoundingClientRect().bottom) {
			target.scrollIntoView({block: "start"});
		}
	});
	// Permission-filtered links may arrive after the editable cells are already in use.
	wrapper.querySelector("tbody").addEventListener("click", ({target}) => {
		const button = target.closest("[data-progress-toggle]");
		if (!button) return;
		const detail = button.closest("tr").nextElementSibling;
		detail.hidden = !detail.hidden;
		button.setAttribute("aria-expanded", String(!detail.hidden));
		if (detail.hidden) frm.__progress_expanded.delete(button.dataset.progressToggle);
		else frm.__progress_expanded.add(button.dataset.progressToggle);
	});
	wrapper.querySelector("[data-progress-jump]")?.addEventListener("change", ({target}) => {
		if (!target.value) return;
		const group = wrapper.querySelector(`[data-progress-group="${Number(target.value)}"]`);
		target.value = "";
		group.focus({preventScroll: true});
		group.scrollIntoView({block: "start"});
	});
}

function pending_progress_assignees(frm) {
	return (frm.__progress_detail_controls || [])
		.filter(control => control.__progress_change && frm.doc.custom_project_progress_items?.includes(control.doc))
		.map(control => control.__progress_change.done);
}

function track_progress_assignee(frm, control) {
	const project = frm.doc;
	const validate = control.validate_and_set_in_model.bind(control);
	const write = control.set_model_value.bind(control);
	const current = change => control.__progress_change === change && frm.doc === project &&
		project.custom_project_progress_items?.includes(control.doc);
	let running;
	// Keep Frappe's Link validation and model events. Only the latest input may
	// commit, even when a second change arrives while the first is validating.
	control.set_model_value = value => {
		if (!current(running)) return;
		// An unrecognized Link returns no name. Preserve the previous assignee
		// unless the user explicitly cleared the field.
		if (running?.value && !value) {
			running.invalid = true;
			return;
		}
		return write(value);
	};
	control.validate_and_set_in_model = (value, ...args) => {
		const previous = control.__progress_change;
		if (previous && previous.value === value) return previous.done;
		const change = {value};
		control.__progress_change = change;
		// ControlLink ignores a second edit during its own change event. Serialize
		// this input only, skipping superseded edits and removed template rows.
		change.done = Promise.resolve(previous?.done).then(async () => {
			try {
				if (!current(change)) return;
				running = change;
				await validate(value, ...args);
				if (current(change) && change.invalid) {
					control.set_input(control.get_model_value());
					frappe.msgprint(__("Select a valid system user for the node assignee."));
					return false;
				}
			} catch (error) {
				control.inside_change_event = false;
				if (!current(change)) return;
				control.set_input(control.get_model_value());
				console.error("Project assignee validation failed", error);
				frappe.msgprint(__("Could not verify the node assignee. Please select the user again."));
				return false;
			} finally {
				running = undefined;
				if (control.__progress_change === change) delete control.__progress_change;
			}
		});
		return change.done;
	};
}

function bind_progress_detail_controls(frm, wrapper) {
	for (const parent of wrapper.querySelectorAll("[data-progress-field]")) {
		const row = frm.doc.custom_project_progress_items[Number(parent.dataset.progressIndex)];
		const fieldname = parent.dataset.progressField;
		const df = frappe.meta.get_docfield("Project Progress Item", fieldname, frm.doc.name);
		const label = __(df.label, null, row.doctype);
		const control = frappe.ui.form.make_control({
			parent, frm, doctype: row.doctype, docname: row.name, doc: row,
			df: {...df, label}, only_input: true, render_input: true,
		});
		if (fieldname === "responsible_user") {
			control.get_query = () => ({filters: {enabled: 1, user_type: "System User"}});
			track_progress_assignee(frm, control);
			control.$input?.on("awesomplete-open", () => {
				control.awesomplete?.ul.scrollIntoView({block: "nearest", inline: "nearest"});
			});
		}
		if (fieldname === "remarks") control.$input?.[0]?.style.removeProperty("height");
		control.$input?.attr("aria-label", `${label}: ${row.subject}`);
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

function progress_subject_html(row, index, checksEnabled, open) {
	const escape = frappe.utils.escape_html;
	const subject = escape(row.subject || "—");
	const count = row.references?.length;
	const label = escape(__("Linked Documents"));
	const title = count ? `<button type="button" class="client-progress-subject" data-progress-toggle="${escape(row.name)}"
		aria-expanded="${open}" aria-controls="client-progress-details-${index}" title="${label}">
		<span>${subject}</span>
		<span class="client-progress-badge"><span class="sr-only">${label} </span>${count}</span>
	</button>` : `<span class="client-progress-subject">${subject}</span>`;
	return title + (checksEnabled ? progress_business_summary(row.progress_summary) : "");
}

function progress_detail_html(links, index, open, columnCount, checksEnabled) {
	if (!links?.length) return "";
	const escape = frappe.utils.escape_html;
	const anchors = links.map(({reference_doctype, reference_name, doctype_label, progress_summary}) => {
		const url = frappe.utils.get_form_link(reference_doctype, reference_name);
		const link = `<a href="${escape(url)}">${escape(doctype_label || reference_doctype)} ${escape(reference_name)}</a>`;
		const summary = links.length > 1 && progress_summary
			? `<span class="client-progress-link-summary text-muted"${checksEnabled ? "" : " hidden"}>${escape(progress_summary)}</span>` : "";
		return `<div>${link}${summary}</div>`;
	}).join("");
	return `<tr class="client-progress-detail" id="client-progress-details-${index}" ${open ? "" : "hidden"}>
		<td colspan="${columnCount}"><dl>
			<dt>${escape(__("Linked Documents"))}</dt><dd class="client-progress-links">${anchors}</dd>
		</dl></td>
	</tr>`;
}

function progress_node_status(row) {
	return __(row.status || "待开始", null, "Project Progress Item");
}

function first_incomplete_progress_stage(rows) {
	const current = rows.find(row => row.status !== "已完成");
	return current ? current.progress_category || "" : null;
}

function build_progress_reference_summary_html(rows, checksEnabled = true, filling = false, canWrite = false, selectedStage, editing = false, expanded = new Set()) {
	const escape = frappe.utils.escape_html;
	const text = value => escape(String(value || "—"));
	const date = value => value ? escape(frappe.datetime.str_to_user(String(value).slice(0, 10))) : "—";
	const stages = new Map();
	const indexedRows = rows.map((row, index) => {
		const stage = row.progress_category || "";
		if (!stages.has(stage)) stages.set(stage, {first: index, count: 0});
		stages.get(stage).count++;
		return {row, index, stage};
	});
	const activeStage = selectedStage === null || stages.has(selectedStage)
		? selectedStage : first_incomplete_progress_stage(rows);
	const visibleRows = activeStage === null ? indexedRows : indexedRows.filter(({stage}) => stage === activeStage);
	const stageLabel = stage => escape(stage ? __(stage) : __("No Stage"));
	const toolbar = `
		<div class="client-progress-toolbar">
			<strong>${escape(__("项目节点进度"))}</strong>
			${stages.size === 1 ? `<span>${stageLabel(stages.keys().next().value)} (${rows.length})</span>` : ""}
			${canWrite ? `
				${rows.length ? `<button type="button" class="btn btn-default btn-xs" data-fill-progress>${filling ? __("Finish Filling") : __("Fill Node Details")}</button>` : ""}
				<button type="button" class="btn btn-default btn-xs" data-edit-progress aria-expanded="${editing}">${editing ? __("Close Node Configuration") : __("Configure Nodes")}</button>
			` : ""}
		</div>`;
	if (editing && canWrite) return toolbar;
	if (!rows.length) {
		const hint = canWrite ? __("Select a progress template to load all stages and nodes, or add custom nodes in the node editor.")
			: __("No progress nodes configured.");
		return toolbar + `<div class="client-progress-empty text-muted">${escape(hint)}</div>`;
	}
	const stageButton = (stage, label, count) => `
		<button type="button" class="btn btn-xs ${stage === activeStage ? "btn-primary" : "btn-default"}"
			${stage === null ? "data-progress-all-stages" : `data-progress-stage="${escape(stage)}"`}
			aria-pressed="${stage === activeStage}">${label} (${count})</button>`;
	const navigation = stages.size > 1 ? `
		<div class="client-progress-stages" role="group" aria-label="${escape(__("Business Stage"))}">
			${[...stages].map(([stage, {count}]) => stageButton(stage, stageLabel(stage), count)).join("")}
			${stageButton(null, escape(__("All Stages")), rows.length)}
		</div>` : "";
	const showGroups = activeStage === null && stages.size > 1;
	const columns = {
		subject: __("节点名称", null, "Project Progress Item"),
		responsible_user: __("负责人", null, "Project Progress Item"),
		expected_start_date: __("Planned Start"), expected_end_date: __("Planned Finish"),
		actual_started_on: __("Actual Start Time"), actual_completed_on: __("Actual Completion Time"),
		status: __("状态", null, "Project Progress Item"),
		remarks: __("备注", null, "Project Progress Item"),
	};
	const columnCount = Object.keys(columns).length;
	const editable = new Set(["responsible_user", "expected_start_date", "expected_end_date", "remarks"]);
	const jump = showGroups ? `
		<tr><th colspan="${columnCount}" class="client-progress-jump">
			<select data-progress-jump aria-label="${escape(__("Jump to Stage"))}">
				<option value="">${escape(__("Jump to Stage"))}</option>
				${[...stages].map(([stage, {first}]) => `<option value="${first}">${stageLabel(stage)}</option>`).join("")}
			</select>
		</th></tr>` : "";
	const body = visibleRows.map(({row, index, stage}, visibleIndex) => {
		const open = expanded.has(row.name);
		const group = showGroups && visibleRows[visibleIndex - 1]?.stage !== stage ? `
			<tr class="client-progress-group"><th colspan="${columnCount}" tabindex="-1" data-progress-group="${index}">${stageLabel(stage)}</th></tr>` : "";
		const cell = (fieldname, value) => {
			const content = filling && canWrite && editable.has(fieldname)
				? `<div class="client-progress-input" data-progress-index="${index}" data-progress-field="${fieldname}"></div>`
				: value;
			return `<td data-column="${fieldname}" data-label="${escape(columns[fieldname])}">${content}</td>`;
		};
		return `${group}
			<tr data-progress-row="${index}" data-progress-name="${escape(row.name || "")}">
				<td data-column="subject">${progress_subject_html(row, index, checksEnabled, open)}</td>
				${cell("responsible_user", text(row.responsible_user))}
				${cell("expected_start_date", date(row.expected_start_date))}
				${cell("expected_end_date", date(row.expected_end_date))}
				${cell("actual_started_on", escape(format_project_completion_time(row.actual_started_on)))}
				${cell("actual_completed_on", escape(format_project_completion_time(row.actual_completed_on)))}
				${cell("status", text(progress_node_status(row)))}
				${cell("remarks", text(row.remarks))}
			</tr>
			${progress_detail_html(row.references, index, open, columnCount, checksEnabled)}`;
	}).join("");
	return `${toolbar}
		${navigation}
		${checksEnabled ? "" : progress_manual_hint()}
		<table class="client-project-progress-overview" aria-label="${escape(__("项目节点进度"))}">
			<colgroup>${Object.keys(columns).map(key => `<col data-column="${key}">`).join("")}</colgroup>
			<thead>${jump}<tr class="client-progress-headings">
				${Object.values(columns).map(label => `<th scope="col">${escape(label)}</th>`).join("")}
			</tr></thead>
			<tbody>${body}</tbody>
		</table>`;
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
	const project = frm.doc;
	return frappe.call({
		method: `client_akivision.utils.project_progress.${method}`,
		args: { project: project.name, ...args }, freeze: true,
		callback: () => {
			if (frm.doc !== project) return;
			// Replacing a subset from the same template also changes the initial stage.
			if (method === "apply_progress_template" && args.mode === "replace_unlinked") {
				frm.__progress_stage_filter = undefined;
				frm.__progress_expanded = new Set();
			}
			return frm.reload_doc();
		},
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
		{fieldname: "responsible_user", fieldtype: "Link", options: "User", label: __("Initial Assignee (adjust each node after applying)"), get_query: () => ({filters: {enabled: 1, user_type: "System User"}})},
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
