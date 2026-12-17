(() => {
	const api = "client_akivision.client_akivision.page.sales_order_dashboard.sales_order_dashboard.";
	const delivery_labels = {
		not_delivered: __("Not Delivered"),
		partly_delivered: __("Partly Delivered"),
		fully_delivered: __("Fully Delivered"),
		closed: __("Closed"),
		not_applicable: __("Not Applicable"),
		history_review: __("Historical delivery needs review"),
		unverified: __("Unverified delivery status"),
	};
	const delivery_colors = ["#d79816", "#4793c5", "#16866f", "#64748b", "#9ca7b5", "#9980bd", "#c7cdd4"];
	const series_colors = ["#d79816", "#6586ae"];
	const source_labels = {
		all: __("All sources"), formal: __("Submitted documents"),
		archive: __("Historical archive"), review: __("Needs review"),
	};
	const issue_labels = {
		header: __("Check the original company, document number, customer or date"),
		customer: __("The customer code and name identify different or ambiguous customers"),
		overlap: __("Check the match with a submitted document"),
		amount: __("Check the amount or currency"),
	};

	function button(parent, label, handler, class_name = "") {
		return $("<button>", {type: "button", class: class_name, text: label}).on("click", handler).appendTo(parent);
	}

	function panel(parent, label, class_name = "") {
		const section = $("<section>", {class: "aki-sales-panel " + class_name}).appendTo(parent);
		$("<h2>", {text: label}).appendTo(section);
		return section;
	}

	function table_body(parent, columns) {
		const scroll = $("<div>", {class: "aki-sales-table-scroll", tabindex: 0}).appendTo(parent);
		const table = $("<table>", {class: "aki-sales-table"}).appendTo(scroll);
		const header = $("<tr>").appendTo($("<thead>").appendTo(table));
		for (const column of columns) $("<th>", {text: column, scope: "col"}).appendTo(header);
		return $("<tbody>").appendTo(table);
	}

	function date_range(dates) {
		return dates.map(day => frappe.datetime.str_to_user(day)).join(" – ");
	}

	function month_label(month, with_year = false) {
		return new Intl.DateTimeFormat((frappe.boot.lang || "en").replace("_", "-"), {
			month: "short", ...(with_year ? {year: "numeric"} : {}), timeZone: "UTC",
		}).format(new Date(month + "-01T00:00:00Z"));
	}

	function number(value, currency) {
		if (value == null) return "—";
		return currency ? format_currency(value, currency) : format_number(value, null, 0);
	}

	function percent(value) {
		return value == null ? "—" : format_number(value, null, 1) + "%";
	}

	function amount_note(totals) {
		if (!totals.amount_pending) return "";
		return totals.amount == null ? __("Order amount needs review") : __("Confirmed subtotal");
	}

	function delta_class(value) {
		if (value > 0) return "aki-sales-up";
		if (value < 0) return "aki-sales-down";
		return "";
	}

	class SalesOrderDashboard {
		constructor(wrapper) {
			this.page = frappe.ui.make_app_page({parent: wrapper, title: __("Sales Order Dashboard"), single_column: true});
			this.root = $("<div>", {class: "aki-sales-dashboard"}).appendTo(this.page.main);
			this.filters = $("<section>", {class: "aki-sales-filters", "aria-label": __("Sales statistics filters")}).appendTo(this.root);
			this.status = $("<div>", {class: "aki-sales-message", role: "status", "aria-live": "polite"}).appendTo(this.root);
			this.results = $("<div>", {class: "aki-sales-results"}).appendTo(this.root);
			this.request = 0;
			this.charts = [];
			this.values = {company: frappe.defaults.get_user_default("Company") || "", mode: "month"};
			this.make_filters();
			this.page.set_secondary_action(__("Refresh"), () => this.load());
		}

		make_filters() {
			this.company = this.link_filter("company", __("Company"), "Company", value =>
				this.load({company: value}));
			this.year = this.select_filter("fiscal-year", __("Fiscal Year"), fiscal_year =>
				this.load({fiscal_year}));
			this.month = this.select_filter("month", __("Through Month"), month => this.load({month}));
			this.currency = this.select_filter("currency", __("Transaction currency"), currency => this.load({currency}));
			this.customer = this.link_filter("customer", __("Customer"), "Customer", customer => this.load({customer}));
			const mode = $("<div>", {class: "aki-sales-period-switch", role: "group", "aria-label": __("Period")}).appendTo(this.filters);
			this.this_month = button(mode, __("Month (CM)"), () => this.load({mode: "month"}));
			this.ytd = button(mode, __("Year to Date (YTD)"), () => this.load({mode: "ytd"}));
			const closed_label = $("<label>", {class: "aki-sales-include-closed"}).appendTo(this.filters);
			this.closed = $("<input>", {type: "checkbox"}).appendTo(closed_label).on("change", () =>
				this.load({include_closed_orders: this.closed.prop("checked")}));
			$("<span>", {text: __("Include Closed Orders")}).appendTo(closed_label);
			this.company.control.set_input(this.values.company);
			this.update_mode();
		}

		filter_box(name, label) {
			const id = "aki-sales-filter-" + name;
			const box = $("<div>", {class: "aki-sales-filter"}).appendTo(this.filters);
			$("<label>", {for: id, text: label}).appendTo(box);
			return {box, id};
		}

		link_filter(name, label, options, on_change) {
			const {box, id} = this.filter_box(name, label);
			const control = frappe.ui.form.make_control({
				parent: box, only_input: true, render_input: true,
				df: {fieldtype: "Link", fieldname: name, label, options, onchange: () => on_change(control.get_value() || "")},
			});
			control.$input.attr("id", id);
			return {box, control};
		}

		select_filter(name, label, on_change) {
			const {box, id} = this.filter_box(name, label);
			return $("<select>", {id, class: "form-control", disabled: true}).appendTo(box)
				.on("change", event => {
					if (!event.currentTarget.disabled) on_change(event.currentTarget.value);
				});
		}

		update_mode() {
			this.this_month.attr("aria-pressed", String(this.values.mode === "month"));
			this.ytd.attr("aria-pressed", String(this.values.mode === "ytd"));
		}

		set_options(control, options, selected, label = value => value) {
			control.empty().prop("disabled", !options.length);
			for (const value of options) $("<option>", {value, text: label(value)}).appendTo(control);
			control.val(selected);
		}

		async load(changes = {}) {
			const request = ++this.request;
			if ("company" in changes) {
				changes = {...changes, fiscal_year: "", currency: "", customer: ""};
				this.set_options(this.year, [], "");
				this.set_options(this.currency, [], "");
			}
			if ("fiscal_year" in changes) {
				changes = {...changes, month: ""};
				this.set_options(this.month, [], "");
			}
			this.values = {...this.values, ...changes};
			for (const name of ["company", "customer"]) {
				if (name in changes) this[name].control.set_input(this.values[name]);
			}
			this.update_mode();
			this.status.text(__("Loading...")).show();
			this.results.attr("aria-busy", "true").prop("inert", true);
			try {
				const data = await frappe.xcall(api + "get_data", {filters: this.values}, "GET", {silent: true});
				if (request !== this.request) return;
				this.values = data.filters;
				this.company.control.set_input(this.values.company);
				this.customer.control.set_input(this.values.customer);
				this.customer.box.toggle(data.read_customers);
				this.set_options(this.year, data.years, this.values.fiscal_year);
				this.set_options(this.month, data.months, this.values.month, value => month_label(value, true));
				this.set_options(this.currency, data.currencies, this.values.currency);
				this.currency.parent().toggle(data.read_amounts);
				this.closed.prop("checked", this.values.include_closed_orders);
				this.update_mode();
				this.render(data);
				this.status.empty().hide();
			} catch (error) {
				if (request !== this.request) return;
				this.clear_results();
				this.status.text(__("The sales dashboard could not be loaded."));
				button(this.status, __("Retry"), () => this.load(), "btn btn-default btn-xs");
			} finally {
				if (request === this.request) this.results.attr("aria-busy", "false").prop("inert", false);
			}
		}

		clear_results() {
			for (const chart of this.charts) chart.destroy();
			this.charts = [];
			this.results.empty();
		}

		render(data) {
			this.clear_results();
			this.data = data;
			const context = $("<div>", {class: "aki-sales-context"}).appendTo(this.results);
			$("<span>", {text: date_range(data.period.current)}).appendTo(context);
			$("<span>", {text: __("Submitted orders {0} · Archived orders {1}",
				[data.sources.formal || 0, data.sources.archive || 0])}).appendTo(context);
			if (data.review_count) {
				button(context, __("{0} archived records to review", [data.review_count]),
					() => this.show_details({source: "review"}), "aki-sales-text-link");
			}
			if (data.history_unavailable) {
				$("<div>", {class: "aki-sales-message", text: __("Sales archive could not be read")}).appendTo(this.results);
			}
			this.render_overview(data);
			const analytics = $("<div>", {class: "aki-sales-analytics"}).appendTo(this.results);
			this.render_trend(analytics, data);
			const progress = $("<div>", {class: "aki-sales-progress"}).appendTo(analytics);
			if (data.target) this.render_target(progress, data.target);
			this.render_delivery(progress, data.deliveries);
			if (data.read_customers) this.render_customers(data);
		}

		render_overview(data) {
			const {actual, previous, delta, rate} = data.summary;
			const currency = data.filters.currency;
			const grid = $("<div>", {class: "aki-sales-metrics"}).appendTo(this.results);
			const card = (label, value, detail, drill, accent = "") => {
				const item = button(grid, "", () => this.show_details(drill), "aki-sales-metric " + accent);
				$("<span>", {class: "aki-sales-metric-label", text: label}).appendTo(item);
				$("<strong>", {text: value}).appendTo(item);
				$("<small>", {text: detail}).appendTo(item);
			};
			if (data.read_amounts) {
				const amount = actual.amount ?? (actual.amount_pending ? null : 0);
				card(__("Tax-inclusive Order Amount"), number(amount, currency),
					amount_note(actual) || __("Transaction currency") + " " + currency, {measure: "amount"}, "aki-sales-featured");
			}
			card(__("Sales Orders Count"), number(actual.count), __("Order counts include all currencies."), {});
			if (data.read_amounts) {
				card(__("Prior Year Order Amount"), number(previous.amount, currency),
					amount_note(previous) || date_range(data.period.previous),
					{period: "previous", measure: "amount"});
				const change = actual.amount_pending || previous.amount_pending
					? __("Order amount needs review") : __("Amount Change") + " " + number(delta, currency);
				card(__("Year-over-year Change"), percent(rate),
					change, {measure: "amount"}, delta_class(delta));
			} else {
				card(__("Prior Year Order Count"), number(previous.count), date_range(data.period.previous), {period: "previous"});
			}
		}

		render_trend(parent, data) {
			const cumulative = data.filters.mode === "ytd";
			const section = panel(parent, cumulative ? __("Cumulative Order Comparison") : __("Monthly Order Comparison"));
			const measure = data.read_amounts ? "amount" : "count";
			const currency = data.read_amounts ? data.filters.currency : undefined;
			const pending = row => data.read_amounts && (row.actual.amount_pending || row.previous.amount_pending);
			const has_pending = data.trend.some(pending);
			const labels = [__("Selected Fiscal Year"), __("Prior Year")];
			const datasets = ["actual", "previous"].map((side, index) => ({
				name: labels[index],
				values: data.trend.map(row => row[side].amount_pending ? null : row[side][measure]),
			}));
			const has_points = datasets.some(set => set.values.some(value => data.read_amounts ? value != null : value > 0));
			if (!has_points && !has_pending) {
				$("<div>", {class: "aki-sales-empty", text: __("No Data")}).appendTo(section);
				return;
			}
			if (has_pending) {
				$("<p>", {class: "aki-sales-subtitle", text: __("The chart shows only verified period amounts.")}).appendTo(section);
			}
			if (has_points) {
				const legend = $("<div>", {class: "aki-sales-chart-legend"}).appendTo(section);
				for (const [index, label] of labels.entries()) {
					const item = $("<span>", {text: label}).appendTo(legend);
					$("<i>", {"aria-hidden": "true"}).css("background-color", series_colors[index]).prependTo(item);
				}
				const canvas = $("<div>", {class: "aki-sales-trend"}).appendTo(section);
				this.charts.push(new frappe.Chart(canvas[0], {
					type: "bar", height: 238, colors: series_colors, showLegend: 0,
					disableEntryAnimation: true, animate: false,
					data: {labels: data.trend.map(row => month_label(row.month)), datasets},
					tooltipOptions: {formatTooltipY: value => number(value, currency)},
					barOptions: {spaceRatio: 0.45},
				}));
			}
			const months = $("<div>", {class: "aki-sales-months", role: "group", "aria-label": __("Monthly order details")}).appendTo(section);
			for (const row of data.trend) {
				const chip = button(months, month_label(row.month), () => this.show_details({month: row.month, measure}),
					"aki-sales-month " + delta_class(row.delta));
				chip.attr("aria-label", __("View orders through {0}", [month_label(row.month, true)]));
				if (data.read_amounts) {
					$("<small>", {text: pending(row) ? __("Needs review") : percent(row.rate)}).appendTo(chip);
				}
			}
		}

		render_target(parent, target) {
			const section = panel(parent, __("Annual Sales Target"), "aki-sales-target");
			$("<p>", {class: "aki-sales-subtitle", text: __("Company-wide submitted orders · Company currency")}).appendTo(section);
			if (target.status !== "configured") {
				$("<div>", {class: "aki-sales-empty", text: target.status === "review"
					? __("Annual sales target needs review") : __("Annual sales target awaiting configuration")}).appendTo(section);
				return;
			}
			const totals = $("<dl>", {class: "aki-sales-target-totals"}).appendTo(section);
			for (const [label, value] of [
				[__("Year-to-date Achievement"), target.actual],
				[__("Target Amount"), target.target],
				[target.remaining < 0 ? __("Above Target") : __("Remaining to Target"), Math.abs(target.remaining)],
			]) {
				const pair = $("<div>").appendTo(totals);
				$("<dt>", {text: label}).appendTo(pair);
				$("<dd>", {text: number(value, target.currency)}).appendTo(pair);
			}
			const progress = $("<div>", {class: "aki-sales-target-progress"}).appendTo(section);
			$("<progress>", {max: 100, value: Math.max(0, Math.min(target.rate, 100)), "aria-label": __("Target Completion")}).appendTo(progress);
			$("<strong>", {text: percent(target.rate)}).appendTo(progress);
		}

		render_delivery(parent, delivery) {
			const section = panel(parent, __("Order Delivery Status"));
			const entries = Object.entries(delivery_labels).map(([key, label], index) => ({
				key, label, color: delivery_colors[index], count: delivery[key] || 0,
			})).filter(entry => entry.count);
			if (!entries.length) {
				$("<div>", {class: "aki-sales-empty", text: __("No Data")}).appendTo(section);
				return;
			}
			const breakdown = $("<div>", {class: "aki-sales-delivery"}).appendTo(section);
			const canvas = $("<div>", {class: "aki-sales-donut"}).appendTo(breakdown);
			this.charts.push(new frappe.Chart(canvas[0], {
				type: "donut", height: 158, showLegend: 0, colors: entries.map(entry => entry.color),
				disableEntryAnimation: true, animate: false,
				data: {labels: entries.map(entry => entry.label), datasets: [{values: entries.map(entry => entry.count)}]},
			}));
			const legend = $("<div>", {class: "aki-sales-delivery-legend"}).appendTo(breakdown);
			for (const entry of entries) {
				const item = button(legend, "", () => this.show_details({delivery: entry.key}), "aki-sales-status-link");
				$("<i>", {"aria-hidden": "true"}).css("background-color", entry.color).appendTo(item);
				$("<span>", {text: entry.label}).appendTo(item);
				$("<strong>", {text: number(entry.count)}).appendTo(item);
			}
		}

		render_customers(data) {
			const section = panel(this.results, __("Top Customers"));
			if (!data.customers.length) {
				$("<div>", {class: "aki-sales-empty", text: __("No Data")}).appendTo(section);
				return;
			}
			const measure = data.read_amounts ? "amount" : "count";
			const currency = data.read_amounts ? data.filters.currency : undefined;
			const max = Math.max(1, ...data.customers.map(customer => Math.abs(customer[data.filters.mode].actual[measure] || 0)));
			const columns = [__("Customer"), __("Month (CM)"), __("Prior Year Month")];
			if (data.read_amounts) columns.push(__("Month YoY"));
			columns.push(__("Year to Date (YTD)"), __("Prior Year YTD"));
			if (data.read_amounts) columns.push(__("YTD YoY"));
			const body = table_body(section, columns);
			for (const customer of data.customers) {
				const row = $("<tr>").appendTo(body);
				const cell = $("<th>", {scope: "row"}).appendTo(row);
				button(cell, customer.label, () => this.show_details({customer_key: customer.key, measure}), "aki-sales-text-link");
				const ratio = Math.abs(customer[data.filters.mode].actual[measure] || 0) / max;
				$("<progress>", {max: 1, value: ratio, "aria-label": __("Customer rank")}).appendTo(cell);
				for (const mode of ["month", "ytd"]) {
					const comparison = customer[mode];
					for (const side of ["actual", "previous"]) {
						const drill = {customer_key: customer.key, measure, period: side === "actual" ? "current" : "previous"};
						const cell = $("<td>").appendTo(row);
						button(cell, number(comparison[side][measure], currency),
							() => this.show_details(drill, mode), "aki-sales-text-link");
						const note = amount_note(comparison[side]);
						if (note) $("<small>", {text: note}).appendTo(cell);
					}
					if (data.read_amounts) {
						const delta = $("<td>", {class: delta_class(comparison.delta), text: percent(comparison.rate)}).appendTo(row);
						if (comparison.delta != null) $("<small>", {text: number(comparison.delta, currency)}).appendTo(delta);
					}
				}
			}
		}

		show_details(drill = {}, mode = this.data.filters.mode) {
			const filters = {...this.data.filters, mode};
			let start = 0, page_size = 30, request = 0, closed = false, ready = false;
			const dialog = new frappe.ui.Dialog({
				title: __("Sales totals details"), size: "extra-large",
				fields: [
					{fieldtype: "Select", fieldname: "source", label: __("Source"), default: drill.source || "all",
						options: Object.entries(source_labels).map(([value, label]) => ({value, label})),
						onchange: () => { if (ready) load(0); }},
					{fieldtype: "HTML", fieldname: "details"},
				],
				onhide: () => { closed = true; },
			});
			const panel = dialog.fields_dict.details.$wrapper;
			const status = $("<p>", {class: "text-muted", role: "status"}).appendTo(panel);
			const grid = $("<div>", {class: "aki-sales-detail-grid"}).appendTo(panel);
			const pager = $("<div>", {class: "aki-sales-pager"}).appendTo(panel);
			const previous = button(pager, __("Previous page", null, "Sales history"),
				() => load(Math.max(0, start - page_size)), "btn btn-default btn-sm");
			const next = button(pager, __("Next page", null, "Sales history"),
				() => load(start + page_size), "btn btn-default btn-sm");

			async function load(offset) {
				const id = ++request;
				previous.add(next).prop("disabled", true);
				grid.empty();
				status.text(__("Loading..."));
				try {
					const result = await frappe.xcall(api + "get_details", {
						filters, ...drill, start: offset, source: dialog.get_value("source") || "all",
					}, "GET", {silent: true});
					if (id !== request || closed) return;
					start = offset;
					page_size = result.page_size;
					if (!result.rows.length && start && start >= result.total) {
						return load(Math.max(0, Math.floor((result.total - 1) / page_size) * page_size));
					}
					const summary = result.total ? __("Rows {0}–{1} of {2}", [start + 1, start + result.rows.length, result.total]) : __("No Data");
					status.text([date_range(result.dates), summary, result.history_unavailable && __("Sales archive could not be read")]
						.filter(Boolean).join(" · "));
					previous.prop("disabled", !start);
					next.prop("disabled", start + result.rows.length >= result.total);
					if (!result.rows.length) return;
					const body = table_body(grid, [__("Source"), __("Sales document number"), __("Customer Name"), __("Date"),
						...(result.read_amounts ? [__("Amount")] : []), __("Delivery Status"), __("Notes")]);
					for (const entry of result.rows) {
						const row = $("<tr>").appendTo(body);
						const archived = entry.source === "archive";
						$("<td>", {text: source_labels[entry.source]}).appendTo(row);
						const ref = $("<td>").appendTo(row);
						const doctype = archived ? "Data Import" : "Sales Order";
						const name = archived ? entry.task : entry.name;
						$("<a>", {href: frappe.utils.get_form_link(doctype, name),
							text: entry.number || __("Excel row {0}", [entry.row])}).appendTo(ref)
							.on("click", () => dialog.hide());
						$("<td>", {text: entry.customer || ""}).appendTo(row);
						$("<td>", {text: entry.date ? frappe.datetime.str_to_user(entry.date) : "—"}).appendTo(row);
						if (result.read_amounts) $("<td>", {text: number(entry.amount, entry.currency)}).appendTo(row);
						$("<td>", {text: delivery_labels[entry.delivery] || ""}).appendTo(row);
						const notes = [archived && __("Excel row {0}", [entry.row]), issue_labels[entry.issue]];
						$("<td>", {text: notes.filter(Boolean).join(" · ")}).appendTo(row);
					}
				} catch (error) {
					if (id !== request || closed) return;
					status.text(__("The sales totals could not be loaded. Try again."));
					button(status, __("Retry"), () => load(offset), "btn btn-default btn-xs");
				}
			}
			dialog.show();
			ready = true;
			load(0);
		}
	}

	frappe.pages["sales-order-dashboard"].on_page_load = wrapper => {
		wrapper.sales_order_dashboard = new SalesOrderDashboard(wrapper);
	};
	frappe.pages["sales-order-dashboard"].on_page_show = wrapper => wrapper.sales_order_dashboard.load();
})();
