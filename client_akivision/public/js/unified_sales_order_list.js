frappe.provide("client_akivision.unified_sales_orders");

client_akivision.unified_sales_orders = (function () {
	const api = "/api/method/client_akivision.client_akivision.api.unified_sales_orders.";
	const delivery_fields = ["advance_payment_status", "skip_delivery_note", "per_delivered", "delivery_date"];

	async function query(method, args, signal) {
		const response = await fetch(api + method + "?" + new URLSearchParams(args), {
			headers: {Accept: "application/json"}, cache: "no-store", signal,
		});
		if (!response.ok) throw new Error("Order query failed");
		return (await response.json()).message;
	}

	function open_archive(reference) {
		const dialog = new frappe.ui.Dialog({
			title: __("Historical order details"), size: "extra-large",
			fields: [{fieldtype: "HTML", fieldname: "history"}],
		});
		const request = new AbortController();
		dialog.$wrapper.one("hidden.bs.modal", () => request.abort());
		const body = dialog.fields_dict.history.$wrapper;
		body.text(__("Loading historical records..."));
		dialog.show();
		query("get_archived_order", reference, request.signal).then(data => {
			if (request.signal.aborted) return;
			body.empty();
			client_akivision.sales_history.render_order_detail(body, data);
		}).catch(() => {
			if (!request.signal.aborted) body.text(__("The historical order could not be loaded. Refresh the list and try again."));
		});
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
		const wrapper = page.wrapper[0];
		let use_register = true;
		let active;
		let start = 0;
		let request;
		let mode = "pending";
		let history_source;
		let filters = {keyword: "", from_date: "", to_date: "", source: "formal", pending_only: 1};

		const tools = $("<div>", {class: "aki-order-register-tools"}).insertBefore(page.page_form);
		const modes = $("<div>", {
			class: "aki-order-register-modes", role: "group", "aria-label": __("Sales data scope"),
		}).appendTo(tools);
		const mode_buttons = new Map();
		for (const [value, label] of [["pending", __("Pending orders")], ["all", __("All orders")]]) {
			const button = $("<button>", {
				type: "button", class: "btn btn-sm", text: label, "aria-pressed": String(value === mode),
			}).on("click", () => { if (value !== mode) search(value); }).appendTo(modes);
			mode_buttons.set(value, button);
		}
		const actions = $("<div>", {class: "aki-order-register-actions"}).appendTo(tools);
		const view_button = $("<button>", {type: "button", class: "btn btn-default btn-sm"}).appendTo(actions);
		const create_button = listview.can_create && !frappe.boot.read_only ? $("<button>", {
			type: "button", class: "btn btn-primary btn-sm", text: __("Sales Order Entry"),
		}).on("click", () => {
			if (frappe.boot.page_info?.["sales-order-entry"]) frappe.set_route("sales-order-entry");
			else frappe.new_doc(listview.doctype);
		}).appendTo(actions) : null;

		const panel = $("<section>", {class: "aki-sales-history-panel aki-order-register-panel", "aria-label": __("Sales Order Search")})
			.hide().insertAfter(listview.$frappe_list);
		const form = $("<form>", {class: "aki-order-register-filters", role: "search"}).appendTo(panel);
		const search_label = $("<label>", {class: "aki-order-register-field aki-order-register-keyword"}).appendTo(form);
		$("<span>", {text: __("Order or customer")}).appendTo(search_label);
		const keyword = $("<input>", {
			type: "search", class: "form-control input-sm", maxlength: 140,
			placeholder: __("Search orders, customers or archived items"),
		}).appendTo(search_label);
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
			class: "aki-history-grid aki-order-register-grid", role: "region", tabindex: 0, "aria-label": __("Sales Order"),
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
			const headings = [
				["po", __("Customer PO No")], ["system-order", __("System Order No")],
				["date", __("Order Date", null, "Sales history")], ["customer", __("Customer")],
				["internal-model", __("Internal Model", null, "Sales order list")],
				["external-model", __("External Model")], ["goods", __("Goods Name")], ["qty", __("Quantity")],
			];
			if (data.read_prices) headings.push(["unit-price", __("Tax Inclusive Price")]);
			if (data.read_amounts) headings.push(["amount", __("Order Total Amount")]);
			headings.push(["status", __("Status")], ["sales-person", __("Sales Person")]);
			const header = $("<tr>").appendTo($("<thead>").appendTo(table));
			for (const [column, label] of headings) {
				$("<th>", {class: "aki-order-column-" + column, text: label, scope: "col"}).appendTo(header);
			}
			for (const row of data.rows) render_order(table, row, data);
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

				if (index) continue;
				if (data.read_amounts) {
					order_cell("amount", row.amount_review ? __("Archive needs review")
						: row.amount != null && row.currency ? format_currency(row.amount, row.currency) : "—");
				}
				const indicator = formal ? formal_indicator(row) : null;
				const label = formal && row.status ? __(row.status) : row.status;
				const status_cell = order_cell("status", indicator ? "" : label || (row.review ? "" : "—"));
				if (indicator) {
					$("<span>", {class: `indicator-pill no-indicator-dot ${indicator[1]}`, text: indicator[0]}).appendTo(status_cell);
				}
				if (row.review) $("<span>", {class: "indicator-pill orange", text: __("Archive needs review")}).appendTo(status_cell);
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
				const data = await query("get_orders", {...filters, start: offset}, signal);
				if (signal.aborted) return;
				if (filters.source !== "formal" && !data.history_unavailable) {
					history_source = data.history_source;
					show_archive_controls();
				}
				if (data.total && offset >= data.total) {
					return load(Math.floor((data.total - 1) / data.page_size) * data.page_size);
				}
				render(data);
				status.text(data.history_unavailable ? __("Historical orders are temporarily unavailable.") : "");
				retry.toggle(Boolean(data.history_unavailable));
				if (!data.total && !data.history_unavailable) status.text(__("No matching sales orders"));
				footer.toggle(Boolean(data.total));
				paging.toggle(data.total > data.page_size);
				count.text(__("Orders {0}–{1} of {2}", [offset + 1, offset + data.rows.length, data.total]));
				previous.prop("disabled", offset === 0).off("click").on("click", () => load(offset - data.page_size));
				next.prop("disabled", offset + data.page_size >= data.total).off("click").on("click", () => load(offset + data.page_size));
			} catch {
				if (signal.aborted) return;
				grid.empty().hide();
				footer.hide();
				status.text(__("The order list could not be loaded."));
				retry.show();
			} finally {
				if (!signal.aborted) grid.removeAttr("aria-busy");
			}
		}

		function validate_dates() {
			const from_date = first_date.val();
			const to_date = last_date.val();
			const invalid = from_date && to_date && from_date > to_date;
			date_warning.text(invalid ? __("Choose a valid order date range.") : "");
			last_date.attr("aria-invalid", invalid ? "true" : null);
			return invalid ? null : {from_date, to_date};
		}

		function search(next_mode = mode) {
			const dates = validate_dates();
			if (!dates) return;
			mode = next_mode;
			const pending = mode === "pending";
			for (const [value, button] of mode_buttons) button.attr("aria-pressed", String(value === mode));
			show_archive_controls();
			filters = {
				keyword: keyword.val().trim(), ...dates, source: pending ? "formal" : "all", pending_only: Number(pending),
			};
			load(0);
		}
		form.on("submit", event => {
			event.preventDefault();
			search();
		});
		first_date.add(last_date).on("input", validate_dates);
		retry.on("click", () => load(start));

		function show_view(with_native_filters = false) {
			active = use_register && !with_native_filters;
			view_button.text(active ? __("Work with current orders") : __("Return to sales order search"));
			tools.toggleClass("aki-order-register-native", !active);
			modes.toggle(active);
			create_button?.toggle(active);
			page.wrapper.toggleClass("aki-sales-history-active", active);
			panel.toggle(active);
			if (active) {
				document.addEventListener("keydown", suppress_shortcut);
				load(start);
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
