frappe.provide("client_akivision.unified_sales_orders");

client_akivision.unified_sales_orders = (function () {
	const api = "/api/method/client_akivision.client_akivision.api.";
	const delivery_fields = ["advance_payment_status", "skip_delivery_note", "per_delivered", "delivery_date"];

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

	function document_link(cell, reference, doctype, label, dialog) {
		if (reference.source === "formal") {
			$("<a>", {
				class: "aki-order-register-link", href: frappe.utils.get_form_link(doctype, reference.number),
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

	function formal_indicator(row) {
		const state = row.indicator;
		if (state?.docstatus !== 1 || !row.status) return null;
		const indicator = frappe.listview_settings["Sales Order"].get_indicator?.({
			...state, status: row.status, grand_total: row.amount,
		});
		if (!indicator) return null;
		const rule = indicator[2];
		if (rule === `status,=,${row.status}` || rule === "advance_payment_status,=,Requested") return indicator;
		if (!delivery_fields.every(field => Object.hasOwn(state, field))) return null;
		// The native overdue rule takes precedence over amount-dependent delivery and billing rules.
		const overdue = rule?.includes("|delivery_date,<,Today|");
		const billing_visible = row.amount != null && Object.hasOwn(state, "per_billed");
		return overdue || billing_visible ? indicator : null;
	}

	function mount(listview, linked_filters, suppress_shortcut) {
		const {page} = listview;
		const delivery = listview.doctype === "Delivery Note";
		const wrapper = page.wrapper[0];
		let use_register = true;
		let active;
		let start = 0;
		let request;
		let mode = delivery ? "current" : "pending";
		let history_source;
		let filters = {keyword: "", from_date: "", to_date: "", source: "formal"};
		if (!delivery) {
			filters.pending_only = 1;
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
		const tabs = delivery ? [["current", __("Current deliveries")], ["all", __("All deliveries")]]
			: [["pending", __("Pending orders")], ["all", __("All orders")]];
		for (const [value, label] of tabs) {
			const button = $("<button>", {
				type: "button", class: "btn btn-default btn-sm", text: label, "aria-pressed": String(value === mode),
			}).on("click", () => { if (value !== mode) search(value); }).appendTo(modes);
			mode_buttons.set(value, button);
		}
		const actions = $("<div>", {class: "aki-order-register-actions"}).appendTo(tools);
		if (!delivery && frappe.model?.can_read?.("Bin") &&
			["Sales User", "Sales Manager", "System Manager"].some(role => frappe.user_roles?.includes(role))) {
			$("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Product Stock and Orders")})
				.on("click", product_progress).appendTo(actions);
		}
		const create_button = !delivery && listview.can_create && !frappe.boot.read_only ? $("<button>", {
			type: "button", class: "btn btn-primary btn-sm", text: __("Sales Order Entry"),
		}).on("click", () => {
			if (frappe.boot.page_info?.["sales-order-entry"]) frappe.set_route("sales-order-entry");
			else frappe.new_doc(listview.doctype);
		}).appendTo(actions) : null;
		const view_button = $("<button>", {type: "button", class: "btn btn-default btn-sm"}).appendTo(actions);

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
			? search_control("keyword", __("Delivery, order or customer"), __("Search delivery numbers, orders or customers"))
			: search_control("keyword", __("Order or customer"), __("Search orders, customers or archived items"));
		const po_no = delivery ? null : search_control("po_no", __("Customer PO No"),
			__("Enter all or part of the customer order number"));
		function date_control(label) {
			const container = $("<label>", {class: "aki-order-register-field"}).appendTo(form);
			$("<span>", {text: label}).appendTo(container);
			return $("<input>", {type: "date", class: "form-control input-sm"}).appendTo(container);
		}
		const first_date = date_control(__("From Date"));
		const last_date = date_control(__("To Date"));
		const filter_actions = $("<div>", {class: "aki-order-register-actions"}).appendTo(form);
		$("<button>", {type: "submit", class: "btn btn-default btn-sm", text: __("Search")}).appendTo(filter_actions);
		$("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Clear Filters")})
			.on("click", () => {
				keyword.val("");
				po_no?.val("");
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
				["delivery-number", __("Delivery Note No")], ["po", __("Customer PO No")],
				["date", __("Delivery Note Date", null, "Sales history")], ["customer", __("Customer")],
				["internal-model", __("Internal Model", null, "Sales order list")],
				["external-model", __("External Model")], ["goods", __("Goods Name")],
				["qty", __("Quantity")], ["uom", __("UOM")], ["status", __("Status")],
			] : [
				["po", __("Customer PO No")], ["system-order", __("System Order No")],
				["date", __("Order Date", null, "Sales history")], ["customer", __("Customer")],
				["internal-model", __("Internal Model", null, "Sales order list")],
				["external-model", __("External Model")], ["goods", __("Goods Name")], ["qty", __("Quantity")],
			];
			if (!delivery) {
				if (data.read_prices) headings.push(["unit-price", __("Tax Inclusive Price")]);
				if (data.read_amounts) headings.push(["amount", __("Order Total Amount")]);
				headings.push(["delivery-progress", __("Delivery Progress")], ["status", __("Status")],
					["sales-person", __("Sales Person")]);
			}
			const header = $("<tr>").appendTo($("<thead>").appendTo(table));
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
				const order = cell("po", item.order ? "" : po_no || "—");
				if (item.order) {
					document_link(order, item.order, "Sales Order", po_no || __("Open Sales Order"));
				}
				if (item.review) $("<div>", {class: "aki-order-register-secondary", text: __("Archive needs review")}).appendTo(order);
				if (!index) {
					group("date", row.date ? frappe.datetime.str_to_user(row.date) : "—");
					group("customer", row.customer_name || "—");
				}
				cell("internal-model", item.internal_model || "—");
				cell("external-model", item.external_model || "—");
				cell("goods", item.goods_name || "—");
				cell("qty", quantity(item.qty));
				cell("uom", item.uom ? __(item.uom) : "—");
				if (!index) {
					const label = row.status ? __(row.status) : (row.source === "archive" ? __("Archived sales records") : "");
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
					if (formal) {
						$("<a>", {
							class: "aki-order-register-link", href: frappe.utils.get_form_link("Sales Order", row.number), text: row.number,
						}).appendTo(system_order);
					}
					order_cell("date", row.date ? frappe.datetime.str_to_user(row.date) : "—");
					const customer = order_cell("customer", row.customer_name || row.customer_code || "—");
					if (row.customer_name && row.customer_code && row.customer_name !== row.customer_code) {
						$("<div>", {class: "aki-order-register-secondary", text: row.customer_code}).appendTo(customer);
					}
				}

				cell("internal-model", item.internal_model || "—");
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
				const indicator = formal ? formal_indicator(row) : null;
				const label = formal && row.status ? __(row.status) : row.status;
				render_status(order_cell("status", ""), indicator?.[0] || label, row.review, indicator?.[1]);
				order_cell("sales-person", row.sales_person?.join(", ") || "—");
			}
		}

		async function load(offset) {
			request?.abort();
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
				if (po_no) {
					const can_read = data.read_po_no !== false;
					po_no.closest("label").toggle(can_read);
					if (!can_read) {
						po_no.val("");
						// A cached list may still have a filter the user can no longer see.
						if (filters.po_no) {
							filters.po_no = "";
							return load(0);
						}
					}
				}
				if (filters.source !== "formal" && !data.history_unavailable) {
					history_source = data.history_source;
					show_archive_controls();
				}
				if (data.total && offset >= data.total) {
					return load(Math.floor((data.total - 1) / data.page_size) * data.page_size);
				}
				render(data);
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
			filters = {
				keyword: keyword.val().trim(), ...dates, source: mode === "all" ? "all" : "formal",
			};
			if (!delivery) {
				filters.pending_only = Number(mode === "pending");
				filters.po_no = po_no.val().trim();
			}
			load(0);
		}
		form.on("submit", event => {
			event.preventDefault();
			search();
		});
		first_date.add(last_date).on("input", validate_dates);
		retry.on("click", () => load(start));

		function show_view(with_native_filters = false) {
			// A deliberate job switch can revisit a cached list left on All Orders.
			const from_home = !delivery && !with_native_filters
				&& client_akivision.job_home?.take_view(listview.doctype, "pending");
			if (from_home) {
				use_register = true;
				listview._akiSteps?.showAll?.();
				form[0].reset();
			}
			active = use_register && !with_native_filters;
			const delivery_view = active ? __("Work with current delivery notes") : __("Return to delivery note search");
			view_button.text(delivery ? delivery_view : (active ? __("Work with current orders") : __("Return to sales order search")));
			modes.toggle(active);
			create_button?.toggle(active);
			page.wrapper.toggleClass("aki-sales-history-active", active);
			panel.toggle(active);
			if (active) {
				document.addEventListener("keydown", suppress_shortcut);
				if (from_home) search("pending");
				else load(start);
			} else {
				request?.abort();
				document.removeEventListener("keydown", suppress_shortcut);
				listview.set_result_height();
			}
		}
		view_button.on("click", () => {
			use_register = !active;
			if (use_register && window.location.search) {
				const url = new URL(window.location.href);
				url.search = "";
				window.history.replaceState(window.history.state, "", url);
			}
			show_view();
			if (!active) listview.update_url_with_filters();
		});
		page.wrapper.on("hide.akiUnifiedSalesOrders", event => {
			if (event.target !== wrapper) return;
			request?.abort();
			document.removeEventListener("keydown", suppress_shortcut);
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
		show_view(linked_filters);
	}

	return {mount};
})();
