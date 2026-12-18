frappe.pages["aki-fulfilment-tasks"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Fulfilment Exceptions"),
		single_column: true,
	});
	const api = "client_akivision.utils.fulfilment_tasks.";
	const drafts = "client_akivision.utils.purchase_receiving_automation.";
	const roleLabels = {
		sales: __("Sales"), buying: __("Purchasing"), production: __("Production"),
		quality: __("Quality"), warehouse: __("Warehouse"),
	};
	const stageLabels = {
		purchase_exception: __("Confirm Purchase Terms"),
		sales_exception: __("Review Sales Fulfilment"),
		production_exception: __("Review Production Supply"),
		delivery_exception: __("Review Stock Issue"),
		receipt_address: __("Check Supplier Address Access"),
		retry: __("Draft Preparation Needs Attention"),
	};
	let selectedRole;
	let selectedCompany;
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
				method: api + "get_fulfilment_exceptions",
				type: "GET",
				args: {
					...(selectedCompany ? { company: selectedCompany } : {}),
					role: selectedRole || undefined,
					query: search.get_value() || "", page: requestedPage,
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
			.text(__(task.issue || task.status)).appendTo(stage);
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
		const retry = task.action === "retry" || task.action === "retry_production";
		const label = retry ? __("Prepare Next Draft Again") : __("Open Document");
		$('<button type="button" class="btn btn-default btn-sm"></button>').text(label).on("click", async function () {
			if (!canAct()) return;
			if (!retry) return openForm(task.doctype, task.name);
			this.disabled = true;
			try {
				const production = task.action === "retry_production";
				await frappe.call({
					method: production ? "client_akivision.utils.production_drafts.retry" : drafts + "retry_next_step",
					type: "POST", freeze: true,
					args: production ? {work_order: task.name} : {doctype: task.doctype, name: task.name},
				});
				if (canAct()) frappe.show_alert(__("Next fulfilment draft preparation queued."));
			} finally {
				this.disabled = false;
			}
		}).appendTo($("<td></td>").appendTo(row));
	}
};
