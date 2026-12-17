frappe.pages["aki-fulfilment-tasks"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Fulfilment Tasks"),
		single_column: true,
	});
	const api = "client_akivision.utils.fulfilment_tasks.";
	const drafts = "client_akivision.utils.purchase_receiving_automation.";
	const roleLabels = {
		sales: __("Sales"), buying: __("Purchasing"), production: __("Production"),
		quality: __("Quality"), warehouse: __("Warehouse"),
	};
	const stageLabels = {
		review_order: __("Review Sales Order"),
		confirm_purchase: __("Confirm Purchase Terms"),
		review_purchase_order: __("Review Purchase Order"),
		confirm_arrival: __("Confirm Arrival Notice"),
		review_work_order: __("Review Work Order"),
		review_request: __("Review Material Request"),
		review_stock_entry: __("Review Production Stock Entry"),
		production_batch: __("Production Batch"),
		inspect: __("Record Inspection Results"),
		review_receipt: __("Confirm Receipt into Quarantine"),
		review_release: __("Confirm Quality Release"),
		dispatch: __("Confirm Physical Dispatch"),
		sales_progress: __("Sales Fulfilment Progress"),
		await_arrival: __("Awaiting Arrival"),
		await_material: __("Awaiting Materials"),
		await_inspection_draft: __("Inspection to Create"),
		await_receipt_draft: __("Awaiting Receipt Draft"),
		await_release_draft: __("Awaiting Release Draft"),
		await_replenishment: __("Awaiting Stock"),
		sales_exception: __("Review Sales Fulfilment"),
		production_exception: __("Review Production Supply"),
		delivery_exception: __("Review Stock Issue"),
		retry: __("Draft Preparation Needs Attention"),
	};
	let selectedRole;
	let selectedCompany;
	let selectedView = "actionable";
	let pageNumber = 1;
	let sequence = 0;

	const company = page.add_field({
		label: __("Company"),
		fieldname: "company",
		fieldtype: "Link",
		options: "Company",
		only_select: true,
		change: () => {
			const value = company.get_value() || "";
			if (value !== selectedCompany) {
				selectedCompany = value;
				load(1);
			}
		},
	});
	company.$input.attr("aria-label", __("Company"));
	company.$input.on("input", clearCompanySelection);
	company.$wrapper.on("click", ".btn-clear", clearCompanySelection);
	const search = page.add_field({
		fieldtype: "Data", fieldname: "query", label: __("Document Number or Item"),
	});
	search.$input.attr({ "aria-label": __("Document Number or Item"), maxlength: 100 })
		.on("input", frappe.utils.debounce(() => load(1), 300));
	page.set_secondary_action(__("Refresh"), () => load(), "refresh");

	const body = $('<div class="aki-fulfilment-tasks"></div>').appendTo(page.body);
	const roles = $('<div class="aki-task-tabs" role="group"></div>').attr("aria-label", __("Role")).appendTo(body);
	const views = $('<div class="aki-task-tabs" role="group"></div>').attr("aria-label", __("Status")).appendTo(body);
	const list = $('<div class="aki-task-list" aria-live="polite"></div>').appendTo(body);
	const paging = $('<div class="aki-task-pagination"></div>').appendTo(body);
	const previous = $('<button type="button" class="btn btn-default btn-sm"></button>')
		.text(__("Previous")).on("click", () => load(pageNumber - 1)).appendTo(paging);
	const pageLabel = $("<span></span>").appendTo(paging);
	const next = $('<button type="button" class="btn btn-default btn-sm"></button>')
		.text(__("Next")).on("click", () => load(pageNumber + 1)).appendTo(paging);
	wrapper.on_page_show = () => load();

	function tab(parent, label, current, select) {
		$('<button type="button" class="btn btn-sm"></button>')
			.addClass(current ? "btn-primary" : "btn-default")
			.attr("aria-pressed", current).text(label).on("click", select).appendTo(parent);
	}

	async function load(requestedPage = pageNumber) {
		const request = ++sequence;
		paging.hide();
		if (selectedCompany === "") {
			pageNumber = 1;
			list.attr("aria-busy", false).empty().append($("<p></p>").text(__("Select a company to view fulfilment tasks.")));
			return;
		}
		list.attr("aria-busy", true).empty().append($("<p></p>").text(__("Loading")));
		try {
			const { message } = await frappe.call({
				method: api + "get_fulfilment_tasks",
				type: "GET",
				args: {
					...(selectedCompany ? { company: selectedCompany } : {}),
					role: selectedRole || undefined,
					view: selectedView, query: search.get_value() || "", page: requestedPage,
				},
			});
			if (request !== sequence) return;
			if (selectedCompany === undefined && message.company) company.set_input(message.company);
			selectedCompany = message.company || "";
			selectedRole = message.role;
			pageNumber = requestedPage;
			render(message);
		} catch {
			if (request !== sequence) return;
			list.empty().append($("<p></p>").text(__("Could not load fulfilment tasks. Refresh to retry.")));
		} finally {
			if (request === sequence) list.attr("aria-busy", false);
		}
	}

	function clearCompanySelection() {
		// Let the Link validate a previously selected name again when it is typed back in.
		company.last_value = undefined;
		selectedCompany = "";
		load(1);
	}

	function render(data) {
		roles.empty().toggle(data.roles.length > 1);
		for (const role of data.roles) {
			tab(roles, roleLabels[role], role === selectedRole, () => {
				selectedRole = role;
				load(1);
			});
		}
		views.empty();
		for (const [view, label] of [
			["actionable", __("My Pending Tasks")],
			["waiting", selectedRole === "sales" ? __("Sales Fulfilment Progress") : __("Waiting for Previous Step")],
			["blocked", __("Needs Attention")],
		]) {
			tab(views, label, view === selectedView, () => {
				selectedView = view;
				load(1);
			});
		}
		list.empty();
		if (data.tasks.length) {
			const table = $('<table class="table aki-task-table"></table>').appendTo(list);
			const header = $("<tr></tr>").appendTo($("<thead></thead>").appendTo(table));
			for (const label of [__("Document"), __("Stage"), __("Item and Quantity"), __("Action")]) {
				$('<th scope="col"></th>').text(label).appendTo(header);
			}
			const rows = $("<tbody></tbody>").appendTo(table);
			for (const task of data.tasks) renderTask(rows, task);
		} else {
			$('<p class="text-muted"></p>').text(data.company
				? __("No fulfilment tasks on this page.")
				: __("Select a company to view fulfilment tasks.")).appendTo(list);
		}
		pageLabel.text(__("Page {0}", [pageNumber]));
		paging.toggle(pageNumber > 1 || Boolean(data.next_page));
		previous.prop("disabled", pageNumber === 1);
		next.prop("disabled", !data.next_page);
	}

	function openForm(doctype, name) {
		frappe.set_route("Form", doctype, name);
	}

	function renderTask(parent, task) {
		const taskSequence = sequence;
		const canAct = () => taskSequence === sequence && selectedCompany && company.get_value() === selectedCompany;
		const row = $("<tr></tr>").appendTo(parent);
		const document = $("<td></td>").appendTo(row);
		$('<a></a>').attr("href", "/desk/" + frappe.router.slug(task.doctype) + "/" + encodeURIComponent(task.name))
			.text(task.name).on("click", event => {
				if (!canAct()) {
					event.preventDefault();
					return;
				}
				if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
				event.preventDefault();
				openForm(task.doctype, task.name);
			}).appendTo(document);
		$('<div class="text-muted"></div>').text(__(task.doctype)).appendTo(document);
		const stage = $("<td></td>").appendTo(row);
		$("<div></div>").text(stageLabels[task.stage]).appendTo(stage);
		if (task.issue || task.status) $('<div class="text-muted"></div>')
			.text(task.issue || __(task.status)).appendTo(stage);
		const items = $("<td></td>").appendTo(row);
		for (const item of task.items) {
			const quantity = item.qty == null ? "" : format_number(item.qty);
			$("<div></div>").text([item.item_code, quantity, item.uom].filter(Boolean).join(" · ")).appendTo(items);
			if (item.delivered_qty != null) {
				const dispatched = item.dispatched_qty == null ? __("Unknown") : format_number(item.dispatched_qty);
				$('<div class="text-muted"></div>').text(__("Issued {0} · Dispatched {1}", [
					format_number(item.delivered_qty), dispatched,
				])).appendTo(items);
			}
		}
		const batchLabel = task.purpose === "Manufacture" ? __("Confirm Batch Production") : __("Confirm Batch Material Issue");
		const label = {
			claim: __("Claim and Open"), claim_purchase: __("Take Over Purchase Draft"),
			retry: __("Prepare Next Draft Again"), production_batch: batchLabel,
		}[task.action] || __("Open Document");
		$('<button type="button" class="btn btn-default btn-sm"></button>').text(label).on("click", async function () {
			if (!canAct()) return;
			if (task.action === "production_batch") return prepareBatch(task, label, canAct);
			if (task.action === "open") return openForm(task.doctype, task.name);
			this.disabled = true;
			try {
				if (task.action === "claim") {
					await frappe.call({ method: drafts + "claim_inspection", type: "POST", args: { name: task.name }, freeze: true });
					if (canAct()) openForm(task.doctype, task.name);
				} else if (task.action === "claim_purchase") {
					const { message: name } = await frappe.call({
						method: "client_akivision.utils.supply_buying.claim_purchase_draft", type: "POST", freeze: true,
						args: { material_request: task.name },
					});
					if (canAct()) openForm("Purchase Order", name);
				} else if (task.action === "retry") {
					await frappe.call({ method: drafts + "retry_next_step", type: "POST",
						args: { doctype: task.doctype, name: task.name }, freeze: true });
					if (canAct()) frappe.show_alert(__("Next fulfilment draft preparation queued."));
				}
			} finally {
				this.disabled = false;
			}
		}).appendTo($("<td></td>").appendTo(row));
	}

	function prepareBatch(task, label, canAct) {
		const dialog = new frappe.ui.Dialog({
			title: label,
			fields: [{
				fieldname: "qty", label: __("Actual Batch Quantity"), fieldtype: "Float", reqd: 1,
				description: __("Max: {0}", [format_number(task.max_qty)]),
			}],
			primary_action_label: __("Prepare Stock Entry Draft"),
			async primary_action({ qty }) {
				if (!canAct()) {
					dialog.hide();
					return;
				}
				dialog.get_primary_btn().prop("disabled", true);
				try {
					const { message: name } = await frappe.call({
						method: api + "prepare_production_entry", type: "POST", freeze: true,
						args: { work_order: task.name, purpose: task.purpose, qty, version: task.version },
					});
					dialog.hide();
					if (canAct()) openForm("Stock Entry", name);
				} finally {
					dialog.get_primary_btn().prop("disabled", false);
				}
			},
		});
		dialog.show();
	}
};
