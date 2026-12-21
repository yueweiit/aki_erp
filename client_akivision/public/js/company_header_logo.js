// Keep company branding independent of the currently selected workspace.
(() => {
	const selector = ".body-sidebar > .sidebar-header";
	function sync_logo() {
		document.querySelectorAll(selector).forEach((header) => {
			if (header.querySelector(".aki-company-logo")) return;
			const brand = document.createElement("a");
			brand.className = "aki-company-logo";
			brand.href = "/desk/desktop";
			brand.title = frappe.boot?.aki_job_home?.jobs.length > 1 ? __("All modules and job switcher") : __("All modules");
			brand.setAttribute("aria-label", brand.title);
			const image = document.createElement("img");
			image.src = "/assets/client_akivision/images/aki_vision_logo.png";
			image.alt = "AKI VISION — Make it Easy";
			image.width = 130;
			image.height = 52;
			brand.append(image);
			// Keep the old dropdown disabled. Open the explicit desktop route so
			// reloading it or opening it in a new tab stays on the module grid.
			["click", "mousedown", "pointerdown"].forEach((event) => {
				header.addEventListener(event, (e) => {
					e.stopImmediatePropagation();
					if (e.type !== "click" || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
					e.preventDefault();
					frappe.set_route("desktop");
				}, true);
			});
			header.prepend(brand);
		});
	}
	function setup() {
		sync_logo();
		// Frappe replaces the header when switching workspaces.
		new MutationObserver((records) => {
			if (records.some((record) => [...record.addedNodes].some((node) =>
				node.nodeType === 1 && (node.matches(selector) || node.querySelector(selector))
			))) sync_logo();
		}).observe(document.body, { childList: true, subtree: true });
	}
	if (document.readyState === "loading") {
		document.addEventListener("DOMContentLoaded", setup, { once: true });
	} else setup();
})();
