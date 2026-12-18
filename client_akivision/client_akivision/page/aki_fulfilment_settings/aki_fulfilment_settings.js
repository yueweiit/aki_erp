frappe.pages["aki-fulfilment-settings"].on_page_load = function (wrapper) {
	$(wrapper).addClass("aki-fulfilment-page");
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Automatic Fulfilment Settings"),
		single_column: true,
	});
	const api = "client_akivision.utils.fulfilment_settings.";
	const body = $('<main class="aki-fulfilment-settings"></main>').appendTo(page.body);
	const autoDelivery = "custom_aki_auto_delivery";
	const supplyPlanning = "custom_aki_plan_supply";
	const autoReceiving = "custom_aki_auto_purchase_receiving";
	const directReceipt = "custom_aki_direct_purchase_receipt";
	const autoEntries = "custom_aki_auto_production_entries";
	const autoProductionQuality = "custom_aki_auto_production_quality";
	const sections = [
		[__("Sales Delivery"), [autoDelivery]],
		[__("Production and Supply Planning"), ["custom_enable_layered_manufacturing", supplyPlanning, autoEntries]],
		[__("Quality and Execution"), [
			"custom_aki_quality_hold",
			autoReceiving,
			directReceipt,
			autoProductionQuality,
			"custom_aki_quarantine_warehouse",
			"custom_aki_rejected_warehouse",
			"custom_aki_fulfilment_user",
		]],
	];
	let settings;
	let draft;
	let saving = false;
	let loadSequence = 0;
	let deliveryHelp;
	let checklistHelp;

	const company = page.add_field({
		label: __("Company"),
		fieldname: "company",
		fieldtype: "Link",
		options: "Company",
		only_select: true,
		change: () => {
			const selected = company.get_value() || "";
			updateActions();
			if (saving || selected === settings?.company) return;
			confirmDiscard(() => loadSettings(selected), () => {
				company.set_input(settings.company);
				updateActions();
			});
		},
	});
	company.$input.attr("aria-label", __("Company"));
	const saveButton = page.set_primary_action(__("Save"), saveSettings, "save");
	company.$input.on("input", updateActions);
	company.$wrapper.on("click", ".btn-clear", updateActions);
	page.set_secondary_action(__("Refresh"), () => {
		confirmDiscard(() => loadSettings(company.get_value() || null));
	}, "refresh");

	loadSettings(null);

	function changes() {
		const pending = {};
		if (!settings) return pending;
		for (const [key, field] of Object.entries(settings.fields)) {
			if (field.read_only) continue;
			const value = field.fieldtype === "Check" ? cint(draft[key]) : draft[key] || null;
			if (value !== (field.fieldtype === "Check" ? field.value : field.value || null)) {
				pending[key] = value;
			}
		}
		return pending;
	}

	function confirmDiscard(continueAction, cancelAction) {
		if (Object.keys(changes()).length) {
			frappe.confirm(__("Discard unsaved fulfilment settings?"), continueAction, cancelAction);
		} else {
			continueAction();
		}
	}

	async function loadSettings(selected) {
		if (saving) return;
		const sequence = ++loadSequence;
		settings = null;
		saveButton.prop("disabled", true);
		showMessage(__("Loading"), true);
		if (selected === "") {
			showMessage(__("Select a company to view fulfilment settings."));
			return;
		}
		company.$input.prop("disabled", true);
		try {
			const { message } = await frappe.call({
				method: api + "get_settings",
				type: "GET",
				args: selected ? { company: selected } : {},
			});
			if (sequence !== loadSequence) return;
			if (!message) {
				showMessage(__("Select a company to view fulfilment settings."));
				return;
			}
			company.set_input(message.company);
			render(message);
		} catch {
			if (sequence === loadSequence) showMessage(__("Could not load fulfilment settings. Refresh to retry."));
		} finally {
			if (sequence === loadSequence) {
				company.$input.prop("disabled", false);
				updateActions();
			}
		}
	}

	function showMessage(message, busy = false) {
		body.empty().attr("aria-busy", busy);
		$('<p class="aki-fulfilment-message text-muted" role="status"></p>').text(message).appendTo(body);
	}

	function render(data) {
		settings = data;
		draft = {};
		deliveryHelp = null;
		checklistHelp = null;
		body.empty().attr("aria-busy", false);
		const layout = $('<div class="aki-fulfilment-layout"></div>').appendTo(body);
		const form = $("<div></div>").appendTo(layout);
		for (const [label, keys] of sections) {
			const section = $('<section class="aki-fulfilment-panel"></section>').appendTo(form);
			$("<h4></h4>").text(label).appendTo(section);
			for (const key of keys) {
				const field = data.fields[key];
				if (!field) {
					if (key === supplyPlanning && data.missing_fields.includes(key)) {
						appendHint(section, __("Sales supply planning is awaiting site synchronization."));
					}
					if (key === autoReceiving && data.missing_fields.includes(key)) {
						appendHint(section, __("Purchase receiving automation is awaiting site synchronization."));
					}
					if (key === autoEntries && data.missing_fields.includes(key)) {
						appendHint(section, __("Production draft automation is awaiting site synchronization."));
					}
					if (key === autoProductionQuality && data.missing_fields.includes(key)) {
						appendHint(section, __("Finished goods quality automation is awaiting site synchronization."));
					}
					continue;
				}
				draft[key] = field.value;
				const control = frappe.ui.form.make_control({
					parent: section,
					doctype: "Company",
					doc: draft,
					render_input: true,
					df: {
						fieldname: key,
						label: field.label,
						fieldtype: field.fieldtype,
						options: field.options,
						read_only: field.read_only ? 1 : 0,
						only_select: true,
						change: updateActions,
					},
				});
				if (field.filters) control.get_query = () => ({ filters: field.filters });
				if (key === autoDelivery) deliveryHelp = appendHint(section, "");
				if (key === supplyPlanning) {
					appendHint(section, __("Requires automatic delivery and layered manufacturing for new sales orders."));
				}
				if (key === autoReceiving) {
					appendHint(section, __("After each confirmation the system prepares the next purchase receiving draft."));
				}
				if (key === directReceipt) {
					appendHint(section, __("For newly submitted orders, warehouse staff confirm actual quantities on the receipt without a receiving notice. Requires automatic receiving and quarantine."));
				}
				if (key === autoEntries) {
					appendHint(section, __("Prepare batches from available materials and transferred quantities. Operators confirm before posting."));
				}
				if (key === autoProductionQuality) {
					appendHint(section, __("Prepare inspection and release drafts after production is received into quarantine."));
				}
			}
		}
		if (data.missing_fields.some(key => ![supplyPlanning, autoReceiving, autoProductionQuality, autoEntries].includes(key))) {
			appendHint(form, __("Some fulfilment settings are awaiting site synchronization."));
		}
		if (data.defaults_pending) {
			appendHint(form, __("Save after meeting the requirements to apply the remaining fulfilment defaults."));
		}
		renderChecks(layout, data.checks);
		updateActions();
	}

	function appendHint(parent, message) {
		return $('<p class="aki-fulfilment-hint text-muted"></p>').text(message).appendTo(parent);
	}

	function renderChecks(parent, groups) {
		const panel = $('<section class="aki-fulfilment-panel"></section>').appendTo(parent);
		$("<h4></h4>").text(__("Activation Requirements")).appendTo(panel);
		checklistHelp = appendHint(panel, __("These checks use the saved company settings."));
		for (const group of groups) {
			if (!group.items.length) continue;
			const header = $('<div class="aki-fulfilment-check-heading"></div>').appendTo(panel);
			$("<h5></h5>").text(group.label).appendTo(header);
			if (group.link) {
				$('<a></a>')
					.text(__("Open Settings"))
					.attr("href", "/desk/" + frappe.router.slug(group.link))
					.on("click", (event) => {
						if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
						event.preventDefault();
						frappe.set_route("Form", group.link, group.link);
					})
					.appendTo(header);
			}
			const list = $('<ul class="aki-fulfilment-checks"></ul>').appendTo(panel);
			for (const [label, satisfied] of group.items) {
				const row = $("<li></li>").appendTo(list);
				$("<span></span>").text(label).appendTo(row);
				$('<span class="indicator-pill"></span>')
					.addClass(satisfied ? "green" : "orange")
					.text(satisfied ? __("Met") : __("Needs Configuration"))
					.appendTo(row);
			}
		}
	}

	function canSave(dirty) {
		return settings && !saving && company.get_value() === settings.company && (dirty || settings.can_retry_defaults);
	}

	function updateActions() {
		const dirty = Object.keys(changes()).length > 0;
		saveButton.prop("disabled", !canSave(dirty));
		checklistHelp?.toggle(dirty);
		deliveryHelp?.text(cint(draft[autoDelivery])
			? __("Stock is issued when the delivery note is submitted. Warehouse staff confirm dispatch.")
			: __("Draft delivery notes and work orders may still be created."));
	}

	async function saveSettings() {
		const values = changes();
		if (!canSave(Object.keys(values).length > 0)) return;
		const modified = settings.modified;
		saving = true;
		company.$input.prop("disabled", true);
		updateActions();
		try {
			const { message } = await frappe.call({
				method: api + "save_settings",
				args: { company: settings.company, modified, values },
				freeze: true,
			});
			render(message);
			if (message.modified !== modified) {
				frappe.show_alert({ message: __("Settings saved"), indicator: "green" });
			}
		} catch {
			// The server displays the validation error. Keep the edited values for correction.
		} finally {
			saving = false;
			company.set_input(settings.company);
			company.$input.prop("disabled", false);
			updateActions();
		}
	}
};
