(() => {
	const list = frappe.views.ListView.prototype;
	if (list.aki_identifier_columns) return;

	const sales_order = "Sales Order";
	const old_order_number = "custom_order_number";
	const original_columns = new WeakMap();
	const rendered_headers = new WeakMap();

	function is_sales_list(view) {
		return view?.view_name === "List" && view.doctype === sales_order;
	}

	function preferred_column(columns, fieldname) {
		const matches = columns.filter(column => column.df?.fieldname === fieldname);
		return matches.find(column => column.type === "Subject") || matches[0];
	}

	// A saved layout can reuse the very same column object at several indices.
	function replace_columns(columns, fieldnames, keep, display = keep) {
		if (!keep) return columns;
		const index = columns.indexOf(keep);
		const visible = columns.filter((column, i) => i === index || !fieldnames.includes(column.df?.fieldname));
		if (display !== keep) visible[visible.indexOf(keep)] = display;
		return visible.length === columns.length && display === keep ? columns : visible;
	}

	function labelled(column, label) {
		return column && column.df.label !== label ? { ...column, df: { ...column.df, label } } : column;
	}

	function sales_columns(view) {
		const columns = view.columns;
		const native = preferred_column(columns, "name");
		const alias = preferred_column(columns, old_order_number);
		const subject = [native, alias].find(column => column?.type === "Subject");
		const keep = subject || (view.list_view_settings?.fields && alias) || native || alias;
		if (!alias || keep === native) return replace_columns(columns, ["name", old_order_number], keep);
		const df = native?.df || { fieldname: "name", label: __("ID"), fieldtype: "Data" };
		return replace_columns(columns, ["name", old_order_number], keep, { ...keep, df });
	}

	function has_distinct_display(view, column) {
		const df = column.df;
		return (df.fieldtype && df.fieldtype !== "Data") || df.options || df.formatter ||
			view.settings.formatters?.[df.fieldname] || frappe.meta.docfield_map[view.doctype]?.[df.fieldname]?.formatter ||
			view.meta.masked_fields?.includes(df.fieldname);
	}

	function master_columns(view, columns, fieldname) {
		const native = preferred_column(columns, "name");
		const business = preferred_column(columns, fieldname);
		const item_code = view.doctype === "Item" && fieldname === "item_code";
		const shown = item_code ? labelled(business, __("Item Code")) : business;
		if (native && business && business.df.fieldtype === "Data" &&
			!has_distinct_display(view, native) && !has_distinct_display(view, business) &&
			view.data.every(row => row.name && row.name === row[fieldname])) {
			const keep = native.type === "Subject" ? native : business;
			// Subject supplies the real document link. The business field supplies its label, value and sort key.
			const display = keep === business ? shown : { ...keep, df: shown.df };
			return replace_columns(columns, ["name", fieldname], keep, display);
		}
		const id = item_code ? labelled(native, business ? __("ID") : __("Item Code")) : native;
		return replace_columns(replace_columns(columns, ["name"], native, id), [fieldname], business, shown);
	}

	const render_list = list.render_list;
	list.render_list = function (...args) {
		const rule = this.meta?.autoname;
		if (this.view_name === "List" && !is_sales_list(this) && rule?.startsWith("field:") && this.columns) {
			// Re-evaluate the full layout on every page. A historical key can differ from the document name.
			const source = original_columns.get(this.columns) || this.columns;
			this.columns = master_columns(this, source, rule.slice(6));
			if (this.columns !== source) original_columns.set(this.columns, source);
		}
		return render_list.apply(this, args);
	};

	const render_header = list.render_header;
	list.render_header = function (refresh = false) {
		if (this.view_name === "List" && this.columns) {
			if (is_sales_list(this)) {
				// Frappe draws the header and skeleton before the first request or its error handler.
				this.columns = sales_columns(this);
			} else if (!this.meta?.autoname?.startsWith("field:")) {
				this.columns = replace_columns(this.columns, ["name"], preferred_column(this.columns, "name"));
			}
			const previous = rendered_headers.get(this);
			const columns = this.columns;
			if (previous && (previous.length !== columns.length || previous.some((old, i) =>
				old.type !== columns[i].type || old.df?.fieldname !== columns[i].df?.fieldname ||
				old.df?.label !== columns[i].df?.label))) refresh = true;
			rendered_headers.set(this, columns);
		}
		return render_header.call(this, refresh);
	};

	const setup_sort_selector = list.setup_sort_selector;
	list.setup_sort_selector = function (...args) {
		if (!is_sales_list(this)) return setup_sort_selector.apply(this, args);
		if (this.sort_by === old_order_number) this.sort_by = "name";
		const result = setup_sort_selector.apply(this, args);
		const selector = this.sort_selector;
		if (selector) {
			selector.args.options = selector.args.options.filter(option => option.fieldname !== old_order_number);
			selector.wrapper.find(`.dropdown-menu .option[data-value="${old_order_number}"]`).closest("li").remove();
		}
		return result;
	};

	function canonical_filter(filter) {
		return filter[0] === sales_order && filter[1] === old_order_number
			? [sales_order, "name", ...filter.slice(2)] : filter;
	}

	function is_number_filter(filter) {
		return filter[0] === sales_order && (filter[1] === "name" || filter[1] === old_order_number);
	}

	const validate_filters = list.validate_filters;
	list.validate_filters = function (filters) {
		const valid = validate_filters.call(this, filters);
		if (!is_sales_list(this) || valid.length === filters.length) return valid;
		// Frappe keeps one saved predicate per field. Both old and new number predicates now save as name.
		return filters.filter(filter => valid.includes(filter) || is_number_filter(filter));
	};

	const setup_filter_area = list.setup_filter_area;
	list.setup_filter_area = function (...args) {
		if (!is_sales_list(this) || this.hide_filters) return setup_filter_area.apply(this, args);
		// Install the same routing for initial preferences and filters applied after the list opens.
		const initial = this.filters;
		this.filters = [];
		try {
			setup_filter_area.apply(this, args);
		} finally {
			this.filters = initial;
		}
		const area = this.filter_area;
		const set_standard = area.set_standard_filter.bind(area);
		area.set_standard_filter = filters => {
			const numbers = filters.filter(is_number_filter);
			if (!numbers.length || (numbers.length === 1 && numbers[0][1] === "name")) return set_standard(filters);
			// One quick input cannot hold two conditions. The native advanced group keeps their conjunction.
			const result = set_standard(filters.filter(filter => !is_number_filter(filter)));
			const advanced = new Set(result.non_standard_filters);
			result.non_standard_filters = filters
				.filter(filter => is_number_filter(filter) || advanced.has(filter))
				.map(canonical_filter);
			return result;
		};
		// A user can also have pinned the legacy field as a quick filter.
		const get = area.get.bind(area);
		area.get = () => get().map(canonical_filter);
		const remove_filters = area.remove_filters.bind(area);
		area.remove_filters = filters => {
			const quick = this.page.fields_dict[old_order_number];
			if (quick && filters.some(f => f[0] === sales_order && f[1] === old_order_number)) quick.set_value("");
			return remove_filters(filters.map(canonical_filter));
		};
		if (initial?.length) return area.set(initial).catch(() => area.clear(false));
	};

	const make_select = frappe.ui.Filter.prototype.make_select;
	frappe.ui.Filter.prototype.make_select = function (...args) {
		if (!is_sales_list(this.filter_list)) return make_select.apply(this, args);
		if (this.doctype === sales_order && this.fieldname === old_order_number) this.fieldname = "name";
		const result = make_select.apply(this, args);
		const select = this.fieldselect;
		select.options = select.options.filter(option =>
			option.doctype !== sales_order || option.fieldname !== old_order_number);
		select.awesomplete.list = select.options;
		if (select.fields_by_name[sales_order]) delete select.fields_by_name[sales_order][old_order_number];
		return result;
	};

	list.aki_identifier_columns = true;
})();
