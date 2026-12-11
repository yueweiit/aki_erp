(() => {
	let unreadCounts = {};
	let lastStartedRequest = 0;
	let lastAppliedRequest = 0;

	function unreadCount(link) {
		if (link.origin !== window.location.origin) return 0;
		if (link.search) {
			const filters = new URLSearchParams(link.search);
			filters.delete("sidebar"); // Desk uses this option to select the workspace.
			if (filters.toString()) return 0;
		}
		const list = link.pathname.match(/^\/(?:desk|app)\/([^/]+)(?:\/view\/list)?\/?$/);
		return list ? unreadCounts[list[1].replaceAll("-", "_")] || 0 : 0;
	}

	function renderBadges() {
		for (const link of document.querySelectorAll(".body-sidebar .sidebar-items a.item-anchor[href]")) {
			const badge = link.querySelector(":scope > .auto-fulfilment-badge");
			if (!(unreadCount(link) > 0)) {
				badge?.remove();
				continue;
			}
			const label = link.querySelector(":scope > .sidebar-item-label");
			if (badge || !label) continue;

			const dot = document.createElement("span");
			const description = __("Unread auto-generated drafts");
			dot.className = "auto-fulfilment-badge";
			dot.setAttribute("role", "img");
			dot.setAttribute("aria-label", description);
			dot.title = description;
			label.after(dot);
		}
	}

	function refresh() {
		if (!window.frappe?.session?.user) return;
		const request = ++lastStartedRequest;
		return frappe.call({
			method: "client_akivision.utils.auto_draft_read.get_unread_auto_draft_counts",
		}).then(
			(response) => {
				if (!response?.message || request < lastAppliedRequest) return false;
				lastAppliedRequest = request;
				unreadCounts = response.message;
				renderBadges();
				return true;
			},
			() => false // Frappe handles the request error. Keep the last successful counts.
		);
	}

	const menuObserver = new MutationObserver(renderBadges);
	function observeMenu(sidebar) {
		menuObserver.disconnect();
		const menu = sidebar?.$items_container?.[0];
		// Both workspace and editor rebuilds replace direct children. Badges are nested inside them.
		if (menu) menuObserver.observe(menu, { childList: true });
	}

	$(document).on("sidebar_setup.akiAutoDraftBadges", (_event, data) => observeMenu(data?.sidebar));
	observeMenu(window.frappe?.app?.sidebar);
	window.clientAkivisionRefreshAutoFulfilmentBadges = refresh;
	frappe?.realtime?.on("sales_order_auto_fulfilment_complete", refresh);
	frappe?.router?.on("change", refresh);
	window.setTimeout(refresh, 1000);
})();
