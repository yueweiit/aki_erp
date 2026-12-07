(function () {
	const widgets = frappe.widget.widget_factory;
	const order_card_method = "client_akivision.utils.order_dashboard_metrics.get_order_card";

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
			const { value, filters } = await frappe.xcall(order_card_method, {
				name: this.card_doc.name,
				company: frappe.defaults.get_user_default("Company"),
			});
			this.filters = this.order_filters = filters;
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
			if (!this.is_order_card() || this.order_filters?.length) return super.set_route();
		}

		render_stats() {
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

	widgets.chart = class extends widgets.chart {
		render() {
			if (this.chart_doc.source === "Order Amount by Fiscal Period") {
				const { company, fiscal_year, include_closed_orders } = this.data || {};
				const subtitle = [company, fiscal_year, include_closed_orders && __("Include Closed Orders")];
				this.subtitle_field.text(subtitle.filter(Boolean).join(" · "));
			}
			return super.render();
		}

		get_chart_args() {
			const args = super.get_chart_args();
			if (this.chart_doc.source === "Order Amount by Fiscal Period" && this.data?.currency) {
				args.tooltipOptions.formatTooltipY = (value) => format_currency(value, this.data.currency);
			}
			return args;
		}
	};
})();
