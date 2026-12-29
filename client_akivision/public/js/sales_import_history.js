frappe.provide("client_akivision.sales_history");

client_akivision.sales_history = (function () {
	const api = "client_akivision.client_akivision.api.sales_import_history.";

	function url(method, args) {
		return "/api/method/" + api + method + "?" + new URLSearchParams(args);
	}

	async function read(method, args, signal) {
		const response = await fetch(url(method, args), {
			headers: {Accept: "application/json"},
			cache: "no-store",
			signal,
		});
		if (!response.ok) throw new Error("Sales history request failed");
		return (await response.json()).message;
	}

	const field_suffix = /\s*\[([\w.]+)\]$/;
	const item_suffix = /\s*\((?:明细|销售出库明细|销售订单明细|items|sales order items?|delivery note items?|yyyy-mm-dd)\)$/i;
	const tax_inclusive = ["含税单价", "单价(含税)", "Tax Inclusive Price", "Tax Inclusive Unit Price", "Unit Price (Incl. Tax)"];
	const tax_exclusive = ["不含税单价", "未含税单价", "未税单价", "税前单价", "单价(不含税)", "单价(未税)",
		"Tax Exclusive Price", "Tax Exclusive Unit Price", "Unit Price (Excl. Tax)"];
	const order_quantities = ["订单数量", "订购数量", "订货数量", "下单数量", "Order Qty", "Order Quantity", "Ordered Quantity"];
	const delivery_quantities = ["发货数量", "送货数量", "出货数量", "Delivered Qty", "Delivered Quantity", "Shipped Quantity"];

	function header_label(title) {
		return title.normalize("NFKC").trim().replace(field_suffix, "").replace(item_suffix, "")
			.toLowerCase().replace(/tax-(inclusive|exclusive)/g, "tax$1")
			.replace(/\s+/g, "").replace(/’/g, "'").replace(/\.$/, "");
	}

	function common_columns(doctype, headers) {
		if (!["Sales Order", "Delivery Note"].includes(doctype)) return [];
		const delivery = doctype === "Delivery Note";
		const other_quantities = new Set((delivery ? order_quantities : delivery_quantities).map(header_label));
		const positions = new Map();
		headers.forEach((title, index) => {
			const field = title.normalize("NFKC").trim().match(field_suffix);
			const heading = header_label(title);
			const key = field ? field[1].toLowerCase() : heading;
			if (["items.qty", "qty"].includes(key) && other_quantities.has(heading)) return;
			// An ambiguous heading stays available by position in the original view.
			positions.set(key, positions.has(key) ? null : index);
		});
		function find(...keys) {
			const indices = new Set();
			for (const key of keys) {
				const index = positions.get(header_label(key));
				if (Number.isInteger(index)) indices.add(index);
			}
			return [...indices];
		}
		const columns = [];
		function add(label, kind, indices, extra) {
			if (indices.length) columns.push({label, kind, indices, ...extra});
		}

		const po = find("po_no", "客户订单号", "客户采购订单号", "Customer PO No", "Customer Order No",
			"Customer's Purchase Order", "Customer's Purchase Order No");
		if (delivery) {
			add(__("Delivery Note No"), "reference", find("custom_excel_delivery_no",
				"送货单号", "原送货单号", "Delivery Note No", "Original Delivery Note No"));
		} else {
			add(__("Customer PO No"), "reference", po);
		}
		add(__("Customer Name"), "name", find("customer_name", "custom_excel_customer_name",
			"客户名称", "Customer Name", "customer", "客户"));
		if (delivery) {
			add(__("Delivery Note Date", null, "Sales history"), "date", find("posting_date",
				"送货日期", "发货日期", "过账日期", "Posting Date", "Delivery Note Date", "Delivery Date", "日期", "Date"));
			add(__("Customer PO No"), "reference", po);
		} else {
			add(__("Order Date", null, "Sales history"), "date", find("transaction_date",
				"订单日期", "Order Date", "日期", "Date"));
		}
		add(__("Product Code"), "code", find("items.item_code", "item_code",
			"产品代码", "物料编码", "产品编码", "Product Code", "Item Code"));
		add(__("Internal Model"), "code", find("items.custom_internal_model", "内部机种", "内部型号", "Internal Model"));
		add(__("Product Name", null, "Sales history"), "name", find("items.item_name", "items.custom_excel_goods_name",
			"item_name", "货物名称", "物料名称", "商品名称", "产品名称", "Goods Name", "Item Name", "Product Name"));
		const qty = find("items.qty", "qty", "数量", "Quantity", ...(delivery ? delivery_quantities : order_quantities));
		const unit = find("items.uom", "items.custom_excel_unit", "uom", "单位", "Unit");
		if (!qty.length) add(__("UOM"), "measure", unit);
		else add(unit.length ? __("Quantity / Unit") : __("Quantity"), "measure", qty, {unit});
		const [rate] = find("items.rate", "rate", ...tax_inclusive, ...tax_exclusive, "单价", "Unit Price");
		if (rate !== undefined) {
			const caption = header_label(headers[rate]);
			let label = __("Unit Price", null, "Sales history");
			if (tax_exclusive.some(alias => header_label(alias) === caption)) {
				label = __("Tax Exclusive Price", null, "Sales history");
			} else if (tax_inclusive.some(alias => header_label(alias) === caption)) {
				label = __("Tax Inclusive Price");
			}
			const currency = find("currency", "货币", "币种", "交易币种", "单据币种", "Document Currency", "Transaction Currency");
			add(label, "measure", [rate], {currency});
		}
		return columns;
	}

	function first_value(values, indices) {
		for (const index of indices) {
			const value = String(values[index] ?? "");
			if (value.trim()) return value;
		}
		return "";
	}

	function common_value(values, column) {
		let value = column.kind === "name"
			? first_value(values, column.indices)
			: String(values[column.indices[0]] ?? "");
		if (column.kind === "measure" && column.indices.length > 1) {
			const measured = column.indices.map(index => String(values[index] ?? "").trim()).filter(Boolean);
			value = [...new Set(measured)].join(" / ");
		}
		if (column.kind === "date") return value.replace(/^(\d{4}-\d{2}-\d{2})[ T]00:00:00$/, "$1");
		const suffix = column.unit ?? (value.trim() ? column.currency : undefined);
		if (!suffix?.length) return value;
		return [value, first_value(values, suffix)].filter(Boolean).join(" ");
	}

	function mount(root, {task, doctype, dialog, frm, signal}) {
		const call = async (method, options = {}, type = "GET") => {
			const args = {data_import: task, ...options};
			if (!dialog) return read(method, args, signal);
			return (await frappe.call({method: api + method, type, args})).message;
		};

		const meta = $("<div>", {class: "aki-history-meta"}).appendTo(root);
		const source = $("<strong>").appendTo(meta);
		const sheet = $("<span>").appendTo(meta);
		const status = $("<span>", {role: "status"}).appendTo(meta);
		const archive_currency = $("<span>").appendTo(meta);
		const toolbar = $("<div>", {class: "aki-history-toolbar"}).appendTo(root);
		const filters = $("<form>", {class: "aki-history-search", role: "search"}).appendTo(toolbar);
		const input = $("<input>", {
			type: "search", class: "form-control input-sm",
			placeholder: __("Search orders, customers or items"), "aria-label": __("Search original values"),
		}).appendTo(filters);
		$("<button>", {type: "submit", class: "btn btn-default btn-sm", text: __("Search")}).appendTo(filters);
		const tools = $("<div>", {class: "aki-history-buttons"}).appendTo(toolbar);
		const toggle = $("<button>", {type: "button", class: "btn btn-default btn-sm"}).hide().appendTo(tools);
		const download = $("<a>", {
			class: "btn btn-default btn-sm",
			text: __("Download original workbook"),
			href: url("download_source", {data_import: task}),
		}).hide().appendTo(tools);
		const confirm_currency = $("<button>", {
			type: "button", class: "btn btn-default btn-sm", text: __("Confirm sales archive currency"),
		}).hide().appendTo(tools);
		const grid = $("<div>", {
			class: "aki-history-grid", role: "region", tabindex: 0, "aria-label": __("Historical sales records"),
		}).appendTo(root);
		const refresh_names = () => update_name_buttons(grid[0]);
		const resize = new ResizeObserver(refresh_names);
		resize.observe(grid[0]);
		const stop_observing = () => resize.disconnect();
		signal?.addEventListener("abort", stop_observing, {once: true});
		dialog?.$wrapper.one("hidden.bs.modal", stop_observing);
		const footer = $("<div>", {class: "aki-history-footer"}).hide().appendTo(root);
		const pages = $("<span>", {role: "status"}).appendTo(footer);
		const pager = $("<div>", {class: "aki-history-buttons"}).appendTo(footer);
		const page_button = (label, direction) => $("<button>", {
			type: "button", class: "btn btn-default btn-sm", text: label,
		}).on("click", () => perform(() => load(data.start + direction * data.page_size, search))).appendTo(pager);
		const previous = page_button(__("Previous page", null, "Sales history"), -1);
		const next = page_button(__("Next page", null, "Sales history"), 1);
		let busy = false, data, search = "";
		let original = Boolean(dialog), columns = [];

		function display() {
			const show_original = original || !columns.length;
			toggle.toggle(Boolean(columns.length))
				.text(show_original ? __("Show common columns") : __("Show all original columns"));
			render_rows(grid, data, show_original ? null : columns);
			if (!show_original) {
				refresh_names();
				if (document.fonts?.status === "loading") document.fonts.ready.then(refresh_names);
			}
		}
		toggle.on("click", () => {
			original = !original;
			display();
		});

		function actions() {
			filters.find("button").prop("disabled", busy);
			toggle.prop("disabled", busy || !data);
			confirm_currency.prop("disabled", busy || !data);
			previous.prop("disabled", busy || !data || data.start === 0);
			next.prop("disabled", busy || !data || data.start + data.page_size >= data.matched);
			dialog?.get_primary_btn().prop("disabled", busy || !data);
		}

		async function load(start = 0, term = "") {
			const result = await call("get_history", {start, search: term});
			if (signal?.aborted) return;
			if (!dialog && !result?.archived) throw new Error("An archived workbook is required");
			// The workbook in an unarchived task can shrink between page requests.
			if (result.matched > 0 && result.start >= result.matched) {
				return load(Math.floor((result.matched - 1) / result.page_size) * result.page_size, term);
			}
			data = result;
			search = term;
			columns = common_columns(doctype, data.columns);
			source.text(data.file_name);
			sheet.text(__("Worksheet {0}", [data.sheet]));
			status.text(data.archived
				? __("{0} archived detail rows", [data.total]) : __("Workbook contains {0} Excel rows", [data.total]));
			footer.toggle(Boolean(data.matched));
			pages.text(data.matched ? __("Rows {0}–{1} of {2}", [data.start + 1, data.start + data.rows.length, data.matched]) : "");
			download.toggle(Boolean(data.archived));
			const currency = data.currency_confirmation?.currency;
			archive_currency.text(currency ? __("Blank currencies use {0}", [currency]) : "");
			confirm_currency.toggle(Boolean(dialog && data.can_confirm_currency));
			if (dialog) {
				if (data.can_archive) dialog.set_primary_action(__("Archive {0} rows", [data.total]), archive);
				else dialog.get_primary_btn().addClass("hide");
			}
			display();
		}

		async function perform(fn) {
			if (busy || signal?.aborted) return;
			busy = true;
			actions();
			try {
				await fn();
			} catch {
				if (signal?.aborted) return;
				data = null;
				source.empty();
				sheet.empty();
				archive_currency.empty();
				footer.hide();
				toggle.hide();
				download.hide();
				confirm_currency.hide();
				grid.empty();
				dialog?.get_primary_btn().addClass("hide");
				status.text(__("The historical records could not be loaded. Search again to refresh."));
			} finally {
				busy = false;
				actions();
			}
		}

		function archive() {
			return perform(async () => {
				const count = await call("archive_source", {source_hash: data.source_hash}, "POST");
				frappe.show_alert({message: __("Archived {0} Excel rows", [count]), indicator: "green"});
				dialog.get_primary_btn().addClass("hide");
				if (frm.doc.name === task) await frm.reload_doc();
				await load(data.start, search);
			});
		}

		confirm_currency.on("click", () => {
			if (!data?.can_confirm_currency || busy) return;
			const {source_hash, currency_confirmation: confirmation} = data;
			const settings = new frappe.ui.Dialog({
				title: __("Confirm sales archive currency"),
				fields: [
					{fieldtype: "Link", options: "Currency", label: __("Currency"), fieldname: "currency",
						default: confirmation.currency, description: __("Applies to archived amounts with a blank currency. Clear the field to remove the confirmation.")},
					{fieldtype: "Small Text", label: __("Confirmation reason"), fieldname: "reason", reqd: 1},
					{fieldtype: "HTML", fieldname: "audit"},
				],
				primary_action_label: __("Save confirmation"),
				primary_action: async values => {
					settings.get_primary_btn().prop("disabled", true);
					try {
						await call("confirm_archive_currency", {
							...values, source_hash, revision: confirmation.revision, currency: values.currency || "",
						}, "POST");
					} catch {
						return;
					} finally {
						settings.get_primary_btn().prop("disabled", false);
					}
					settings.hide();
					await perform(() => load(data.start, search));
				},
			});
			if (confirmation.confirmed_at) {
				const audit = __("Last confirmation by {0} on {1}", [confirmation.confirmed_by, confirmation.confirmed_at]);
				settings.fields_dict.audit.$wrapper.text([audit, confirmation.reason].filter(Boolean).join(" · "));
			}
			settings.show();
		});

		filters.on("submit", (event) => {
			event.preventDefault();
			perform(() => load(0, input.val().trim()));
		});
		status.text(__("Loading historical records..."));
		return perform(load);
	}

	function render_rows(grid, data, common) {
		grid.empty().scrollTop(0).scrollLeft(0);
		if (!data.rows.length) {
			$("<p>", {class: "aki-history-empty", role: "status", text: __("No matching Excel rows")}).appendTo(grid);
			return;
		}
		// Older responses may have a shorter header than the rows on this page.
		const width = Math.max(data.columns.length, ...data.rows.map(row => row.values.length));
		const columns = common || [
			{kind: "row", label: __("Excel row")},
			...Array.from({length: width}, (_, index) => ({
				index, label: data.columns[index] || __("Column {0}", [index + 1]),
			})),
		];
		const table = $("<table>", {class: "aki-history-table " + (common ? "aki-history-common" : "aki-history-original")});
		const head = $("<tr>").appendTo($("<thead>").appendTo(table));
		for (const col of columns) {
			const th = $("<th>", {scope: "col", text: col.label}).appendTo(head);
			if (common) th.addClass("aki-history-col-" + col.kind).toggleClass("aki-history-number", col.kind === "measure");
		}
		const body = $("<tbody>").appendTo(table);
		for (const row of data.rows) {
			const tr = $("<tr>", {"data-row": row.row}).appendTo(body);
			const zero_rates = common ? row.zero_rate_columns || [] : [];
			const values = zero_rates.length ? row.values.slice() : row.values;
			for (const index of zero_rates) values[index] = "0";
			for (const col of columns) {
				if (col.kind === "row") {
					$("<th>", {scope: "row", text: row.row}).appendTo(tr);
					continue;
				}
				const value = common ? common_value(values, col) : values[col.index] ?? "";
				const td = $("<td>").toggleClass("aki-history-number", col.kind === "measure").appendTo(tr);
				if (col.kind === "name" && value) {
					$("<span>", {class: "aki-history-name", text: value}).appendTo(td);
				} else {
					td.text(value);
					if (common && zero_rates.includes(col.indices[0])) {
						$("<small>", {class: "text-muted", text: " " + __("Blank in original")}).appendTo(td);
					}
				}
			}
		}
		table.on("click", "button.aki-history-name", function () {
			this.setAttribute("aria-expanded", String(this.getAttribute("aria-expanded") !== "true"));
		});
		grid.append(table);
	}

	function update_name_buttons(grid) {
		const names = grid.querySelectorAll(".aki-history-name");
		if (!names.length || !grid.clientWidth) return;
		// Read the layout before replacing any elements. A wrapped, expanded name can still collapse.
		const changes = [];
		for (const name of names) {
			const wraps = name.getAttribute("aria-expanded") === "true"
				&& name.clientHeight > Math.ceil(parseFloat(getComputedStyle(name).lineHeight));
			const clipped = wraps || name.scrollWidth > name.clientWidth;
			if (clipped !== (name.tagName === "BUTTON")) changes.push({name, clipped});
		}
		for (const {name, clipped} of changes) {
			const focused = name === document.activeElement;
			const next = document.createElement(clipped ? "button" : "span");
			next.className = name.className;
			next.textContent = name.textContent;
			if (clipped) {
				next.type = "button";
				next.title = name.textContent;
				next.setAttribute("aria-expanded", "false");
			} else if (focused) next.tabIndex = -1;
			name.replaceWith(next);
			if (focused) next.focus({preventScroll: true});
		}
	}

	function render_order_detail(root, data, doctype = "Sales Order") {
		const meta = $("<div>", {class: "aki-history-meta"}).appendTo(root);
		$("<strong>", {text: data.file_name}).appendTo(meta);
		$("<span>", {text: __("Worksheet {0}", [data.sheet])}).appendTo(meta);
		const actions = $("<div>", {class: "aki-history-toolbar"}).appendTo(root);
		const toggle = $("<button>", {type: "button", class: "btn btn-default btn-sm"}).appendTo(actions);
		if (data.data_import) {
			$("<a>", {
				class: "btn btn-default btn-sm",
				text: __("Download original workbook"),
				href: url("download_source", {data_import: data.data_import}),
			}).appendTo(actions);
		}
		const grid = $("<div>", {
			class: "aki-history-grid", role: "region", tabindex: 0, "aria-label": __("Historical sales records"),
		}).appendTo(root);
		const columns = common_columns(doctype, data.columns);
		let original = !columns.length;
		function display() {
			toggle.toggle(Boolean(columns.length)).text(original ? __("Show common columns") : __("Show all original columns"));
			render_rows(grid, data, original ? null : [{kind: "row", label: __("Excel row")}, ...columns]);
			if (!original) update_name_buttons(grid[0]);
		}
		toggle.on("click", () => {
			original = !original;
			display();
		});
		display();
	}

	return {
		mount,
		render_order_detail,
		get_list_source(reference_doctype, signal) {
			return read("get_list_history_source", {reference_doctype}, signal);
		},
	};
})();

client_akivision.open_sales_history = function (frm) {
	const dialog = new frappe.ui.Dialog({
		title: __("Historical sales records"), size: "extra-large",
		fields: [{fieldtype: "HTML", fieldname: "history"}],
	});
	dialog.show();
	return client_akivision.sales_history.mount(dialog.fields_dict.history.$wrapper, {
		task: frm.doc.name, doctype: frm.doc.reference_doctype, dialog, frm,
	});
};
