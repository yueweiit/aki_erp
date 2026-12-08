frappe.provide("client_akivision");

client_akivision.open_sales_history = function (frm) {
	const task = frm.doc.name;
	const api = "client_akivision.client_akivision.api.sales_import_history.";
	const call = async (method, args = {}, type = "GET") => (await frappe.call({
		method: api + method, type, args: {data_import: task, ...args},
	})).message;

	const dialog = new frappe.ui.Dialog({
		title: __("Historical sales records"), size: "extra-large",
		fields: [{fieldtype: "HTML", fieldname: "history"}],
	});
	const root = dialog.fields_dict.history.$wrapper;
	const source = $("<div>", {class: "text-muted mb-2"}).appendTo(root);
	const status = $("<div>", {class: "mb-2", role: "status"}).appendTo(root);
	const toolbar = $("<div>", {class: "d-flex flex-wrap align-items-center mb-2"}).appendTo(root);
	const filters = $("<form>", {class: "d-flex align-items-center mr-3 mb-1"}).appendTo(toolbar);
	const input = $("<input>", {
		type: "search", class: "form-control input-sm mr-2",
		placeholder: __("Search original values"), "aria-label": __("Search original values"),
	}).appendTo(filters);
	$("<button>", {type: "submit", class: "btn btn-default btn-xs", text: __("Search")}).appendTo(filters);

	const button = (label, click) => $("<button>", {
		type: "button", class: "btn btn-default btn-xs mr-2 mb-1", text: label,
	}).on("click", click).appendTo(toolbar);
	const previous = button(__("Previous"), () => perform(() => load(data.start - data.page_size, search)));
	const pages = $("<span>", {class: "mr-2 mb-1"}).appendTo(toolbar);
	const next = button(__("Next"), () => perform(() => load(data.start + data.page_size, search)));
	const download = $("<a>", {
		class: "btn btn-default btn-xs mr-2 mb-1",
		text: __("Download original workbook"),
		href: "/api/method/" + api + "download_source?data_import=" + encodeURIComponent(task),
	}).hide().appendTo(toolbar);
	const grid = $("<div>", {class: "table-responsive"}).css("max-height", "55vh").appendTo(root);
	let busy = false, data, search = "";

	function actions() {
		filters.find("button").prop("disabled", busy);
		previous.prop("disabled", busy || !data || data.start === 0);
		next.prop("disabled", busy || !data || data.start + data.page_size >= data.matched);
		dialog.get_primary_btn().prop("disabled", busy);
	}

	async function load(start = 0, term = "") {
		data = await call("get_history", {start, search: term});
		search = term;
		source.text(__("Workbook {0}, worksheet {1}", [data.file_name, data.sheet]));
		const caption = data.archived ? __("Archived {0} Excel rows", [data.total]) : __("Workbook contains {0} Excel rows", [data.total]);
		status.text(search ? caption + " · " + __("Found {0} matching rows", [data.matched]) : caption);
		const page = Math.floor(data.start / data.page_size) + 1;
		pages.text(data.matched ? page + " / " + Math.ceil(data.matched / data.page_size) : "");
		download.toggle(data.archived);
		if (data.can_archive) dialog.set_primary_action(__("Archive {0} rows", [data.total]), archive);
		else dialog.get_primary_btn().hide();
		grid.empty();
		if (!data.rows.length) {
			$("<p>", {class: "text-muted", text: __("No matching Excel rows")}).appendTo(grid);
			return;
		}
		const table = $("<table>", {class: "table table-sm table-bordered"}).appendTo(grid);
		const head = $("<tr>").appendTo($("<thead>").appendTo(table));
		$("<th>", {scope: "col", text: __("Excel row")}).appendTo(head);
		for (const [i, title] of data.columns.entries()) {
			$("<th>", {scope: "col", text: title || __("Column {0}", [i + 1])}).appendTo(head);
		}
		const body = $("<tbody>").appendTo(table);
		for (const row of data.rows) {
			const tr = $("<tr>", {"data-row": row.row}).appendTo(body);
			$("<th>", {scope: "row", text: row.row}).appendTo(tr);
			for (const value of row.values) $("<td>", {text: value}).css("white-space", "pre-wrap").appendTo(tr);
		}
	}

	async function perform(fn) {
		if (busy) return;
		busy = true;
		actions();
		try {
			await fn();
		} catch {
			status.text(__("The historical records could not be loaded. Search again to refresh."));
		} finally {
			busy = false;
			actions();
		}
	}

	function archive() {
		return perform(async () => {
			const count = await call("archive_source", {source_hash: data.source_hash}, "POST");
			frappe.show_alert({message: __("Archived {0} Excel rows", [count]), indicator: "green"});
			dialog.get_primary_btn().hide();
			if (frm.doc.name === task) await frm.reload_doc();
			await load(data.start, search);
		});
	}

	filters.on("submit", (event) => {
		event.preventDefault();
		perform(() => load(0, input.val().trim()));
	});
	status.text(__("Loading import file..."));
	dialog.show();
	return perform(load);
};
