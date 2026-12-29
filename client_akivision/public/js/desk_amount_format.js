(function () {
	const widgets = frappe.widget.widget_factory;
	const order_card_method = "client_akivision.utils.order_dashboard_metrics.get_order_card";
	const sales_card_names = new Set([
		"Annual Sales", "Sales Orders Count", "Total Sales Amount", "Average Sales Order Value", "总订单数", "总销售额",
	]);
	const trend_source = "Order Amount by Fiscal Period";
	const sales_details_method = "client_akivision.utils.order_dashboard_metrics.get_sales_dashboard_details";
	const sales_ranking_block = "Top 10 Selling Products";
	const sales_ranking_method = "client_akivision.utils.sales_product_ranking.get_sales_product_ranking";
	const ranking_review_method = "client_akivision.utils.sales_product_ranking.get_sales_product_ranking_reviews";
	const sales_scope_widgets = ".aki-sales-total-card, .aki-sales-ranking-widget";
	const ranking_scope_key = "aki-sales-ranking-scope";
	// Frappe's standard time-series response uses the English abbreviations in get_period().
	const period_months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ");

	function format_period_labels(labels, interval) {
		if (interval === "Quarterly") {
			return labels.map(label => {
				const match = /^Quarter ([1-4]) (\d{4})$/.exec(label);
				return match ? __("Quarter {0} {1}", [match[1], match[2]], "Dashboard period") : label;
			});
		}
		if (interval !== "Monthly") return labels;

		const locale = (frappe.boot.lang || "en").replace(/_/g, "-");
		let formatter;
		try {
			formatter = new Intl.DateTimeFormat(locale, {
				calendar: "gregory", year: "numeric", month: "short", timeZone: "UTC",
			});
		} catch (error) {
			if (error instanceof RangeError) return labels;
			throw error;
		}
		return labels.map(label => {
			const match = /^([A-Z][a-z]{2}) (\d{4})$/.exec(label);
			const month = match ? period_months.indexOf(match[1]) : -1;
			return month < 0 ? label : formatter.format(Date.UTC(Number(match[2]), month, 1));
		});
	}

	function is_selling_workspace() {
		return frappe.get_route?.()[0] === "Workspaces" && frappe.workspace?._page?.name === "Selling";
	}

	function sales_scope_for_widget(widget, in_workspace) {
		const page = widget.closest(".page-container");
		if (!in_workspace) return page.data("aki-sales-scope");
		return page.find(".aki-sales-trend-scope").first().data("aki-sales-scope") ?? page.data(ranking_scope_key);
	}

	function sales_year_fields() {
		return [
			{fieldname: "fiscal_year", fieldtype: "Data", label: __("Fiscal year or calendar year"),
				options: "", depends_on: "eval:!doc.all_years"},
			{fieldname: "all_years", fieldtype: "Check", label: __("All years")},
		];
	}

	function order_scope(filters = {}, card_name, in_workspace = false) {
		const scope = {
			company: filters.company || frappe.defaults.get_user_default("Company"),
			fiscal_year: filters.fiscal_year || "",
			all_years: cint(filters.all_years),
			include_closed_orders: cint(filters.include_closed_orders),
		};
		if (!in_workspace && (card_name === "Total Sales Amount" || card_name === "总销售额")) {
			scope.fiscal_year = "";
			scope.all_years = 1;
		} else if (card_name === "Annual Sales" && scope.all_years) {
			scope.fiscal_year = "";
			scope.all_years = 0;
		}
		return scope;
	}

	function format_sales_amount(value, currency) {
		const precision = frappe.boot.sysdefaults.currency_precision || null;
		const amount = format_number(value, get_number_format(currency), precision);
		return currency ? currency + " " + amount : amount;
	}

	function format_ranked_quantity(quantity, uom) {
		const unit = __(uom);
		if (quantity >= 1 || quantity <= 0) {
			return `${frappe.format(quantity, {fieldtype: "Float"}, {inline: true})} ${unit}`;
		}

		const number_format = get_number_format();
		const precision = get_number_format_info(number_format).decimal_str
			? cint(frappe.boot.sysdefaults?.float_precision) || cint(frappe.defaults.get_default("float_precision")) || 3
			: 0;
		const minimum = 1 / 10 ** precision;
		const amount = format_number(Math.max(minimum, quantity), number_format, precision);
		const label = `${amount} ${unit}`;
		return quantity < minimum ? __("Less than {0}", [label]) : label;
	}

	function sales_notes(result) {
		return [
			result.history_unavailable && __("Sales archive could not be read"),
			result.review_count > 0 && __("{0} archived records to review", [result.review_count]),
		].filter(Boolean);
	}

	function ranking_review_labels() {
		return {
			header: __("Check the original company, document number, customer or date"),
			customer: __("The customer code and name identify different or ambiguous customers"),
			overlap: __("Check the match with a submitted document"),
			missing_detail: __("No product details found"),
			product_conflict: __("Conflicting product identifiers"),
			conflicting_line: __("Conflicting archived line values"),
			quantity_conflict: __("Archived rows disagree on quantity"),
			missing_product: __("Missing product code or internal model"),
			unmatched_product: __("No accessible product matches"),
			ambiguous_product: __("Several finished goods match"),
			invalid_quantity: __("Missing or invalid ordered quantity"),
			missing_uom: __("Missing quantity unit"),
			invalid_conversion: __("Archived unit conversion cannot be verified"),
			stock_uom_unavailable: __("Stock unit cannot be verified"),
			missing_conversion: __("No usable conversion to the stock unit"),
		};
	}

	function review_summary(reasons, labels) {
		return Object.entries(reasons || {}).map(([key, count]) =>
			__("{0} ({1})", [labels[key] || __("Needs review"), count])
		).join(" · ");
	}

	function show_ranking_reviews(filters) {
		let start = 0, page_size = 30, closed = false, request = 0;
		const labels = ranking_review_labels();
		const dialog = new frappe.ui.Dialog({
			title: __("Archived order lines to review"),
			size: "extra-large",
			fields: [{fieldtype: "HTML", fieldname: "details"}],
			onhide: () => { closed = true; },
		});
		const panel = dialog.fields_dict.details.$wrapper;
		const status = $("<div>", {class: "text-muted", role: "status"}).appendTo(panel);
		const summary = $("<div>", {class: "text-muted small mb-2"}).appendTo(panel);
		const grid = $("<div>", {class: "aki-history-grid", tabindex: 0, "aria-label": __("Archived order lines to review")})
			.appendTo(panel);
		const pager = $("<div>", {class: "aki-history-buttons mt-2"}).appendTo(panel);
		const previous = $("<button>", {type: "button", class: "btn btn-default btn-sm",
			text: __("Previous page", null, "Sales history")}).appendTo(pager).on("click", () => load(start - page_size));
		const next = $("<button>", {type: "button", class: "btn btn-default btn-sm",
			text: __("Next page", null, "Sales history")}).appendTo(pager).on("click", () => load(start + page_size));

		async function load(offset) {
			const id = ++request;
			previous.prop("disabled", true);
			next.prop("disabled", true);
			status.text(__("Loading..."));
			summary.empty();
			grid.empty();
			try {
				const result = await frappe.xcall(ranking_review_method, {filters, start: offset}, "GET", {silent: true});
				if (closed || id !== request) return;
				start = offset;
				page_size = result.page_size;
				if (!result.rows.length && start && !result.history_unavailable) {
					return load(Math.max(0, Math.floor((result.total - 1) / page_size) * page_size));
				}
				status.text(result.history_unavailable ? __("Sales archive could not be read") : result.total
					? __("Rows {0}–{1} of {2}", [start + 1, start + result.rows.length, result.total])
					: __("No Data"));
				summary.text(review_summary(result.reasons, labels));
				if (!result.rows.length) return;

				const table = $("<table>", {class: "table table-sm"}).appendTo(grid);
				const head = $("<tr>").appendTo($("<thead>").appendTo(table));
				const body = $("<tbody>").appendTo(table);
				for (const title of [__("Excel row"), __("Product Code"), __("Quantity"), __("UOM"), __("Reason not included")]) {
					$("<th>", {scope: "col", text: title}).appendTo(head);
				}
				for (const row of result.rows) {
					const tr = $("<tr>").appendTo(body);
					const source_rows = row.source_rows?.length ? row.source_rows.join(" / ") : row.row;
					for (const value of [source_rows, row.product_code, row.quantity, row.uom,
						labels[row.reason] || __("Needs review")]) {
						$("<td>", {text: value === "" || value == null ? "—" : String(value)}).appendTo(tr);
					}
				}
				previous.prop("disabled", start === 0);
				next.prop("disabled", start + page_size >= result.total);
			} catch {
				if (closed || id !== request) return;
				status.text(__("Unable to load the archived order lines."));
				$("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Retry")})
					.appendTo(grid).on("click", () => load(offset));
			}
		}

		dialog.show();
		load(0);
		return dialog;
	}

	function show_sales_details(filters, card_name, initial_source = "all") {
		let start = 0, request = 0, closed = false, ready = false;
		const issues = {
			header: __("Check the original company, document number, customer or date"),
			customer: __("The customer code and name identify different or ambiguous customers"),
			overlap: __("Check the match with a submitted document"),
			amount: __("Check the amount or currency"),
		};
		const dialog = new frappe.ui.Dialog({
			title: __("Sales totals details"),
			size: "extra-large",
			fields: [
				{fieldtype: "Select", fieldname: "source", label: __("Source"), options: [
					{value: "all", label: __("All sources")},
					{value: "formal", label: __("Submitted documents")},
					{value: "archive", label: __("Historical archive")},
					{value: "review", label: __("Needs review")},
				], default: initial_source, onchange: () => { if (ready) load(0); }},
				{fieldtype: "HTML", fieldname: "details"},
			],
			onhide: () => { closed = true; },
		});
		const panel = dialog.fields_dict.details.$wrapper;
		const status = $("<p>", {role: "status", class: "text-muted"}).appendTo(panel);
		const grid = $("<div>", {class: "aki-history-grid", tabindex: 0}).appendTo(panel);
		const pager = $("<div>", {class: "aki-history-buttons mt-2"}).appendTo(panel);
		const previous = $("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Previous page", null, "Sales history")})
			.appendTo(pager);
		const next = $("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Next page", null, "Sales history")})
			.appendTo(pager);

		function load(offset) {
			const id = ++request;
			previous.prop("disabled", true);
			next.prop("disabled", true);
			grid.empty();
			status.text(__("Loading..."));
			return frappe.xcall(sales_details_method, {
				filters, card_name, start: offset, source: dialog.get_value("source") || initial_source,
			}).then(result => {
				if (id !== request || closed) return;
				start = offset;
				if (!result.rows.length && start && result.total < start + 1) {
					return load(Math.max(0, Math.floor((result.total - 1) / result.page_size) * result.page_size));
				}
				const summary = result.total
					? __("Rows {0}–{1} of {2}", [start + 1, start + result.rows.length, result.total])
					: __("No Data");
				status.text([summary, ...sales_notes(result)].join(" · "));
				if (!result.rows.length) return;
				const table = $("<table>", {class: "table table-sm"}).appendTo(grid);
				const head = $("<tr>").appendTo($("<thead>").appendTo(table));
				const body = $("<tbody>").appendTo(table);
				const headings = [
					__("Source"), __("Sales document number"), __("Customer Name"), __("Date"),
					...(result.read_amounts ? [__("Amount")] : []), __("Notes"),
				];
				for (const label of headings) $("<th>", {scope: "col", text: label}).appendTo(head);
				for (const row of result.rows) {
					const tr = $("<tr>").appendTo(body);
					const archived = row.source === "archive";
					$("<td>", {text: archived ? __("Historical archive") : __("Submitted documents")}).appendTo(tr);
					const ref = $("<td>").appendTo(tr);
					const doctype = archived ? "Data Import" : result.doctype;
					const name = archived ? row.task : row.name;
					const label = row.number || __("Excel row {0}", [row.row]);
					if (name) {
						$("<a>", {href: "#", text: label}).appendTo(ref).on("click", event => {
							event.preventDefault();
							dialog.hide();
							frappe.set_route("Form", doctype, name);
						});
					} else {
						ref.text(label);
					}
					$("<td>", {text: row.customer || ""}).appendTo(tr);
					$("<td>", {text: row.date ? frappe.datetime.str_to_user(row.date) : ""}).appendTo(tr);
					if (result.read_amounts) {
						$("<td>", {text: row.amount == null ? "" : format_sales_amount(row.amount, row.currency)}).appendTo(tr);
					}
					const notes = [archived && __("Excel row {0}", [row.row]), issues[row.issue]];
					if (archived && row.issue && result.doctype === "Sales Order") {
						notes.push(row.counted ? __("Included in the order count") : __("Order count pending review"));
					}
					$("<td>", {text: notes.filter(Boolean).join(" · ")}).appendTo(tr);
				}
				previous.prop("disabled", start === 0).off("click").on("click", () => load(start - result.page_size));
				next.prop("disabled", start + result.page_size >= result.total).off("click").on("click", () => load(start + result.page_size));
			}).catch(() => {
				if (id !== request || closed) return;
				status.text(__("The sales totals could not be loaded. Try again."));
				$("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Retry")})
					.appendTo(grid).on("click", () => load(offset));
			});
		}

		dialog.show();
		ready = true;
		load(0);
	}

	// Desk dashboards, report charts and form graphs share this axis formatter.
	const format_axis_number = (value) => String(value);
	frappe.utils.format_chart_axis_number = format_axis_number;

	frappe.Chart = class extends frappe.Chart {
		constructor(parent, options) {
			const desk_chart = options.axisOptions?.numberFormatter === format_axis_number;
			const full_axis =
				desk_chart && ["line", "bar", "axis-mixed"].includes(options.type ?? "line");
			// Keep the SVG attached during the initial resize and while measuring axis labels.
			super(
				parent,
				desk_chart
					? { ...options, disableEntryAnimation: 1, animate: full_axis ? 0 : options.animate }
					: options
			);
			if (!full_axis) return;

			const original_padding = this.measures.paddings.left;
			const draw = this.draw.bind(this);
			const fit_labels = () => {
				const bounds = this.svg?.getBoundingClientRect();
				if (!bounds?.width) return;

				let label_inset = Infinity;
				for (const label of this.svg.querySelectorAll(".y.axis text")) {
					label_inset = Math.min(label_inset, label.getBoundingClientRect().left - bounds.left);
				}

				const padding = this.measures.paddings;
				const left = Math.max(original_padding, padding.left + Math.ceil(4 - label_inset));
				if (padding.left !== left) {
					padding.left = left;
					draw();
				}
			};
			let fit_scheduled = false;
			const render_and_fit = (render) => (...args) => {
				const result = render(...args);
				if (!fit_scheduled) {
					fit_scheduled = true;
					requestAnimationFrame(() => {
						fit_scheduled = false;
						fit_labels();
					});
				}
				return result;
			};
			this.draw = render_and_fit(draw);
			this.update = render_and_fit(this.update.bind(this));
		}
	};

	widgets.number_card = class extends widgets.number_card {
		is_order_card() {
			return this.card_doc.type === "Document Type" && this.card_doc.method === order_card_method;
		}

		async get_data() {
			if (!this.is_order_card()) return super.get_data();

			this.order_filters = [];
			const name = this.card_doc.name;
			const is_sales = this.card_doc.document_type === "Sales Order" && sales_card_names.has(name);
			const in_workspace = this.options?.for_workspace && is_selling_workspace();
			const scope = is_sales
				? order_scope(sales_scope_for_widget(this.widget, in_workspace), name, in_workspace)
				: order_scope();
			if (is_sales) {
				this.sales_card_pending = true;
				this.widget.addClass("aki-sales-total-card")
					.off("akiSalesScopeChange").on("akiSalesScopeChange", () => this.render_card());
			}
			const request = this.order_card_request = {};
			const { value, filters, sales_summary } = await frappe.xcall(order_card_method, {
				name,
				...scope,
			}).catch(error => {
				if (!is_sales) throw error;
				return {value: null, filters: []};
			});
			if (request !== this.order_card_request) return;
			this.sales_card_pending = false;
			this.filters = this.order_filters = filters;
			this.sales_summary = sales_summary;
			this.sales_detail_scope = sales_summary ? {
				...scope, company: sales_summary.company, fiscal_year: sales_summary.fiscal_year || "",
			} : null;
			if (sales_summary?.amounts.length) {
				this.number = value;
				this.formatted_number = "";
				return;
			}
			this.data = value;
			if (value === null) {
				this.number = null;
				this.formatted_number = __("N/A", null, "Number not available");
				return;
			}
			return this.settings.get_number(value);
		}

		get_filters() {
			return this.is_order_card() ? this.order_filters || [] : super.get_filters();
		}

		set_route() {
			if (this.sales_card_pending) return;
			if (this.sales_summary) return show_sales_details(this.sales_detail_scope, this.card_doc.name);
			if (!this.is_order_card() || this.order_filters?.length) return super.set_route();
		}

		render_number() {
			if (this.sales_card_pending) return;
			super.render_number();
			if (!this.sales_summary) return;
			const summary = this.sales_summary;
			const number = this.body.find(".number");
			if (summary.amounts.length) {
				number.empty();
				for (const {currency, value} of summary.amounts) {
					$("<div>", {text: format_sales_amount(value, currency)}).appendTo(number);
				}
			}
			const is_count = this.card_doc.function === "Count";
			const info = $("<div>", {class: "text-muted small"}).appendTo(this.body);
			const scope = [summary.company, summary.fiscal_year || __("All years")].filter(Boolean);
			$("<div>", {text: scope.join(" · ")}).appendTo(info);
			if (is_count && summary.official_count != null) {
				$("<div>", {text: __("{0} submitted orders, {1} archived orders", [
					summary.official_count, summary.archive_count,
				])}).appendTo(info);
			}
			if (summary.history_unavailable) {
				$("<div>", {text: __("Sales archive could not be read")}).appendTo(info);
			}
			const actions = [{source: "all", label: __("View details")}];
			if (summary.review_count > 0) {
				const label = is_count && summary.review_counted != null
					? __("{0} archived records to review, {1} included in the order count", [
						summary.review_count, summary.review_counted,
					])
					: __("{0} archived records to review before including their amounts", [summary.review_count]);
				actions.push({source: "review", label});
			}
			for (const {source, label} of actions) {
				$("<button>", {type: "button", class: "btn btn-link btn-xs d-block p-0 text-left text-wrap", text: label})
					.appendTo(info).on("click", event => {
						event.stopPropagation();
						if (!this.sales_card_pending) show_sales_details(this.sales_detail_scope, this.card_doc.name, source);
					});
			}
		}

		render_stats() {
			if (this.sales_summary) return;
			if (!this.is_order_card() || this.order_filters?.length) return super.render_stats();
		}

		set_formatted_number(df, doc) {
			const card = this.card_doc;
			const is_stock_value =
				card.document_type === "Bin" && card.aggregate_function_based_on === "stock_value";
			if (df?.fieldtype !== "Currency" && !card.currency && !is_stock_value) {
				return super.set_formatted_number(df, doc);
			}

			const company = Array.isArray(this.filters)
				? this.filters.find((filter) => filter[1] === "company" && filter[2] === "=")?.[3]
				: null;
			// The cached card is shared across widgets. Keep display settings local to this card.
			this.card_doc = { ...card, show_full_number: 1 };
			try {
				return super.set_formatted_number(df, doc || (company ? { company } : undefined));
			} finally {
				this.card_doc = card;
			}
		}
	};

	if (widgets.custom_block) {
		widgets.custom_block = class extends widgets.custom_block {
			async make_custom_block() {
				if (this.custom_block_name !== sales_ranking_block || !is_selling_workspace()) {
					return super.make_custom_block();
				}
				this.widget.addClass("aki-sales-ranking-widget");
				this.title_field.text(__(sales_ranking_block));
				this.widget.off("akiSalesScopeChange.akiSalesRanking")
					.on("akiSalesScopeChange.akiSalesRanking", () => {
						this.update_ranking_filter_button();
						this.load_ranking();
					});
				// EditorJS inserts the workspace block after constructing the widget.
				const request = this.ranking_request;
				await new Promise(resolve => requestAnimationFrame(resolve));
				if (!this.widget[0].isConnected) return;
				this.update_ranking_filter_button();
				if (this.ranking_request === request) await this.load_ranking();
			}

			update_ranking_filter_button() {
				const page = this.widget.closest(".page-container");
				const has_trend = page.find('.aki-sales-trend-scope, [chart_name="Sales Order Trends"] .widget').length;
				const show_filter = !has_trend && !this.in_customize_mode;
				if (show_filter && !this.ranking_filter_button) {
					const label = __("Sales statistics filters");
					this.ranking_filter_button = $("<button>", {
						type: "button", class: "btn btn-default btn-xs", text: __("Filter", null, "Sales dashboard"),
						title: label, "aria-label": label,
					}).appendTo(this.action_area).on("click", () => this.open_ranking_filters());
				}
				this.ranking_filter_button?.toggle(show_filter);
			}

			open_ranking_filters() {
				const page = this.widget.closest(".page-container");
				const dialog = new frappe.ui.Dialog({
					title: __("Sales statistics filters"),
					fields: [
						{fieldname: "company", fieldtype: "Link", options: "Company", label: __("Company"), reqd: 1},
						...sales_year_fields(),
						{fieldname: "include_closed_orders", fieldtype: "Check", label: __("Include Closed Orders")},
					],
					primary_action_label: __("Set"),
					primary_action: (values) => {
						page.data(ranking_scope_key, order_scope(values));
						dialog.hide();
						page.find(sales_scope_widgets).trigger("akiSalesScopeChange");
					},
				});
				dialog.show();
				dialog.set_values(order_scope(sales_scope_for_widget(this.widget, true)));
			}

			async load_ranking() {
				const scope = order_scope(sales_scope_for_widget(this.widget, true));
				const request = this.ranking_request = {};
				this.ranking_review_dialog?.hide();
				this.ranking_review_dialog = null;
				this.subtitle_field.text(__("Ranked by ordered quantity"));
				this.body.empty().attr("aria-busy", "true");
				$("<div>", {class: "text-muted", role: "status", text: __("Loading...")}).appendTo(this.body);
				try {
					const data = await frappe.xcall(sales_ranking_method, {filters: scope}, "GET", {silent: true});
					if (request !== this.ranking_request || !this.widget[0].isConnected) return;
					this.render_ranking(data, scope);
				} catch {
					if (request !== this.ranking_request || !this.widget[0].isConnected) return;
					this.body.empty();
					$("<div>", {class: "text-muted", role: "status", text: __("Unable to load the product ranking.")})
						.appendTo(this.body);
					$("<button>", {type: "button", class: "btn btn-default btn-xs mt-2", text: __("Refresh")})
						.appendTo(this.body).on("click", () => this.load_ranking());
				} finally {
					if (request === this.ranking_request) this.body.removeAttr("aria-busy");
				}
			}

			render_ranking(data, scope) {
				this.body.empty();
				if (data.company) {
					this.subtitle_field.text([
						__("Ranked by ordered quantity"), data.company, data.fiscal_year || __("All years"),
					].join(" · "));
				}
				if (data.rows.length) {
					const labels = data.rows.map(({internal_model, item_code}) =>
						String(internal_model ?? "").trim() || `${__("Item Code")} ${item_code}`
					);
					const max_quantity = Math.max(...data.rows.map(row => Number(row.quantity)));
					const list = $("<ol>", {
						class: "aki-sales-ranking-list", role: "list", "aria-label": __("Ranked by ordered quantity"),
						style: `--aki-sales-ranking-columns: ${data.rows.length}`,
					}).appendTo(this.body);
					data.rows.forEach(({item_code, quantity, uom}, index) => {
						const value = Number(quantity);
						const row = $("<li>", {
							style: `--aki-sales-ranking-share: ${value / max_quantity}`,
						}).appendTo(list);
						const product = $("<div>", {class: "aki-sales-ranking-product"}).appendTo(row);
						const label = labels[index];
						$("<div>", {class: "aki-sales-ranking-model", text: label}).appendTo(product);
						if (labels.indexOf(label) !== labels.lastIndexOf(label)) {
							$("<div>", {class: "text-muted small", text: item_code}).appendTo(product);
						}
						const track = $("<div>", {class: "aki-sales-ranking-track"}).appendTo(row);
						$("<span>", {class: "aki-sales-ranking-quantity", text: format_ranked_quantity(value, uom)})
							.appendTo(track);
						$("<span>", {class: "aki-sales-ranking-bar", "aria-hidden": "true"}).appendTo(track);
					});
				} else {
					$("<div>", {class: "text-muted", role: "status", text: __("No data matching the current filters.")})
						.appendTo(this.body);
				}
				if (data.history_included || data.history_incomplete || data.history_unavailable) {
					const notes = $("<div>", {class: "text-muted small mt-2 d-flex flex-wrap align-items-center gap-2"})
						.appendTo(this.body);
					if (data.history_included_count != null && (data.history_included_count || data.history_review_count)) {
						$("<span>", {text: __("{0} archived order lines included", [data.history_included_count])}).appendTo(notes);
					} else if (data.history_included) {
						$("<span>", {text: __("Verified archived order lines included.")}).appendTo(notes);
					}
					if (scope && data.history_review_count > 0) {
						$("<button>", {
							type: "button", class: "btn btn-default btn-xs",
							text: __("{0} archived order lines to review", [data.history_review_count]),
							title: review_summary(data.history_review_reasons, ranking_review_labels()),
						}).appendTo(notes).on("click", () => { this.ranking_review_dialog = show_ranking_reviews(scope); });
					} else if (data.history_incomplete) {
						$("<span>", {text: __("Some archived order lines could not be verified.")}).appendTo(notes);
					}
					if (data.history_unavailable) {
						$("<span>", {text: __("Sales archive could not be read")}).appendTo(notes);
					}
				}
			}
		};
	}

	widgets.chart = class extends widgets.chart {
		set_chart_title(source = this.title || this.label || this.name) {
			const title = __(source) || "";
			const limit = this.widget.width() < 600 ? 40 : 60;
			this.title_field.empty().attr("title", title);
			$("<span>", {class: "ellipsis", title, text: frappe.ellipsis(title, limit)}).appendTo(this.title_field);
			if (this.subtitle) this.subtitle_field.html(this.subtitle);
		}

		async fetch(filters, refresh, args) {
			const doc = this.chart_doc;
			const interval = args?.time_interval || doc.time_interval;
			const data = await super.fetch(filters, refresh, args);
			if (!Array.isArray(data?.labels) || !["Count", "Sum", "Average", "Group By"].includes(doc.chart_type)) {
				return data;
			}
			const display = {...data};
			if (doc.timeseries && doc.chart_type !== "Group By") {
				display.labels = format_period_labels(data.labels, interval);
			} else if (doc.chart_type === "Group By" && doc.document_type && doc.group_by_based_on) {
				await frappe.model.with_doctype(doc.document_type);
				const field = frappe.meta.get_docfield(doc.document_type, doc.group_by_based_on);
				if (field?.fieldtype === "Select" && typeof field.options === "string") {
					const options = new Set(field.options.split(/\r?\n/).filter(Boolean));
					display.labels = data.labels.map(label => options.has(label) ? __(label, null, doc.document_type) : label);
				}
			}
			const title = __(doc.name);
			if (title !== doc.name && Array.isArray(data.datasets)) {
				display.datasets = data.datasets.map(series => series.name === doc.name ? {...series, name: title} : series);
			}
			return display;
		}

		is_sales_trend() {
			return this.chart_doc.source === trend_source && this.chart_doc.name === "Sales Order Trends";
		}

		setup_filter_dialog(fields) {
			if (!this.is_sales_trend()) return super.setup_filter_dialog(fields);
			const [year, all_years] = sales_year_fields();
			fields = fields.map(field => {
				if (field.fieldname === "fiscal_year") return {...field, ...year};
				if (field.fieldname === "period") return {...field, depends_on: "eval:!doc.all_years"};
				return field;
			});
			fields.push(
				all_years,
				{fieldname: "sales_document", fieldtype: "Select", label: __("Sales measure"), options: [
					{value: "Sales Order", label: __("Order Amount")},
					{value: "Delivery Note", label: __("Delivery amount")},
				], default: "Sales Order"},
				{fieldname: "currency", fieldtype: "Link", label: __("Transaction currency"), options: "Currency"},
			);
			return super.setup_filter_dialog(fields);
		}

		fetch_and_update_chart() {
			if (!this.is_sales_trend()) return super.fetch_and_update_chart();
			const filters = {...this.filters};
			const scope = order_scope(filters);
			const page = this.widget.closest(".page-container");
			const in_workspace = is_selling_workspace();
			const previous_scope = order_scope(sales_scope_for_widget(this.widget, in_workspace));
			const publisher = in_workspace ? this.widget.addClass("aki-sales-trend-scope") : page;
			const first_publish = in_workspace && !publisher.data("aki-sales-scope");
			publisher.data("aki-sales-scope", scope);
			if (first_publish || JSON.stringify(scope) !== JSON.stringify(previous_scope)) {
				page.find(sales_scope_widgets).trigger("akiSalesScopeChange");
			}
			const request = this.sales_trend_request = {};
			return frappe.xcall(this.settings.method, {chart_name: this.chart_doc.name, filters}, undefined, {silent: true}).then(data => {
				if (request !== this.sales_trend_request) return;
				if (data?.currency !== this.data?.currency || data?.sales_document !== this.data?.sales_document) {
					this.chart_wrapper.empty();
					delete this.dashboard_chart;
				}
				this.data = data;
				this.sales_detail_scope = data?.company ? {
					...filters, company: data.company, fiscal_year: data.fiscal_year || "",
					all_years: cint(data.all_years), sales_document: data.sales_document,
					include_closed_orders: cint(data.include_closed_orders), currency: data.currency,
				} : null;
				this.sales_details_button?.prop("disabled", !this.sales_detail_scope);
				this.render();
			}).catch(() => {
				if (request !== this.sales_trend_request) return;
				this.sales_detail_scope = null;
				this.sales_details_button?.prop("disabled", true);
				this.loading.hide();
				this.chart_wrapper.hide();
				this.error_state.text(__("The sales totals could not be loaded. Try again.")).show();
			});
		}

		prepare_chart_actions() {
			super.prepare_chart_actions();
			if (!this.is_sales_trend()) return;
			this.sales_detail_scope = null;
			this.sales_details_button = $("<button>", {type: "button", class: "btn btn-default btn-xs", text: __("View details")})
				.prop("disabled", true).appendTo(this.action_area).on("click", () => {
					if (this.sales_detail_scope) show_sales_details(this.sales_detail_scope);
				});
		}

		setup_filter_button() {
			super.setup_filter_button();
			if (!this.is_sales_trend() || !this.filter_button) return;
			const label = __("Sales statistics filters");
			$("<span>", {class: "ml-1", text: __("Filter", null, "Sales dashboard")}).appendTo(this.filter_button);
			this.filter_button.attr({role: "button", tabindex: 0, title: label, "aria-label": label})
				.on("keydown", event => {
					if (event.key !== "Enter" && event.key !== " ") return;
					event.preventDefault();
					this.filter_button.trigger("click");
				});
		}

		render() {
			if (this.chart_doc.source === trend_source) {
				const data = this.data || {};
				const subtitle = [
					data.company, data.all_years ? __("All years") : data.fiscal_year,
					data.include_closed_orders && __("Include Closed Orders"),
				];
				if (this.is_sales_trend()) {
					subtitle.push(data.currency, ...sales_notes(data));
					this.set_chart_title(data.sales_document === "Delivery Note" ? "Delivery Note Trends" : undefined);
				}
				this.subtitle_field.text(subtitle.filter(Boolean).join(" · "));
			}
			return super.render();
		}

		get_chart_args() {
			const args = super.get_chart_args();
			if (this.chart_doc.source === trend_source && this.data?.currency) {
				args.tooltipOptions.formatTooltipY = (value) => format_currency(value, this.data.currency);
			}
			return args;
		}
	};
})();
