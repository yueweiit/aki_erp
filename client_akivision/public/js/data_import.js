frappe.ui.form.on("Data Import", {
	setup(frm) {
		for (const event of ["show_import_status", "show_import_log", "render_import_log", "show_import_warnings", "show_report_error_button"]) {
			const handlers = frappe.ui.form.get_event_handler_list(frm.doctype, event);
			for (const [index, handler] of handlers.entries()) {
				if (handler.aki_skip_archived_import) continue;
				const guarded = (form, ...args) => {
					if (form.doc.__onload?.sales_history !== "archived") return handler(form, ...args);
				};
				guarded.aki_skip_archived_import = true;
				handlers[index] = guarded;
				if (frm.events[event] === handler) frm.events[event] = guarded;
			}
		}
		const show_preview = frm.events.show_import_preview;
		frm.events.show_import_preview = (form, preview) => {
			if (preview?.custom_mode && JSON.parse(form.doc.template_options || "{}").aki_upsert) {
				return client_akivision.render_fixed_preview(form.get_field("import_preview").$wrapper, preview);
			}
			if ((preview?.sales_summary || preview?.sales_staging) &&
				(preview.sales_task !== form.doc.name || preview.sales_file !== form.doc.import_file)) return;
			if (preview?.sales_staging) {
				form.sales_document_preview = null;
				const wrapper = form.get_field("import_preview").$wrapper.empty();
				wrapper.siblings(".sales-document-summary").remove();
				form.remove_custom_button(__("Export Errored Rows"));
				return form.trigger("update_primary_action");
			}
			form.sales_document_preview = preview?.sales_summary ? preview : null;
			const wrapper = form.get_field("import_preview").$wrapper;
			wrapper.siblings(".sales-document-summary").remove();
			if (!preview?.sales_summary) return show_preview(form, preview);
			form.remove_custom_button(__("Export Errored Rows"));
			frappe.require("data_import_tools.bundle.js", () => {
				if (form.sales_document_preview !== preview) return;
				form.import_preview = client_akivision.make_import_preview({
					wrapper, doctype: form.doc.reference_doctype, preview_data: preview, import_log: preview.import_log, frm: form,
					events: {
						remap_column(changed) {
							const options = JSON.parse(form.doc.template_options || "{}");
							options.column_to_field_map = {...options.column_to_field_map, ...changed};
							return form.set_value("template_options", JSON.stringify(options)).then(() => form.save());
						},
					},
				});
			});
			const {blocked, eligible} = preview.sales_summary;
			const panel = $("<div>", {class: "sales-document-summary alert alert-info"}).insertBefore(wrapper);
			$("<span>", {text: client_akivision.sales_summary_text(preview)}).appendTo(panel);
			client_akivision.render_sales_checks(panel, preview, form.doc.reference_doctype, async (id) => {
				if (form.is_dirty() || form.import_in_progress || form.sales_document_preview !== preview) return;
				try {
					await frappe.call({method: "client_akivision.client_akivision.api.data_import.confirm_sales_import_review",
						args: {data_import: form.doc.name, review_revision: preview.review_revision, review_id: id}});
				} finally {
					await form.reload_doc();
				}
			});
			if (preview.sales_issue_count > preview.warnings.length) {
				$("<div>", {class: "small", text: __("Showing {0} of {1} issues. The download contains all reasons.",
					[preview.warnings.length, preview.sales_issue_count])}).appendTo(panel);
			}
			if (preview.sales_has_failed_documents) {
				$("<button>", {type: "button", class: "btn btn-default btn-xs ml-2", text: __("Download failed documents")})
					.on("click", () => form.trigger("export_errored_rows")).appendTo(panel);
			}
			if (blocked || (eligible && !preview.preview_revision)) {
				$("<button>", {type: "button", class: "btn btn-default btn-xs ml-2", text: __("Preview Again")})
					.on("click", async function () {
						if (form.is_dirty() || form.import_in_progress || form.sales_document_preview !== preview) return;
						const {name, import_file, import_type, mute_emails, submit_after_import} = form.doc;
						await frappe.call({method: "client_akivision.client_akivision.api.data_import.preview_inline_import",
							args: {data_import: name, import_file, import_type, mute_emails, submit_after_import}, btn: $(this)});
						await form.reload_doc();
					}).appendTo(panel);
			}
			form.trigger("update_primary_action");
		};
	},
	update_primary_action(frm) {
		if (frm.is_new()) {
			frm.disable_save();
			frm.page.clear_indicator?.();
			return frm.page.clear_primary_action();
		}
		const history = frm.doc.__onload?.sales_history;
		if (history && !frm.is_dirty()) {
			const label = history === "available" ? __("Archive original workbook") : __("View historical records");
			frm.page.set_primary_action(label, () => client_akivision.open_sales_history(frm)).prop("disabled", false);
			return;
		}
		if (frm.doc.__onload?.sales_staging && !frm.is_dirty()) {
			const label = frm.doc.__onload.sales_staging === "closed" ? __("View staging records") : __("Stage and edit");
			frm.page.set_primary_action(label, () => client_akivision.open_sales_staging(frm)).prop("disabled", false);
			return;
		}
		const preview = frm.sales_document_preview;
		if (frm.is_dirty() || frm.doc.status === "Success") return;
		if (!preview || preview.sales_task !== frm.doc.name || preview.sales_file !== frm.doc.import_file) {
			if (frm.doc.import_file && JSON.parse(frm.doc.template_options || "{}").sales_document_batch_v1) {
				frm.page.set_primary_action(__("Loading import file..."), () => {}).prop("disabled", true);
			}
			return;
		}
		const {eligible} = preview.sales_summary;
		frm.page.set_primary_action(__("Import {0} eligible documents", [eligible]), async () => frappe.call({
			method: "client_akivision.client_akivision.api.data_import.start_inline_import",
			args: {data_import: frm.doc.name, preview_revision: preview.preview_revision},
			btn: frm.page.btn_primary,
		}));
		frm.page.btn_primary.prop("disabled", !eligible || !preview.preview_revision || !!frm.import_in_progress);
	},
	refresh(frm) {
		const upsert = Boolean(JSON.parse(frm.doc.template_options || "{}").aki_upsert);
		if (upsert || frm.aki_was_upsert) {
			frm.toggle_display("import_type", !upsert);
			frm.set_intro(upsert ? __("Insert or Update Records") : "");
		}
		frm.aki_was_upsert = upsert;
		const history = frm.doc.__onload?.sales_history;
		const staging = frm.doc.__onload?.sales_staging;
		if (history === "archived") {
			frm.set_read_only();
			frm.disable_save();
			frm.dashboard.clear_headline();
			frm.toggle_display(["import_log_section", "import_warnings_section"], false);
			frm.page.set_indicator(__("History archived"), "green");
			frm.remove_custom_button(__("Export Errored Rows"));
			frm.trigger("update_primary_action");
		} else if (history && staging) {
			const label = staging === "closed" ? __("View staging records") : __("Stage and edit");
			frm.add_custom_button(label, () => client_akivision.open_sales_staging(frm));
		}
		if (["open", "closed"].includes(staging)) {
			for (const field of ["import_file", "import_type", "reference_doctype", "submit_after_import", "google_sheets_url"]) {
				frm.set_df_property(field, "read_only", 1);
			}
		}
		client_akivision.render_import_selector(frm);
		client_akivision.render_reference_preflight(frm);
	},
	async before_save(frm) {
		if (frm.is_new() || !frm.doc.name || frm.__checking_import_version) return;
		frm.__checking_import_version = true;
		try {
			const response = await frappe.db.get_value("Data Import", frm.doc.name, "modified");
			const current_modified = response?.message?.modified;
			if (current_modified && current_modified !== frm.doc.modified) {
				frappe.validated = false;
				await frm.reload_doc();
				frappe.show_alert({
					message: __("导入任务已更新，已刷新为最新状态。请确认后再次保存。"),
					indicator: "blue",
				});
			}
		} finally {
			frm.__checking_import_version = false;
		}
	},
});

window.client_akivision = window.client_akivision || {};
window.client_akivision.render_reference_preflight = function (frm) {
	if (frm.is_new() || frm.doc.reference_doctype !== "Customer" || !frm.doc.import_file) return;
	if (frm.__reference_preflight_button) return;
	frm.__reference_preflight_button = true;
	frm.add_custom_button(__("关联数据预检"), async () => {
		const response = await frappe.call(
			"client_akivision.client_akivision.api.data_import.preview_reference_resolution",
			{sheet_id: "customer_list", file_url: frm.doc.import_file}
		);
		const plan = response.message;
		if (!plan) return;
		const summary = plan.summary || {};
		const conflict_text = summary.conflicts || summary.choices
			? `<div class="alert alert-warning">${__("有 {0} 个关联项需要确认，请逐项选择处理方式。", [summary.choices || summary.conflicts])}</div>`
			: `<div class="alert alert-success">${__("预检通过，可以确认关联数据。")}</div>`;
		const decisions = {};
		const rows = (plan.rows || []).map((row) => {
			const references = [["contact", "联系人", row.contact], ["address", "地址", row.address], ["sales_person", "负责业务", row.sales_person]];
			const actions = references.filter(([, , item]) => item).map(([kind, label, item]) => {
				const key = `${row.item_id}:${kind}`;
				const candidates = item.candidates || [];
				decisions[key] = item.action === "create" ? "create" : item.action === "reuse" ? "reuse" : "skip";
				const options = candidates.map((candidate) => `<option value="link:${frappe.utils.escape_html(candidate.name)}">${frappe.utils.escape_html(candidate.name)}${candidate.mobile_no ? `（${frappe.utils.escape_html(candidate.mobile_no)}）` : ""}</option>`).join("");
				return `<div class="client-reference-row"><strong>${__(label)}：</strong>${frappe.utils.escape_html(item.value || "")} <select class="form-control input-sm client-reference-action" data-decision="${key}"><option value="skip">${__("暂不处理")}</option>${item.action === "create" ? `<option value="create" selected>${__("确认新建")}</option>` : ""}${item.action === "reuse" ? `<option value="reuse" selected>${__("使用现有关联")}</option>` : ""}${options}</select></div>`;
			}).join("");
			return `<tr><td>${row.row_number}</td><td>${frappe.utils.escape_html(row.customer_name || "")}</td><td>${actions || __("无需处理")}</td></tr>`;
		}).join("");
		const dialog = new frappe.ui.Dialog({
			title: __("关联数据预检"),
			fields: [{fieldname: "html", fieldtype: "HTML"}],
			primary_action_label: __("确认创建并继续"),
			primary_action: async () => {
				dialog.$wrapper.find(".client-reference-action").each((_, select) => { decisions[select.dataset.decision] = select.value; });
				if (Object.values(decisions).some((value) => value === "skip")) return frappe.msgprint(__("仍有项目选择了暂不处理，请处理后再继续。"));
				const result = await frappe.call(
					"client_akivision.client_akivision.api.data_import.confirm_reference_resolution",
					{token: plan.token, decisions: JSON.stringify(decisions), create_sales_people: 1, create_existing_customer_contacts: 1}
				);
				dialog.hide();
				frappe.msgprint(__("已处理：销售人员 {0} 个，联系人 {1} 个，地址 {2} 个。新客户行的联系人和地址将在客户导入后继续处理。", [
					(result.message || {}).sales_people?.length || 0,
					(result.message || {}).contacts?.length || 0,
					(result.message || {}).addresses?.length || 0,
				]));
			},
		});
		dialog.fields_dict.html.$wrapper.html(`
			${conflict_text}
			<div class="mb-3">${__("拟创建销售人员：{0}；联系人：{1}；地址：{2}；待客户导入后处理的行：{3}", [
				summary.sales_people_to_create || 0, summary.contacts_to_create || 0,
				summary.addresses_to_create || 0, summary.pending_customer_rows || 0
			])}</div>
			<table class="table table-bordered table-sm"><thead><tr><th>${__("行号")}</th><th>${__("客户")}</th><th>${__("关联处理")}</th></tr></thead><tbody>${rows}</tbody></table>
			${(plan.rows || []).length > 30 ? `<div class="text-muted">${__("仅显示前 30 行，完整结果已由服务端校验。")}</div>` : ""}
		`);
		dialog.show();
	});
};


window.client_akivision.render_import_selector = async function (frm) {
	const active = frm.aki_import_workspace;
	if (active?.name === frm.doc.name && frm.is_new()) return active.retry?.();
	active?.dispose();
	if (!frm.is_new()) return;

	const layout = frm.layout.wrapper;
	const panel = $("<section>", {class: "aki-transfer-workspace", "data-client-import-selector": ""}).insertBefore(layout);
	layout.addClass("aki-transfer-replaced");
	frm.page.clear_primary_action();
	const controls = $("<div>", {class: "aki-transfer-controls"}).appendTo(panel);
	const target = $("<div>").appendTo(controls);
	const module_label = $("<label>", {text: __("Module")}).appendTo(controls);
	const module = $("<select>", {class: "form-control", "data-role": "module"}).appendTo(module_label);
	const host = $("<div>").appendTo(panel);
	let version = 0;
	let selected_sheet;
	const clear = () => {
		++version;
		host.data("import-dialog")?.dispose_import();
		host.removeData("import-dialog").empty();
	};
	const workspace = frm.aki_import_workspace = {
		name: frm.doc.name,
		dispose() {
			clear();
			panel.remove();
			layout.removeClass("aki-transfer-replaced");
			delete frm.aki_import_workspace;
			$(frm.page.wrapper).off("hide.akiImportWorkspace");
		},
	};
	$(frm.page.wrapper).one("hide.akiImportWorkspace", () => workspace.dispose());
	const show_retry = (action) => {
		host.empty();
		$("<span>", {class: "text-muted mr-2", text: __("Could not load the import options.")}).appendTo(host);
		workspace.retry = () => {
			delete workspace.retry;
			host.empty();
			return action();
		};
		$("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Retry")})
			.one("click", workspace.retry).appendTo(host);
	};
	let catalog;
	try {
		({message: catalog} = await frappe.call("client_akivision.client_akivision.api.data_import.get_import_tables", {include_standard: 1}));
	} catch {
		if (frm.aki_import_workspace === workspace) show_retry(() => {
			workspace.dispose();
			return client_akivision.render_import_selector(frm);
		});
		return;
	}
	if (frm.aki_import_workspace !== workspace) return;
	const tables = catalog.filter(t => t.importable);
	module.append(new Option(__("All modules"), ""));
	for (const [key, label] of new Map(tables.map(t => [t.module_key, __(t.module_label)]))) module.append(new Option(label, key));
	const target_control = frappe.ui.form.make_control({
		parent: target, doctype: "Data Import", render_input: true,
		df: {fieldtype: "Autocomplete", fieldname: "aki_import_table", label: __("Business table"), description: __("Search by table name"), onchange: select_table},
	});
	let options = [];
	function refresh_options() {
		options = module.val() ? tables.filter(t => t.module_key === module.val()) : tables;
		target_control.set_data(options.map(t => ({
			label: __(t.table_label), value: t.sheet_id,
		})));
	}
	async function select_table() {
		const table = options.find(t => t.sheet_id === target_control.get_value());
		if (selected_sheet === table?.sheet_id) return;
		selected_sheet = table?.sheet_id;
		delete workspace.retry;
		clear();
		const current = version;
		if (!table) return;
		try {
			await frappe.model.with_doctype(table.doctype);
			if (current !== version) return;
			await client_akivision.open_inline_import({
				doctype: table.doctype, container: host, tables, sheet: table.sheet_id,
				on_lock(locked) {
					target_control.$input.prop("disabled", locked);
					module.prop("disabled", locked);
				},
				on_close() { frappe.set_route("List", "Data Import"); },
			});
		} catch {
			if (current !== version) return;
			clear();
			selected_sheet = null;
			show_retry(select_table);
		}
	}
	module.on("change", async () => {
		refresh_options();
		await target_control.set_value("");
		target_control.$input.trigger("focus");
	});
	refresh_options();
	const initial = tables.find(t => t.doctype === frm.doc.reference_doctype) || options[0];
	if (initial) await target_control.set_value(initial.sheet_id);
	else $("<p>", {class: "text-muted", text: __("No importable tables")}).appendTo(host);
};

window.client_akivision.open_import_wizard = frm => client_akivision.render_import_selector(frm);
