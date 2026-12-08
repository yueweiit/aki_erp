// The native Link keeps the Sales Order name. Only these two form fields present the customer PO.
frappe.aki_customer_order ??= (() => {
	const states = new WeakMap();
	const requested = new WeakMap();
	const copyEnabled = new WeakSet();
	const title = () => __("Sales Order (Customer Order No.)");

	function state(row) {
		if (!states.has(row)) states.set(row, {revision: 0, pending: false, orders: []});
		return states.get(row);
	}

	function label(frm, row) {
		const name = row.sales_order;
		if (!name) return "";
		const edit = state(row);
		if (edit.selected?.name === name) return edit.selected.po_no || name;
		return frm.doc.__onload?.aki_customer_order_numbers?.[name] || locals["Sales Order"]?.[name]?.po_no || name;
	}

	function canOpen(frm, row) {
		const order = state(row).selected;
		if (order && order.name === row.sales_order) return order.readable;
		return frm.doc.__onload?.aki_readable_sales_orders?.includes(row.sales_order)
			|| (frappe.model.can_read("Sales Order") && Boolean(locals["Sales Order"]?.[row.sales_order]));
	}

	function update(frm) {
		$(frm.wrapper).find(".aki-order-picker").each(function () {
			$(this).data("render")();
		});
	}

	async function loadMapped(frm) {
		const doc = frm.doc;
		if (!doc.company || !frm.has_perm(frm.is_new() ? "create" : "write")) return;
		const rows = frm.doctype === "Work Order" ? [doc] : doc.items || [];
		const company = doc.company;
		const needed = rows.filter(row => (frm.is_new() || row.__islocal) && row.sales_order && !state(row).selected);
		for (let i = 0; i < needed.length; i += 100) {
			const batch = [];
			for (const row of needed.slice(i, i + 100)) {
				const source = {};
				for (const key of ["name", "sales_order", "sales_order_item", "sales_order_packed_item", "production_item",
					"item_code", "material_request", "material_request_item", "production_plan", "production_plan_item",
					"production_plan_sub_assembly_item", "_amended_from"]) source[key] = row[key];
				const key = JSON.stringify([company, source, doc.__aki_copy_source, doc.amended_from]);
				if (requested.get(row) === key) continue;
				requested.set(row, key);
				batch.push({row, source, key});
			}
			if (!batch.length) continue;
			const retry = () => {
				for (const {row, key} of batch) if (requested.get(row) === key) requested.delete(row);
			};
			try {
				const result = await frappe.xcall("client_akivision.utils.customer_order_reference.mapped_numbers", {
					doctype: frm.doctype, company, docname: frm.is_new() ? null : doc.name,
					copied_from: doc.__aki_copy_source, amended_from: doc.amended_from, sources: batch.map(b => b.source),
				});
				if (frm.doc !== doc || doc.company !== company) {
					retry();
					return;
				}
				doc.__onload ??= {};
				const numbers = doc.__onload.aki_customer_order_numbers ??= {};
				const locks = doc.__onload.aki_order_source_locks ??= {};
				const readable = new Set(doc.__onload.aki_readable_sales_orders || []);
				for (const {row, source, key} of batch) {
					if (requested.get(row) !== key || row.sales_order !== source.sales_order) continue;
					if (Object.hasOwn(result.numbers, row.sales_order)) numbers[row.sales_order] = result.numbers[row.sales_order];
					if (Object.hasOwn(result.source_locks || {}, row.name)) locks[row.name] = result.source_locks[row.name];
					if (result.readable.includes(row.sales_order)) readable.add(row.sales_order);
				}
				doc.__onload.aki_readable_sales_orders = [...readable];
				update(frm);
			} catch (error) {
				retry();
				// Desk reports the request error. This and all unstarted batches can retry on refresh.
				return;
			}
		}
	}

	function enableCopy(frm) {
		if (copyEnabled.has(frm)) return;
		copyEnabled.add(frm);
		const copy = frm.copy_doc;
		frm.copy_doc = function (onload, fromAmend) {
			const source = this.doc.name;
			return copy.call(this, doc => {
				if (!fromAmend) {
					doc.__aki_copy_source = source;
					// A duplicate of a merged plan has no single order or copied plan to own its reference key.
					if (!doc.production_plan && !doc.sales_order) doc.sales_order_item = null;
				}
				if (onload) onload(doc);
			}, fromAmend);
		};
	}

	function editable(frm, row, field) {
		const role = frm.doctype === "Work Order" ? "AKI Production Operator" : "Purchase User";
		const projected = frm.doc.__onload?.aki_order_source_locks?.[row.name];
		const hasSource = row.material_request_item || row.production_plan_item || row.production_plan_sub_assembly_item;
		const locked = projected ?? Boolean(hasSource && row.sales_order);
		const manual = frm.doctype === "Work Order" && row.custom_aki_manual_sales_link;
		return !frm.doc.docstatus && !frm.read_only && !locked && (manual || (!row.sales_order_item && !row.sales_order_packed_item))
			&& (!field || field.get_status() === "Write")
			&& frm.has_perm(frm.is_new() ? "create" : "write")
			&& (frappe.model.can_select("Sales Order") || frappe.model.can_read("Sales Order") || frappe.user.has_role(role));
	}

	async function choose(frm, row, order, line) {
		const edit = state(row);
		const revision = edit.revision;
		if (order && (edit.company !== frm.doc.company || edit.item !== frm.doc.production_item)) {
			edit.orders = [];
			edit.message = "";
			update(frm);
			return false;
		}
		row.__aki_customer_order_input = order ? edit.text.trim() : undefined;
		row.__aki_customer_order_line = line?.name;
		const changed = row.sales_order !== (order?.name || "");
		edit.selected = order;
		edit.order = null;
		edit.lines = [];
		edit.orders = [];
		edit.message = "";
		// The scoped lookup already validated this selection. Desk would otherwise request
		// fields from the full Sales Order as a side effect of updating the Work Order model.
		const field = row === frm.doc && order && !order.readable ? frm.fields_dict.sales_order : null;
		const previous = field?._validated;
		if (field) field._validated = true;
		try {
			await frappe.model.set_value(row.doctype, row.name, "sales_order", order?.name || "");
			if (changed && field && order.has_project === false && revision === edit.revision && row.project) {
				await frm.set_value("project", "");
			}
			if (revision === edit.revision) edit.pending = false;
		} finally {
			if (field) field._validated = previous;
		}
		update(frm);
		return !edit.pending;
	}

	async function resolve(frm, row, more = false) {
		const edit = state(row);
		if (!edit.pending) return true;
		if (edit.company !== frm.doc.company || edit.item !== frm.doc.production_item) {
			edit.orders = [];
			edit.lines = [];
			edit.order = null;
			edit.more = false;
		}
		if (edit.task) return edit.task;
		if ((edit.orders.length || edit.lines?.length) && !more) return false;
		const number = edit.text.trim();
		if (!number) return choose(frm, row, null);
		const doc = frm.doc;
		const {company, production_item} = doc;
		edit.company = company;
		edit.item = production_item;
		const revision = edit.revision;
		const current = () => frm.doc === doc && company === doc.company && production_item === doc.production_item
			&& edit.revision === revision && (row === doc || doc.items?.includes(row));
		const task = (async () => {
			const args = {doctype: frm.doctype, docname: frm.is_new() ? null : doc.name, company, production_item, number};
			if (!edit.order) {
				const result = await frappe.xcall("client_akivision.utils.customer_order_reference.find_orders",
					{...args, start: more ? edit.orders.length : 0});
				if (!current()) return false;
				for (const order of result.orders) order.readable = result.readable.includes(order.name);
				if (more || result.orders.length !== 1 || result.has_more) {
					edit.orders = more ? edit.orders.concat(result.orders) : result.orders;
					edit.more = result.has_more;
					edit.message = edit.orders.length ? __("Choose the matching sales order.") : __("No matching sales order.");
					update(frm);
					return false;
				}
				edit.order = result.orders[0];
			}
			const order = edit.order;
			if (frm.doctype !== "Work Order") return choose(frm, row, order);
			const result = await frappe.xcall("client_akivision.utils.customer_order_reference.work_order_lines", {
				company, production_item, number, sales_order: order.name, docname: args.docname, start: more ? edit.lines.length : 0,
			});
			if (!current()) return false;
			order.has_project = result.has_project;
			if (!more && result.lines.length === 1 && !result.has_more) return choose(frm, row, order, result.lines[0]);
			edit.lines = more ? edit.lines.concat(result.lines) : result.lines;
			edit.more = result.has_more;
			edit.message = __("Choose the matching sales order line for this finished item.");
			update(frm);
			return false;
		})();
		edit.task = task;
		try {
			return await task;
		} catch (error) {
			if (current()) {
				edit.message = __("The sales order lookup failed. Please try again.");
				update(frm);
			}
			return false;
		} finally {
			if (edit.task === task) edit.task = null;
		}
	}

	function mount(frm, row, parent, field) {
		if (!parent?.length) return;
		const existing = parent.children(".aki-order-picker");
		if (existing.data("row") === row) {
			existing.data("render")();
			return;
		}
		existing.remove();
		if (field) parent.children(".form-group").hide();
		const box = $('<div class="form-group aki-order-picker">').appendTo(parent).data("row", row);
		const id = frappe.dom.get_unique_id();
		$('<label class="control-label">').attr("for", id).text(title()).appendTo(box);
		const input = $('<input type="text" class="form-control" autocomplete="off">').attr("id", id).appendTo(box);
		const display = $('<div class="like-disabled-input">').appendTo(box);
		const open = $('<a class="small">').text(__("Open Sales Order")).appendTo(box);
		const choices = $('<div aria-live="polite">').appendTo(box);
		const edit = state(row);

		function render() {
			const write = editable(frm, row, field);
			const value = write && edit.pending ? edit.text : label(frm, row);
			if (input.val() !== value) input.val(value);
			input.toggle(write).prop("disabled", !write);
			display.toggle(!write).text(value);
			open.toggle(Boolean(row.sales_order && canOpen(frm, row)))
				.attr("href", row.sales_order ? frappe.utils.get_form_link("Sales Order", row.sales_order) : null);
			choices.empty();
			if (!write || !edit.pending) return;
			if (edit.message) $('<div class="text-muted small">').text(edit.message).appendTo(choices);
			for (const order of edit.orders) {
				const date = frappe.datetime.str_to_user(order.transaction_date);
				$('<button type="button" class="btn btn-default btn-xs mr-1 mb-1">')
					.text([order.customer_name, date, order.name].filter(Boolean).join(" · ")).appendTo(choices)
					.on("click", () => {
						edit.order = order;
						edit.orders = [];
						edit.more = false;
						resolve(frm, row);
					});
			}
			for (const line of edit.lines || []) {
				const date = line.delivery_date ? frappe.datetime.str_to_user(line.delivery_date) : "";
				$('<button type="button" class="btn btn-default btn-xs mr-1 mb-1">')
					.text([__("Sales order line {0}", [line.idx]), line.item_code, date].filter(Boolean).join(" · "))
					.appendTo(choices).on("click", () => choose(frm, row, edit.order, line));
			}
			if (edit.more && (edit.orders.length || edit.lines?.length)) {
				$('<button type="button" class="btn btn-default btn-xs">').text(__("Show more")).appendTo(choices)
					.on("click", () => resolve(frm, row, true));
			}
		}
		box.data("render", render);
		input.on("input", () => {
			Object.assign(edit, {revision: edit.revision + 1, pending: true, text: input.val(),
				task: null, order: null, orders: [], lines: [], more: false, message: ""});
			frm.dirty();
			update(frm);
		}).on("keydown", e => {
			if (e.key === "Enter" && !e.originalEvent?.isComposing) {
				e.preventDefault();
				e.stopPropagation();
				resolve(frm, row);
			}
		}).on("change", () => resolve(frm, row));
		render();
	}

	async function validate(frm) {
		const rows = frm.doctype === "Work Order" ? [frm.doc] : frm.doc.items || [];
		for (const row of rows) {
			if (states.get(row)?.pending && !(await resolve(frm, row))) {
				frappe.throw(__("Choose the matching sales order before saving."));
			}
		}
	}

	function afterSave(frm) {
		const rows = frm.doctype === "Work Order" ? [frm.doc] : frm.doc.items || [];
		for (const row of rows) {
			delete row.__aki_customer_order_input;
			delete row.__aki_customer_order_line;
		}
		delete frm.doc.__aki_copy_source;
	}

	return {afterSave, enableCopy, loadMapped, mount, update, validate};
})();
