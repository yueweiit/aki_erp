// Resolve only the initial, untargeted Desk visit. Bookmarks, filtered lists,
// sessions restored by Desk and embedded forms keep their own navigation.
(() => {
	const home = frappe.boot?.aki_job_home;
	if (!home || !frappe.boot.setup_complete || window.self !== window.top) return;

	let landing;
	function prepare(job) {
		landing = {...job};
		if (job.kind === "Report") return ["query-report", job.entity];
		return job.kind === "Page" ? job.entity : frappe.router.slug(job.entity);
	}

	function initialVisit() {
		if (!/^\/desk\/?$/.test(location.pathname) || location.search || location.hash) return false;
		try {
			return !localStorage.getItem("session_last_route") && !localStorage.getItem("route_options");
		} catch {
			return false;
		}
	}

	if (initialVisit()) {
		// app_include_js runs before Application.startup. Let the native router
		// render just once; sidebar/view hints must never become list filters.
		const route = home.target ? prepare(home.target) : "desktop";
		history.replaceState(history.state, "", frappe.router.make_url(Array.isArray(route) ? route : [route]));
	}

	function matches(route) {
		if (!landing) return false;
		if (landing.kind === "Report") return route[0] === "query-report" && route[1] === landing.entity;
		return landing.kind === "Page" ? route[0] === landing.entity
			: route[0] === "List" && route[1] === landing.entity && route[2] === "List";
	}

	frappe.router.on("change", () => {
		if (!matches(frappe.get_route())) {
			landing = null;
			return;
		}
		// Item, Bin and Material Request can belong to several sidebars. Select
		// the intended one before the standard resolver consults the last visit.
		const sidebar = frappe.app.sidebar;
		if (landing.sidebar && sidebar.sidebar_title !== landing.sidebar) sidebar.setup(landing.sidebar);
		landing.sidebar = null;
	});

	frappe.provide("client_akivision.job_home");
	client_akivision.job_home.fallback_route = () => {
		if (!home.target) return ["desktop"];
		const route = prepare(home.target);
		return Array.isArray(route) ? route : [route];
	};
	client_akivision.job_home.take_view = (doctype, view) => {
		if (!matches(frappe.get_route()) || landing.entity !== doctype || landing.view !== view) return false;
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

	$(document).on("desktop_screen.akiJobHome", (_event, {desktop}) => {
		const grid = desktop.wrapper.children(".icons-container").first();
		grid.children(".aki-home-heading, .aki-home-jobs").remove();
		if (!grid.length || desktop.edit_mode) return;
		$("<h2>", {class: "aki-home-heading", text: __("All modules")}).prependTo(grid);
		if (home.jobs.length < 2) return;

		const section = $("<section>", {class: "aki-home-jobs"}).prependTo(grid);
		$("<h2>", {class: "aki-home-heading", text: home.target ? __("Switch job") : __("Choose your job")})
			.appendTo(section);
		const choices = $("<div>", {class: "aki-job-choices"}).appendTo(section);
		for (const job of home.jobs) {
			const button = $("<button>", {type: "button", class: "aki-job-choice"}).appendTo(choices);
			const title = $("<strong>").text(__(job.profile)).appendTo(button);
			if (home.target?.profile === job.profile) {
				$("<span>", {class: "aki-home-default", text: __("Login default")}).appendTo(title);
			}
			$("<span>").text(destination(job)).appendTo(button);
			button.on("click", async () => {
				choices.children().prop("disabled", true);
				try {
					const {home: latest, ...target} = await frappe.xcall(
						"client_akivision.utils.job_home.choose_job", {profile: job.profile}
					);
					Object.assign(home, latest);
					if (button.is(":visible")) frappe.set_route(prepare(target));
				} catch {
					frappe.show_alert({message: __("Could not switch jobs. Refresh and try again."), indicator: "red"});
				} finally {
					choices.children().prop("disabled", false);
				}
			});
		}
	});
})();
