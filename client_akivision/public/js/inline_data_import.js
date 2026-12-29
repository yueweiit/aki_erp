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
			legacy_company: dialog.get_value("legacy_company") || "",
			quantity: values.flat_quantity || 1,
			is_default: values.flat_is_default ? 1 : 0,
		};
	};

	const set_options_locked = (dialog, locked, doctype) => {
		// 物料三列表支持在预览后切换新增、更新或新增并更新；其他参数仍锁定。
		const fields = ["use_csv_sniffer", "custom_delimiters", "delimiter_options", "import_mode", "flat_company", "flat_quantity", "flat_is_default", "mute_emails", "submit_after_import"];
		if (doctype !== "Item") fields.push("import_type");
		fields.forEach((fieldname) => {
			const field = dialog.fields_dict[fieldname];
			if (!field) return;
			field.df.read_only = locked ? 1 : 0;
			field.refresh?.();
		});
	};

	const set_step = (dialog, index) => {
		dialog.fields_dict.steps_html.$wrapper.find("li").each((i, el) => {
			$(el).toggleClass("active", i === index).attr("aria-current", i === index ? "step" : null);
		});
	};

	const render_template_fields = (dialog, state, groups) => {
		state.picker?.dispose();
		state.template_groups = groups;
		state.picker = client_akivision.transfer_field_picker(dialog.fields_dict.template_fields_html.$wrapper,
			groups, {show_readonly: true});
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
			return: __("Company return warehouse"), only: __("Only available warehouse"), pending: __("Awaiting Warehouse")};
		const details = $("<details>", {class: "mb-2"}).appendTo(panel);
		$("<summary>", {text: __("Warehouses for previewed rows")}).appendTo(details);
		const table = $("<table>", {class: "table table-sm"}).appendTo(details);
		const head = $("<tr>").appendTo($("<thead>").appendTo(table));
		for (const title of [__("Excel row"), __("Final warehouse"), __("Source")]) $("<th>", {text: title}).appendTo(head);
		const body = $("<tbody>").appendTo(table);
		for (const [number, warehouse, origin] of preview.sales_warehouses) {
			const row = $("<tr>").appendTo(body);
			for (const value of [number, warehouse || "—", origins[origin]]) $("<td>", {text: value}).appendTo(row);
		}
	};

	const add_failed_download = (wrapper, task) => {
		wrapper.find(".sales-failed-download").remove();
		$("<button>", {type: "button", class: "btn btn-default btn-xs sales-failed-download",
			text: __("Download failed documents")}).on("click", () => download_failed_sales(task)).prependTo(wrapper);
	};

	const render_fixed_preview = (wrapper, preview_data) => {
		const escape = (value) => frappe.utils.escape_html(String(value ?? ""));
		const warnings = preview_data.warnings || [];
		const is_supplier = preview_data.custom_mode === "supplier_flat_columns";
		const is_item = preview_data.custom_mode === "item_three_columns";
		const message = warnings.length
			? warnings.map((w) => `<div>${escape(w.message)}</div>`).join("")
			: (is_item ? __("Identified {0} items. New items can be purchased and tracked in stock. New finished goods are enabled for sales by default. Updates use the existing item settings.", [preview_data.payload_count]) : is_supplier
				? __("已识别 {0} 个供应商。供应商编号作为系统编号；联系人、地址及银行账户自动关联。", [preview_data.payload_count])
				: __("已识别 {0} 个客户。客户编号作为系统编号；负责业务关联业务人员。", [preview_data.payload_count]));
		const hint = is_item ? __("分类必须是系统已有的末级物料分类；物料编码请使用 Excel 文本格式，保留前导零。库存单位使用库存设置中的默认单位，未设置时为 Nos。") : __("地址未提供独立城市列，城市暂记为“待补充”。更新时空白单元格保留原值。编号、电话及银行账号请使用 Excel 文本格式。");
		wrapper.html(`<div class="alert alert-${warnings.length ? "warning" : "success"}">${message}</div><div class="text-muted small">${hint}</div><div class="table-responsive"><table class="table table-bordered table-sm"><thead><tr>${preview_data.columns.map((c) => `<th>${escape(c.header_title)}</th>`).join("")}</tr></thead><tbody>${preview_data.data.map((row) => `<tr>${row.map((v) => `<td>${escape(v)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
	};

	const render_preview = async (dialog, state, preview_data, request_id) => {
		preview_data = preview_data || {};
		preview_data.warnings = preview_data.warnings || [];
		preview_data.import_log = preview_data.import_log || [];
		state.preview_data = preview_data;
		if (["customer_seven_columns", "supplier_flat_columns", "item_three_columns"].includes(preview_data.custom_mode)) {
			render_fixed_preview(dialog.fields_dict.preview_html.$wrapper, preview_data);
			state.has_blocking_warnings = preview_data.warnings.length > 0;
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
					set_step(dialog, 2);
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
					if ((state.sales_import || status.legacy_receipt) && status.status !== "Success") {
						if (status.legacy_receipt && status.success) {
							dialog.set_df_property("import_file", "read_only", 1);
							dialog.set_df_property("legacy_company", "read_only", 1);
						}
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
						if (state.close_embedded) state.close_embedded();
						else dialog.hide();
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

	const open_inline_import = async ({doctype, list_view, container, tables, sheet, on_lock, on_close}) => {
		if (!container && active_dialog) {
			active_dialog.show();
			return;
		}

		const meta = frappe.get_meta?.(doctype);
		const state = {
			doctype,
			task_name: null,
			create_key: null,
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
		let disposed = false;
		let pending_discard;
		let sheets_request;
		const new_key = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
			n => n.toString(16).padStart(2, "0")).join("");
		const is_upsert = () => dialog?.get_value("import_type") === "Insert or Update Records";
		const csv_options = () => ({
			use_csv_sniffer: Number(Boolean(dialog.get_value("use_csv_sniffer"))),
			custom_delimiters: Number(Boolean(dialog.get_value("custom_delimiters"))),
			delimiter_options: dialog.get_value("delimiter_options"),
		});
		const discard_upload = async () => {
			if (!pending_discard) return;
			const args = pending_discard;
			await call("discard_inline_import", args);
			if (pending_discard === args) pending_discard = null;
		};
		let template_fields_request = 0;
		let field_selection_key;
		let template_fields_ready = Promise.resolve();
		let template_tables_ready = Promise.resolve();
		const fixed_templates = {
			customer_list: "download_customer_import_template",
			supplier_list: "download_supplier_import_template",
		};
		const selected_sheet = () => is_upsert() && ["Customer", "Supplier"].includes(doctype)
			? (doctype === "Customer" ? "customer_list" : "supplier_list") : state.template_sheet;

		const render_placement = (table) => {
			const wrapper = dialog.fields_dict.placement_html.$wrapper.empty();
			if (!table?.has_presentation) return;
			const details = $("<details>", {class: "aki-field-placement"}).appendTo(wrapper);
			$("<summary>", {text: __("Where to find imported data")}).appendTo(details);
			details.one("toggle", async () => {
				const {message: data} = await call("get_import_presentation", {sheet_id: table.sheet_id});
				if (disposed || selected_sheet() !== table.sheet_id || !details[0].isConnected) return;
				const list = $("<dl>").appendTo(details);
				const field_labels = (dt, fields) => (fields || []).map(name =>
					name === "name" ? __("ID") : __(frappe.meta.get_docfield(dt, name)?.label || "")).filter(Boolean);
				const row = (label, values) => {
					if (!values.length) return;
					$("<dt>", {text: label}).appendTo(list);
					$("<dd>", {text: values.join(__(", "))}).appendTo(list);
				};
				row(__("List View"), field_labels(doctype, data.list_fields));
				for (const section of data.detail_sections || []) row(__(section.label), field_labels(doctype, section.fields));
				for (const child of data.child_tables || []) {
					const df = frappe.meta.get_docfield(doctype, child.table_field);
					if (df) row(__(child.label || df.label), field_labels(df.options, child.fields));
				}
				row(__("Related records"), (data.related_records || []).map(v => __(v)));
				row(__("Calculated fields"), (data.computed_fields || []).map(v => __(v)));
			});
		};

		const fetch_fields = (sheet_id, mode) => {
			const import_type = mode === "Insert or Update Records" ? "Insert New Records" : mode;
			return sheet_id === "__standard__" ? call("get_standard_import_fields", {doctype, import_type})
				: call("get_import_fields", {sheet_id, import_type, fixed_template: Number(Boolean(fixed_templates[sheet_id]))});
		};

		const load_template_fields = () => {
			if (!dialog || disposed || (is_upsert() && doctype === "Item")) return;
			const sheet_id = selected_sheet();
			const mode = dialog.get_value("import_type") || "Insert New Records";
			const key = JSON.stringify([sheet_id, mode]);
			if (field_selection_key === key) return template_fields_ready;
			field_selection_key = key;
			const request = ++template_fields_request;
			state.picker?.dispose();
			state.picker = null;
			state.template_groups = [];
			dialog.fields_dict.template_fields_html.$wrapper.empty();
			const table = state.template_tables.find(t => t.sheet_id === sheet_id);
			render_placement(table);
			template_fields_ready = fetch_fields(sheet_id, mode).then((response) => {
				if (!disposed && request === template_fields_request) render_template_fields(dialog, state, response.message || []);
			}).catch(() => {
				if (!disposed && request === template_fields_request) {
					field_selection_key = null;
					$("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Retry")})
						.one("click", load_template_fields).appendTo(dialog.fields_dict.template_fields_html.$wrapper);
				}
			});
			return template_fields_ready;
		};

		const load_template_tables = async () => {
			const catalog = tables || (await call("get_import_tables", {doctype})).message || [];
			if (disposed) return;
			state.template_tables = catalog.filter(
				(table) => table.importable && !table.standard && table.doctype === doctype
			);
			state.recommended_template = state.template_tables.find(t => t.sheet_id === sheet) || (doctype === "Supplier"
				? state.template_tables.find((table) => table.sheet_id === "supplier_list")
				: null) || state.template_tables[0];
			const initial = state.recommended_template?.sheet_id || "__standard__";
			dialog.fields_dict.template_sheet.df.default = initial;
			dialog.set_df_property("template_sheet", "options", [
				{ value: "__standard__", label: __("标准模板（全部可导入字段）") },
				...state.template_tables.map((table) => ({
					value: table.sheet_id,
					label: table.table_label,
				})),
			]);
			state.template_sheet = initial;
			dialog.fields_dict.template_sheet.set_input(initial);
			await load_template_fields();
			if (disposed) return;
			render_quick_actions();
		};

		const download_selected_template = async (recommended = false) => {
			await template_tables_ready;
			if (disposed) return;
			if (is_upsert() && doctype === "Item") {
				open_url_post(`/api/method/${api}download_item_import_template`, {});
				return;
			}
			const chosen = selected_sheet();
			const sheet_id = recommended && !is_upsert() ? state.recommended_template?.sheet_id || "__standard__" : chosen;
			const import_type = dialog.get_value("import_type") || "Insert New Records";
			const changed = () => disposed || selected_sheet() !== chosen ||
				(dialog.get_value("import_type") || "Insert New Records") !== import_type;
			if (changed()) return;
			if (!recommended) load_template_fields();
			await template_fields_ready;
			if (changed()) return;
			let selected;
			if (recommended) {
				const groups = chosen === sheet_id && state.template_groups.length
					? state.template_groups : (await fetch_fields(sheet_id, import_type)).message || [];
				if (changed()) return;
				selected = Object.fromEntries(groups.map(group => [
					group.key, group.fields.filter(field => field.default_selected).map(field => field.fieldname),
				]));
			} else {
				selected = state.picker?.selected() || {};
			}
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
			const mode = import_type === "Insert or Update Records" ? "Insert New Records" : import_type;
			const context = sheet_id === "__standard__" ? {doctype, fields: selected} : (await call("validate_import_context", {
				sheet_id, import_type: mode, fields: JSON.stringify(selected),
			})).message;
			if (!context || changed()) return;
			open_url_post("/api/method/frappe.core.doctype.data_import.data_import.download_template", {
				doctype: context.doctype,
				export_fields: context.fields,
				...(context.sheet_id ? {template_sheet: context.sheet_id} : {}),
				export_records: "blank_template",
				file_type: "Excel",
			});
		};

		const set_advanced_visible = (visible) => {
			if (!visible) state.picker?.hide_hint();
			dialog.get_secondary_btn().toggleClass("hide", !visible);
			state.advanced_visible = visible;
			["template_sheet", "template_fields_html", "legacy_company", "use_csv_sniffer", "custom_delimiters", "delimiter_options", "import_mode", "flat_company", "flat_quantity", "flat_is_default", "mute_emails", "submit_after_import"].forEach((fieldname) => {
				const field = dialog.fields_dict[fieldname];
				if (!field) return;
				const selected = fieldname === "template_sheet" ? state.template_sheet :
					field.df.fieldtype === "Select" ? field.get_value() ?? field.df.default : null;
				// Frappe's hidden flag can override a wrapper-only toggle.
				const show = visible && (fieldname !== "import_mode" || doctype === "BOM")
					&& (!is_upsert() || (fieldname !== "template_sheet" && (fieldname !== "template_fields_html" || doctype !== "Item")))
					&& (fieldname !== "custom_delimiters" || dialog.get_value("use_csv_sniffer"))
					&& (fieldname !== "delimiter_options" || (dialog.get_value("use_csv_sniffer") && dialog.get_value("custom_delimiters")))
					&& (fieldname !== "legacy_company" || ["Purchase Order", "Purchase Receipt", "Stock Entry", "Payment Entry"].includes(doctype))
					&& (!fieldname.startsWith("flat_") || state.import_mode === "bom_flattened");
				field.df.hidden = show ? 0 : 1;
				field.refresh?.();
				if (selected != null) field.set_input(selected);
				field.$wrapper
					.toggle(show)
					.toggleClass("hide", !show)
					.attr("data-advanced-field", fieldname);
			});
			dialog.fields_dict.quick_actions_html?.$wrapper
				.find('[data-role="advanced-toggle"]')
				.text(visible ? __("Hide import options") : __("Fields and import options"));
		};

		const render_quick_actions = () => {
			const wrapper = dialog.fields_dict.quick_actions_html.$wrapper;
			const recommended = state.recommended_template;
			const recommended_label = is_upsert() ? __("Use the recommended template for this import method.") : recommended
				? __("Recommended template: {0}", [recommended.table_label])
				: __("Standard template");
			const sheet_action = container && !is_upsert() && state.import_mode !== "bom_flattened" && !state.file_url
				? `<button type="button" class="btn btn-link btn-sm" data-role="google-sheets">${__("Import from Google Sheets")}</button>` : "";
			const flat_action = doctype === "BOM" ? `<button type="button" class="btn btn-link btn-sm" data-role="flat-bom-mode">${__("使用展开表直接导入")}</button>` : "";
			wrapper.html(`<div class="client-inline-import-quick-actions">
				<div class="client-inline-import-recommendation">${frappe.utils.escape_html(recommended_label)}</div>
				<div class="client-inline-import-action-row">
					<button type="button" class="btn btn-default btn-sm" data-role="recommended-template">${__("Download recommended template")}</button>
					${flat_action}
					${sheet_action}
					<button type="button" class="btn btn-link btn-sm" data-role="advanced-toggle">${state.advanced_visible ? __("Hide import options") : __("Fields and import options")}</button>
				</div>
			</div>`);
			wrapper.find('[data-role="recommended-template"]').on("click", () => download_selected_template(true));
			wrapper.find('[data-role="google-sheets"]').on("click", () => {
				frappe.prompt({fieldname: "url", fieldtype: "Data", label: __("Google Sheets URL"), reqd: 1},
					async ({url}) => {
						if (disposed || state.file_url || is_upsert()) return;
						const args = {...get_values(dialog), doctype, google_sheets_url: url.trim()};
						const identity = JSON.stringify(args);
						if (sheets_request?.identity !== identity) sheets_request = {identity, key: new_key()};
						const result = await call("create_inline_import", {...args, request_key: sheets_request.key});
						if (!disposed) frappe.set_route("Form", "Data Import", result.message.name);
					}, __("Import from Google Sheets"), __("Preview"));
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
			dialog.set_primary_action(__("Start Import"), start_import);
			state.file_url = file_url;
			render_quick_actions();
			on_lock?.(true);
			set_step(dialog, 1);
			state.preview_data = null;
			dialog.fields_dict.preview_html.$wrapper.empty();
			return request_preview(dialog, state, async (request_id) => {
				await discard_upload();
				if (request_id !== state.request_id) return;
				if (!state.task_name) {
					state.create_key ||= new_key();
					const key = state.create_key;
					const created = await call("create_inline_import", {
						doctype, request_key: key,
						...get_values(dialog),
					});
					if (disposed || key !== state.create_key || !state.file_url) return;
					state.task_name = created.message.name;
					const task_link = dialog.fields_dict.task_html.$wrapper.empty();
					$("<a>", {href: frappe.utils.get_form_link("Data Import", state.task_name),
						text: __("View import task")}).appendTo(task_link);
					set_options_locked(dialog, true, doctype);
				}
				if (request_id !== state.request_id) return;
				return call("preview_inline_import", {
					data_import: state.task_name,
					import_file: file_url,
					...get_values(dialog), ...csv_options(),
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
				set_step(dialog, 2);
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
				{fieldname: "steps_html", fieldtype: "HTML"},
				{fieldname: "quick_actions_html", fieldtype: "HTML"},
				{
					fieldname: "import_file",
					label: __("Import File"),
					fieldtype: "Attach",
					description: __("Upload a CSV, XLS or XLSX file to preview its contents."),
					options: {restrictions: {allowed_file_types: [".csv", ".xls", ".xlsx"]}},
					onchange() {
						if (state.running || state.finished) return;
						const value = this.get_value();
						if (value && value !== state.file_url) {
							prepare_preview(value);
						} else if (!value && state.file_url) {
							if (state.create_key) {
								pending_discard = {doctype, request_key: state.create_key, data_import: state.task_name};
							}
							state.task_name = null;
							state.create_key = null;
							state.file_url = null;
							state.preview_data = null;
							state.request_id++;
							set_primary_enabled(dialog, false);
							set_options_locked(dialog, false, doctype);
							on_lock?.(false);
							set_step(dialog, 0);
							dialog.fields_dict.task_html.$wrapper.empty();
							render_quick_actions();
							state.preview_request = state.preview_request.then(discard_upload).catch(() => {
								if (disposed || state.file_url) return;
								set_status(dialog, __("Could not clear the upload. Select the file again to retry."), "warning");
							});
							set_status(dialog, __("Upload a file to preview."), "info");
							dialog.fields_dict.preview_html.$wrapper.empty();
						}
					},
				},
				{fieldname: "status_html", fieldtype: "HTML"},
				{fieldname: "placement_html", fieldtype: "HTML"},
				{fieldname: "preview_html", fieldtype: "HTML"},
				{fieldname: "task_html", fieldtype: "HTML"},
				{
					fieldname: "import_type",
					label: __("导入方式"),
					fieldtype: "Select",
					options: ["Insert New Records", "Update Existing Records", ...(["Item", "Customer", "Supplier"].includes(doctype) ? ["Insert or Update Records"] : [])].join("\n"),
					default: "Insert New Records",
					onchange() {
						if (!dialog || disposed) return;
						render_quick_actions();
						set_advanced_visible(state.advanced_visible);
						if (state.file_url && doctype === "Item") prepare_preview(state.file_url);
						return load_template_fields();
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
						if (dialog) {
							render_quick_actions();
							set_advanced_visible(state.advanced_visible || state.import_mode === "bom_flattened");
						}
					},
				},
				{fieldname: "legacy_company", label: __("Company for legacy ledgers"), fieldtype: "Link", options: "Company", hidden: 1,
					description: __("Used when the legacy workbook has no Company column."),
					onchange: () => state.file_url && prepare_preview(state.file_url)},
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
						if (!state.advanced_visible || !dialog) return;
						state.template_sheet = this.get_value() || "__standard__";
						return load_template_fields();
					},
				},
				{fieldname: "template_fields_html", fieldtype: "HTML", hidden: 1},
				{fieldname: "use_csv_sniffer", fieldtype: "Check", label: __("Detect CSV type"), hidden: 1,
					onchange: () => dialog && set_advanced_visible(state.advanced_visible)},
				{fieldname: "custom_delimiters", fieldtype: "Check", label: __("Custom Delimiters"), hidden: 1,
					onchange: () => dialog && set_advanced_visible(state.advanced_visible)},
				{fieldname: "delimiter_options", fieldtype: "Data", label: __("Delimiter Options"), hidden: 1,
					default: ",;\\t|"},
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
			primary_action_label: __("Start Import"),
			primary_action: start_import,
			secondary_action_label: __("下载模板"),
			secondary_action: () => download_selected_template(),
		});

		// Reload the saved attachment even when Frappe reuses the same URL.
		dialog.fields_dict.import_file.reload_attachment = () => state.file_url && prepare_preview(state.file_url);
		dialog.$wrapper.addClass("client-inline-import-dialog");
		dialog.fields_dict.import_file.$input.text(__("Upload File"));
		const steps = $("<ol>", {class: "aki-transfer-steps"}).appendTo(dialog.fields_dict.steps_html.$wrapper);
		for (const label of [__("Prepare file"), __("Review preview"), __("Import result")]) $("<li>", {text: label}).appendTo(steps);
		set_step(dialog, 0);
		dialog.dispose_import = () => {
			disposed = true;
			if (!state.task_name && state.create_key) pending_discard = {doctype, request_key: state.create_key};
			if (pending_discard) {
				state.preview_request.then(discard_upload).catch(() =>
					frappe.show_alert({message: __("Could not clear the upload. Check the import task list."), indicator: "orange"}));
			}
			state.picker?.dispose();
			state.request_id++;
			clearTimeout(state.poll_timer);
			if (active_dialog === dialog) {
				active_dialog = null;
				window.client_akivision.inline_import_dialog = null;
			}
		};
		dialog.onhide = dialog.dispose_import;
		if (container) {
			container.data("import-dialog", dialog);
			state.close_embedded = on_close;
			dialog.$wrapper.removeClass("modal fade").addClass("aki-embedded-import")
				.removeAttr("role tabindex aria-hidden").appendTo(container).show();
		} else {
			active_dialog = dialog;
			window.client_akivision.inline_import_dialog = dialog;
			dialog.show();
		}
		set_advanced_visible(false);
		set_primary_enabled(dialog, false);
		set_status(dialog, __("Upload a file to preview."), "info");
		const prepare_templates = () => {
			template_tables_ready = load_template_tables().catch(() => {
				if (disposed) return;
				const wrapper = dialog.fields_dict.quick_actions_html.$wrapper.empty();
				$("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Retry")})
					.one("click", prepare_templates).appendTo(wrapper);
			});
			return template_tables_ready;
		};
		await prepare_templates();
		return dialog;
	};

	window.client_akivision = window.client_akivision || {};
	window.client_akivision.open_inline_import = open_inline_import;
	window.client_akivision.make_import_preview = make_import_preview;
	window.client_akivision.sales_summary_text = sales_summary_text;
	window.client_akivision.render_fixed_preview = render_fixed_preview;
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
