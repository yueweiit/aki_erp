// The brand link replaces the workspace dropdown. Keep account actions on the sidebar avatar.
(() => {
	const header_selector = ".body-sidebar > .sidebar-header";
	const user_selector = ".body-sidebar-bottom .dropdown-navbar-user > .sidebar-user-button";
	const selector = header_selector + ", " + user_selector;

	function restore_user_focus(dialog, button) {
		dialog.$wrapper.one("hidden.bs.modal", () => {
			if (window.cur_dialog || document.querySelector(".modal.show")) return;
			if (button.isConnected && document.activeElement === document.body) {
				button.focus({ preventScroll: true });
			}
		});
	}

	function confirm_user_action(button, message, method, on_success) {
		// frappe.app.logout() doesn't return its dialog. Keep a direct reference so
		// concurrent business confirmations retain their own keyboard shortcuts.
		const dialog = frappe.confirm(message, () => {
			if (window.cur_dialog !== dialog || !dialog.display) return;
			dialog.get_primary_btn().prop("disabled", true);
			frappe.call({
				method,
				freeze: true,
				callback: (response) => {
					if (!response.exc) on_success();
				},
			});
		});
		// Opt out of Frappe's global Enter-to-accept shortcut for this dialog only.
		// The browser activates the focused Yes, No or Close button exactly once.
		dialog.confirm_dialog = false;
		restore_user_focus(dialog, button);
	}

	function setup_user_menu(button) {
		const group = $(button).parent();
		if (group.children(".dropdown-menu").length) return;
		const menu = $("<div>", {
			class: "dropdown-menu aki-user-menu", role: "menu", "aria-label": __("User Menu"),
		});
		function action(icon, label, run) {
			const item = $("<button>", {
				type: "button", class: "dropdown-item", role: "menuitem",
			}).on("click", run).appendTo(menu);
			const symbol = $("<span>").html(frappe.utils.icon(icon)).appendTo(item);
			$("<span>").text(label).appendTo(item);
			return symbol;
		}
		action("edit", __("Edit Profile"), () => frappe.ui.toolbar.route_to_user());
		const jobHome = window.client_akivision?.job_home;
		const switchJob = action("refresh", __("Switch job"), () => {
			const dialog = jobHome?.show_switcher?.();
			if (dialog) restore_user_focus(dialog, button);
		}).parent();
		const theme = action("moon", __("Toggle Theme"), () => {
			const switcher = new frappe.ui.ThemeSwitcher();
			restore_user_focus(switcher.dialog, button);
			switcher.show();
		});
		action("rotate-ccw", __("Reset Desktop Layout"), () => {
			confirm_user_action(
				button,
				__("Reset your desktop layout and reload this page? Save any changes first."),
				"frappe.desk.doctype.desktop_layout.desktop_layout.delete_layout",
				() => frappe.ui.toolbar.clear_cache()
			);
		});
		action("log-out", __("Logout"), () => {
			confirm_user_action(button, __("Are you sure you want to log out?"), "logout", () => {
				frappe.app.logged_out = true;
				frappe.app.redirect_to_login();
			});
		});

		group.addClass("dropup").append(menu).on("show.bs.dropdown", () => {
			switchJob.toggle(Boolean(jobHome?.can_switch?.()));
			theme.html(frappe.utils.icon(frappe.ui.get_current_theme() === "dark" ? "sun" : "moon"));
		});
		// Replace only this anchor's direct profile link. Bootstrap handles positioning and dismissal.
		$(button).removeAttr("onclick").attr({
			"data-toggle": "dropdown", "data-offset": "0,6",
			role: "button", tabindex: 0, "aria-haspopup": "true", "aria-expanded": "false",
		}).on("keydown", (event) => {
			if (event.key !== "Enter" && event.key !== " ") return;
			event.preventDefault();
			if (!event.originalEvent?.repeat) button.click();
		});
	}

	function sync_sidebar() {
		document.querySelectorAll(user_selector).forEach(setup_user_menu);
		document.querySelectorAll(header_selector).forEach((header) => {
			if (header.querySelector(".aki-company-logo")) return;
			const brand = document.createElement("a");
			brand.className = "aki-company-logo";
			const home = frappe.boot?.aki_job_home;
			brand.href = "/desk";
			brand.title = home?.target || home?.jobs.length ? __("My home") : __("All modules");
			brand.setAttribute("aria-label", brand.title);
			const image = document.createElement("img");
			image.src = "/assets/client_akivision/images/aki_vision_logo.png";
			image.alt = "AKI VISION — Make it Easy";
			image.width = 130;
			image.height = 52;
			brand.append(image);
			// Keep modifier clicks native so new tabs resolve their own home.
			["click", "mousedown", "pointerdown"].forEach((event) => {
				header.addEventListener(event, (e) => {
					e.stopImmediatePropagation();
					if (e.type !== "click" || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
					e.preventDefault();
					const jobHome = window.client_akivision?.job_home;
					if (jobHome?.open_home) jobHome.open_home();
					else frappe.set_route("desktop");
				}, true);
			});
			header.prepend(brand);
		});
	}
	function setup() {
		sync_sidebar();
		frappe.router.on("change", () => {
			$(user_selector).filter('[aria-expanded="true"]').dropdown("hide").attr("aria-expanded", "false");
		});
		// Frappe replaces the header when switching workspaces.
		new MutationObserver((records) => {
			if (records.some((record) => [...record.addedNodes].some((node) =>
				node.nodeType === 1 && (node.matches(selector) || node.querySelector(selector))
			))) sync_sidebar();
		}).observe(document.body, { childList: true, subtree: true });
	}
	if (document.readyState === "loading") {
		document.addEventListener("DOMContentLoaded", setup, { once: true });
	} else setup();
})();
