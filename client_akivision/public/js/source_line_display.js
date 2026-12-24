// Keep the stored references in the original controls. Format only these form fields.
(() => {
	const headerFields = {
		"Stock Entry": ["custom_sales_order_item", "Source Sales Order Line"],
		"Quality Inspection": ["custom_aki_source_row", "Source Line"],
	};
	const gridFields = {
		"Stock Entry": ["items", "custom_aki_source_row"],
		"Purchase Comparison": ["rows", "material_request_item"],
		"Material Request": ["custom_supplier_comparison_results", "material_request_item"],
		"Project": ["custom_purchase_links", "purchase_order_item"],
	};
	const installed = new WeakSet();
	const escape = frappe.utils.escape_html;

	function lineText(line) {
		return [line.idx ? __("Row {0}", [line.idx]) : "", line.item_code, line.item_name].filter(Boolean).join(" · ");
	}

	function lookup(frm, group, row, field) {
		const { doc } = frm;
		const payload = doc.__onload?.aki_source_lines;
		if (frm.is_new() || !payload || payload.name !== doc.name || payload.company !== doc.company) return;
		const entries = payload.groups[group];
		if (!entries || Object.entries(entries.context).some(([key, value]) => (doc[key] || null) !== (value || null))) return;
		const line = entries.rows[row.name];
		if (!line || (line.line || "") !== (row[field] || "")) return;
		if ((line.item_code && row.item_code && row.item_code !== line.item_code) ||
			(group === "custom_purchase_links" && line.document && row.purchase_order !== line.document)) return;
		return line;
	}

	function documentText(line) {
		const text = escape(line.label);
		const href = escape(frappe.utils.get_form_link(line.doctype, line.document));
		return `<a href="${href}" class="aki-source-document">${text}</a>`;
	}

	function lineFormatter(frm, group, field, showDocument) {
		return (_value, _df, _options, doc) => {
			const row = group === field ? frm.doc : doc;
			if (!row?.[field]) return "";
			const line = lookup(frm, group, row, field);
			let text = __("Source line unavailable");
			if (line?.status === "resolved") text = lineText(line);
			else if (line?.status === "unverified") text = __("Source line needs verification");
			else if (frm.is_new()) text = __("Source details are available after saving");
			const detail = escape(text);
			const source = showDocument && line?.document ? documentText(line) + " · " : "";
			return `${source}<span class="text-break" title="${detail}">${detail}</span>`;
		};
	}

	function header(frm) {
		const [field, label] = headerFields[frm.doctype];
		const df = frm.get_docfield(field);
		if (!df) return;
		df.label = label;
		df.formatter = lineFormatter(frm, field, field, frm.doctype === "Quality Inspection");
		if (frm.doctype === "Stock Entry") {
			const order = frm.get_docfield("custom_sales_order");
			if (order) {
				order.formatter = () => {
					const line = lookup(frm, field, frm.doc, field);
					return line?.document ? documentText(line) : escape(frm.doc.custom_sales_order || "");
				};
			}
		}
	}

	function grid(frm) {
		const [table, field] = gridFields[frm.doctype];
		const grid = frm.fields_dict[table]?.grid;
		const df = grid?.get_docfield(field);
		if (!df) return;
		const formatter = lineFormatter(frm, table, field, table === "items");
		function setFormat(docfield) {
			if (!docfield) return;
			docfield.label = "Source Line";
			docfield.formatter = formatter;
		}
		setFormat(df);
		for (const row of frm.doc[table] || []) {
			// Expanded rows use their own copies. Handle copies left by pagination
			// or by a form refresh without allocating one for every off-screen row.
			setFormat(frappe.meta.docfield_copy[grid.doctype]?.[row.name]?.[field]);
		}
		for (const column of grid.user_defined_columns || []) {
			if (column?.fieldname === field) setFormat(column);
		}
		if (installed.has(grid)) return;
		installed.add(grid);
		$(frm.wrapper).on("grid-row-render.akiSourceLines", (_event, row) => {
			if (row.grid !== grid) return;
			const column = grid.user_defined_columns?.find(df => df?.fieldname === field);
			// Column preferences may be reconstructed from saved settings by Desk.
			if (column && !column.formatter) {
				setFormat(column);
				row.refresh_field(field);
			}
		});
	}

	$(document).on("form-refresh.akiSourceLines", (_event, frm) => {
		if (headerFields[frm.doctype]) header(frm);
		if (gridFields[frm.doctype]) grid(frm);
		if (!headerFields[frm.doctype] && !gridFields[frm.doctype]) return;
		if (installed.has(frm)) return;
		installed.add(frm);
		frm.wrapper.addEventListener("click", event => {
			// A click on a source link should follow the link, even inside a read-only grid.
			if (event.target.closest?.(".aki-source-document")) event.stopPropagation();
		}, true);
	});

	for (const doctype of ["Stock Entry", "Quality Inspection", "Material Request"]) {
		frappe.ui.form.on(doctype, {
			after_cancel(frm) {
				const { doc } = frm;
				// The Desk cancel response skips form onload.
				if (doc.docstatus !== 2 || doc.__onload?.aki_source_lines) return;
				const [header] = headerFields[doctype] || [];
				const [table, field] = gridFields[doctype] || [];
				if (doc[header] || doc.custom_sales_order || doc[table]?.some(row => row[field])) {
					return frm.reload_doc();
				}
			},
		});
	}

	frappe.aki_source_lines = { lineText };
})();
