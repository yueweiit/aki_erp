frappe.provide("client_akivision.unified_sales_orders");

client_akivision.unified_sales_orders = (function () {
	const api = "/api/method/client_akivision.client_akivision.api.";
	const status_colors = {
		Closed: "green", Completed: "green", "On Hold": "orange", Overdue: "red",
		"To Deliver": "orange", "To Deliver and Bill": "orange", "To Bill": "orange",
	};

	async function query(method, args, signal, delivery = false) {
		const module = delivery ? "unified_delivery_notes." : "unified_sales_orders.";
		const response = await fetch(api + module + method + "?" + new URLSearchParams(args), {
			headers: {Accept: "application/json"}, cache: "no-store", signal,
		});
		if (!response.ok) throw new Error("Order query failed");
		return (await response.json()).message;
	}

	function open_detail(title, method, args, delivery, render) {
		const dialog = new frappe.ui.Dialog({
			title, size: "extra-large", fields: [{fieldtype: "HTML", fieldname: "detail"}],
		});
		const request = new AbortController();
		dialog.$wrapper.one("hidden.bs.modal", () => request.abort());
		const body = dialog.fields_dict.detail.$wrapper;
		body.text(__("Loading..."));
		dialog.show();
		query(method, args, request.signal, delivery).then(data => {
			if (request.signal.aborted) return;
			body.empty();
			render(body, data, dialog);
		}).catch(() => {
			if (!request.signal.aborted) body.text(__("The details could not be loaded. Refresh the list and try again."));
		});
	}

	function open_archive({row, source_hash}, doctype = "Sales Order") {
		const delivery = doctype === "Delivery Note";
		open_detail(
			delivery ? __("Historical delivery details") : __("Historical order details"),
			delivery ? "get_archived_delivery" : "get_archived_order", {row, source_hash}, delivery,
			(body, data) => client_akivision.sales_history.render_order_detail(body, data, doctype),
		);
	}

	function render_delivery_detail(root, data, dialog) {
		const date = data.date && frappe.datetime.str_to_user(data.date);
		const status = data.status && __(data.status);
		$("<p>", {text: [data.display_number, data.customer_name, date, status].filter(Boolean).join(" · ")})
			.appendTo(root);
		const grid = $("<div>", {
			class: "aki-history-grid", role: "region", tabindex: 0, "aria-label": __("Delivery Note"),
		}).appendTo(root);
		const table = $("<table>", {class: "aki-history-table"}).appendTo(grid);
		const head = $("<tr>").appendTo($("<thead>").appendTo(table));
		for (const label of [__("Customer PO No"), __("System Order No"), __("Goods Name"),
			__("Internal Model", null, "Sales order list"), __("External Model"), __("Quantity")]) {
			$("<th>", {text: label, scope: "col"}).appendTo(head);
		}
		const body = $("<tbody>").appendTo(table);
		for (const item of data.items) {
			const row = $("<tr>").appendTo(body);
			const cell = text => $("<td>", {text: text || "—"}).appendTo(row);
			cell(item.po_no);
			const order = $("<td>", {text: item.order ? "" : "—"}).appendTo(row);
			if (item.order) document_link(order, item.order, "Sales Order", item.order.number, dialog);
			cell(item.goods_name);
			cell(item.internal_model);
			cell(item.external_model);
			cell(quantity(item.qty, item.uom));
		}
	}

	function document_link(cell, reference, doctype, label, dialog) {
		if (reference.source === "formal") {
			if (doctype === "Delivery Note" && reference.read_only) {
				$("<button>", {
					type: "button", class: "aki-order-register-link", text: label || reference.number,
				}).on("click", () => {
					dialog?.hide();
					open_detail(__("Delivery Note"), "get_delivery_detail",
						{delivery_note: reference.number}, true, render_delivery_detail);
				}).appendTo(cell);
				return;
			}
			$("<a>", {
				class: "aki-order-register-link", href: frappe.utils.get_form_link(doctype, reference.number),
				"data-doctype": doctype, "data-name": reference.number,
				text: label || reference.number,
			}).on("click", () => dialog?.hide()).appendTo(cell);
			return;
		}
		$("<button>", {
			type: "button", class: "aki-order-register-link",
			text: label || reference.number || `${__("Excel row")} ${reference.row}`,
		}).on("click", () => {
			dialog?.hide();
			open_archive(reference, doctype);
		}).appendTo(cell);
	}

	function quantity(value, uom) {
		if (value == null) return "—";
		return [format_number(value, null, Number.isInteger(value) ? 0 : undefined), uom ? __(uom) : ""]
			.filter(Boolean).join(" ");
	}

	function product_progress() {
		frappe.prompt([{
			fieldname: "keyword", fieldtype: "Data", label: __("Product code, name or model"), reqd: 1,
		}], ({keyword}) => open_detail(__("Product Stock and Orders"), "product_progress",
			{keyword: keyword.trim()}, false, (body, data, dialog) => {
				if (!data.products.length) {
					body.text(__("No matching products in your scope."));
					return;
				}
				if (data.more) $("<p>", {class: "text-warning", text:
					__("Showing up to 20 products and 50 order references. Refine your search for more detail.")}).appendTo(body);
				const table = headings => {
					const grid = $("<table>", {class: "table table-sm"}).appendTo(
						$("<div>", {class: "table-responsive"}).appendTo(body));
					const head = $("<tr>").appendTo($("<thead>").appendTo(grid));
					for (const label of headings) $("<th>").text(label).appendTo(head);
					return $("<tbody>").appendTo(grid);
				};
				const cell = (row, value) => $("<td>").text(value ?? "—").appendTo(row);
				const stock = table([__("Item Code"), __("Item Name"), __("Internal Model", null, "Sales order list"),
					__("External Model"), __("Warehouse"), __("Actual Qty"), __("Reserved Qty")]);
				for (const item of data.products) {
					for (const wh of item.warehouses.length ? item.warehouses : [{}]) {
						const row = $("<tr>").appendTo(stock);
						for (const value of [item.name, item.item_name, item.custom_internal_model, item.custom_external_model,
							wh.warehouse, quantity(wh.actual_qty, item.uom), quantity(wh.reserved_qty, item.uom)]) cell(row, value);
					}
				}
				$("<h5>").text(__("Open Sales Orders")).appendTo(body);
				if (!data.orders.length) {
					$("<p>", {class: "text-muted"}).text(__("No visible open orders.")).appendTo(body);
					return;
				}
				const orders = table([__("Item Code"), __("Customer PO No"), __("System Order No"),
					__("Delivery Date"), __("Order Delivery Progress"), __("Status")]);
				for (const order of data.orders) {
					const row = $("<tr>").appendTo(orders);
					cell(row, order.product);
					cell(row, order.po_no);
					document_link(cell(row, ""), {source: "formal", number: order.name}, "Sales Order", order.name, dialog);
					cell(row, order.delivery_date && frappe.datetime.str_to_user(order.delivery_date));
					cell(row, order.per_delivered != null ? format_delivery_percent(order.per_delivered) : null);
					cell(row, __(order.status));
				}
			}), __("Product Stock and Orders"), __("Search"));
	}

	function format_archive_delivery_progress(progress) {
		const {matched_qty, qty, review} = progress ?? {};
		if (review || !Number.isFinite(matched_qty) || !Number.isFinite(qty)
			|| qty <= 0 || matched_qty < 0 || matched_qty > qty) {
			return __("Archive needs review");
		}
		return format_delivery_percent(matched_qty / qty * 100, matched_qty > 0);
	}

	function format_delivery_percent(value, has_delivery) {
		const percent = typeof value === "string" && value.trim() ? Number(value) : value;
		if (!Number.isFinite(percent) || percent < 0) return null;
		const delivered = has_delivery ?? (percent > 0);
		const number_format = get_number_format();
		const percent_format = {"#,###": "#,###.##", "#.###": "#.###,##"}[number_format] ?? number_format;
		if (delivered && percent < 0.01) {
			return "<" + format_number(0.01, percent_format, 2) + "%";
		}
		// Keep nearly complete deliveries distinguishable from 100%.
		const display = percent < 100 ? Math.min(99.99, Math.round(percent * 100) / 100) : percent;
		return format_number(display, percent_format, Number.isInteger(display) ? 0 : 2) + "%";
	}

	function format_formal_delivery_progress(order) {
		if (Number(order?.docstatus) !== 1) return null;
		return format_delivery_percent(order.per_delivered);
	}

	function render_status(cell, label, review, color = "gray") {
		const badge = (text, style) => $("<span>", {
			class: `indicator-pill no-indicator-dot ${style}`, text,
		}).appendTo(cell);
		if (label) badge(label, color);
		if (review) badge(__("Archive needs review"), "orange");
		if (!label && !review) cell.text("—");
	}

	function open_progress(row) {
		const args = row.source === "formal" ? {sales_order: row.number} : row.history[0];
		open_detail(__("Delivery Progress"), "get_order_delivery_progress", args, true, render_progress);
	}

	function render_progress(root, data, dialog) {
		const formal = data.source === "formal";
		const progress = formal ? format_delivery_percent(data.percent) : null;
		if (progress != null) {
			$("<p>", {text: __("System delivered {0}", [progress])}).appendTo(root);
		}
		if (!data.items.length) {
			$("<p>", {text: __("No delivery progress details")}).appendTo(root);
			return;
		}
		const grid = $("<div>", {
			class: "aki-history-grid", role: "region", tabindex: 0, "aria-label": __("Delivery Progress"),
		}).appendTo(root);
		const table = $("<table>", {class: "aki-history-table"}).appendTo(grid);
		const header = $("<tr>").appendTo($("<thead>").appendTo(table));
		const headings = [__("Goods Name"), __("Order Quantity")];
		if (formal) headings.push(__("System Delivered Qty"));
		headings.push(__("Matched Historical Qty"), __("Linked Delivery Notes"));
		for (const text of headings) $("<th>", {text, scope: "col"}).appendTo(header);
		const body = $("<tbody>").appendTo(table);
		for (const item of data.items) {
			const tr = $("<tr>").appendTo(body);
			const cell = text => $("<td>", {text}).appendTo(tr);
			cell(item.item_name || item.item_code || "—");
			cell(quantity(item.qty, item.uom));
			if (formal) cell(quantity(item.delivered_qty, item.uom));
			const matched = cell(quantity(item.matched_qty, item.uom));
			if (item.review) $("<div>", {text: __("Archive needs review")}).appendTo(matched);
			const references = cell("");
			for (const note of [...item.deliveries, ...(item.historical_deliveries || [])]) {
				const line = $("<div>").appendTo(references);
				document_link(line, note.reference, "Delivery Note", null, dialog);
				$("<span>", {text: " · " + [
					note.date ? frappe.datetime.str_to_user(note.date) : "",
					quantity(note.qty, note.uom), note.status ? __(note.status) : "",
				].filter(Boolean).join(" · ")}).appendTo(line);
			}
			if (!references.children().length) references.text("—");
		}
	}

	function mount(listview, linked_filters, suppress_shortcut) {
		const {page} = listview;
		const delivery = listview.doctype === "Delivery Note";
		const wrapper = page.wrapper[0];
		let use_register = true;
		let active;
		let start = 0;
		let request;
		let mode = "pending";
		let history_source;
		let filters = {keyword: "", po_no: "", from_date: "", to_date: "", source: "formal", pending_only: 1};
		if (!delivery) {
			listview.settings = {
				...listview.settings,
				formatters: {
					...listview.settings?.formatters,
					per_delivered(_value, _field, doc) {
						// The native renderer passes an empty value for zero. Use the document value.
						const label = format_formal_delivery_progress(doc) ?? "—";
						return `<span class="aki-delivery-progress-value">${frappe.utils.escape_html(label)}</span>`;
					},
				},
			};
		}

		const tools = $("<div>", {class: "aki-order-register-tools"}).insertBefore(page.page_form);
		const modes = $("<div>", {
			class: "btn-group aki-order-register-modes", role: "group", "aria-label": __("Sales data scope"),
		}).appendTo(tools);
		const mode_buttons = new Map();
		const views = frappe.boot.aki_fulfilment_views?.[listview.doctype] || {};
		const tabs = delivery ? [["pending", __("Pending dispatch")], ["all", __("All deliveries")]]
			: [["pending", __("Pending orders")], ["all", __("All orders")]];
		if (!delivery && frappe.boot.aki_amount_protection?.pending?.["Sales Order"]) {
			tabs.push(["price_review", __("Awaiting price review")]);
		}
		for (const [key, label] of [["actionable", __("My Pending Tasks")],
			["waiting", __("Waiting for Previous Step")], ["blocked", __("Needs Attention")]]) {
			if (views[key]) tabs.push([key, label]);
		}
		for (const [value, label] of tabs) {
			const button = $("<button>", {
				type: "button", class: "btn btn-default btn-sm", text: label, "aria-pressed": String(value === mode),
			}).on("click", () => { if (value !== mode) search(value); }).appendTo(modes);
			mode_buttons.set(value, button);
		}
		const register_actions = $("<div>", {class: "aki-order-register-actions"}).appendTo(tools);
		const {doctype} = listview;
		const model = frappe.model;
		const restricted = frappe.boot.aki_amount_protection?.enabled;
		const can_import = !restricted && !frappe.boot.read_only && model?.can_import?.(doctype, null, listview.meta);
		const can_export = !restricted && model?.can_export?.(doctype);
		const can_print = !restricted && model?.can_print?.(doctype);
		const checkboxes = new Map();
		const selected = new Set();
		let select_all, result;
		let saved_scroll;
		let filters_changed = false;

		function button(parent, label, run, style = "btn btn-default btn-sm") {
			return $("<button>", {type: "button", class: style, text: label}).on("click", run).appendTo(parent);
		}
		function menu(label) {
			const root = $("<div>", {class: "dropdown"}).appendTo(register_actions);
			const toggle = $("<button>", {
				type: "button", class: "btn btn-default btn-sm dropdown-toggle", text: label,
				"data-toggle": "dropdown", "aria-haspopup": "true", "aria-expanded": "false",
			}).appendTo(root);
			const items = $("<div>", {class: "dropdown-menu dropdown-menu-right"}).appendTo(root);
			return {root, toggle, add: (text, run) => button(items, text, run, "dropdown-item")};
		}

		if (!delivery && model?.can_read?.("Bin") &&
			["Sales User", "Sales Manager", "System Manager"].some(role => frappe.user_roles?.includes(role))) {
			button(register_actions, __("Product Stock and Orders"), product_progress);
		}
		if (listview.can_create && !frappe.boot.read_only) {
			button(register_actions, delivery ? __("New Delivery Note") : __("Sales Order Entry"), () => {
				if (!delivery && frappe.boot.page_info?.["sales-order-entry"]) frappe.set_route("sales-order-entry");
				else frappe.new_doc(doctype);
			}, "btn btn-primary btn-sm");
		}
		if (can_import) button(register_actions, __("Import"), () => {
			client_akivision.open_inline_import({doctype, list_view: {
				refresh: () => active ? load(0) : listview.refresh(),
			}});
		});
		function export_filters() {
			return {...filters, ...(result.export_source ? {source: result.export_source} : {})};
		}
		function export_blocked() {
			return mode === "price_review" || filters_changed || !result?.total
				|| (result.history_unavailable && !result.export_source)
				|| (result.export_total ?? result.owner_export_total) === 0;
		}
		const download = can_export ? button(register_actions, __("Export"), () => {
			if (export_blocked()) return;
			const names = [...selected];
			const count = names.length || (result.export_total ?? result.owner_export_total ?? result.total);
			if (!count) return frappe.msgprint(__("No matching documents to export."));
			const args = {doctype, filters: export_filters(), expected_total: count,
				...(names.length ? {names} : {})};
			const prompt = names.length ? __("Export the {0} selected system documents?", [names.length])
				: result.owner_export_total != null
					? __("Export only the {0} system documents you own out of {1} matching documents?", [count, result.total])
					: result.export_total != null
						? __("Export the {0} system documents within your export scope?", [count])
						: __("Export the current results across all pages ({0} documents), including any historical records?", [count]);
			frappe.confirm(prompt, () => open_url_post(api + "sales_register_export.download_register", args));
		}) : null;
		const operations = can_print || (delivery && can_export) ? menu(__("Actions")) : null;
		if (can_print) operations.add(__("Customer Reconciliation PDF"), reconcile);
		if (delivery && can_export) operations.add(__("Export reconciliation details"), () => {
			const names = [...selected];
			if (names.length) frappe.confirm(__("Export reconciliation details for {0} documents?", [names.length]),
				() => open_url_post("/api/method/client_akivision.utils.selected_document_export.download_reconciliation_export",
					{document_type: doctype, document_names: names}));
		});
		const more = menu(__("More"));
		more.add(__("Advanced List"), switch_view);
		const update = can_export && can_import && model.can_write(doctype)
			? more.add(__("Update template"), () => {
				if (export_blocked()) return;
				const names = [...selected];
				client_akivision.open_list_export({
					doctype, register_update: {filters: export_filters()},
					get_checked_items: () => names, get_filters_for_args: () => [],
				});
			}) : null;
		more.add(__("Refresh"), () => filters_changed ? search() : load(start));
		const view_button = button(tools, delivery ? __("Return to delivery note search") : __("Return to sales order search"), switch_view);
		async function reconcile() {
			if (!selected.size) return;
			const args = {source_doctype: doctype, document_names: [...selected]};
			const endpoint = "client_akivision.utils.customer_reconciliation_pdf.";
			const {message} = await frappe.call(endpoint + "preview_customer_reconciliation", args);
			if (!message) return;
			const text = __("Generate a reconciliation PDF for {0} documents ({1} lines)?", [args.document_names.length, message.row_count]);
			const summary = [message.company_name, message.customer, format_currency(message.total, message.currency)].join(" · ");
			frappe.confirm(text + "<br>" + frappe.utils.escape_html(summary),
				() => open_url_post("/api/method/" + endpoint + "download_customer_reconciliation_pdf", args));
		}

		function sync_selection() {
			const n = selected.size;
			select_all?.prop("checked", n > 0 && n === checkboxes.size).prop("indeterminate", n > 0 && n < checkboxes.size)
				.prop("disabled", !checkboxes.size);
			operations?.root.toggle(Boolean(result?.can_reconcile));
			operations?.toggle.prop("disabled", !n || filters_changed).text(n ? __("Actions ({0})", [n]) : __("Actions"));
			const disable_export = export_blocked();
			download?.prop("disabled", disable_export)
				.text(n ? __("Export ({0})", [n]) : __("Export"));
			update?.prop("disabled", disable_export);
		}

		function selection_cell(cell, row) {
			if (row.source !== "formal") {
				$("<span>", {class: "aki-register-history-tag", text: __("History", null, "Sales register")}).appendTo(cell);
				return;
			}
			if (row.read_only) return;
			const box = $("<input>", {type: "checkbox", "aria-label": __("Select {0}", [row.number])})
				.on("change", () => {
					if (box.prop("checked")) selected.add(row.number);
					else selected.delete(row.number);
					sync_selection();
				}).appendTo(cell);
			checkboxes.set(row.number, box);
		}

		function clear_selection() {
			selected.clear();
			checkboxes.clear();
			select_all = null;
			sync_selection();
		}

		function task_cell(group, row) {
			if (!filters.task_view) return;
			const cell = group("task", row.task_label || "—");
			if (row.task_issue) $("<div>", {class: "aki-order-register-secondary", text: row.task_issue}).appendTo(cell);
		}

		const panel = $("<section>", {class: "aki-sales-history-panel aki-order-register-panel",
			"aria-label": delivery ? __("Delivery Note Search") : __("Sales Order Search")})
			.hide().insertAfter(listview.$frappe_list);
		const form = $("<form>", {class: "aki-order-register-filters", role: "search"}).appendTo(panel);
		function search_control(name, label, placeholder) {
			const container = $("<label>", {class: "aki-order-register-field aki-order-register-keyword"}).appendTo(form);
			$("<span>", {text: label}).appendTo(container);
			return $("<input>", {
				type: "search", name, class: "form-control input-sm", maxlength: 140, placeholder,
			}).appendTo(container);
		}
		const keyword = delivery
			? search_control("keyword", __("Delivery, order, customer or item"), __("Search deliveries, orders, customers, item codes, models or goods"))
			: search_control("keyword", __("Order, customer or item"), __("Search orders, customers, item codes, models or goods"));
		const po_no = search_control("po_no", __("Customer PO No"),
			__("Enter all or part of the customer order number"));
		const extra_key = delivery ? "dispatch_status" : "sales_person";
		function dispatch_control() {
			const container = $("<label>", {class: "aki-order-register-field"}).appendTo(form);
			$("<span>", {text: __("Dispatch Status")}).appendTo(container);
			const input = $("<select>", {name: extra_key, class: "form-control input-sm"}).appendTo(container);
			for (const value of ["", "Awaiting Warehouse", "Awaiting Stock", "Awaiting Dispatch", "Blocked", "Dispatched"]) {
				$("<option>", {value, text: value ? __(value) : __("All")}).appendTo(input);
			}
			return input;
		}
		const extra = delivery ? dispatch_control() : search_control(extra_key, __("Sales Person"), __("Search sales persons"));
		function date_control(label) {
			const container = $("<label>", {class: "aki-order-register-field"}).appendTo(form);
			$("<span>", {text: label}).appendTo(container);
			return $("<input>", {type: "date", class: "form-control input-sm"}).appendTo(container);
		}
		const first_date = date_control(__("From Date"));
		const last_date = date_control(__("To Date"));
		const company_field = $("<label>", {class: "aki-order-register-field"}).hide().appendTo(form);
		$("<span>", {text: __("Company")}).appendTo(company_field);
		const company = $("<select>", {name: "company", class: "form-control input-sm"}).appendTo(company_field);
		const default_company = $("<option>", {value: "", text: __("All permitted companies")}).appendTo(company);
		let loaded_companies = false;
		function show_companies(show) {
			company_field.toggle(show);
			if (!show || loaded_companies || !frappe.db?.get_list) return;
			loaded_companies = true;
			frappe.db.get_list("Company", {fields: ["name"], limit: 0, order_by: "name asc"}).then(rows => {
				for (const row of rows) {
					$("<option>", {value: row.name, text: row.name}).appendTo(company);
				}
			}).catch(() => { loaded_companies = false; });
		}
		const filter_actions = $("<div>", {class: "aki-order-register-actions"}).appendTo(form);
		let advanced = false;
		const advanced_button = button(filter_actions, __("Advanced Filters"), () => {
			advanced = !advanced;
			advanced_button.attr("aria-expanded", String(advanced));
			show_companies(advanced || Boolean(filters.task_view || company.val()));
		}).attr("aria-expanded", "false");
		const submit = $("<button>", {type: "submit", class: "btn btn-default btn-sm", text: __("Search")}).appendTo(filter_actions);
		$("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Clear Filters")})
			.on("click", () => {
				keyword.val("");
				po_no.val("");
				extra.val("");
				company.val("");
				advanced = false;
				advanced_button.attr("aria-expanded", "false");
				first_date.val("");
				last_date.val("");
				search();
			}).appendTo(filter_actions);

		const info = $("<div>", {class: "aki-history-meta"}).appendTo(panel);
		const date_warning = $("<span>", {
			id: "aki-order-date-warning-" + frappe.dom.get_unique_id(), role: "alert", class: "text-danger",
		}).appendTo(info);
		last_date.attr("aria-describedby", date_warning.attr("id"));
		const status = $("<span>", {role: "status"}).appendTo(info);
		const retry = $("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Retry")})
			.hide().appendTo(info);
		const archive_notice = $("<div>", {class: "aki-history-toolbar"}).hide().appendTo(panel);
		$("<span>", {text: __("Historical workbook not archived yet")}).appendTo(archive_notice);
		const open_import = $("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Open import task")})
			.on("click", () => {
				if (history_source?.can_archive) frappe.set_route("Form", "Data Import", history_source.data_import);
			}).appendTo(archive_notice);
		const grid = $("<div>", {
			class: "aki-history-grid aki-order-register-grid", role: "region", tabindex: 0, "aria-label": __(listview.doctype),
		}).hide().appendTo(panel);
		const footer = $("<div>", {class: "aki-history-footer aki-order-register-footer"}).hide().appendTo(panel);
		const count = $("<span>", {role: "status"}).appendTo(footer);
		const paging = $("<div>", {class: "aki-history-buttons"}).appendTo(footer);
		const previous = $("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Previous page", null, "Sales history")})
			.appendTo(paging);
		const next = $("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Next page", null, "Sales history")})
			.appendTo(paging);

		function show_archive_controls() {
			archive_notice.toggle(mode === "all" && Boolean(history_source && !history_source.archived));
			open_import.toggle(Boolean(history_source?.can_archive));
		}

		function render(data) {
			grid.empty().scrollTop(0).toggle(Boolean(data.rows.length));
			if (!data.rows.length) return;
			const table = $("<table>", {class: "aki-history-table aki-order-register-table"}).appendTo(grid);
			const headings = delivery ? [
				["delivery-number", __("Delivery Note No")], ["po", __("Customer PO No")], ["system-order", __("System Order No")],
				["date", __("Delivery Note Date", null, "Sales history")], ["customer", __("Customer")],
				["internal-model", __("Internal Model", null, "Sales order list")],
				["external-model", __("External Model")], ["goods", __("Goods Name")],
				["qty", __("Quantity")], ["uom", __("UOM")], ["dispatch", __("Dispatch Status")], ["status", __("Status")],
			] : [
				["po", __("Customer PO No")], ["system-order", __("System Order No")],
				["date", __("Order Date", null, "Sales history")], ["date", __("Delivery Date")], ["customer", __("Customer")],
				["internal-model", __("Internal Model", null, "Sales order list")],
				["external-model", __("External Model")], ["goods", __("Goods Name")], ["qty", __("Quantity")],
			];
			if (!delivery) {
				if (data.read_prices) headings.push(["unit-price", __("Tax Inclusive Price")]);
				if (data.read_amounts) headings.push(["amount", __("Order Total Amount")]);
				headings.push(["delivery-progress", __("Delivery Progress")], ["status", __("Status")],
					["sales-person", __("Sales Person")]);
			}
			if (filters.task_view) {
				const customer = headings.findIndex(([name]) => name === "customer");
				headings.splice(customer + 1, 0, ["task", __("Current Task")]);
			}
			const header = $("<tr>").appendTo($("<thead>").appendTo(table));
			const selection = $("<th>", {class: "aki-order-column-select", scope: "col"}).appendTo(header);
			select_all = $("<input>", {type: "checkbox", "aria-label": __("Select system records on this page")})
				.on("change", () => {
					const checked = select_all.prop("checked");
					selected.clear();
					for (const [name, box] of checkboxes) {
						box.prop("checked", checked);
						if (checked) selected.add(name);
					}
					sync_selection();
				}).appendTo(selection);
			for (const [column, label] of headings) {
				$("<th>", {class: "aki-order-column-" + column, text: label, scope: "col"}).appendTo(header);
			}
			for (const row of data.rows) {
				if (delivery) render_delivery(table, row);
				else render_order(table, row, data);
			}
		}

		function render_delivery(table, row) {
			const body = $("<tbody>").appendTo(table);
			const items = row.items?.length ? row.items : [{}];
			for (const [index, item] of items.entries()) {
				const tr = $("<tr>").appendTo(body);
				const cell = (column, text, rowspan = 1) =>
					$("<td>", {class: "aki-order-column-" + column, text, rowspan}).appendTo(tr);
				const group = (column, text) => cell(column, text, items.length);
				if (!index) {
					selection_cell(group("select", ""), row);
					const number = row.display_number || row.original_number || row.number;
					const formal = row.source === "formal" && row.number;
					const history = row.history || [];
					const delivery_number = group("delivery-number", formal || history.length ? "" : number || "—");
					if (formal) document_link(delivery_number, row, "Delivery Note", number);
					for (const [history_index, ref] of history.entries()) {
						const primary = !formal && history_index === 0;
						const target = primary ? delivery_number
							: $("<div>", {class: "aki-order-register-secondary"}).appendTo(delivery_number);
						document_link(target, {...ref, source: "archive"}, "Delivery Note",
							primary ? number : __("Historical delivery details"));
					}
				}
				const po_no = item.po_no ?? row.po_no;
				const row_link = item.order?.source === "formal";
				const order = cell("po", item.order && (po_no || !row_link) ? "" : po_no || "—");
				if (item.order && (po_no || !row_link)) {
					document_link(order, item.order, "Sales Order", po_no || __("Historical order details"));
				}
				const system_number = cell("system-order", row_link ? "" : "—");
				if (row_link) document_link(system_number, item.order, "Sales Order", item.order.number);
				if (item.review) $("<div>", {class: "aki-order-register-secondary", text: __("Archive needs review")}).appendTo(order);
				if (!index) {
					group("date", row.date ? frappe.datetime.str_to_user(row.date) : "—");
					group("customer", row.customer_name || "—");
					task_cell(group, row);
				}
				cell("internal-model", item.internal_model || "—");
				cell("external-model", item.external_model || "—");
				cell("goods", item.goods_name || "—");
				cell("qty", quantity(item.qty));
				cell("uom", item.uom ? __(item.uom) : "—");
				if (!index) {
					const label = row.status ? __(row.status) : (row.source === "archive" ? __("Archived sales records") : "");
					group("dispatch", row.dispatch_status ? __(row.dispatch_status) : "—");
					render_status(group("status", ""), label, row.review);
				}
			}
		}

		function progress_button(cell, row, label) {
			$("<button>", {type: "button", class: "aki-order-register-link aki-delivery-progress-value", text: label})
				.on("click", () => open_progress(row)).appendTo(cell);
		}

		function render_order(table, row, data) {
			const body = $("<tbody>").appendTo(table);
			const items = row.items?.length ? row.items : [{}];
			const formal = row.source === "formal";
			const price_currency = formal ? row.currency : row.unit_price_currency;
			for (const [index, item] of items.entries()) {
				const tr = $("<tr>").appendTo(body);
				const cell = (column, text, rowspan = 1) =>
					$("<td>", {class: "aki-order-column-" + column, text, rowspan}).appendTo(tr);
				const order_cell = (column, text) => cell(column, text, items.length);
				if (!index) {
					selection_cell(order_cell("select", ""), row);
					const po = order_cell("po", formal || !row.po_no ? row.po_no || "—" : "");
					for (const ref of row.history || []) {
						const primary = !formal && row.po_no;
						let label = __("Historical order details");
						if (primary) label = row.po_no;
						else if (!formal && row.number) label = __("Original Order No {0}", [row.number]);
						$("<button>", {
							type: "button", class: "aki-order-register-link" + (primary ? "" : " aki-order-register-related"),
							text: label,
							title: [__("Historical order details"), formal ? "" : row.number, `${__("Excel row")} ${ref.row}`]
								.filter(Boolean).join(" · "),
						}).on("click", () => open_archive(ref)).appendTo(po);
					}
					const system_order = order_cell("system-order", formal ? "" : "—");
					if (formal) document_link(system_order, row, "Sales Order", row.number);
					order_cell("date", row.date ? frappe.datetime.str_to_user(row.date) : "—");
					order_cell("date", row.delivery_date ? frappe.datetime.str_to_user(row.delivery_date) : "—");
					const customer = order_cell("customer", row.customer_name || row.customer_code || "—");
					if (row.customer_name && row.customer_code && row.customer_name !== row.customer_code) {
						$("<div>", {class: "aki-order-register-secondary", text: row.customer_code}).appendTo(customer);
					}
					task_cell(order_cell, row);
				}

				const model = cell("internal-model", item.internal_model || "—");
				if (!formal && item.item_code) model.attr("title", `${__("Item Code")} ${item.item_code}`);
				cell("external-model", item.external_model || "—");
				cell("goods", item.goods_name || "—");
				cell("qty", item.qty == null ? "—" : format_number(item.qty, null, Number.isInteger(item.qty) ? 0 : undefined));
				if (data.read_prices) {
					cell("unit-price", item.unit_price == null ? "—" : price_currency
						? format_currency(item.unit_price, price_currency) : format_number(item.unit_price));
				}

				if (!index && data.read_amounts) {
					order_cell("amount", row.amount_review ? __("Archive needs review")
						: row.amount != null && row.currency ? format_currency(row.amount, row.currency) : "—");
				}
				if (!formal) {
					const progress = item.delivery_progress;
					const progress_cell = cell("delivery-progress", "");
					const text = format_archive_delivery_progress(progress);
					if (progress) progress_button(progress_cell, row, text);
					else progress_cell.text(text);
				}
				if (index) continue;
				if (formal) {
					const text = format_formal_delivery_progress(row.indicator);
					const progress = order_cell("delivery-progress", text == null ? "—" : "");
					if (text != null) progress_button(progress, row, text);
				}
				const state = row.display_status || row.status;
				const label = formal && state ? __(state) : state;
				render_status(order_cell("status", ""), label, row.review, formal ? status_colors[state] : undefined);
				order_cell("sales-person", row.sales_person?.join(", ") || "—");
			}
		}

		async function load(offset, restore = false) {
			request?.abort();
			result = null;
			clear_selection();
			if (!restore) saved_scroll = null;
			start = offset;
			const current = new AbortController();
			request = current;
			const {signal} = current;
			status.text(__("Loading..."));
			grid.empty().hide().attr("aria-busy", "true");
			footer.hide();
			retry.hide();
			previous.prop("disabled", true);
			next.prop("disabled", true);
			try {
				const data = await query(delivery ? "get_deliveries" : "get_orders", {...filters, start: offset}, signal, delivery);
				if (signal.aborted) return;
				for (const [input, key, readable] of [[po_no, "po_no", data.read_po_no],
					[extra, extra_key, delivery ? data.read_dispatch : data.read_sales_person]]) {
					input.closest("label").toggle(readable !== false);
					if (readable === false) {
						input.val("");
						if (filters[key]) {
							filters[key] = "";
							return load(0);
						}
					}
				}
				if (data.task_company && !filters.company) {
					default_company.text(__("Default Company") + " · " + data.task_company);
					filters.company = data.task_company;
				}
				if (filters.source !== "formal" && !data.history_unavailable) {
					history_source = data.history_source;
					show_archive_controls();
				}
				if (data.total && offset >= data.total) {
					return load(Math.floor((data.total - 1) / data.page_size) * data.page_size);
				}
				render(data);
				result = data;
				sync_selection();
				listview._akiRefreshUnread?.();
				if (saved_scroll) {
					grid.scrollTop(saved_scroll.top).scrollLeft(saved_scroll.left);
					saved_scroll = null;
				}
				status.text(data.history_unavailable
					? (delivery ? __("Historical deliveries are temporarily unavailable.") : __("Historical orders are temporarily unavailable."))
					: "");
				retry.toggle(Boolean(data.history_unavailable));
				if (!data.total && !data.history_unavailable) {
					status.text(delivery ? __("No matching deliveries") : __("No matching sales orders"));
				}
				footer.toggle(Boolean(data.total));
				paging.toggle(data.total > data.page_size);
				const counts = [offset + 1, offset + data.rows.length, data.total];
				count.text(delivery ? __("Deliveries {0}–{1} of {2}", counts) : __("Orders {0}–{1} of {2}", counts));
				previous.prop("disabled", offset === 0).off("click").on("click", () => load(offset - data.page_size));
				next.prop("disabled", offset + data.page_size >= data.total).off("click").on("click", () => load(offset + data.page_size));
			} catch {
				if (signal.aborted) return;
				result = null;
				clear_selection();
				grid.empty().hide();
				footer.hide();
				status.text(delivery ? __("The delivery list could not be loaded.") : __("The order list could not be loaded."));
				retry.show();
			} finally {
				if (!signal.aborted) grid.removeAttr("aria-busy");
			}
		}

		function validate_dates() {
			const from_date = first_date.val();
			const to_date = last_date.val();
			const invalid = from_date && to_date && from_date > to_date;
			date_warning.text(invalid
				? (delivery ? __("Choose a valid delivery date range.") : __("Choose a valid order date range.")) : "");
			last_date.attr("aria-invalid", invalid ? "true" : null);
			return invalid ? null : {from_date, to_date};
		}

		function search(next_mode = mode) {
			const dates = validate_dates();
			if (!dates) return;
			mode = next_mode;
			for (const [value, button] of mode_buttons) button.attr("aria-pressed", String(value === mode));
			show_archive_controls();
			const task_view = views[mode] ? mode : "";
			filters = {
				keyword: keyword.val().trim(), po_no: po_no.val().trim(), ...dates,
				source: mode === "all" ? "all" : "formal", pending_only: Number(mode === "pending"),
			};
			if (task_view) filters.task_view = task_view;
			if (mode === "price_review") filters.review_only = 1;
			if (extra.val()?.trim()) filters[extra_key] = extra.val().trim();
			if (company.val()) filters.company = company.val();
			default_company.text(task_view ? __("Default Company") : __("All permitted companies"));
			show_companies(advanced || Boolean(task_view || filters.company));
			filters_changed = false;
			submit.toggleClass("btn-primary", false).toggleClass("btn-default", true);
			load(0);
		}
		form.on("input change", () => {
			filters_changed = true;
			submit.toggleClass("btn-default", false).toggleClass("btn-primary", true);
			selected.clear();
			for (const box of checkboxes.values()) box.prop("checked", false);
			sync_selection();
		});
		form.on("submit", event => {
			event.preventDefault();
			search();
		});
		first_date.add(last_date).on("input", validate_dates);
		retry.on("click", () => load(start));

		function pause() {
			remember_scroll();
			request?.abort();
			clear_selection();
			document.removeEventListener("keydown", suppress_shortcut);
		}
		// Desk hides the page before emitting "hide". A hidden grid reports both offsets as zero.
		function remember_scroll() {
			if (active && result && grid[0]?.getClientRects().length) {
				saved_scroll = {top: grid.scrollTop(), left: grid.scrollLeft()};
			}
		}
		grid.on("scroll pointerdown keydown click", remember_scroll);
		function show_view(with_native_filters = false) {
			const landing = !with_native_filters && ["pending", "actionable"].find(key =>
				mode_buttons.has(key) && client_akivision.job_home?.take_view(doctype, key));
			if (landing) {
				use_register = true;
				form[0].reset();
				advanced = false;
				advanced_button.attr("aria-expanded", "false");
			}
			const show = use_register && !with_native_filters;
			if (!show && active) pause();
			active = show;
			modes.toggle(active);
			register_actions.toggle(active);
			view_button.toggle(!active);
			page.wrapper.toggleClass("aki-sales-history-active", active);
			panel.toggle(active);
			if (active) {
				if (listview.get_checked_items?.(true)?.length) listview.clear_checked_items();
				document.addEventListener("keydown", suppress_shortcut);
				if (landing) search(landing);
				else load(start, true);
			} else {
				listview.set_result_height();
				listview._akiRefreshUnread?.();
			}
		}
		function switch_view() {
			use_register = !active;
			if (use_register && window.location.search) {
				const url = new URL(window.location.href);
				url.search = "";
				window.history.replaceState(window.history.state, "", url);
			}
			show_view();
			if (!active) listview.update_url_with_filters();
		}
		page.wrapper.on("hide.akiUnifiedSalesOrders", event => {
			if (event.target !== wrapper) return;
			pause();
		});
		page.wrapper.on("show.akiUnifiedSalesOrders", event => {
			if (event.target !== wrapper) return;
			show_view(Boolean(window.location.search || frappe.has_route_options()));
		});
		const update_native_url = listview.update_url_with_filters.bind(listview);
		listview.update_url_with_filters = () => {
			// A background refresh of the native list must not turn this entry into a filtered link.
			if (!active) update_native_url();
		};
		listview._akiRegister = {
			get active() { return active; },
			get names() { return [...checkboxes.keys()]; },
			grid,
		};
		show_view(linked_filters);
	}

	return {mount};
})();
