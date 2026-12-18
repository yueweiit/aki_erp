(() => {
	const api = "client_akivision.utils.fulfilment_tasks.get_list_steps";
	const labels = {actionable: __("My Pending Tasks"), waiting: __("Waiting for Previous Step"), blocked: __("Needs Attention")};
	const stages = {
		review_order: __("Review Sales Order"), confirm_purchase: __("Confirm Purchase Terms"),
		review_purchase_order: __("Review Purchase Order"), confirm_arrival: __("Confirm Arrival Notice"),
		review_work_order: __("Review Work Order"), review_request: __("Review Material Request"),
		review_stock_entry: __("Review Production Stock Entry"), production_batch: __("Production Batch"),
		inspect: __("Record Inspection Results"), review_receipt: __("Confirm Receipt into Quarantine"),
		warehouse_transfer: __("Awaiting Warehouse Transfer"),
		putaway: __("Awaiting Putaway Location"), review_release: __("Confirm Quality Release"), dispatch: __("Confirm Physical Dispatch"),
		sales_progress: __("Sales Fulfilment Progress"), await_arrival: __("Awaiting Arrival"),
		await_material: __("Awaiting Materials"), await_inspection_draft: __("Inspection to Create"),
		await_receipt_draft: __("Awaiting Receipt Draft"), await_release_draft: __("Awaiting Release Draft"),
		await_replenishment: __("Awaiting Stock"), sales_exception: __("Review Sales Fulfilment"),
		production_exception: __("Review Production Supply"), purchase_exception: __("Confirm Purchase Terms"),
		delivery_exception: __("Review Stock Issue"), retry: __("Draft Preparation Needs Attention"),
	};

	for (const [doctype, views] of Object.entries(frappe.boot.aki_fulfilment_views || {})) {
		const settings = frappe.listview_settings[doctype] ||= {};
		if (settings._akiSteps) continue;
		settings._akiSteps = true;
		const original = settings.onload;
		settings.onload = function (listview) {
			original?.call(this, listview);
			if (listview.view_name === "List" && !listview._akiSteps) mount(listview, views);
		};
	}

	function mount(list, views) {
		list._akiSteps = true;
		const {page, doctype} = list;
		const bar = $("<div>", {class: "aki-step-controls", role: "group", "aria-label": __("Fulfilment Progress")})
			.insertBefore(page.page_form);
		const panel = $("<div>", {class: "aki-step-results", "aria-live": "polite"}).insertAfter(bar).hide();
		const tabs = new Map();
		let view = "", sequence = 0, pageNumber = 1, lastPurpose;
		function stockPurpose() {
			if (doctype !== "Stock Entry") return;
			const purpose = list.get_filters_for_args().find(f => f[1] === "purpose" && f[2] === "=")?.[3];
			if (["Material Transfer for Manufacture", "Manufacture"].includes(purpose)) return purpose;
		}
		for (const key of ["", ...Object.keys(labels).filter(key => views[key])]) {
			const button = $("<button>", {type: "button", class: "btn btn-sm btn-default",
				text: key ? labels[key] : __("All Documents"), "aria-pressed": String(!key)})
				.on("click", () => select(key)).appendTo(bar);
			tabs.set(key, button);
		}
		const controls = $("<div>", {class: "aki-step-search"}).appendTo(bar).hide();
		const company = frappe.ui.form.make_control({
			parent: controls, doctype, render_input: true, only_input: true,
			df: {fieldtype: "Link", fieldname: "aki_step_company", options: "Company", label: __("Company"),
				only_select: true, change: () => load(1)},
		});
		company.set_input(frappe.defaults.get_user_default("Company") || "");
		company.$input.attr({"aria-label": __("Company"), placeholder: __("Company")}).on("input", () => {
			sequence++;
			panel.empty();
			company.last_value = undefined;
		});
		const search = $("<input>", {class: "form-control input-xs ml-2", type: "search", maxlength: 100,
			placeholder: __("Document Number or Item"), "aria-label": __("Document Number or Item")})
			.on("input", frappe.utils.debounce(() => load(1), 300)).appendTo(controls);
		$("<button>", {class: "btn btn-sm btn-default ml-2", type: "button", text: __("Refresh")})
			.on("click", () => load(pageNumber)).appendTo(controls);

		function select(key) {
			sequence++;
			view = key;
			page.wrapper.toggleClass("aki-step-filtered", !!key);
			controls.toggle(!!key);
			for (const [name, tab] of tabs) {
				tab.toggleClass("btn-primary", name === key).toggleClass("btn-default", name !== key)
					.attr("aria-pressed", String(name === key));
			}
			panel.empty().toggle(!!key);
			if (key) {
				list.clear_checked_items?.();
				load(1);
			} else list.set_result_height();
		}

		async function load(number) {
			if (!view) return;
			const id = ++sequence;
			lastPurpose = stockPurpose();
			const args = {doctype, view, company: company.get_value(), query: search.val(), page: number, purpose: lastPurpose};
			panel.empty();
			if (!args.company) return panel.text(__("Select a company to view fulfilment tasks."));
			panel.text(__("Loading"));
			try {
				const {message} = await frappe.call({method: api, type: "GET", args});
				if (id !== sequence || company.get_value() !== args.company) return;
				pageNumber = number;
				panel.empty();
				if (args.purpose) $("<strong>").text(args.purpose === "Manufacture" ? __("Production Receipt") : __("Production Material Issue")).appendTo(panel);
				if (!message.tasks.length) $("<p>").text(__("No fulfilment tasks on this page.")).appendTo(panel);
				else render(message.tasks);
				if (number > 1 || message.next_page) {
					for (const [label, target] of [[__("Previous"), number - 1], [__("Next"), message.next_page]]) {
						$("<button>", {class: "btn btn-sm btn-default mr-2", type: "button", text: label, disabled: !target})
							.on("click", () => load(target)).appendTo(panel);
					}
				}
			} catch {
				if (id === sequence) panel.text(__("Could not load fulfilment tasks. Refresh to retry."));
			}
		}

		function render(tasks) {
			const table = $("<table>", {class: "table table-hover"}).appendTo($("<div>", {class: "table-responsive"}).appendTo(panel));
			const head = $("<tr>").appendTo($("<thead>").appendTo(table));
			for (const label of [__("Document"), __("Stage"), __("Item and Quantity"), __("Status")]) {
				$("<th>").text(label).appendTo(head);
			}
			const body = $("<tbody>").appendTo(table);
			for (const task of tasks) {
				const row = $("<tr>").appendTo(body);
				$("<a>", {href: frappe.utils.get_form_link(doctype, task.name), text: task.name}).appendTo($("<td>").appendTo(row));
				$("<td>").text(stages[task.stage]).appendTo(row);
				const items = $("<td>").appendTo(row);
				for (const item of task.items) {
					$("<div>").text([item.item_code, format_number(item.qty), item.uom].filter(Boolean).join(" · ")).appendTo(items);
				}
				$("<td>").text(__(task.issue || task.status || "")).appendTo(row);
			}
		}

		// Desk reuses one list instance when changing between the two production shortcuts.
		const renderList = list.render.bind(list);
		list.render = (...args) => {
			const result = renderList(...args);
			if (view && stockPurpose() !== lastPurpose) load(1);
			return result;
		};
		page.wrapper.on("hide.akiSteps", event => { if (event.target === page.wrapper[0]) sequence++; });
		page.wrapper.on("show.akiSteps", event => {
			if (event.target === page.wrapper[0] && view) load(pageNumber);
		});
		$(document).on("aki-unread-drafts-refresh", () => {
			if (view && window.cur_list === list && frappe.get_route()[0] === "List") load(pageNumber);
		});
	}
})();
