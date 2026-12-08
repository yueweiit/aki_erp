(() => {
	const api = "client_akivision.client_akivision.api.data_import.";
	let active_dialog = null;

	const call = (method, args) => frappe.call({method: `${api}${method}`, args});

	const require_import_bundle = () =>
		new Promise((resolve) => frappe.require("data_import_tools.bundle.js", resolve));

	const format_status = (status) =>
		({
			Pending: __("等待导入"),
			Success: __("导入完成"),
			"Partial Success": __("部分成功"),
			Error: __("导入失败"),
			"Timed Out": __("导入超时"),
		}[status] || status);

	const set_status = (dialog, message, indicator = "blue") => {
		const wrapper = dialog.fields_dict.status_html?.$wrapper;
		if (!wrapper) return;
		wrapper.html(`<div class="alert alert-${indicator} client-inline-import-status">${message}</div>`);
	};

	const message_html = (message) => frappe.utils.escape_html(frappe.utils.unescape_html(
		String(message || "").replace(/<\/?(?:strong|b|em|i|code)>/gi, "")
	));

	const preview_error_message = (error, fallback = __("The import preview could not be generated. Check the error log or upload the file again.")) => {
		const messages = error?.responseJSON?._server_messages;
		try {
			for (const entry of JSON.parse(messages || "[]")) {
				let msg = entry;
				if (typeof entry === "string") {
					try {
						msg = JSON.parse(entry);
					} catch {
						// Frappe also accepts plain strings as server messages.
					}
				}
				if (typeof msg === "string" && msg.trim()) return msg;
				if (typeof msg?.message === "string" && msg.message.trim()) return msg.message;
			}
		} catch {
			// Keep the framework's error report available for unexpected failures.
		}
		return fallback;
	};

	const warning_items = (warnings) => warnings.map((warning) => (
		`<li data-col="${Number(warning.col) || ""}">${message_html(warning.message || __("The import file has a problem."))}</li>`
	));

	const set_primary_enabled = (dialog, enabled) => {
		dialog.get_primary_btn().toggleClass("disabled", !enabled).prop("disabled", !enabled);
	};

	const show_preview_error = (dialog, state, request_id, error) => {
		if (request_id !== state.request_id) return;
		state.has_blocking_warnings = true;
		set_primary_enabled(dialog, false);
		set_status(dialog, message_html(preview_error_message(error)), "danger");
	};

	const get_values = (dialog) => {
		const values = dialog.get_values() || {};
		return {
			import_type: values.import_type || "Insert New Records",
			mute_emails: values.mute_emails ? 1 : 0,
			submit_after_import: values.submit_after_import ? 1 : 0,
			import_mode: values.import_mode || "standard",
			company: values.flat_company || "",
			quantity: values.flat_quantity || 1,
			is_default: values.flat_is_default ? 1 : 0,
		};
	};

	const set_options_locked = (dialog, locked, doctype) => {
		// 物料三列表支持在预览后切换新增、更新或新增并更新；其他参数仍锁定。
		const fields = ["import_mode", "flat_company", "flat_quantity", "flat_is_default", "mute_emails", "submit_after_import"];
		if (doctype !== "Item") fields.push("import_type");
		fields.forEach((fieldname) => {
			const field = dialog.fields_dict[fieldname];
			if (!field) return;
			field.df.read_only = locked ? 1 : 0;
			field.refresh?.();
		});
	};

	const selected_template_fields = (dialog) => {
		const selected = {};
		dialog.fields_dict.template_fields_html?.$wrapper
			.find("input[data-fieldname]:checked")
			.each((_, input) => {
				selected[input.dataset.group] = selected[input.dataset.group] || [];
				selected[input.dataset.group].push(input.dataset.fieldname);
			});
		return selected;
	};

	const bind_template_field_hints = (dialog) => {
		const $modal = dialog.$wrapper;
		const modal = $modal[0];
		const option_selector = ".client-inline-template-option";
		const description_selector = "[data-template-field-description]";
		const described_option_selector = `${option_selector}:has(${description_selector})`;
		let active_option = null;
		let active_tooltip = null;
		let hovered_option = null;
		let focused_option = null;
		let show_frame = 0;
		let hover_timer = 0;

		const close_tooltip = () => {
			window.clearTimeout(hover_timer);
			if (!active_option) return;
			if (show_frame) {
				window.cancelAnimationFrame(show_frame);
				show_frame = 0;
			} else {
				$(active_option).tooltip("hide").tooltip("dispose");
			}
			active_option = null;
			active_tooltip = null;
		};

		const hide = () => {
			hovered_option = null;
			focused_option = null;
			close_tooltip();
		};

		const show = (option) => {
			if (active_option === option) {
				window.clearTimeout(hover_timer);
				return;
			}
			close_tooltip();
			const hint = option?.querySelector(description_selector)?.textContent;
			if (!hint) return;

			active_option = option;
			// Let the browser scroll a newly focused field into view before positioning the tooltip.
			show_frame = window.requestAnimationFrame(() => {
				show_frame = 0;
				$(option).tooltip({
					title: hint,
					placement: "top",
					boundary: "viewport",
					container: document.body,
					trigger: "manual",
					animation: false,
					customClass: "client-inline-template-tooltip",
				}).tooltip("show");
				active_tooltip = document.getElementById(option.getAttribute("aria-describedby"));
				$(active_tooltip).on("pointerleave", schedule_hover_update);
			});
		};

		const schedule_hover_update = () => {
			window.clearTimeout(hover_timer);
			// Allow the pointer to cross from the option to the tooltip mounted outside the field list.
			hover_timer = window.setTimeout(() => {
				if (!active_tooltip?.matches(":hover")) show(hovered_option || focused_option);
			}, 150);
		};

		$modal
			// A layout change can uncover an option under a stationary pointer after Escape.
			.on("pointermove.inlineTemplateHint", described_option_selector, function (event) {
				if (hovered_option === this || event.originalEvent?.pointerType === "touch") return;
				hovered_option = this;
				if (active_option && active_option !== this) schedule_hover_update();
				else show(this);
			})
			.on("pointerleave.inlineTemplateHint", described_option_selector, function () {
				if (hovered_option !== this) return;
				hovered_option = null;
				schedule_hover_update();
			})
			.on("focusin.inlineTemplateHint", described_option_selector, function (event) {
				if (!event.target.matches(":focus-visible")) return;
				focused_option = this;
				show(this);
			})
			.on("focusout.inlineTemplateHint", described_option_selector, function (event) {
				if (focused_option !== this || this.contains(event.relatedTarget)) return;
				focused_option = null;
				schedule_hover_update();
			})
			.on("click.inlineTemplateHint", (event) => {
				const button = event.target.closest(".client-inline-template-field-help");
				if (button) {
					show(button.closest(option_selector));
				} else if (active_option && !active_option.contains(event.target)) {
					hide();
				}
			});

		const dismiss_on_escape = (event) => {
			if (event.key !== "Escape" || !active_option) return;
			event.preventDefault();
			event.stopPropagation();
			hide();
		};

		const dismiss_on_scroll = () => {
			if (!show_frame) hide();
		};
		modal.addEventListener("scroll", dismiss_on_scroll, true);
		modal.addEventListener("toggle", hide, true);
		document.addEventListener("keydown", dismiss_on_escape, true);

		return {
			hide,
			dispose() {
				hide();
				$modal.off(".inlineTemplateHint");
				modal.removeEventListener("scroll", dismiss_on_scroll, true);
				modal.removeEventListener("toggle", hide, true);
				document.removeEventListener("keydown", dismiss_on_escape, true);
			},
		};
	};

	const render_template_fields = (dialog, state, groups) => {
		state.template_groups = groups || [];
		const wrapper = dialog.fields_dict.template_fields_html.$wrapper;
		if (!groups?.length) {
			wrapper.html(`<div class="text-muted small">${__("当前表单没有注册业务模板，将使用标准模板。")}</div>`);
			return;
		}
		const escape = (value) => frappe.utils.escape_html(String(value || ""));
		const help_label = escape(__("Help"));
		const info_icon = frappe.utils.icon("info", "sm");
		const fields = groups
			.map(
				(group) => `<details class="data-import-field-group" open>
					<summary><strong>${escape(__(group.label))}</strong> <span class="text-muted">(${escape(__(group.doctype))})</span></summary>
					<div class="data-import-field-picker">${(group.fields || [])
						.map((field) => {
							const label = escape(__(field.label || field.fieldname));
							const hint = field.import_hint ? escape(__(field.import_hint)) : "";
							const hint_id = hint ? frappe.dom.get_unique_id() : "";
							const description = hint_id ? `aria-describedby="${hint_id}"` : "";
							const disabled = !field.writable || field.locked;
							const selection_attrs = field.writable
								? `data-group="${escape(group.key)}" data-fieldname="${escape(field.fieldname)}" ${field.default_selected ? "checked" : ""}`
								: "";
							const help = hint
								? `<button type="button" class="client-inline-template-field-help"
									tabindex="${disabled ? 0 : -1}" aria-label="${label} · ${help_label}" ${description}>${info_icon}</button>
									<span id="${hint_id}" data-template-field-description hidden>${hint}</span>`
								: "";
							return `<div class="client-inline-template-option">
								<label>
									<input type="checkbox" ${selection_attrs} ${disabled ? "disabled" : ""} ${description}>
									<span class="client-inline-template-field-label">${label}${field.writable && field.input_required ? " *" : ""}</span>
								</label>
								${help}
							</div>`;
						})
						.join("")}</div>
				</details>`
			)
			.join("");
		wrapper.html(`<div class="client-inline-template-help">${__("模板字段仅影响模板下载；上传文件仍会按标准 Data Import 规则校验。")}</div><div class="client-import-fields-toolbar"><span data-role="template-selected-count" class="text-muted"></span><button type="button" class="btn btn-xs btn-default" data-role="template-select-all">${__("全选")}</button><button type="button" class="btn btn-xs btn-default" data-role="template-clear-all">${__("清空")}</button></div>${fields}`);
		const update_count = () => {
			const count = wrapper.find("input[data-fieldname]:checked").length;
			wrapper.find('[data-role="template-selected-count"]').text(__("已选择 {0} 个字段", [count]));
		};
		wrapper.off("change.inlineTemplate").on("change.inlineTemplate", "input[data-fieldname]", update_count);
		wrapper.find('[data-role="template-select-all"]').on("click", () => {
			wrapper.find("input[data-fieldname]:not(:disabled)").prop("checked", true);
			update_count();
		});
		wrapper.find('[data-role="template-clear-all"]').on("click", () => {
			wrapper.find("input[data-fieldname]:not(:disabled)").prop("checked", false);
			update_count();
		});
		update_count();
	};

	const make_import_preview = (options) => {
		const {preview_data} = options;
		const mappable_columns = preview_data.columns.filter(column => !column.generated && !column.lookup_only);
		class InlineImportPreview extends frappe.data_import.ImportPreview {
			add_actions() {
				super.add_actions();
				if (this.preview_data.sales_summary) {
					// The sales summary owns the download action for the current document-level issues.
					this.wrapper.find('[data-action="export_errored_rows"]').remove();
				}
			}

			show_column_mapper() {
				const preview = this.preview_data;
				this.preview_data = { ...preview, columns: mappable_columns };
				try {
					super.show_column_mapper();
				} finally {
					this.preview_data = preview;
				}
			}
		}

		return new InlineImportPreview({...options, events: {
			...options.events,
			remap_column(changed) {
				const mapping = Object.fromEntries(Object.entries(changed).map(([index, field]) => [
					mappable_columns[Number(index) + 1]?.index ?? index, field,
				]));
				return options.events.remap_column(mapping);
			},
		}});
	};

	const download_failed_sales = (task) => open_url_post(
		"/api/method/frappe.core.doctype.data_import.data_import.download_errored_template", {data_import_name: task}
	);

	const sales_summary_text = (preview) => {
		const {total, eligible, blocked, successful} = preview.sales_summary;
		const review = preview.sales_review_count || 0;
		return __("Total {0} · Ready {1} · To review {2} · To correct {3} · Already imported {4}",
			[total, eligible, review, blocked - review, successful]);
	};

	const render_sales_checks = (wrapper, preview, doctype, confirm_review) => {
		const panel = $("<div>").prependTo(wrapper);
		const add_links = (parent, documents) => {
			for (const name of documents || []) {
				$("<a>", {class: "ml-2", text: name, href: frappe.utils.get_form_link(doctype, name),
					target: "_blank", rel: "noopener"}).appendTo(parent);
			}
		};
		for (const known of preview.sales_existing_documents || []) {
			const row = $("<p>", {text: __("Existing documents for Excel row {0}", [known.row])}).appendTo(panel);
			add_links(row, known.documents);
		}
		for (const check of preview.sales_reviews || []) {
			const row = $("<div>", {class: "alert alert-warning"}).appendTo(panel);
			$("<div>", {text: __("Excel rows {0}. {1}", [check.row, check.message])}).appendTo(row);
			if (check.numbers?.length) $("<div>", {text: __("Original document numbers: {0}", [check.numbers.join(", ")])}).appendTo(row);
			add_links(row, check.documents);
			const label = check.kind === "independent" ? __("Confirm independent unnumbered document") : __("Confirm separate sales order");
			$("<button>", {type: "button", class: "btn btn-xs btn-default ml-2 sales-review-confirm", text: label})
				.on("click", async function () {
					const btn = $(this).prop("disabled", true);
					try { await confirm_review(check.id); } finally { btn.prop("disabled", false); }
				}).appendTo(row);
		}
		if (!preview.sales_warehouses?.length) return;
		const origins = {line: __("Item row"), header: __("Document header"), form: __("Form default warehouse"), item: __("Item default"),
			item_group: __("Item group default"), brand: __("Brand default"), stock: __("Stock settings default"),
			return: __("Company return warehouse"), only: __("Only available warehouse")};
		const details = $("<details>", {class: "mb-2"}).appendTo(panel);
		$("<summary>", {text: __("Warehouses for previewed rows")}).appendTo(details);
		const table = $("<table>", {class: "table table-sm"}).appendTo(details);
		const head = $("<tr>").appendTo($("<thead>").appendTo(table));
		for (const title of [__("Excel row"), __("Final warehouse"), __("Source")]) $("<th>", {text: title}).appendTo(head);
		const body = $("<tbody>").appendTo(table);
		for (const [number, warehouse, origin] of preview.sales_warehouses) {
			const row = $("<tr>").appendTo(body);
			for (const value of [number, warehouse, origins[origin]]) $("<td>", {text: value}).appendTo(row);
		}
	};

	const add_failed_download = (wrapper, task) => {
		wrapper.find(".sales-failed-download").remove();
		$("<button>", {type: "button", class: "btn btn-default btn-xs sales-failed-download",
			text: __("Download failed documents")}).on("click", () => download_failed_sales(task)).prependTo(wrapper);
	};

	const render_preview = async (dialog, state, preview_data, request_id) => {
		preview_data = preview_data || {};
		preview_data.warnings = preview_data.warnings || [];
		preview_data.import_log = preview_data.import_log || [];
		state.preview_data = preview_data;
		if (["customer_seven_columns", "supplier_flat_columns", "item_three_columns"].includes(preview_data.custom_mode)) {
			const escape = (value) => frappe.utils.escape_html(String(value ?? ""));
			const warnings = preview_data.warnings || [];
			const is_supplier = preview_data.custom_mode === "supplier_flat_columns";
			const is_item = preview_data.custom_mode === "item_three_columns";
			const message = warnings.length
				? warnings.map((w) => `<div>${escape(w.message)}</div>`).join("")
				: (is_item ? __("已识别 {0} 个物料。新建物料默认不可销售、可采购、管理库存；更新时保留原业务设置。", [preview_data.payload_count]) : is_supplier
					? __("已识别 {0} 个供应商。供应商编号作为系统编号；联系人、地址及银行账户自动关联。", [preview_data.payload_count])
					: __("已识别 {0} 个客户。客户编号作为系统编号；负责业务关联业务人员。", [preview_data.payload_count]));
			const hint = is_item ? __("分类必须是系统已有的末级物料分类；物料编码请使用 Excel 文本格式，保留前导零。库存单位使用库存设置中的默认单位，未设置时为 Nos。") : __("地址未提供独立城市列，城市暂记为“待补充”。更新时空白单元格保留原值。编号、电话及银行账号请使用 Excel 文本格式。");
			dialog.fields_dict.preview_html.$wrapper.html(`<div class="alert alert-${warnings.length ? "warning" : "success"}">${message}</div><div class="text-muted small">${hint}</div><div class="table-responsive"><table class="table table-bordered table-sm"><thead><tr>${preview_data.columns.map((c) => `<th>${escape(c.header_title)}</th>`).join("")}</tr></thead><tbody>${preview_data.data.map((row) => `<tr>${row.map((v) => `<td>${escape(v)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
			state.has_blocking_warnings = warnings.length > 0;
			return;
		}
		if (preview_data.custom_mode === "bom_flattened") {
			render_flat_bom_preview(dialog, state, preview_data);
			return;
		}
		await require_import_bundle();
		await frappe.model.with_doctype(state.doctype);
		if (request_id !== state.request_id) return;
		const wrapper = dialog.fields_dict.preview_html.$wrapper;
		wrapper.empty();
		const warnings = (preview_data.warnings || []).filter((warning) => warning.type !== "info");

		const fake_frm = {
			doc: {
				status: "Pending",
				import_file: state.file_url,
				reference_doctype: state.doctype,
			},
			trigger(event_name) {
				if (event_name === "export_errored_rows") {
					if (preview_data.sales_has_failed_documents) download_failed_sales(state.task_name);
					else frappe.msgprint(__("导入尚未开始，没有失败行可下载。"));
				}
			},
			get_field(fieldname) {
				if (fieldname === "import_warnings") return { $wrapper: wrapper };
				return { $wrapper: wrapper };
			},
			scroll_to_field() {
				const warnings_panel = wrapper.find(".client-inline-import-warnings")[0];
				if (!warnings_panel) return;
				const details = warnings_panel.querySelector("details");
				if (details) details.open = true;
				warnings_panel.scrollIntoView({block: "nearest"});
			},
		};


		state.preview_component = make_import_preview({
			wrapper,
			doctype: state.doctype,
			preview_data,
			import_log: preview_data.import_log || [],
			frm: fake_frm,
			events: {
				remap_column(column_map) {
					if (state.running || state.finished || state.preview_data !== preview_data) return;
					return request_preview(dialog, state, () => call("update_inline_import_template_options", {
						data_import: state.task_name,
						template_options: JSON.stringify({column_to_field_map: column_map}),
					}));
				},
			},
		});
		if (warnings.length) {
			const warning_html = warning_items(preview_data.sales_summary ? warnings.map(w => {
				const label = preview_data.columns[w.col]?.header_title;
				const message = label ? __("{0} · {1}", [label, w.message]) : w.message;
				return {...w, message: w.row ? __("Excel rows {0}. {1}", [w.row, message]) : message};
			}) : warnings);
			const remaining = warning_html.length > 8
				? `<details><summary>${__("Show Warnings")}</summary><ul class="mb-0">${warning_html.slice(8).join("")}</ul></details>`
				: "";
			wrapper.prepend(`<div class="alert alert-warning client-inline-import-warnings"><strong>${__("导入前需要处理以下问题")}</strong><ul class="mb-0">${warning_html.slice(0, 8).join("")}</ul>${remaining}</div>`);
		} else if (preview_data.delivery_note_summary) {
			const {document_count, item_count} = preview_data.delivery_note_summary;
			$("<div>", {
				class: "alert alert-info",
				text: __("Recognized {0} delivery note(s) with {1} item row(s).", [document_count, item_count]),
			}).prependTo(wrapper);
		}
		const summary = preview_data.sales_summary;
		if (summary) render_sales_checks(wrapper, preview_data, state.doctype, (id) => {
			if (state.running || state.finished || state.preview_data !== preview_data) return;
			return request_preview(dialog, state, () => call("confirm_sales_import_review", {
				data_import: state.task_name, review_revision: preview_data.review_revision, review_id: id,
			}));
		});
		if (preview_data.sales_has_failed_documents) {
			add_failed_download(wrapper, state.task_name);
			if (preview_data.sales_issue_count > warnings.length) {
				$("<p>", {class: "small text-muted", text: __("Showing {0} of {1} issues. The download contains all reasons.",
					[warnings.length, preview_data.sales_issue_count])}).prependTo(wrapper);
			}
		}
		state.has_blocking_warnings = summary ? !summary.eligible : warnings.length > 0;
	};

	const apply_preview = async (dialog, state, data, request_id) => {
		if (request_id !== state.request_id) return;
		await render_preview(dialog, state, data, request_id);
		if (request_id !== state.request_id) return;
		if (data.sales_summary) {
			const {eligible, blocked} = data.sales_summary;
			dialog.set_primary_action(__("Import {0} eligible documents", [eligible]), state.start_import);
			set_status(dialog, sales_summary_text(data), blocked ? "warning" : "success");
			set_primary_enabled(dialog, eligible > 0);
		} else if (state.has_blocking_warnings) {
			set_status(dialog, __("请先处理预览中的警告，再开始导入。"), "warning");
			set_primary_enabled(dialog, false);
		} else {
			set_status(dialog, __("文件已解析，可以开始导入。"), "success");
			set_primary_enabled(dialog, true);
		}
	};

	const request_preview = (dialog, state, get_preview) => {
		const request_id = ++state.request_id;
		state.has_blocking_warnings = true;
		set_primary_enabled(dialog, false);
		set_status(dialog, __("正在解析文件并生成预览…"), "info");
		// Preview and column mapping both update the same Data Import task.
		state.preview_request = state.preview_request.then(async () => {
			if (request_id !== state.request_id) return;
			try {
				const response = await get_preview(request_id);
				if (response) await apply_preview(dialog, state, response.message, request_id);
			} catch (error) {
				show_preview_error(dialog, state, request_id, error);
			}
		});
		return state.preview_request;
	};

	const render_flat_bom_preview = (dialog, state, preview_data) => {
		const wrapper = dialog.fields_dict.preview_html.$wrapper;
		const escape = (value) => frappe.utils.escape_html(String(value ?? ""));
		const summary = preview_data.summary || {};
		const warnings = (preview_data.warnings || []).filter((warning) => warning.type !== "info");
		const warning_html = warnings.length
			? `<div class="alert alert-warning"><strong>${__("导入前需要处理以下问题")}</strong><ul class="mb-0">${warnings.slice(0, 12).map((warning) => `<li>${escape(warning.message || warning.type)}</li>`).join("")}</ul>${warnings.length > 12 ? `<div class="small text-muted">${__("还有 {0} 个问题未展开", [warnings.length - 12])}</div>` : ""}</div>`
			: `<div class="alert alert-success">${__("已识别 1 张 BOM 和 {0} 条直接组件，可继续检查后导入。", [summary.components || 0])}</div>`;
		const columns = (preview_data.columns || []).map((column) => column.header_title);
		const rows = (preview_data.data || []).map((row) => `<tr>${row.map((cell) => `<td>${escape(cell)}</td>`).join("")}</tr>`).join("");
		wrapper.html(`${warning_html}<div class="client-flat-bom-summary"><span>${__("型号")}: <strong>${escape(summary.root)}</strong></span><span>${__("公司")}: <strong>${escape(summary.company || __("未选择"))}</strong></span><span>${__("生产数量")}: <strong>${escape(summary.quantity)}</strong></span></div><div class="table-responsive client-flat-bom-preview"><table class="table table-bordered table-sm"><thead><tr>${columns.map((column) => `<th>${escape(column)}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>`);
		state.has_blocking_warnings = warnings.length > 0;
	};

	const set_running = (dialog, state, running) => {
		state.running = running;
		dialog.set_df_property("import_file", "read_only", running ? 1 : 0);
		dialog.fields_dict.preview_html.$wrapper
			.find('[data-action="show_column_mapper"], .sales-review-confirm')
			.prop("disabled", running);
	};

	const poll_status = (dialog, state, list_view, start_import) => {
		clearTimeout(state.poll_timer);
		const request_id = state.request_id;
		const read_status = async () => {
			try {
				const response = await call("get_inline_import_status", {data_import: state.task_name});
				if (request_id !== state.request_id) return;
				const status = response.message || {};
				const total = status.total || 0;
				const counts = __("成功 {0} / {1}，失败 {2}", [status.success || 0, total, status.failed || 0]);
				if (!status.running && ["Success", "Partial Success", "Error", "Timed Out"].includes(status.status)) {
					set_running(dialog, state, false);
					const indicator = status.status === "Success" ? "success" : "warning";
					const warnings = status.warnings || [];
					const failures = status.failures || [];
					if (state.preview_data?.sales_summary && status.failed) {
						add_failed_download(dialog.fields_dict.preview_html.$wrapper, state.task_name);
						if (state.preview_data.sales_reviews?.length) {
							return dialog.fields_dict.import_file.reload_attachment();
						}
					}
					const messages = warning_items(warnings);
					for (const failure of failures) {
						const message = failure.rows.length
							? __("Excel rows {0}. {1}", [failure.rows.join(", "), failure.message])
							: failure.message;
						messages.push(`<li>${message_html(message)}</li>`);
					}
					const details = messages.length ? `<ul class="mb-0">${messages.join("")}</ul>` : "";
					set_status(dialog, `${format_status(status.status)}：${counts}${details}`, indicator);
					if (state.sales_import && status.status !== "Success") {
						state.has_blocking_warnings = !status.retryable;
						if (failures.length && !status.retryable) {
							dialog.set_primary_action(__("Preview Again"), () => dialog.fields_dict.import_file.reload_attachment());
							set_primary_enabled(dialog, true);
							return;
						}
						dialog.set_primary_action(__("Retry Failed Rows"), start_import);
						set_primary_enabled(dialog, !state.has_blocking_warnings);
						return;
					}
					if (status.status === "Error" && warnings.length && !status.retryable && !status.success) {
						state.has_blocking_warnings = true;
						set_primary_enabled(dialog, false);
						return;
					}
					state.finished = true;
					dialog.set_df_property("import_file", "read_only", 1);
					dialog.set_primary_action(__("关闭"), () => {
						dialog.hide();
						list_view?.refresh?.();
					});
					set_primary_enabled(dialog, true);
					return;
				}
				set_status(dialog, `${__("正在后台导入")}：${counts}`, "info");
				state.poll_timer = window.setTimeout(read_status, 1500);
			} catch (error) {
				if (request_id !== state.request_id) return;
				set_running(dialog, state, false);
				set_status(dialog, __("读取导入进度失败，请到导入日志中确认任务状态。"), "warning");
				set_primary_enabled(dialog, true);
			}
		};
		state.poll_timer = window.setTimeout(read_status, 1500);
	};

	const open_inline_import = async ({doctype, list_view}) => {
		if (active_dialog) {
			active_dialog.show();
			return;
		}

		const meta = frappe.get_meta?.(doctype);
		const state = {
			doctype,
			task_name: null,
			file_url: null,
			preview_data: null,
			running: false,
			finished: false,
			sales_import: ["Sales Order", "Delivery Note"].includes(doctype),
			request_id: 0,
			preview_request: Promise.resolve(),
			poll_timer: null,
			template_tables: [],
			template_groups: [],
			template_sheet: "__standard__",
			recommended_template: null,
		};
		let dialog;
		let template_field_hints;
		let template_fields_request = 0;
		let template_fields_ready = Promise.resolve();
		let template_tables_ready = Promise.resolve();
		const fixed_templates = {
			customer_list: "download_customer_import_template",
			supplier_list: "download_supplier_import_template",
		};

		const load_template_fields = () => {
			template_field_hints?.hide();
			const request = ++template_fields_request;
			const sheet_id = dialog.get_value("template_sheet");
			state.template_sheet = sheet_id || "__standard__";
			if (state.template_sheet === "__standard__") {
				render_template_fields(dialog, state, []);
				template_fields_ready = Promise.resolve();
				return template_fields_ready;
			}
			dialog.fields_dict.template_fields_html.$wrapper.empty();
			const import_type = dialog.get_value("import_type") || "Insert New Records";
			template_fields_ready = call("get_import_fields", {
				sheet_id,
				import_type,
				fixed_template: Number(Boolean(fixed_templates[sheet_id])),
			}).then((response) => {
				if (request === template_fields_request) {
					render_template_fields(dialog, state, response.message || []);
				}
			});
			return template_fields_ready;
		};

		const load_template_tables = async () => {
			const response = await call("get_import_tables", {});
			state.template_tables = (response.message || []).filter(
				(table) => table.importable && table.doctype === doctype
			);
			state.recommended_template = (doctype === "Supplier"
				? state.template_tables.find((table) => table.sheet_id === "supplier_list")
				: null) || state.template_tables[0];
			dialog.set_df_property("template_sheet", "options", [
				{ value: "__standard__", label: __("标准模板（全部可导入字段）") },
				...state.template_tables.map((table) => ({
					value: table.sheet_id,
					label: table.table_label,
				})),
			]);
			await dialog.set_value("template_sheet", state.recommended_template?.sheet_id || "__standard__");
			await load_template_fields();
			render_quick_actions();
		};

		const download_selected_template = async (recommended = false) => {
			await template_tables_ready;
			const sheet_id = dialog.get_value("template_sheet");
			const import_type = dialog.get_value("import_type") || "Insert New Records";
			if (!sheet_id || sheet_id === "__standard__") {
				await require_import_bundle();
				new frappe.data_import.DataExporter(doctype, import_type);
				return;
			}
			if (state.template_sheet !== sheet_id) {
				load_template_fields();
			}
			await template_fields_ready;
			if (dialog.get_value("template_sheet") !== sheet_id ||
				(dialog.get_value("import_type") || "Insert New Records") !== import_type) return;
			const selected = recommended
				? Object.fromEntries(state.template_groups.map((group) => [
					group.key, group.fields.filter((field) => field.default_selected).map((field) => field.fieldname),
				]))
				: selected_template_fields(dialog);
			if (!Object.values(selected).some((fields) => fields.length)) {
				frappe.msgprint(__("请先选择至少一个模板字段。"));
				return;
			}
			if (fixed_templates[sheet_id]) {
				open_url_post(`/api/method/${api}${fixed_templates[sheet_id]}`, {
					columns: JSON.stringify(selected[doctype]),
				});
				return;
			}
			const response = await call("validate_import_context", {
				sheet_id,
				import_type,
				fields: JSON.stringify(selected),
			});
			const context = response.message;
			if (!context) return;
			open_url_post("/api/method/frappe.core.doctype.data_import.data_import.download_template", {
				doctype: context.doctype,
				export_fields: context.fields,
				template_sheet: context.sheet_id,
				export_records: "blank_template",
				file_type: "Excel",
			});
		};

		const set_advanced_visible = (visible) => {
			if (!visible) template_field_hints?.hide();
			state.advanced_visible = visible;
			["template_sheet", "template_fields_html", "import_mode", "flat_company", "flat_quantity", "flat_is_default", "import_type", "mute_emails", "submit_after_import"].forEach((fieldname) => {
				const field = dialog.fields_dict[fieldname];
				if (!field) return;
				const selected = field.df.fieldtype === "Select" ? field.get_value() ?? field.df.default : null;
				// Frappe's hidden flag can override a wrapper-only toggle.
				field.df.hidden = visible ? 0 : 1;
				field.refresh?.();
				if (selected != null) field.set_input(selected);
				field.$wrapper
					.toggle(visible)
					.toggleClass("hide", !visible)
					.attr("data-advanced-field", fieldname);
			});
			dialog.fields_dict.quick_actions_html?.$wrapper
				.find('[data-role="advanced-toggle"]')
				.text(visible ? __("收起高级设置") : __("高级设置"));
		};

		const render_quick_actions = () => {
			const wrapper = dialog.fields_dict.quick_actions_html.$wrapper;
			const recommended = state.recommended_template;
			const recommended_label = recommended
				? __("推荐模板：{0}", [recommended.table_label])
				: __("使用标准模板");
			const flat_action = doctype === "BOM" ? `<button type="button" class="btn btn-link btn-sm" data-role="flat-bom-mode">${__("使用展开表直接导入")}</button>` : "";
			wrapper.html(`<div class="client-inline-import-quick-actions">
				<div class="client-inline-import-recommendation">${frappe.utils.escape_html(recommended_label)}</div>
				<div class="client-inline-import-action-row">
					<button type="button" class="btn btn-default btn-sm" data-role="recommended-template">${__("下载推荐模板")}</button>
					${flat_action}
					<button type="button" class="btn btn-link btn-sm" data-role="advanced-toggle">${__("高级设置")}</button>
				</div>
			</div>`);
			wrapper.find('[data-role="recommended-template"]').on("click", async () => {
				const sheet = recommended?.sheet_id || "__standard__";
				if (dialog.get_value("template_sheet") !== sheet) {
					await dialog.set_value("template_sheet", sheet);
					await load_template_fields();
				}
				await download_selected_template(true);
			});
			wrapper.find('[data-role="flat-bom-mode"]').on("click", async () => {
				await dialog.set_value("import_mode", "bom_flattened");
				set_advanced_visible(true);
				set_status(dialog, __("已切换为展开表直接导入，请选择公司后上传文件。"), "info");
			});
			wrapper.find('[data-role="advanced-toggle"]').on("click", () => set_advanced_visible(!state.advanced_visible));
		};

		const prepare_preview = (file_url) => {
			if (state.running || state.finished) return;
			dialog.set_primary_action(__("开始导入"), start_import);
			state.file_url = file_url;
			state.preview_data = null;
			dialog.fields_dict.preview_html.$wrapper.empty();
			return request_preview(dialog, state, async (request_id) => {
				if (!state.task_name) {
					const created = await call("create_inline_import", {
						doctype,
						...get_values(dialog),
					});
					if (request_id !== state.request_id) {
						call("discard_inline_import", {data_import: created.message.name}).catch(() => {});
						return;
					}
					state.task_name = created.message.name;
					set_options_locked(dialog, true, doctype);
				}
				return call("preview_inline_import", {
					data_import: state.task_name,
					import_file: file_url,
					...get_values(dialog),
				});
			});
		};

		const start_import = async () => {
			if (state.running || state.finished || !state.task_name || !state.file_url || !state.preview_data) return;
			if (state.has_blocking_warnings) {
				frappe.msgprint(__("请先处理导入警告。"));
				return;
			}
			set_running(dialog, state, true);
			set_primary_enabled(dialog, false);
			set_status(dialog, __("正在提交后台导入任务…"), "info");
			const request_id = state.request_id;
			try {
				await call("start_inline_import", {
					data_import: state.task_name,
					preview_revision: state.preview_data.preview_revision,
				});
				if (request_id !== state.request_id) return;
				set_status(dialog, __("任务已提交，正在等待处理…"), "info");
				poll_status(dialog, state, list_view, start_import);
			} catch (error) {
				if (request_id !== state.request_id) return;
				set_running(dialog, state, false);
				set_primary_enabled(dialog, true);
				set_status(dialog, message_html(preview_error_message(error, __("导入任务启动失败。"))), "danger");
			}
		};

		state.start_import = start_import;
		dialog = new frappe.ui.Dialog({
			title: `${__("导入")} ${__(doctype)}`,
			fields: [
				{fieldname: "quick_actions_html", fieldtype: "HTML"},
				{
					fieldname: "import_file",
					label: __("导入文件"),
					fieldtype: "Attach",
					description: __("支持 CSV、XLS、XLSX；直接上传文件即可开始智能预览。"),
					options: {restrictions: {allowed_file_types: [".csv", ".xls", ".xlsx"]}},
					onchange() {
						if (state.running || state.finished) return;
						const value = this.get_value();
						if (value && value !== state.file_url) {
							prepare_preview(value);
						} else if (!value && state.file_url) {
							const discarded_task = state.task_name;
							state.task_name = null;
							state.file_url = null;
							state.preview_data = null;
							state.request_id++;
							set_primary_enabled(dialog, false);
							set_options_locked(dialog, false, doctype);
							if (discarded_task) {
								state.preview_request.then(() => call("discard_inline_import", {data_import: discarded_task})).catch(() => {});
							}
							set_status(dialog, __("请上传文件开始预览。"), "info");
							dialog.fields_dict.preview_html.$wrapper.empty();
						}
					},
				},
				{fieldname: "status_html", fieldtype: "HTML"},
				{fieldname: "preview_html", fieldtype: "HTML"},
				{
					fieldname: "import_type",
					label: __("导入方式"),
					fieldtype: "Select",
					options: `Insert New Records\nUpdate Existing Records\nInsert or Update Records`,
					default: "Insert New Records",
					onchange() {
						if (state.file_url && doctype === "Item") prepare_preview(state.file_url);
						load_template_fields();
					},
				},
				{
					fieldname: "import_mode",
					label: __("导入模式"),
					fieldtype: "Select",
					options: doctype === "BOM" ? "standard\nbom_flattened" : "standard",
					default: "standard",
					onchange() {
						state.import_mode = this.get_value();
						if (state.import_mode === "bom_flattened") set_advanced_visible(true);
					},
				},
				...(doctype === "BOM"
					? [
						{fieldname: "flat_company", label: __("公司"), fieldtype: "Link", options: "Company", hidden: 1, description: __("展开表没有公司列，必须在这里选择。")},
						{fieldname: "flat_quantity", label: __("生产数量"), fieldtype: "Float", hidden: 1, default: 1},
						{fieldname: "flat_is_default", label: __("设为默认 BOM"), fieldtype: "Check", hidden: 1, default: 0},
					]
					: []),
				{
					fieldname: "template_sheet",
					label: __("数据模板"),
					fieldtype: "Select",
					options: "__standard__",
					default: "__standard__",
					description: __("选择业务模板后，可在下方勾选需要导出的字段。"),
					onchange() {
						load_template_fields();
					},
				},
				{fieldname: "template_fields_html", fieldtype: "HTML", hidden: 1},
				{
					fieldname: "mute_emails",
					label: __("不发送通知邮件"),
					fieldtype: "Check",
					hidden: 1,
					default: 1,
				},
				...(meta?.is_submittable
					? [{fieldname: "submit_after_import", label: __("导入后自动提交"), fieldtype: "Check", default: 0, hidden: 1}]
					: []),
			],
			primary_action_label: __("开始导入"),
			primary_action: start_import,
			secondary_action_label: __("下载模板"),
			secondary_action: () => download_selected_template(),
		});

		// Reload the saved attachment even when Frappe reuses the same URL.
		dialog.fields_dict.import_file.reload_attachment = () => state.file_url && prepare_preview(state.file_url);
		dialog.$wrapper.addClass("client-inline-import-dialog");
		template_field_hints = bind_template_field_hints(dialog);
		dialog.onhide = () => {
			template_field_hints.dispose();
			state.request_id++;
			clearTimeout(state.poll_timer);
			active_dialog = null;
			window.client_akivision.inline_import_dialog = null;
		};
		active_dialog = dialog;
		window.client_akivision.inline_import_dialog = dialog;
		set_advanced_visible(false);
		dialog.show();
		set_primary_enabled(dialog, false);
		set_status(dialog, __("请上传文件开始预览。"), "info");
		template_tables_ready = load_template_tables();
		await template_tables_ready;
	};

	window.client_akivision = window.client_akivision || {};
	window.client_akivision.open_inline_import = open_inline_import;
	window.client_akivision.make_import_preview = make_import_preview;
	window.client_akivision.sales_summary_text = sales_summary_text;
	window.client_akivision.render_sales_checks = render_sales_checks;

	const patch_list_import = () => {
		const ListView = window.frappe?.views?.ListView;
		if (!ListView || ListView.prototype.__clientAkivisionInlineImport) return Boolean(ListView);
		const original_get_menu_items = ListView.prototype.get_menu_items;
		ListView.prototype.get_menu_items = function () {
			const items = original_get_menu_items.call(this);
			const import_label = __("Import", null, "Button in list view menu");
			const import_item = items.find(
				(item) => item.standard && (item.label === import_label || item.label === __("Import"))
			);
			if (import_item) {
				import_item.action = () => open_inline_import({doctype: this.doctype, list_view: this});
			}
			return items;
		};
		ListView.prototype.__clientAkivisionInlineImport = true;
		return true;
	};

	if (!patch_list_import()) {
		const timer = window.setInterval(() => {
			if (patch_list_import()) window.clearInterval(timer);
		}, 100);
		window.setTimeout(() => window.clearInterval(timer), 15000);
	}
})();
