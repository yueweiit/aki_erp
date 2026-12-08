frappe.provide("client_akivision");

client_akivision.open_sales_staging = async function (frm) {
	const name = frm.doc.name;
	const doctype = frm.doc.reference_doctype;
	const call = async (method, args = {}) => (await frappe.call({
		method: "client_akivision.client_akivision.api.sales_import_staging." + method,
		args: {data_import: name, ...args},
	})).message;
	const dialog = new frappe.ui.Dialog({
		title: __("Stage and edit"), size: "extra-large",
		fields: [{fieldtype: "HTML", fieldname: "sheet"}],
	});
	const root = dialog.fields_dict.sheet.$wrapper;
	const edits = new Map();
	const selected = new Set();
	const pageSize = 25;
	let sheet, report, busy = false, column = 0, page = 0, problemOnly = false;
	let reviewError = "", timer, loadId = 0, dismissed = false;
	const key = (n, col) => n + ":" + col;
	const current = (r) => edits.get(key(r.row, column))?.value ?? r.values[column] ?? "";
	const button = (area, title, fn, disabled = false) => $("<button>", {
		type: "button", class: "btn btn-default btn-xs mr-2 mb-1", text: title,
	}).prop("disabled", disabled).on("click", fn).appendTo(area);

	function setValue(row, value, confirm = false) {
		const k = key(row.row, column);
		const formula = row.formula_columns.includes(column + 1);
		if (value === (row.values[column] ?? "") && !(formula && confirm)) edits.delete(k);
		else edits.set(k, {row: row.row, col: column + 1, value, confirm: formula && !!value.trim()});
	}

	async function refresh(terminalStatus, polledVersion) {
		const id = ++loadId;
		const result = await call("open_sheet");
		const live = () => id === loadId && !dismissed;
		if (!live()) return;
		sheet = result;
		if (polledVersion === sheet.version && terminalStatus?.status === "Error" && !sheet.running && !sheet.closed) {
			sheet.job_failed = true;
			if (!sheet.job_warnings.length) {
				sheet.job_warnings = (terminalStatus.warnings || []).map(w => strip_html(w.message || ""));
			}
		}
		report = null;
		reviewError = "";
		if (sheet.closed) return;
		if (sheet.running) {
			const version = sheet.version;
			const poll = async () => {
				if (!live()) return;
				try {
					const response = await frappe.call({
						method: "client_akivision.client_akivision.api.data_import.get_inline_import_status",
						args: {data_import: name},
					});
					if (!live()) return;
					if (response.message.running) timer = setTimeout(poll, 4000);
					else await perform(() => refresh(response.message, version));
				} catch {
					if (live()) {
						reviewError = __("Refresh to check whether draft generation has finished.");
						draw();
					}
				}
			};
			timer = setTimeout(poll, 4000);
			return;
		}
		// Cell corrections can be entered while the server checks the complete workbook.
		call("review", {version: sheet.version}).then((data) => {
			if (!live()) return;
			if (data.problem) reviewError = data.problem;
			else report = data;
			draw();
		}).catch(() => {
			if (!live()) return;
			reviewError = __("The workbook is staged. Review could not finish. Correct the data and refresh.");
			draw();
		});
	}

	async function perform(fn) {
		if (busy) return;
		clearTimeout(timer);
		busy = true;
		draw();
		try {
			await fn();
		} finally {
			busy = false;
			draw();
		}
	}

	async function save() {
		await call("save_cells", {version: sheet.version, changes: [...edits.values()]});
		edits.clear();
		selected.clear();
		await refresh();
	}

	async function mapColumn() {
		const version = sheet.version, index = column;
		const fields = await call("mapping_fields");
		if (dismissed || busy || edits.size || sheet.version !== version || column !== index) return;
		const picker = new frappe.ui.Dialog({
			title: __("Map column {0}", [sheet.headers[index] || index + 1]),
			fields: [{fieldname: "target", fieldtype: "Autocomplete", label: __("Import field"), reqd: 1,
				default: sheet.mapping[index] || "Don't Import",
				options: Object.entries(fields).map(([value, label]) => ({
					value, label: frappe.utils.escape_html(value === "Don't Import" ? label : label + " · " + value),
				}))}],
			primary_action_label: __("Apply"),
			primary_action: async ({target}) => {
				await perform(async () => {
					await call("update_mapping", {version, changes: {[index]: target}});
					picker.hide();
					await refresh();
				});
			},
		});
		picker.show();
	}

	function draw() {
		const active = document.activeElement;
		const focusedRow = active?.matches("input[type=text]") && root[0].contains(active)
			? active.closest("tr")?.dataset.row : null;
		const caret = focusedRow ? [active.selectionStart, active.selectionEnd] : null;
		root.empty();
		if (!sheet) {
			$("<p>", {text: __("Loading import file...")}).appendTo(root);
			return;
		}
		const editable = !busy && !sheet.closed && !sheet.running;
		const disabledAction = !editable || edits.size > 0;
		const summary = $("<div>", {class: "mb-2", role: "status"}).appendTo(root);
		if (report) summary.text(client_akivision.sales_summary_text({
			sales_summary: report.summary, sales_review_count: report.review_count,
		}));
		else if (!busy && !sheet.running && !sheet.closed) summary.text(__("Checking documents. You can already edit the sheet."));
		if (sheet.running) summary.text(sheet.job_state === "queued"
			? __("Draft generation is queued and waiting for a background worker.")
			: __("Generating drafts. The sheet will refresh when the job finishes."));
		if (sheet.closed) summary.text(__("Staging is closed. You can view the source values and generated documents."));
		if (reviewError) summary.text(reviewError);
		if (sheet.job_failed && !sheet.closed && !sheet.running) {
			const alert = $("<div>", {class: "alert alert-danger", role: "alert"}).appendTo(root);
			$("<strong>", {text: __("Draft generation failed")}).appendTo(alert);
			for (const message of sheet.job_warnings) $("<div>", {text: message}).appendTo(alert);
			if (!sheet.job_warnings.length) $("<div>", {text: __("Check the row errors or the import log before retrying.")}).appendTo(alert);
		}
		const actions = $("<div>", {class: "mb-2"}).appendTo(root);
		button(actions, __("Save changes"), () => perform(save), !editable || !edits.size);
		button(actions, __("Refresh"), () => {
			const reload = () => perform(async () => {
				await refresh();
				edits.clear();
				selected.clear();
			});
			if (edits.size) frappe.confirm(__("Discard your unsaved edits and load the latest revision?"), reload);
			else reload();
		}, busy);
		if (!sheet.closed) {
			const count = report?.summary.eligible || 0;
			const label = sheet.job_failed ? __("Retry {0} ready drafts", [count]) : __("Generate {0} ready drafts", [count]);
			button(actions, label, () => perform(async () => {
				await call("generate_drafts", {version: sheet.version, revision: report.revision});
				await refresh();
			}), disabledAction || !count).addClass("btn-primary");
			button(actions, __("Close staging"), () => frappe.confirm(__("Close this completed staging workspace?"), () => perform(async () => {
				await call("close_sheet", {version: sheet.version});
				await refresh();
			})), disabledAction || !sheet.rows.length || sheet.rows.some(r => !r.locked));
		}
		if (report?.reviews.length) {
			client_akivision.render_sales_checks(root, {sales_reviews: report.reviews}, doctype, (id) => perform(async () => {
				await call("confirm_review", {version: sheet.version, revision: report.revision, review_id: id});
				await refresh();
			}));
			root.find(".sales-review-confirm").prop("disabled", disabledAction);
		}
		const reasons = new Map();
		const groups = new Map();
		for (const group of report?.groups || []) for (const n of group.rows) groups.set(n, group);
		for (const w of [...(report?.warnings || []), ...(report?.save_failures || [])]) {
			const message = String(w.message || "");
			if (!reasons.has(w.row)) reasons.set(w.row, new Set());
			reasons.get(w.row).add(message);
		}
		for (const message of reasons.get(null) || []) $("<div>", {class: "text-warning", text: message}).appendTo(root);
		const affected = new Map();
		for (const group of report?.groups || []) {
			const first = group.rows.find(n => reasons.has(n));
			if (first) for (const n of group.rows) affected.set(n, first);
		}
		const bar = $("<div>", {class: "d-flex align-items-center flex-wrap mb-2"}).appendTo(root);
		const select = $("<select>", {class: "form-control input-sm w-auto mr-2", "aria-label": __("Column to edit")}).appendTo(bar);
		sheet.headers.forEach((h, i) => $("<option>", {value: i, text: h || __("Column {0}", [i + 1])}).appendTo(select));
		select.val(column).on("change", () => { column = Number(select.val()); selected.clear(); draw(); });
		if (sheet.can_remap) {
			if (sheet.lookup_columns.includes(column)) {
				$("<span>", {class: "text-muted mr-2", text: __("The internal model column is used for item lookup.")}).appendTo(bar);
			} else {
				button(bar, __("Edit column mapping"), mapColumn, disabledAction).addClass("staging-mapping");
			}
		}
		const filter = $("<label>", {class: "mr-2 mb-1"}).appendTo(bar);
		$("<input>", {type: "checkbox"}).prop("checked", problemOnly).on("change", function () {
			problemOnly = this.checked; page = 0; selected.clear(); draw();
		}).appendTo(filter);
		filter.append(document.createTextNode(" " + __("Rows with issues")));
		const rows = sheet.rows.filter(r => !problemOnly || (!r.locked && (affected.has(r.row) || reasons.has(null))));
		const pages = Math.max(1, Math.ceil(rows.length / pageSize));
		page = Math.min(page, pages - 1);
		button(bar, __("Previous"), () => { page--; draw(); }, page === 0);
		$("<span>", {class: "mr-2", text: (page + 1) + " / " + pages}).appendTo(bar);
		button(bar, __("Next"), () => { page++; draw(); }, page + 1 >= pages);
		const chosen = sheet.rows.filter(r => selected.has(r.row));
		const sameValue = () => chosen.length > 0 && chosen.every(r => !r.locked && current(r) === current(chosen[0]));
		let bulkControls = $();
		if (!sheet.closed) {
			const matchButton = button(bar, __("Select all with this value"), () => {
				const value = current(chosen[0]);
				for (const row of rows) if (!row.locked && current(row) === value) selected.add(row.row);
				draw();
			}, !editable || !sameValue());
			const editButton = button(bar, __("Edit selected rows ({0})", [chosen.length]), () => {
				frappe.prompt({fieldname: "value", label: __("New value"), fieldtype: "Data"}, ({value}) => {
					for (const r of chosen) setValue(r, value || "", true);
					selected.clear(); draw();
				}, __("Change {0} selected rows in this column", [chosen.length]), __("Apply"));
			}, !editable || !sameValue());
			bulkControls = matchButton.add(editButton);
		}
		const table = $("<table>", {class: "table table-sm table-bordered"}).appendTo($("<div>", {class: "table-responsive"}).appendTo(root));
		const head = $("<tr>").appendTo($("<thead>").appendTo(table));
		for (const title of [__("Select"), __("Excel row"), __("Document Number"), __("Source value"), __("Working value"), __("Status")]) {
			$("<th>", {text: title}).appendTo(head);
		}
		const body = $("<tbody>").appendTo(table);
		for (const r of rows.slice(page * pageSize, (page + 1) * pageSize)) {
			const tr = $("<tr>", {"data-row": r.row}).appendTo(body);
			$("<input>", {type: "checkbox", "aria-label": __("Select row {0}", [r.row])})
				.prop({checked: selected.has(r.row), disabled: !editable || r.locked}).on("change", function () {
					if (this.checked) selected.add(r.row); else selected.delete(r.row);
					draw();
				}).appendTo($("<td>").appendTo(tr));
			for (const text of [r.row, groups.get(r.row)?.number || r.number || "", r.original[column] ?? ""]) $("<td>", {text}).appendTo(tr);
			const cell = $("<td>").appendTo(tr);
			if (r.locked || sheet.closed) cell.text(current(r));
			else $("<input>", {type: "text", class: "form-control input-sm", "aria-label": __("Edit Excel row {0}", [r.row])})
				.val(current(r)).prop("disabled", !editable).on("input", function () {
					setValue(r, this.value);
					// Update actions without replacing the focused input.
					actions.find("button").first().prop("disabled", !edits.size || !editable);
					actions.find(".btn-primary").prop("disabled", !!edits.size || !editable || !report?.summary.eligible);
					root.find(".sales-review-confirm").prop("disabled", !!edits.size || !editable);
					root.find(".staging-mapping").prop("disabled", !!edits.size || !editable);
					bulkControls.prop("disabled", !editable || !sameValue());
				}).appendTo(cell);
			if (editable && !r.locked && r.pending_formulas.includes(column + 1)) {
				const checked = edits.get(key(r.row, column))?.confirm;
				button(cell, checked ? __("Formula result verified") : __("Verify formula result"), () => {
					frappe.prompt({fieldname: "value", fieldtype: "Data", label: __("Verified formula result"),
						reqd: 1, default: current(r)}, ({value}) => {
						setValue(r, value, true);
						draw();
					}, __("Verify formula result"), __("Confirm"));
				});
			}
			const status = $("<td>").appendTo(tr);
			if (r.document) $("<a>", {text: r.document, href: frappe.utils.get_form_link(doctype, r.document)}).appendTo(status);
			else if (r.locked) status.text(__("Already imported"));
			else if (reasons.has(r.row)) {
				for (const message of reasons.get(r.row)) $("<div>", {text: message}).appendTo(status);
			} else if (affected.has(r.row)) status.text(__("Check row {0} of this document.", [affected.get(r.row)]));
			else if (report && !reasons.has(null)) status.text(__("Ready to generate"));
		}
		if (focusedRow && !busy) {
			const input = body.find('tr[data-row="' + focusedRow + '"] input[type=text]')[0];
			if (input) { input.focus({preventScroll: true}); input.setSelectionRange(...caret); }
		}
	}

	// Keep unsaved input in the editor if a user closes it inadvertently.
	dialog.$wrapper.on("hide.bs.modal", (event) => {
		if (busy || (edits.size && !window.confirm(__("Discard your unsaved staging changes?")))) event.preventDefault();
	});
	dialog.$wrapper.on("hidden.bs.modal", () => {
		dismissed = true;
		++loadId;
		clearTimeout(timer);
		if (frm.doc.name === name) frm.reload_doc();
	});
	dialog.show();
	await perform(refresh);
};
