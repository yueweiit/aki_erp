frappe.provide("client_akivision.unified_sales_orders");

client_akivision.unified_sales_orders = (function () {
	const api = "/api/method/client_akivision.client_akivision.api.unified_sales_orders.";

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

	function mount(listview, linked_filters, suppress_shortcut) {
		const {page} = listview;
		const wrapper = page.wrapper[0];
		let active = !linked_filters;
		let return_to_list = false;
		let start = 0;
		let request;
		let filters = {keyword: "", company: "", from_date: "", to_date: "", source: "all"};

		const tools = $("<div>", {class: "aki-order-register-tools"}).insertBefore(page.page_form);
		const view_button = $("<button>", {type: "button", class: "btn btn-default btn-sm"}).appendTo(tools);
		const panel = $("<section>", {class: "aki-sales-history-panel aki-order-register-panel", "aria-label": __("Sales Order Search")})
			.hide().insertAfter(listview.$frappe_list);
		const form = $("<form>", {class: "aki-order-register-filters", role: "search"}).appendTo(panel);
		const search_label = $("<label>").appendTo(form);
		$("<span>", {text: __("Order or customer")}).appendTo(search_label);
		const keyword = $("<input>", {
			type: "search", class: "form-control input-sm", maxlength: 140,
			placeholder: __("Search orders, customers or archived items"),
		}).appendTo(search_label);
		const company_box = $("<div>").appendTo(form);
		const company = frappe.ui.form.make_control({
			parent: company_box, doctype: listview.doctype, doc: {doctype: listview.doctype},
			df: {fieldtype: "Link", fieldname: "company", label: __("Company"), options: "Company"},
			render_input: true,
		});

		function date_control(label) {
			const container = $("<label>").appendTo(form);
			$("<span>", {text: label}).appendTo(container);
			return $("<input>", {type: "date", class: "form-control input-sm"}).appendTo(container);
		}
		const first_date = date_control(__("From Date"));
		const last_date = date_control(__("To Date"));
		const source_label = $("<label>").appendTo(form);
		$("<span>", {text: __("Source")}).appendTo(source_label);
		const source = $("<select>", {class: "form-control input-sm"}).appendTo(source_label);
		for (const [value, label] of [
			["all", __("All orders")], ["formal", __("Current sales records")], ["archive", __("Archived sales records")],
		]) {
			$("<option>", {value, text: label}).appendTo(source);
		}
		$("<button>", {type: "submit", class: "btn btn-primary btn-sm", text: __("Search")}).appendTo(form);
		if (listview.can_create && !frappe.boot.read_only) {
			$("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Sales Order Entry")})
				.on("click", () => {
					return_to_list = true;
					if (frappe.boot.page_info?.["sales-order-entry"]) frappe.set_route("sales-order-entry");
					else frappe.new_doc(listview.doctype);
				}).appendTo(form);
		}

		const info = $("<div>", {class: "aki-history-meta"}).appendTo(panel);
		const status = $("<span>", {role: "status"}).appendTo(info);
		const retry = $("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Retry")})
			.hide().appendTo(info);
		const grid = $("<div>", {class: "aki-history-grid", role: "region", tabindex: 0, "aria-label": __("Sales Order")})
			.appendTo(panel);
		const footer = $("<div>", {class: "aki-history-footer"}).hide().appendTo(panel);
		const count = $("<span>", {role: "status"}).appendTo(footer);
		const paging = $("<div>", {class: "aki-history-buttons"}).appendTo(footer);
		const previous = $("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Previous page", null, "Sales history")})
			.appendTo(paging);
		const next = $("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Next page", null, "Sales history")})
			.appendTo(paging);

		function render(data) {
			grid.empty();
			const table = $("<table>", {class: "aki-history-table aki-order-register-table"}).appendTo(grid);
			const headings = [
				__("Source"), __("Order Date", null, "Sales history"), __("Company"), __("Customer Code"),
				__("Customer Name"), __("Sales Order"), __("Customer PO No"), __("Status"),
			];
			if (data.read_amounts) headings.push(__("Tax-inclusive Order Amount"));
			const header = $("<tr>").appendTo($("<thead>").appendTo(table));
			for (const label of headings) $("<th>", {text: label, scope: "col"}).appendTo(header);
			const body = $("<tbody>").appendTo(table);
			for (const row of data.rows) {
				const tr = $("<tr>").appendTo(body);
				const cell = value => $("<td>", {text: value || "—"}).appendTo(tr);
				const formal = row.source === "formal";
				cell(formal ? __("Current sales records") : __("Archived sales records"));
				cell(row.date && frappe.datetime.str_to_user(row.date));
				cell(row.company);
				cell(row.customer_code);
				cell(row.customer_name);
				const order = $("<td>").appendTo(tr);
				if (formal) {
					$("<a>", {href: frappe.utils.get_form_link("Sales Order", row.number), text: row.number})
						.on("click", event => {
							if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
							return_to_list = true;
						}).appendTo(order);
				}
				for (const ref of row.history || []) {
					$("<button>", {
						type: "button", class: "btn btn-default btn-xs aki-order-register-history-link",
						text: formal ? __("Historical order details") : row.number || __("Historical order details"),
					}).on("click", () => open_archive(ref)).appendTo(order);
				}
				cell(row.po_no);
				const status_cell = cell(formal && row.status ? __(row.status) : row.status);
				if (row.review) $("<span>", {class: "indicator-pill orange", text: __("Archive needs review")}).appendTo(status_cell);
				if (data.read_amounts) {
					cell(row.amount_review ? __("Archive needs review")
						: row.amount != null && row.currency ? format_currency(row.amount, row.currency) : "");
				}
			}
		}

		async function load(offset) {
			request?.abort();
			start = offset;
			const current = new AbortController();
			request = current;
			const {signal} = current;
			status.text(__("Loading..."));
			retry.hide();
			previous.prop("disabled", true);
			next.prop("disabled", true);
			try {
				const data = await query("get_orders", {...filters, start: offset}, signal);
				if (signal.aborted) return;
				if (data.total && offset >= data.total) {
					return load(Math.floor((data.total - 1) / data.page_size) * data.page_size);
				}
				render(data);
				status.text(data.history_unavailable ? __("Historical orders are temporarily unavailable.") : "");
				retry.toggle(Boolean(data.history_unavailable));
				if (!data.total && !data.history_unavailable) status.text(__("No matching sales orders"));
				footer.toggle(Boolean(data.total));
				count.text(__("Orders {0}–{1} of {2}", [offset + 1, offset + data.rows.length, data.total]));
				previous.prop("disabled", offset === 0).off("click").on("click", () => load(offset - data.page_size));
				next.prop("disabled", offset + data.page_size >= data.total).off("click").on("click", () => load(offset + data.page_size));
			} catch {
				if (signal.aborted) return;
				grid.empty();
				footer.hide();
				status.text(__("The order list could not be loaded."));
				retry.show();
			}
		}

		function search(event) {
			event.preventDefault();
			const from_date = first_date.val();
			const to_date = last_date.val();
			if (from_date && to_date && from_date > to_date) {
				status.text(__("Choose a valid order date range."));
				return;
			}
			filters = {
				keyword: keyword.val().trim(), company: company.get_value() || "",
				from_date, to_date, source: source.val(),
			};
			load(0);
		}
		form.on("submit", search);
		source.on("change", () => form.trigger("submit"));
		retry.on("click", () => load(start));

		function show_view() {
			view_button.text(active ? __("Work with current orders") : __("Return to sales order search"));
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
			active = !active;
			show_view();
		});
		page.wrapper.on("hide.akiUnifiedSalesOrders", event => {
			if (event.target !== wrapper) return;
			request?.abort();
			document.removeEventListener("keydown", suppress_shortcut);
		});
		page.wrapper.on("show.akiUnifiedSalesOrders", event => {
			if (event.target !== wrapper) return;
			if (!return_to_list && Object.keys(frappe.route_options || {}).length) active = false;
			return_to_list = false;
			show_view();
		});
		show_view();
	}

	return {mount};
})();
