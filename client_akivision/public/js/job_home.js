// Resolve Desk's home aliases before the native router renders a page.
(() => {
	const home = frappe.boot?.aki_job_home;
	if (!home || !frappe.boot.setup_complete || window.self !== window.top) return;

	frappe.provide("client_akivision.job_home");
	const api = client_akivision.job_home;
	let landing;
	function prepare(job) {
		landing = job ? {...job} : null;
		if (!job) return ["desktop"];
		if (job.kind === "Report") return ["query-report", job.entity];
		return [job.kind === "Page" ? job.entity : frappe.router.slug(job.entity)];
	}

	const homePath = /^\/desk(?:\/desktop)?\/?$/;
	// Desk consumes session_last_route before calling router.route(). Its
	// set_route is a no-op when restoring the URL that's already open.
	if (homePath.test(location.pathname)) {
		try {
			const saved = localStorage.getItem("session_last_route");
			if (saved && /^\/?(?:desk(?:\/desktop)?|desktop)\/?$/.test(saved)) {
				localStorage.removeItem("session_last_route");
			}
		} catch {
			// Leave session restoration to Desk when storage is unavailable.
		}
	}

	function isHome() {
		if (!homePath.test(location.pathname)) return false;
		// Old desktop bookmarks can include tracking parameters or an anchor.
		// A redirect or a legacy document link on the Desk root has its own target.
		if (location.pathname.startsWith("/desk/desktop")) return true;
		if (location.hash.includes("/") || new URLSearchParams(location.search).has("redirect-to")) return false;
		try {
			const options = JSON.parse(localStorage.getItem("route_options") || "null");
			return !localStorage.getItem("session_last_route") && !Object.keys(options || {}).length;
		} catch {
			return false;
		}
	}

	// Includes breadcrumb clicks and browser history, not just the initial URL.
	// The existing permission guard still checks the resulting destination.
	const route = frappe.router.route;
	frappe.router.route = function (...args) {
		if (isHome()) {
			const url = this.make_url(prepare(home.target));
			frappe.route_options = null;
			if (location.pathname !== url || location.search || location.hash) {
				history.replaceState(history.state, "", url);
			}
		}
		return route.apply(this, args);
	};

	function openJob(job) {
		const parts = prepare(job);
		frappe.route_options = null;
		// Desk compares only the path and query. Clear a leftover anchor and
		// explicitly render the current home so its view and tab are restored.
		const url = frappe.router.make_url(parts);
		if (location.pathname === url && !location.search) {
			if (location.hash) history.replaceState(history.state, "", url);
			return frappe.router.route();
		}
		return frappe.set_route(parts);
	}

	api.fallback_route = () => prepare(home.target);
	api.open_home = () => openJob(home.target);
	if (home.target || home.jobs.length) window.custom_filters_open_desk_home = api.open_home;

	const list = frappe.views?.ListView?.prototype;
	// A list can finish initialization after its tab has closed. The native
	// breadcrumb setter would then use the new form's route and a missing doc.
	const setBreadcrumbs = list?.set_breadcrumbs;
	if (setBreadcrumbs) {
		list.set_breadcrumbs = function (...args) {
			const page = this.parent?.label;
			if (page?.startsWith("List/") && page !== frappe.get_route_str()) {
				$(this.parent).one("show", () => setBreadcrumbs.apply(this, args));
				return;
			}
			return setBreadcrumbs.apply(this, args);
		};
	}

	// Returning to the same list before its saved filters load leaves Frappe's
	// temporary button in place. Detach only that placeholder so add_inner_button
	// returns a new one and a late response cannot replace the newer menu.
	const setupFilters = list?.setup_list_filter_by;
	if (setupFilters) {
		list.setup_list_filter_by = function (...args) {
			const group = this.page.get_inner_group_button?.(__("Saved Filters"));
			group?.find(`.dropdown-menu > a[data-label="${encodeURIComponent(__("Filters"))}"]`).remove();
			return setupFilters.apply(this, args);
		};
	}

	function matches(route, job) {
		if (!job) return false;
		if (job.kind === "Report") return route[0] === "query-report" && route[1] === job.entity;
		return job.kind === "Page" ? route[0] === job.entity
			: route[0] === "List" && route[1] === job.entity && route[2] === "List";
	}

	window.custom_filters_is_desk_home = route => {
		if (!matches(route, home.target)) return false;
		// A subpage of the same workspace or report can still be closed.
		return route.length === (home.target.kind === "Page" ? 1 : home.target.kind === "Report" ? 2 : 3);
	};

	frappe.router.on("change", () => {
		if (!matches(frappe.get_route(), landing)) {
			landing = null;
			return;
		}
		// Item, Bin and Material Request can belong to several sidebars. Select
		// the intended one before the standard resolver consults the last visit.
		const sidebar = frappe.app.sidebar;
		if (landing.sidebar && sidebar.sidebar_title !== landing.sidebar) sidebar.setup(landing.sidebar);
		landing.sidebar = null;
	});

	api.take_view = (doctype, view) => {
		if (!matches(frappe.get_route(), landing) || landing.entity !== doctype || landing.view !== view) return false;
		landing.view = "";
		return true;
	};

	function destination(job) {
		const labels = {
			"Material Request": __("Purchase requests"),
			"Quality Inspection": __("Quality inspection list"),
			"project-workbench": __("Project workbench"),
			Bin: __("Inventory Details"),
			Item: __("Item list"),
		};
		const label = labels[job.entity] || __(job.entity);
		if (job.view === "actionable") return label + " · " + __("My Pending Tasks");
		if (job.view === "pending") return label + " · " + __("Pending orders");
		return label;
	}

	api.can_switch = () => home.jobs.some(job => job.profile !== home.target?.profile);
	let choiceId = 0;
	let pendingSave, confirmedHome;
	async function saveChoice(profile, id) {
		// A choice writes the user's preference. Even after closing and reopening
		// the dialog, finish the current write before sending the latest one.
		if (pendingSave) await Promise.allSettled([pendingSave]);
		if (id !== choiceId) return;
		try {
			pendingSave = frappe.xcall("client_akivision.utils.job_home.choose_job", {profile});
			const {home: latest, ...target} = await pendingSave;
			confirmedHome = latest;
			return target;
		} finally {
			pendingSave = null;
			// A rejected final choice does not undo an earlier successful POST.
			if (id === choiceId && confirmedHome) {
				Object.assign(home, confirmedHome);
				confirmedHome = null;
			}
		}
	}

	function renderChoices(section, dialog) {
		const choices = $("<div>", {class: "aki-job-choices"}).appendTo(section);
		// A dashboard is a fixed home, not a Role Profile accepted by choose_job.
		const jobs = home.target && !home.target.profile ? [home.target, ...home.jobs] : home.jobs;
		for (const job of jobs) {
			const button = $("<button>", {type: "button", class: "aki-job-choice"}).appendTo(choices);
			const title = $("<strong>").text(job.profile ? __(job.profile) : __("Operations KPI Dashboard")).appendTo(button);
			if (home.target && home.target.profile === job.profile) {
				$("<span>", {class: "aki-home-default", text: __("Login default")}).appendTo(title);
			}
			if (job.profile) $("<span>").text(destination(job)).appendTo(button);
			button.on("click", async () => {
				const id = ++choiceId;
				if (!job.profile) {
					dialog.hide();
					return api.open_home();
				}
				choices.children().prop("disabled", true);
				try {
					const target = await saveChoice(job.profile, id);
					if (id !== choiceId) return;
					if ((dialog && !dialog.display) || !button.is(":visible")) return;
					if (dialog) dialog.hide();
					else frappe.route_flags.replace_route = true;
					await openJob(target);
				} catch {
					if (id === choiceId) {
						frappe.show_alert({message: __("Could not switch jobs. Refresh and try again."), indicator: "red"});
					}
				} finally {
					choices.children().prop("disabled", false);
				}
			});
		}
	}

	let switcher;
	api.show_switcher = () => {
		if (!api.can_switch()) return;
		switcher ??= new frappe.ui.Dialog({
			title: __("Switch job"),
			fields: [{fieldname: "choices", fieldtype: "HTML"}],
			on_page_show() {
				this.$wrapper.find(".aki-job-choice").first().trigger("focus");
			},
		});
		renderChoices(switcher.fields_dict.choices.$wrapper.empty(), switcher);
		switcher.show();
		return switcher;
	};

	$(document).on("desktop_screen.akiJobHome", (_event, {desktop}) => {
		const grid = desktop.wrapper.children(".icons-container").first();
		grid.children(".aki-home-heading, .aki-home-jobs").remove();
		if (!grid.length || desktop.edit_mode) return;
		const choose = !home.target && home.jobs.length > 0;
		grid.toggleClass("aki-choose-job", choose);
		if (!choose) {
			$("<h2>", {class: "aki-home-heading", text: __("All modules")}).prependTo(grid);
			return;
		}
		// The native desktop's layout editor would replace the chooser on right-click.
		desktop.wrapper[0].addEventListener("contextmenu", event => event.stopImmediatePropagation(), true);
		const section = $("<section>", {class: "aki-home-jobs"}).prependTo(grid);
		$("<h2>", {class: "aki-home-heading", text: __("Choose your job")}).appendTo(section);
		$("<p>", {
			class: "text-muted mt-2",
			text: __("We'll remember your choice. You can switch jobs from your profile menu."),
		}).appendTo(section);
		renderChoices(section);
	});
})();
