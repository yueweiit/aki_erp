frappe.pages["project-workbench"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Project Workbench"), single_column: true });
	const api = "client_akivision.utils.project_workbench.";
	const esc = frappe.utils.escape_html;
	const buckets = ["待处理", "进行中", "已逾期", "业务异常", "未来节点", "已完成", "已暂停"];
	const pageLength = 30;
	let start = 0;
	let owner;
	let total = 0;
	let isAdmin = false;
	let latestRequest = 0;
	const status = page.add_field({
		fieldname: "status", label: __("Status"), fieldtype: "Select", default: buckets[0],
		options: buckets.join("\n"), context: "Project Workbench",
		change: () => load(0),
	});
	const body = $('<main class="project-workbench-page"></main>').appendTo(page.body);
	page.set_primary_action(__("Refresh"), () => load(), "refresh");

	function chooseStatus(value) {
		if (status.get_value() !== value) status.set_value(value);
	}

	function addOwnerFilter() {
		if (owner || !isAdmin) return;
		owner = page.add_field({
			fieldname: "responsible_user", label: __("Assignee"), fieldtype: "Link", options: "User",
			change: () => load(0),
		});
	}

	function renderSummary(data) {
		const summary = $('<section class="project-workbench-summary"></section>').attr("aria-label", __("Node Summary")).appendTo(body);
		buckets.forEach((bucket) => {
			const count = data.counts[bucket] || 0;
			$('<button type="button" class="project-workbench-stat"></button>')
				.toggleClass("is-active", status.get_value() === bucket)
				.toggleClass("is-alert", ["已逾期", "业务异常"].includes(bucket) && count > 0)
				.attr("aria-pressed", status.get_value() === bucket)
				.append($('<span class="project-workbench-stat-label"></span>').text(__(bucket, null, "Project Workbench")))
				.append($('<strong></strong>').text(count))
				.on("click", () => chooseStatus(bucket)).appendTo(summary);
		});
	}

	function renderFilterBar() {
		const bar = $('<div class="project-workbench-filter-bar"></div>').appendTo(body);
		$('<span class="project-workbench-filter-note"></span>')
			.text(isAdmin ? __("View project nodes by assignee") : __("Showing only project nodes assigned to me")).appendTo(bar);
		if (isAdmin && owner?.get_value()) {
			$('<button type="button" class="btn btn-default btn-sm"></button>').text(__("Reset Filters"))
				.on("click", () => owner.set_value("")).appendTo(bar);
		}
	}

	function openDetails(row) {
		frappe.call({ method: api + "get_node_details", args: { node: row.name } }).then((response) => {
			const detail = response.message;
			const dialog = new frappe.ui.Dialog({ title: esc(row.subject), fields: [{ fieldtype: "HTML", fieldname: "content" }] });
			const entries = detail.details.map((item) => {
				const lines = [...(item.lines || []), ...(item.quality || [])].map((line) => `<p>${esc(line)}</p>`).join("");
				const link = item.doctype && item.name ? `<button class="btn btn-default btn-sm open-doc" data-dt="${esc(item.doctype)}" data-name="${esc(item.name)}">${esc(__("Open Document"))}</button>` : "";
				return `<article class="project-workbench-detail"><strong>${esc(item.name || "")}</strong><p>${esc(item.summary || "")}</p>${lines}${link}</article>`;
			}).join("");
			dialog.fields_dict.content.$wrapper.html(`${detail.exception ? `<p class="text-danger">${esc(detail.exception)}</p>` : ""}${entries || `<p class="text-muted">${esc(__("No linked business details"))}</p>`}`);
			dialog.fields_dict.content.$wrapper.find(".open-doc").on("click", function () {
				frappe.set_route("Form", $(this).attr("data-dt"), $(this).attr("data-name"));
				dialog.hide();
			});
			dialog.show();
		});
	}

	function completionNote() {
		return { fieldname: "reason", fieldtype: "Small Text", label: __("Completion Note"), reqd: 1 };
	}

	function invalidateProject(name) {
		const doc = frappe.get_doc("Project", name);
		if (!doc || doc.__islocal) return;
		// Follow Desk's doc_update handling without discarding an unsaved form.
		const current = frappe.get_route()[0] === "Form" && window.cur_frm?.doc === doc;
		if (doc.__unsaved || current) {
			doc.__needs_refresh = true;
			if (current) cur_frm.show_conflict_message();
		} else {
			frappe.model.remove_from_locals("Project", name);
		}
	}

	async function updateNode(dialog, row, method, args = {}) {
		if (dialog.saving) return;
		if (row.responsible_user !== frappe.session.user) {
			args.reason ??= dialog.get_value("reason");
			if (!args.reason?.trim()) {
				dialog.set_alert(__("Enter a reason for acting on behalf of the node owner."), "danger");
				dialog.fields_dict.reason.set_focus();
				return;
			}
		}
		if (args.action === "complete" && !args.reason?.trim()) {
			dialog.set_alert(__("Enter a completion note."), "danger");
			dialog.fields_dict.reason.set_focus();
			return;
		}
		dialog.saving = true;
		dialog.clear_alert();
		const buttons = dialog.footer.find("button:enabled").prop("disabled", true);
		// Frappe displays server errors. Keep the note and times for a retry.
		const result = await frappe.call({
			method: api + method, args: { node: row.name, ...args }, freeze: true,
		}).catch(() => null);
		if (!result?.message?.ok || method === "refresh_node") {
			dialog.saving = false;
			buttons.prop("disabled", false);
		}
		if (!result?.message?.ok) {
			dialog.set_alert(__("The node could not be updated. Please try again."), "danger");
			return;
		}
		invalidateProject(row.parent);
		load();
		return result.message;
	}

	async function submitNodeAction(dialog, row, args) {
		if (await updateNode(dialog, row, "act_on_node", args)) dialog.hide();
	}

	function recordHistoricalCompletion(row, note) {
		// Keep these wall-clock values in the site time zone, including dates that
		// fall in a daylight-saving gap on the user's device.
		const inputTime = value => {
			const time = (value || "").replace(" ", "T").slice(0, 19);
			return time.length === 16 ? time + ":00" : time;
		};
		const recordedStart = inputTime(row.actual_started_on);
		const timeZone = frappe.boot.time_zone?.system || frappe.sys_defaults.time_zone;
		const dialog = new frappe.ui.Dialog({
			title: __("Record Historical Completion"),
			fields: [
				{
					fieldname: "actual_completed_on", fieldtype: "Data", label: __("Actual Completion Time"),
					reqd: 1, description: __("Enter times in the site time zone ({0}).", [esc(timeZone)]),
				},
				{
					fieldname: "actual_started_on", fieldtype: "Data", label: __("Actual Start Time"), default: recordedStart,
					description: __("Leave blank if the actual start time is unknown."),
				},
				completionNote(),
			],
			primary_action_label: __("Confirm Completion"),
			primary_action(values) {
				if (!dialog.fields_dict.actual_completed_on.input.reportValidity() ||
					!dialog.fields_dict.actual_started_on.input.reportValidity()) return;
				const completedOn = inputTime(values.actual_completed_on);
				if (!completedOn) return;
				const startedOn = inputTime(values.actual_started_on);
				const args = { action: "complete", reason: values.reason, actual_completed_on: completedOn };
				if (startedOn && startedOn !== recordedStart) args.actual_started_on = startedOn;
				if (!startedOn && recordedStart) args.actual_start_unknown = 1;
				return submitNodeAction(dialog, row, args);
			},
		});
		// A field default would interpret literal notes like "user" as Frappe keywords.
		if (note) dialog.set_value("reason", note);
		for (const fieldname of ["actual_completed_on", "actual_started_on"]) {
			const $input = dialog.fields_dict[fieldname].$input;
			$input.attr({ type: "datetime-local", step: 1 });
			$input.on("paste", event => {
				const input = event.currentTarget;
				const pasted = frappe.utils.get_clipboard_data(event).trim().replace(" ", "T");
				const previous = input.value;
				input.value = pasted;
				if (!input.value) {
					input.value = previous;
					return;
				}
				event.preventDefault();
				$input.trigger("change");
			});
		}
		const $startInput = dialog.fields_dict.actual_started_on.$input;
		$('<button type="button" class="btn btn-link btn-xs px-0"></button>')
			.text(__("Clear Actual Start Time"))
			.on("click", () => $startInput.val("").trigger("change"))
			.insertAfter($startInput);
		dialog.show();
	}

	function renderProcessSummary(summary, row) {
		summary.empty();
		const entries = [
			[__("Project"), row.project_name || row.parent],
			[__("Current Status"), __(row.bucket, null, "Project Workbench")],
			[__("Business Progress"), row.business_summary || __("Awaiting first sync")],
		];
		if (row.bucket === "已完成") {
			entries.push([__("Actual Completion Time"), format_project_completion_time(row.actual_completed_on)]);
		}
		for (const [label, value] of entries) {
			$("<div></div>").text(__("{0}: {1}", [label, value], "Project Workbench")).appendTo(summary);
		}
	}

	function openProcess(row) {
		const pending = row.bucket === "待处理";
		const fields = [{ fieldtype: "HTML", fieldname: "summary" }];
		const delegated = row.responsible_user !== frappe.session.user;
		if (delegated) fields.push({ ...completionNote(), label: __("Reason for acting on behalf") });
		else if (!pending) fields.push({
			...completionNote(),
			description: __("The completion time is recorded automatically when you confirm."),
		});
		const dialog = new frappe.ui.Dialog({ title: esc(row.subject), fields });
		dialog.footer.addClass("project-workbench-process-actions");
		const summary = $('<div class="project-workbench-process-summary"></div>').appendTo(dialog.fields_dict.summary.$wrapper);
		renderProcessSummary(summary, row);
		dialog.set_secondary_action_label(__("Sync Business Progress"));
		dialog.set_secondary_action(async () => {
			const result = await updateNode(dialog, row, "refresh_node");
			if (!result || !dialog.is_visible) return;
			const current = result.node;
			if (current?.name === row.name) {
				const previous = row.bucket;
				row = { ...row, ...current };
				renderProcessSummary(summary, row);
				if (row.bucket === previous) return;
			}
			// The original action no longer applies. Leave any draft text available to copy.
			dialog.get_primary_btn().prop("disabled", true).hide();
			dialog.custom_actions.hide();
			dialog.set_secondary_action_label(__("Close"));
			dialog.set_secondary_action(() => dialog.hide());
			if (!pending && dialog.get_value("reason")) {
				dialog.set_alert(__("The node changed. Your completion note has not been submitted."), "warning");
			}
		});
		dialog.add_custom_action(__("Record Historical Completion"), () => {
			const note = pending && !delegated ? "" : dialog.get_value("reason");
			dialog.hide();
			recordHistoricalCompletion(row, note);
		});
		if (pending) {
			dialog.set_primary_action(__("Start Node"), () => submitNodeAction(dialog, row, {action: "start"}));
		} else {
			// Omit both timestamps so the locked server action records the confirmation time.
			dialog.set_primary_action(__("Mark as Complete", null, "Project Workbench"), values => submitNodeAction(dialog, row, {
				action: "complete", reason: values.reason,
			}));
		}
		dialog.show();
	}

	function renderRows(rows) {
		const section = $('<section class="project-workbench-list"></section>').appendTo(body);
		const completed = status.get_value() === "已完成";
		const heading = $('<div class="project-workbench-list-heading"></div>').appendTo(section);
		$("<h4></h4>").text(completed ? __("Completed Nodes") : __("Pending Nodes")).appendTo(heading);
		$("<span></span>").text(__("{0} records", [total], "Project Workbench")).appendTo(heading);
		if (!rows.length) {
			const empty = $('<div class="project-workbench-empty"></div>').appendTo(section);
			$('<strong></strong>').text(status.get_value() === "待处理" ? __("No pending nodes") : __("No matching project nodes")).appendTo(empty);
			if (status.get_value() === "待处理") $('<button type="button" class="btn btn-default btn-sm"></button>').text(__("View Future Nodes")).on("click", () => chooseStatus("未来节点")).appendTo(empty);
			return;
		}
		const table = $('<div class="table-responsive"><table class="table project-workbench-table"><thead><tr></tr></thead><tbody></tbody></table></div>').appendTo(section).find("table");
		table.toggleClass("project-workbench-completed", completed);
		const header = table.find("thead tr");
		for (const label of [__("Project / Node"), __("Assignee"), completed ? __("Completion Time") : __("Planned Finish"), __("Business Progress"), __("Action")]) {
			$("<th></th>").text(label).appendTo(header);
		}
		const tbody = table.find("tbody");
		rows.forEach((row) => {
			const tr = $('<tr></tr>').appendTo(tbody);
			$('<td class="project-workbench-node"></td>')
				.append($('<a href="#"></a>').text(row.project_name || row.parent).on("click", (event) => { event.preventDefault(); frappe.set_route("Form", "Project", row.parent); }))
				.append($('<strong></strong>').text(row.subject))
				.append($('<span class="text-muted"></span>').text(__(row.progress_category || "")))
				.append($('<span class="project-workbench-status"></span>').toggleClass("is-overdue", row.overdue).text(__(row.overdue ? "已逾期" : row.bucket, null, "Project Workbench"))).appendTo(tr);
			$('<td></td>').attr("data-label", __("Assignee")).text(row.responsible_user || __("Unassigned", null, "Project Workbench")).appendTo(tr);
			const planned = row.expected_end_date ? frappe.datetime.str_to_user(row.expected_end_date) : __("Not Set");
			const dates = $("<td></td>").appendTo(tr);
			if (completed) {
				$('<div class="text-muted"></div>').text(__("Planned {0}", [planned], "Project Workbench")).appendTo(dates);
				$("<div></div>").text(__("Actual {0}", [format_project_completion_time(row.actual_completed_on)], "Project Workbench")).appendTo(dates);
			} else {
				dates.attr("data-label", __("Planned Finish")).text(planned);
			}
			const progress = $('<td class="project-workbench-progress"></td>').text(row.business_summary || __("Awaiting first sync")).appendTo(tr);
			if (row.business_exception) $("<div></div>").text(__("Exception: {0}", [row.business_exception])).appendTo(progress);
			const actions = $('<td class="project-workbench-actions"></td>').appendTo(tr);
			$('<button type="button" class="btn btn-default btn-sm"></button>').text(__("View")).on("click", () => openDetails(row)).appendTo(actions);
			if (["待处理", "进行中"].includes(row.bucket)) $('<button type="button" class="btn btn-primary btn-sm"></button>').text(__("Process", null, "Project Workbench")).on("click", () => openProcess(row)).appendTo(actions);
		});
		const pager = $('<div class="project-workbench-pager"></div>').appendTo(section);
		$('<button class="btn btn-default btn-sm"></button>').text(__("Previous")).prop("disabled", start === 0).on("click", () => load(Math.max(0, start - pageLength))).appendTo(pager);
		$('<button class="btn btn-default btn-sm"></button>').text(__("Next")).prop("disabled", start + pageLength >= total).on("click", () => load(start + pageLength)).appendTo(pager);
	}

	async function load(offset = start) {
		const request = ++latestRequest;
		body.find(".project-workbench-pager button").prop("disabled", true);
		const response = await frappe.call({
			method: api + "get_nodes",
			args: { start: offset, status: status.get_value(), responsible_user: owner?.get_value(), page_length: pageLength },
		}).catch(() => null);
		if (request !== latestRequest) return;
		const data = response?.message;
		if (!data) {
			body.empty();
			$("<p></p>").text(__("Could not load project nodes.")).appendTo(body);
			$('<button class="btn btn-default btn-sm"></button>').text(__("Retry")).on("click", () => load(offset)).appendTo(body);
			return;
		}
		// Commit the new offset only when the latest request has a valid page.
		if (data.total > 0 && offset >= data.total) {
			return load(Math.floor((data.total - 1) / pageLength) * pageLength);
		}
		start = data.total ? offset : 0;
		isAdmin = data.is_admin;
		addOwnerFilter();
		total = data.total;
		body.empty();
		renderSummary(data);
		renderFilterBar();
		renderRows(data.rows);
	}
	load();
};
