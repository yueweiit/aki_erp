frappe.pages["aki-unread-drafts"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({parent: wrapper, title: __("My Unread Drafts"), single_column: true});
	const $body = $('<div class="aki-unread-drafts"></div>').appendTo(page.main);
	let currentPath, pager;

	function show() {
		const [, slug = "sales-order", scope] = frappe.get_route();
		const scoped = scope === "subcontracting";
		const path = frappe.get_route_str();
		if (currentPath === path && pager) return pager.load();
		currentPath = path;
		pager = null;
		$body.empty();
		const types = window.client_akivision.unreadDraftTypes;
		if (!Object.hasOwn(types, slug)) {
			page.set_title(__("My Unread Drafts"));
			$("<p>").text(__("Unsupported unread draft type.")).appendTo($body);
			return;
		}
		const doctype = types[slug];
		const title = scoped ? ({
			"Purchase Order": "Subcontracting Purchase Orders",
			"Stock Entry": "Subcontracting Stock Movements",
		})[doctype] : doctype;
		page.set_title(__("{0} · My Unread Drafts", [__(title || doctype)]));
		const $shell = $("<div>").appendTo($body);
		const $scroll = $('<div class="aki-page-results"></div>').appendTo($shell);
		const $table = $('<table class="table table-hover"></table>').appendTo($scroll);
		const $head = $("<tr>").appendTo($("<thead>").appendTo($table));
		const headings = [__("Document Number")];
		if (doctype === "Sales Order") headings.push(__("Customer"), __("Customer Order No."));
		headings.push(__("Created On"));
		headings.forEach(label => $("<th>", {scope: "col"}).text(label).appendTo($head));
		const $rows = $("<tbody>").appendTo($table);
		pager = new window.client_akivision.PagePager($shell, {
			fetch: async (page, size) => (await frappe.call({
				method: "client_akivision.utils.auto_draft_read.get_unread_draft_page",
				args: {doctype, page, page_size: size, ...(scoped ? {aki_subcontracting: 1} : {})},
			})).message,
			render({rows}) {
				$rows.empty();
				for (const row of rows) {
					const $tr = $("<tr>").appendTo($rows);
					$("<a>", {href: frappe.utils.get_form_link(doctype, row.name)}).text(row.name).appendTo($("<td>").appendTo($tr));
					if (doctype === "Sales Order") {
						$("<td>").attr("title", row.customer || "").text(row.customer_name || row.customer || "").appendTo($tr);
						$("<td>").text(row.po_no || "").appendTo($tr);
					}
					$("<td>").text(frappe.datetime.str_to_user(row.creation)).appendTo($tr);
				}
				if (!rows.length) {
					$("<td>", {colspan: headings.length, class: "text-muted text-center"})
						.text(__("No unread drafts")).appendTo($("<tr>").appendTo($rows));
				}
			},
			clear: () => $rows.empty(),
		});
		return pager.load();
	}
	page.set_secondary_action(__("Refresh"), () => pager?.load(), "refresh");
	wrapper.on_page_show = show;
	$(document).on("aki-unread-drafts-refresh", () => {
		if (frappe.get_route()[0] === "aki-unread-drafts") show();
	});
};
