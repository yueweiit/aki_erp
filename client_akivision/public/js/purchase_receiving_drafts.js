(() => {
	frappe.provide("aki");
	if (aki.purchase_receiving_drafts_loaded) return;
	aki.purchase_receiving_drafts_loaded = true;
	const utils = "client_akivision.utils.";
	const receiving = utils + "purchase_receiving_automation.";
	const plans = ["Sales Order", "Material Request", "Work Order"];
	const generated = "custom_aki_purchase_receiving_draft";
	const formTypes = [...plans, "Purchase Order", "Purchase Receiving Notice", "Purchase Receipt", "Quality Inspection", "Stock Entry"];

	function current(frm, doc) {
		const [view, type, name] = frappe.get_route();
		return frm.doc === doc && view === "Form" && type === doc.doctype && name === doc.name && window.cur_frm === frm;
	}

	function applicable(doc) {
		return doc.docstatus === 1 && (doc.__onload?.aki_batch_progress || (plans.includes(doc.doctype)
			? doc.__onload?.aki_has_supply_plan || doc.__onload?.aki_sales_follow_up : doc.__onload?.aki_auto_receiving));
	}

	function waitingRequest(generation, doc, pending, full) {
		return !full && Boolean(pending) && sameSource(generation, doc) && !generation.retry && !generation.timedOut;
	}

	function sameProgressRequest(request, frm, doc, route) {
		return request && request.panel === frm._akiProgress && request.doc === doc
			&& request.name === doc.name && request.modified === doc.modified
			&& request.docstatus === doc.docstatus && request.onload === doc.__onload
			&& request.batch === doc.__onload?.aki_batch_progress && request.workOrder === doc.work_order
			&& request.token === frm._akiProgressToken && request.route === route;
	}

	function coversProgress(request, waiting, linksOnly = false) {
		return (!request.waiting && !request.linksOnly)
			|| (request.waiting === waiting && request.linksOnly === linksOnly);
	}

	for (const doctype of formTypes) {
		frappe.ui.form.on(doctype, {
			setup(frm) {
				if (doctype !== "Purchase Order") return;
				// ERPNext adds Create → Purchase Receipt in its controller, after form refresh handlers.
				const previous = frm.cscript.custom_refresh;
				frm.cscript.custom_refresh = async function (doc, ...args) {
					if (previous) await previous.call(this, doc, ...args);
					if (frm.doc === doc && doc.docstatus === 1 && doc.custom_aki_direct_purchase_receipt) {
						frm.remove_custom_button(__("Purchase Receipt"), __("Create"));
					}
				};
			},
			refresh(frm) {
				const doc = frm.doc;
				if (frm._akiPollGeneration && (!sameSource(frm._akiPollGeneration, doc) || doc.docstatus !== 1)) {
					stopPolling(frm);
				}
				const generation = frm._akiPollGeneration;
				const pending = sameSource(generation, doc) && __("Checking follow-up drafts…");
				const workProgress = doctype === "Work Order" || Boolean(doc.__onload?.aki_batch_progress);
				const waiting = waitingRequest(generation, doc, pending, workProgress);
				const reading = frm._akiProgressRequest;
				const reuseProgress = applicable(doc)
					&& sameProgressRequest(reading, frm, doc, frappe.get_route())
					&& reading.generation === generation && coversProgress(reading, waiting);
				if (!reuseProgress) {
					frm._akiProgress?.remove();
					frm._akiProgress = null;
				}
				if (doctype === "Purchase Order" && doc.docstatus === 1 && doc.custom_aki_direct_purchase_receipt
					&& doc.__onload?.aki_pending_services && frappe.model.can_create("Purchase Receipt")) {
					frm.add_custom_button(__("Accept Service Items"), () => {
						frappe.model.open_mapped_doc({method: receiving + "make_service_receipt", frm});
					}, __("Create"));
				}
				if (doctype === "Purchase Order" && doc.docstatus === 1 && doc.custom_aki_direct_purchase_receipt
					&& frappe.model.can_read("Purchase Receipt")) {
					const percent = frappe.format(doc.per_received || 0, {fieldtype: "Percent", precision: 2}, {inline: true});
					frm.add_custom_button(__("View Receipts ({0} received)", [percent]), () => {
						frappe.set_route("List", "Purchase Receipt", {
							custom_purchase_order: doc.name, is_return: 0, docstatus: ["<", 2],
						});
					});
				}
				if (doctype === "Purchase Receiving Notice") frm.toggle_reqd("posting_date", !doc[generated]);
				if (doctype === "Quality Inspection") {
					frm.toggle_reqd("inspected_by", true);
					if (doc.docstatus === 0 && doc.__onload?.aki_can_start_inspection) {
						frm.add_custom_button(__("Start Inspection"), async () => {
							if (frm.is_dirty()) return frappe.msgprint(__("Save your changes before starting the inspection."));
							await frappe.call({ method: receiving + "claim_inspection", type: "POST",
								args: {name: doc.name}, freeze: true });
							if (current(frm, doc)) await frm.reload_doc();
						});
					}
				}
				const transfers = doc.__onload?.aki_pending_transfers;
				if (doc.docstatus === 1 && transfers?.length) {
					frm.add_custom_button(__("Transfer to Demand Warehouse"), () => {
						let dialog;
						dialog = new frappe.ui.Dialog({
							title: __("Transfer to Demand Warehouse"),
							fields: [
								{fieldname: "name", fieldtype: "Select", label: __("Pending Supply Transfer"),
									options: transfers.map((row, i) => ({
										label: [i + 1, row.item_code, row.source + " → " + row.target, row.qty].join(" · "),
										value: row.name,
									})), default: transfers[0].name, reqd: 1,
									onchange() {
										const row = transfers.find(t => t.name === this.get_value());
										if (row) dialog?.set_value("qty", row.qty);
									}},
								{fieldname: "qty", fieldtype: "Float", label: __("Stock Qty"), reqd: 1, default: transfers[0].qty},
							],
							primary_action_label: __("Create Transfer Draft"),
							async primary_action(values) {
								if (!current(frm, doc)) return;
								const {message} = await frappe.call({method: utils + "supply_transfer.prepare_transfer",
									args: {...values, company: doc.company}, type: "POST", freeze: true});
								dialog.hide();
								if (message && current(frm, doc)) frappe.set_route("Form", "Stock Entry", message);
							},
						});
						dialog.show();
					});
				}
				if (!applicable(doc)) return;
				if (doctype === "Material Request") frm.remove_custom_button(__("Purchase Order"), __("Create"));
				if (reuseProgress) return;
				frm._akiProgress = $("<div>", {class: "aki-step-info", "aria-live": "polite"})
					.prependTo(frm.layout.wrapper).hide();
				update(frm, pending, workProgress);
			},
			on_submit(frm) {
				const doc = frm.doc;
				if (applicable(doc) || doc.custom_aki_production_draft || doc.custom_quality_inspection) {
					frappe.show_alert(__("Submitted. Follow-up documents are processed in the background."));
				}
				if (doc.docstatus === 1) {
					// Native submit may trigger this before the refreshed onload
					// data and progress panel arrive.
					schedule(frm, doc);
				}
			},
		});
	}

	function stopPolling(frm) {
		clearTimeout(frm._akiProgressTimer);
		frm._akiProgressTimer = null;
		frm._akiPollGeneration = null;
	}

	function sameSource(generation, doc) {
		return generation?.doctype === doc.doctype && generation.name === doc.name;
	}

	function pollDelays(connected, retry) {
		if (retry) return connected ? [1400, 2000, 3200, 8000] : [350, 850, 1300, 1700, 8000];
		return connected ? [4200, 10400, 16400] : [450, 1850, 4200, 8000];
	}

	function schedule(frm, doc, retry = null) {
		// Reloading the same source must not cancel the pending check.
		stopPolling(frm);
		// A progress request started before the retry was queued cannot report its result.
		if (retry) frm._akiProgressToken = null;
		// The commit event wakes a connected form. Leave more time between
		// fallback checks during a burst and keep quicker checks after a retry.
		let preferEvents = Boolean(frappe.realtime.socket?.connected);
		let delays = pollDelays(preferEvents, retry);
		const jitter = Math.floor(Math.random() * 200);
		delays[0] += jitter;
		let extendOffline = !retry;
		const generation = frm._akiPollGeneration = {doctype: doc.doctype, name: doc.name, retry};
		async function poll() {
			const source = frm.doc;
			if (!sameSource(generation, source) || !current(frm, source) || source.docstatus !== 1) {
				return stopPolling(frm);
			}
			if (!delays.length && extendOffline && !frappe.realtime.socket?.connected) {
				// A just-submitted source may still be queued when the first
				// polling window closes and no commit notification can reach it.
				extendOffline = false;
				delays.push(6500, 11000);
			}
			// The worker may finish with the very same error. Show it again at the deadline.
			if (!delays.length) {
				generation.retry = null;
				generation.timedOut = true;
			}
			const completed = await update(frm, delays.length ? __("Checking follow-up drafts…") :
				__("Check the latest progress before retrying. Do not submit the same document twice."));
			if (generation !== frm._akiPollGeneration) return;
			if (completed || !delays.length || !sameSource(generation, frm.doc) || !current(frm, frm.doc)) {
				return stopPolling(frm);
			}
			queueNextPoll();
		}

		function queueNextPoll() {
			const timer = setTimeout(() => {
				if (frm._akiProgressTimer !== timer || generation !== frm._akiPollGeneration) return;
				frm._akiProgressTimer = null;
				delays.shift();
				return poll();
			}, delays[0]);
			frm._akiProgressTimer = timer;
		}

		generation.useOfflinePolling = () => {
			if (!preferEvents || !delays.length) return;
			preferEvents = false;
			delays = pollDelays(false, retry).slice(0, delays.length);
			delays[0] += jitter;
			// An in-flight poll will use the new interval when it completes.
			if (frm._akiProgressTimer !== null) {
				clearTimeout(frm._akiProgressTimer);
				queueNextPoll();
			}
		};
		queueNextPoll();
	}

	async function refreshSource({doctype, name}) {
		const frm = window.cur_frm;
		const doc = frm?.doc;
		if (!frm?._akiProgress || !doc || doc.doctype !== doctype || doc.name !== name || !current(frm, doc)) return;
		// A request started before the commit may have returned the old state.
		// Coalesce concurrent invalidations into the next read for this panel.
		const inFlight = frm._akiProgressRequest;
		if (sameProgressRequest(inFlight, frm, doc, frappe.get_route())) {
			inFlight.refreshAfter ||= inFlight.promise.then(() => {
				if (inFlight.token === frm._akiProgressToken) return refreshProgress(frm, doc);
			});
			return inFlight.refreshAfter;
		}
		return refreshProgress(frm, doc);
	}

	async function refreshProgress(frm, doc, linksFirst = true) {
		if (!current(frm, doc)) return;
		const generation = frm._akiPollGeneration;
		const linksOnly = linksFirst && sameSource(generation, doc) && !generation.retry && !generation.timedOut;
		if (await update(frm, generation && __("Checking follow-up drafts…"), true, linksOnly)
			&& generation === frm._akiPollGeneration) stopPolling(frm);
	}

	frappe.realtime.on("aki_follow_up_changed", refreshSource);
	frappe.realtime.on("disconnect", () => {
		const frm = window.cur_frm;
		const doc = frm?.doc;
		const generation = frm?._akiPollGeneration;
		if (doc?.docstatus === 1 && sameSource(generation, doc) && current(frm, doc)) {
			generation.useOfflinePolling();
		}
	});
	frappe.realtime.on("connect", () => {
		const frm = window.cur_frm;
		const doc = frm?.doc;
		if (!doc || !frm._akiProgress || !current(frm, doc)) return;
		// Socket.IO clears its document rooms when reconnecting.
		frappe.realtime.emit("doc_subscribe", doc.doctype, doc.name);
		refreshSource(doc);
	});

	function nextDocuments(data, doctype) {
		if (data.next_documents) return data.next_documents;
		const types = {
			"Sales Order": ["Delivery Note", "Work Order", "Material Request"],
			"Material Request": ["Purchase Order"],
			"Work Order": ["Stock Entry"],
		};
		// Forms can remain open on an older server response during deployment.
		return data.links.filter(link => types[doctype].includes(link.doctype));
	}

	function update(frm, pending, full = false, linksOnly = false) {
		const panel = frm._akiProgress;
		const doc = frm.doc;
		if (!panel || !applicable(doc)) return;
		const generation = frm._akiPollGeneration;
		const batch = doc.__onload?.aki_batch_progress;
		const waiting = waitingRequest(generation, doc, pending, full);
		const route = frappe.get_route();
		linksOnly = Boolean(linksOnly && (batch || plans.includes(doc.doctype)));
		const reading = frm._akiProgressRequest;
		if (sameProgressRequest(reading, frm, doc, route) && coversProgress(reading, waiting, linksOnly)) {
			return reading.promise;
		}
		// Desk allocates a new route array on navigation, even when returning to the same document.
		const request = {
			panel, doc, name: doc.name, modified: doc.modified, docstatus: doc.docstatus, onload: doc.__onload,
			batch, workOrder: doc.work_order, generation, route, waiting, linksOnly,
		};
		frm._akiProgressRequest = request;
		request.promise = readProgress(frm, doc, panel, pending, request).finally(() => {
			if (frm._akiProgressRequest === request) frm._akiProgressRequest = null;
		});
		return request.promise;
	}

	async function readProgress(frm, doc, panel, pending, request) {
		const batch = request.batch;
		const plan = batch || plans.includes(doc.doctype);
		const args = batch ? {doctype: "Work Order", name: request.workOrder} : {doctype: doc.doctype, name: request.name};
		if (request.linksOnly) args.links_only = true;
		if (request.waiting) args.waiting = true;
		const previous = frm._akiProgressToken;
		const token = previous?.panel === panel ? {...previous} : {panel};
		request.token = frm._akiProgressToken = token;
		const active = () => request.route === frappe.get_route() && current(frm, doc)
			&& panel === frm._akiProgress && token === frm._akiProgressToken;
		let data;
		try {
			const result = await frappe.call({
				method: plan ? utils + "fulfilment_tasks.get_progress" : receiving + "get_next_step", type: "GET", args,
			});
			data = result.message;
		} catch (error) {
			if (!active()) return;
			token.workDetails = null;
			stopPolling(frm);
			const text = __("Could not check draft progress. Refresh the form before retrying.");
			const status = error?.status;
			if (token.linkPreview && (!status || status >= 500 || status === 408 || status === 429)) {
				token.detailsError ||= $("<span>", {class: "text-warning", text}).appendTo(panel);
			} else {
				token.linkPreview = false;
				token.detailsError = null;
				panel.empty().text(text);
			}
			panel.show();
			return true;
		}
		if (!active()) return;
		const preview = plan && data?.links_only && !data.details_complete;
		if (preview) {
			const hasLink = nextDocuments(data, args.doctype).length > 0;
			// Query actions and complete progress after the link has rendered.
			// If there is no link, fetch the reason or available action immediately.
			setTimeout(() => {
				if (active()) refreshProgress(frm, doc, false);
			}, hasLink ? 500 + Math.floor(Math.random() * 600) : 0);
			if (!hasLink) return false;
		}
		token.linkPreview = Boolean(preview);
		token.detailsError = null;
		panel.empty().hide();
		if (!data) {
			token.workDetails = null;
			stopPolling(frm);
			return true;
		}
		if (data.details_deferred) {
			// A lightweight read omits kit checks and actions shown by the full read.
			data = {...data, ...token.workDetails};
		}
		const links = plan ? [...data.links] : data.drafts.map(name => ({doctype: data.doctype, name}));
		if (batch) links.unshift({doctype: args.doctype, name: args.name});
		const issues = plan ? data.issues : [data.issue].filter(Boolean);
		const drafts = plan ? nextDocuments(data, args.doctype).map(link => `${link.doctype}/${link.name}`) : data.drafts;
		const blocked = args.doctype === "Work Order" ? data.production_issue : issues.length;
		if (args.doctype === "Work Order" && !data.details_deferred) {
			token.workDetails = drafts.length || issues.length ? null : {
				steps: data.steps, retry_production: data.retry_production,
			};
		}
		// Retrying queues a job without clearing the prior error or existing partial drafts.
		// Realtime refreshes and timed polls must use the same pre-retry snapshot.
		const generation = frm._akiPollGeneration;
		const retry = sameSource(generation, doc) && generation.retry;
		const waiting = retry && !data.needs_destination
			&& issues.every(issue => retry.issues.includes(issue))
			&& drafts.every(name => retry.drafts.includes(name));
		if (data.needs_destination || (retry && !waiting)) stopPolling(frm);
		const button = (label, method, values) => {
			$("<button>", {type: "button", class: "btn btn-xs btn-default", text: label}).appendTo(panel)
				.on("click", async function () {
					if (!active() || (sameSource(frm._akiPollGeneration, doc) && frm._akiPollGeneration.retry)) return;
					await frappe.call({method, args: values, type: "POST", btn: $(this), freeze: true});
					if (!current(frm, doc)) return;
					if (data.claim_purchase) await update(frm);
					else {
						frappe.show_alert(__("Next fulfilment draft preparation queued."));
						schedule(frm, doc, {issues, drafts});
					}
				});
		};
		if (!waiting) {
			for (const issue of issues.slice(0, 2)) $("<span>", {class: "text-warning", text: __(issue)}).appendTo(panel);
		}
		for (const step of (data.steps || []).slice(0, 3)) $("<span>").text(__(step)).appendTo(panel);
		for (const link of links) {
			$("<a>", {href: frappe.utils.get_form_link(link.doctype, link.name)})
				.text(__(link.doctype) + " " + link.name).appendTo(panel);
		}
		if (waiting) {
			$("<span>", {class: "text-muted", text: __("Checking follow-up drafts…")}).appendTo(panel);
			panel.show();
			return false;
		}
		if (data.claim_purchase) button(__("Take Over Purchase Draft"), utils + "supply_buying.claim_purchase_draft",
			{material_request: doc.name});
		if (data.retry_production && !waiting) button(__("Prepare Next Draft Again"), utils + "production_drafts.retry",
			{work_order: args.name});
		if (data.needs_destination) {
			$("<button>", {type: "button", class: "btn btn-xs btn-primary", text: __("Choose Putaway Location")})
				.appendTo(panel).on("click", () => {
					if (!active()) return;
					frappe.prompt([
						{fieldname: "warehouse", fieldtype: "Link", options: "Warehouse", reqd: 1,
							label: __("Actual Putaway Location"), only_select: true,
							get_query: () => ({filters: {company: doc.company, is_group: 0, disabled: 0,
								custom_aki_stock_state: "Available"}})},
						{fieldname: "qty", fieldtype: "Float", reqd: 1, label: __("Accepted Qty"), default: data.accepted_qty},
						{fieldname: "rejected_qty", fieldtype: "Float", label: __("Rejected Qty"), read_only: 1,
							default: data.rejected_qty, hidden: !data.rejected_qty},
					], async values => {
						if (!current(frm, doc)) return;
						const {message} = await frappe.call({method: receiving + "prepare_putaway", type: "POST",
							args: {inspection: doc.name, warehouse: values.warehouse, qty: values.qty}, freeze: true});
						if (current(frm, doc) && message) frappe.set_route("Form", "Stock Entry", message);
					}, __("Choose Putaway Location"), __("Prepare Release Draft"));
				});
		}
		if (data.can_retry && (!links.length || issues.length) && !waiting
			&& (!generation || generation.timedOut || issues.length)) {
			button(__("Prepare Next Draft Again"), receiving + "retry_next_step", args);
		}
		const ready = !waiting && Boolean(blocked || data.needs_destination || drafts.length);
		if (!ready && pending && (plan || data.can_retry)) {
			$("<span>", {class: "text-muted", text: pending}).appendTo(panel);
		}
		if (panel.children().length) panel.show();
		return ready;
	}
})();
