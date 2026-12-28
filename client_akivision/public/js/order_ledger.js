(() => {
	const api = "/api/method/client_akivision.utils.order_ledger.";
	const button = (label, handler, style = "btn btn-default btn-sm") =>
		$("<button type='button'>").addClass(style).text(label).on("click", handler);
	const field = (root, title, type = "text", value = "") => {
		const label = $("<label>").text(title).appendTo(root);
		const input = type === "select" ? $("<select>") : $("<input>").attr("type", type);
		return input.addClass("form-control").attr("aria-label", title).val(value).appendTo(label);
	};
	const options = (select, values) => {
		for (const [key, label] of Object.entries(values)) $("<option>").val(key).text(label).appendTo(select);
		return select;
	};
	const money = (value, currency) => value == null ? "—" : format_currency(value, currency);
	function previewMoney(value, currency) {
		// The API sends decimal strings. Keep the fractional digits exact and
		// format only the whole number with Frappe's numeric formatter.
		const raw = String(value);
		// Decimal can return scientific notation for amounts below 0.000001.
		const decimal = /e/i.test(raw) ? Number(raw).toFixed(9) : raw;
		if (!/^\d+(?:\.\d+)?$/.test(decimal)) {
			throw new Error(__("The ledger request failed. Check access and refresh."));
		}
		const [whole, fraction = ""] = decimal.split(".");
		const format = get_number_format(currency);
		const {decimal_str, precision} = get_number_format_info(format);
		const decimals = frappe.boot.sysdefaults.currency_precision || precision;
		const minor = fraction.replace(/0+$/, "").padEnd(decimals, "0");
		const amount = format_number(Number(whole), format, 0) + (minor ? (decimal_str || ".") + minor : "");
		const symbol = get_currency_symbol(currency);
		if (!symbol) return amount;
		const symbolOnRight = frappe.model.get_value(":Currency", currency, "symbol_on_right");
		return symbolOnRight ? amount + " " + __(symbol) : __(symbol) + " " + amount;
	}
	const date = value => value ? frappe.datetime.str_to_user(value) : "—";
	const id = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
	const proofKinds = new Set(["Opening", "Payment", "Refund"]);
	const proofFormats = ".pdf,.png,.jpg,.jpeg";
	const proofHint = () => __("Choose a PDF, PNG or JPEG payment proof.") + " (3 MB)";
	const methods = {Bank: __("Bank Transfer"), Cash: __("Cash"), Acceptance: __("Acceptance Bill"), Other: __("Other")};
	const kinds = {Opening: __("Order Opening Balance"), Payment: __("Order Payment"), Refund: __("Refund"),
		Reversal: __("Order Payment Reversal"), Terms: __("Agreed Payment Date"), Reconcile: __("Confirm Order Amount Change")};
	const canPay = row => row.balance > 0 && row.state !== "exception";
	const canConfirm = row => row.amount_changed && row.docstatus === 1 && row.total >= 0
		&& !["Closed", "Cancelled"].includes(row.order_status) && !(row.balance < 0);
	const states = sales => ({
		pending: __("Pending Opening Review"), unpaid: sales ? __("Not Collected") : __("Order Unpaid"),
		partial: sales ? __("Partly Collected") : __("Order Partly Paid"),
		settled: sales ? __("Collection Complete") : __("Order Paid in Full"), exception: __("Ledger Exception"),
	});
	const table = (root, labels) => {
		const grid = $("<table>").appendTo($("<div class='ledger-scroll'>").appendTo(root));
		const head = $("<tr>").appendTo($("<thead>").appendTo(grid));
		for (const label of labels) $("<th>").text(label).appendTo(head);
		return $("<tbody>").appendTo(grid);
	};
	const td = (tr, text, css = "") => $("<td>").text(text === "" || text == null ? "—" : text).addClass(css).appendTo(tr);

	function proofPicker(root, label) {
		const section = $("<div class='ledger-proof-field'>").appendTo(root);
		$("<div class='ledger-opening-label'>").text(label).appendTo(section);
		const picker = $("<div class='ledger-opening-picker'>").appendTo(section);
		const file = $("<input type='file' hidden>").attr("accept", proofFormats).appendTo(picker);
		const helpId = "ledger-proof-help-" + id();
		const choose = button(__("Choose Proof File"), () => file[0].click()).attr("aria-describedby", helpId).appendTo(picker);
		const filename = $("<span class='ledger-opening-filename text-muted' role='status'>").appendTo(picker);
		const clear = button(__("Clear Proof Selection"), () => file.val("").trigger("change")).appendTo(picker).hide();
		$("<p class='ledger-opening-help small text-muted'>").attr("id", helpId).text(proofHint()).appendTo(section);
		const showSelection = (name, canClear = true) => {
			filename.text(name || __("No file selected")).attr("title", name || null).toggleClass("text-muted", !name);
			clear.toggle(Boolean(name) && canClear);
		};
		file.on("change", () => showSelection(file[0].files[0]?.name));
		showSelection();
		return {section, file, actions: choose.add(clear), showSelection};
	}

	async function call(method, args, file, {signal, proof, filename} = {}) {
		const data = new FormData();
		for (const [key, value] of Object.entries(args)) data.append(key, value);
		if (file) data.append("file", file);
		if (proof) data.append("proof", proof);
		const get = method === "context";
		let res;
		try {
			res = await fetch(api + method + (get ? "?" + new URLSearchParams(args) : ""), {
				method: get ? "GET" : "POST", body: get ? null : data, cache: "no-store", signal,
				headers: {"X-Frappe-CSRF-Token": frappe.csrf_token, "X-Requested-With": "XMLHttpRequest"},
			});
		} catch (err) {
			if (signal?.aborted) throw err;
			throw new Error(__("The ledger request failed. Check access and refresh."));
		}
		if (method === "download" && res.ok && res.headers.get("Content-Disposition")?.includes("attachment")) {
			const link = document.createElement("a");
			link.href = URL.createObjectURL(await res.blob());
			link.download = filename || res.headers.get("Content-Disposition").match(/filename="?([\w.-]+)/)?.[1] || "ledger.xlsx";
			link.click();
			setTimeout(() => URL.revokeObjectURL(link.href), 30000);
			return;
		}
		const json = await res.json().catch(() => ({}));
		if (!res.ok || json.message == null || method === "download") {
			let message = __("The ledger request failed. Check access and refresh.");
			if (json._server_messages) {
				const last = JSON.parse(json._server_messages).pop();
				message = JSON.parse(last).message || message;
			}
			throw Object.assign(new Error(message), {status: res.status});
		}
		return json.message;
	}
	function error(e) {
		frappe.msgprint({message: frappe.utils.escape_html(e.message), indicator: "red"});
	}

	class OrderLedger {
		constructor(wrapper, sales) {
			this.sales = sales;
			this.order_type = sales ? "Sales Order" : "Purchase Order";
			this.title = sales ? __("Order Receivables") : __("Order Payables");
			this.page = frappe.ui.make_app_page({parent: wrapper, title: this.title, single_column: true});
			this.root = $("<section class='aki-ledger'>").appendTo(this.page.main);
			this.view = "orders";
			this.seq = 0;
			this.filters = {};
			this.selected = new Map();
			this.proofUploads = new Map();
			this.action = sales ? __("Record Receipt") : __("Record Payment");
			this.paid = sales ? __("Net Received") : __("Net Paid");
			this.staff = sales ? __("Sales Person") : __("Procurement Specialist");
			this.party = sales ? __("Customer") : __("Supplier");
			$(wrapper).on("hide", () => {
				++this.seq;
				this.selected.clear();
				this.root.empty();
			});
		}

		async show() {
			const seq = ++this.seq;
			const route = frappe.route_options || {};
			frappe.route_options = null;
			this.root.empty().text(__("Loading..."));
			try {
				const ctx = await call("context", {order_type: this.order_type});
				if (seq !== this.seq) return;
				this.ctx = ctx;
				this.company = [route.company, this.company, frappe.defaults.get_default("company")]
					.find(c => ctx.companies.includes(c)) || ctx.companies[0];
				if (route.order) {
					this.filters = {order: route.order};
					this.view = "entries";
				}
				this.refresh();
			} catch (e) {
				if (seq === this.seq) this.root.text(e.message);
			}
		}

		args() {
			return {order_type: this.order_type, company: this.company, filters: JSON.stringify(this.filters), view: this.view};
		}

		refresh(start = 0, keepSelection = false) {
			if (!keepSelection) this.selected.clear();
			const seq = ++this.seq;
			const root = this.root.empty();
			const nav = $("<div class='ledger-nav'>").appendTo(root);
			for (const [key, label] of Object.entries({orders: __("By Order"), parties: this.sales ? __("By Customer") : __("By Supplier"), entries: __("Payment Activity")})) {
				button(label, () => {
					if (this.view === "entries" || key === "entries") {
						delete this.filters.from_date;
						delete this.filters.to_date;
					}
					this.view = key;
					this.refresh();
				}, "btn btn-sm " + (key === this.view ? "btn-primary" : "btn-default")).appendTo(nav);
			}
			const company = $("<select class='form-control'>").attr("aria-label", __("Company")).appendTo(nav);
			for (const c of this.ctx.companies) $("<option>").val(c).text(c).appendTo(company);
			company.val(this.company).on("change", () => {
				this.company = company.val();
				this.filters = {};
				this.refresh();
			});
			this.output = this.ctx.output.includes(this.company);
			if (this.output && this.ctx.can_export) button(__("Export Excel"), () => this.download("export")).appendTo(nav);
			if (this.ctx.can_register) {
				if (this.output) button(__("Opening Template"), () => this.download("template"))
					.attr("title", __("Up to 100 pending orders are filled in when export is allowed. Blank amounts are skipped.")).appendTo(nav);
				button(__("Import Opening Balances"), () => this.importDialog()).appendTo(nav);
			}
			this.filterBar();
			const body = $("<div aria-live='polite'>").text(__("Loading...")).appendTo(root);
			call("query", {...this.args(), start}).then(data => {
				if (seq !== this.seq) return;
				body.empty();
				if (!data.rows.length && start) return this.refresh(start - 30);
				if (!data.rows.length) {
					$("<div class='text-muted py-5 text-center'>").text(__("No records match the filters.")).appendTo(body);
					return;
				}
				this.summary(body, data.summary);
				this.grid(body, data.rows);
				const pager = $("<div class='ledger-pager'>").appendTo(body);
				button(__("Previous"), () => this.refresh(start - 30, true)).prop("disabled", !start).appendTo(pager);
				$("<span>").text(__("Rows {0} to {1}", [start + 1, start + data.rows.length])).appendTo(pager);
				button(__("Next"), () => this.refresh(start + 30, true)).prop("disabled", !data.more).appendTo(pager);
			}).catch(e => { if (seq === this.seq) body.text(e.message); });
		}

		filterBar() {
			const form = $("<form class='ledger-filters'>").appendTo(this.root);
			const entries = this.view === "entries";
			const fields = {
				keyword: field(form, this.sales ? __("Order, customer order or customer") : __("Order or supplier")),
				staff: field(form, this.staff),
				state: options(field(form, __("Ledger Status"), "select"), {"": __("All"), ...states(this.sales), overdue: __("Overdue")}),
				from_date: field(form, entries ? __("Payment From") : __("Order From"), "date"),
				to_date: field(form, entries ? __("Payment To") : __("Order To"), "date"),
			};
			for (const [key, input] of Object.entries(fields)) input.val(this.filters[key] || "");
			$("<button type='submit' class='btn btn-primary btn-sm'>").text(__("Search")).appendTo(form);
			form.on("submit", e => {
				e.preventDefault();
				for (const [key, input] of Object.entries(fields)) this.filters[key] = input.val().trim();
				this.refresh();
			});
			button(__("Clear Filters"), () => {
				this.filters = {};
				this.refresh();
			}).appendTo(form);
			const focus = this.filters.order || this.filters.party;
			if (focus) button(focus + " ×", () => {
				delete this.filters.order;
				delete this.filters.party;
				delete this.filters.currency;
				this.refresh();
			}).appendTo(form);
		}

		download(kind, entry_id = "") {
			call("download", {...this.args(), kind, entry_id}).catch(error);
		}

		summary(body, summaries) {
			const entries = this.view === "entries";
			for (const totals of summaries) {
				const cards = $("<div class='ledger-summary'>").appendTo(body);
				const labels = entries ? {opening: __("Order Opening Balance"), payments: this.sales ? __("Amount Collected") : __("Order Payments"), refunds: __("Order Refund Amount")}
					: {total: __("Order Amount"), paid: this.paid, balance: __("Order Balance"), overdue: __("Overdue Amount")};
				for (const [key, title] of Object.entries(labels)) {
					const card = $("<div class='ledger-card'>").text(title).appendTo(cards);
					if (key === "overdue" && totals[key] > 0) card.addClass("overdue");
					$("<strong>").text(totals[key] == null ? __("Order Ledger Verification Pending") : money(totals[key], totals.currency)).appendTo(card);
				}
				if (!entries && (totals.pending_count || totals.exceptions)) {
					$("<p class='text-muted small'>").text(__("{0} pending opening review, {1} exceptions. Both are excluded from balance and overdue totals.",
						[totals.pending_count, totals.exceptions])).appendTo(body);
				}
			}
		}

		grid(body, rows) {
			const orders = this.view === "orders", parties = this.view === "parties";
			const choose = orders && this.ctx.can_register;
			const labels = [this.party, __("Currency")];
			if (parties) labels.push(__("Order Count"), __("Order Amount"), this.paid, __("Order Balance"), __("Overdue Amount"), __("Pending Opening Review"), __("Ledger Exception"));
			else {
				if (this.sales) labels.unshift(__("Customer Order Number"));
				labels.unshift(__("System Order Number"));
				if (orders) labels.push(__("Order Amount"), this.paid, __("Order Balance"), __("Ledger Status"), __("Agreed Payment Date"),
					__("Days Overdue"), __("Last Payment Date"), this.sales ? __("Delivery Progress (%)") : __("Receipt Progress (%)"),
					this.staff, __("Order Date"), __("Order Status"));
				else {
					labels.push(__("Transaction Date"), __("Entry Kind"), __("Allocated Amount"), __("Payment Method"), __("Registration ID"), __("Order Payment Reversal"));
					if (this.ctx.can_register) labels.push(__("Bank Reference"), __("Registered By"), __("Remarks"));
				}
			}
			labels.push(__("Actions"));
			if (choose) labels.unshift("");
			const tools = $("<div class='ledger-tools'>").appendTo(body);
			const tbody = table(body, labels);
			tbody.closest("table").find("th:last").addClass("ledger-actions");
			const selection = () => {
				tools.empty();
				if (!this.selected.size) return;
				$("<span>").text(__("{0} orders selected", [this.selected.size])).appendTo(tools);
				const selected = [...this.selected.values()];
				button(this.action, () => this.register("Payment", selected), "btn btn-primary btn-sm")
					.prop("disabled", !selected.every(canPay)).appendTo(tools);
				button(__("Record Refund"), () => this.register("Refund", selected))
					.prop("disabled", !selected.every(row => row.paid > 0)).appendTo(tools);
				button(__("Clear Selection"), () => {
					this.selected.clear();
					tbody.find(":checkbox").prop("checked", false);
					selection();
				}).appendTo(tools);
			};
			selection();
			for (const row of rows) {
				const tr = $("<tr>").appendTo(tbody);
				const amount = key => td(tr, money(row[key], row.currency), "ledger-number");
				if (choose) {
					const cell = $("<td>").appendTo(tr);
					if (canPay(row) || row.paid > 0) {
						$("<input type='checkbox'>").attr("aria-label", row.order_no).prop("checked", this.selected.has(row.order_no))
							.on("change", e => {
								if (e.target.checked) this.selected.set(row.order_no, row);
								else this.selected.delete(row.order_no);
								selection();
							}).appendTo(cell);
					}
				}
				if (!parties) {
					button(row.order_no, () => frappe.set_route("Form", this.order_type, row.order_no), "ledger-link").appendTo($("<td>").appendTo(tr));
					if (this.sales) td(tr, row.po_no);
				}
				td(tr, row.party_name || row.party).attr("title", row.party);
				td(tr, row.currency);
				if (parties) {
					td(tr, row.order_count);
					for (const k of ["total", "paid", "balance", "overdue"]) amount(k);
					td(tr, row.pending_count);
					td(tr, row.exceptions);
				} else if (orders) {
					for (const k of ["total", "paid", "balance"]) amount(k);
					const color = {settled: "green", partial: "orange", exception: "red", unpaid: "blue", pending: "gray"}[row.state];
					const status = $("<td>").appendTo(tr);
					$("<span class='indicator-pill'>").addClass(color).text(states(this.sales)[row.state]).appendTo(status);
					if (row.balance < 0 && row.total >= 0) {
						$("<div class='ledger-late small'>").text(__("Refund required: {0}", [money(-row.balance, row.currency)])).appendTo(status);
					} else if (row.amount_changed) {
						$("<div class='ledger-late small'>").text(__("Order amount changed")).appendTo(status);
					}
					td(tr, row.due_date ? date(row.due_date) : __("Not Set"));
					td(tr, row.overdue_days || "—", row.overdue_days ? "ledger-late" : "");
					td(tr, date(row.latest));
					td(tr, row.progress == null ? null : format_number(row.progress, null, 2) + "%", "ledger-number");
					td(tr, row.staff);
					td(tr, date(row.transaction_date));
					td(tr, __(row.order_status));
				} else {
					td(tr, date(row.posting_date));
					const kindCell = td(tr, row.entry_kind === "Terms" ? kinds.Terms + " " + date(row.due_date) :
						row.entry_kind === "Payment" && this.sales ? __("Order Receipt") : kinds[row.entry_kind]);
					if (row.entry_kind === "Reconcile") {
						$("<div class='small'>").text(money(row.previous_total, row.currency) + " → " + money(row.order_total, row.currency)).appendTo(kindCell);
					}
					if (["Terms", "Reconcile"].includes(row.entry_kind)) td(tr, null);
					else amount("amount");
					td(tr, methods[row.payment_method]);
					td(tr, row.entry_id);
					td(tr, row.reversed_by ? __("Order Payment Reversed By") + " " + row.reversed_by : row.reverses);
					if (this.ctx.can_register) {
						td(tr, row.bank_reference);
						td(tr, row.owner);
						td(tr, row.remarks);
					}
				}
				const actions = $("<td class='ledger-actions'>").appendTo(tr);
				const add = (title, fn) => button(title, fn, "btn btn-xs btn-default").appendTo(actions);
				if (parties) add(__("View Orders"), () => {
					this.view = "orders";
					this.filters = {...this.filters, party: row.party, currency: row.currency};
					this.refresh();
				});
				else if (orders) {
					if (this.ctx.can_register) {
						if (row.paid == null && row.docstatus === 1) add(__("Confirm Opening"), () => this.register("Opening", [row]));
						if (canConfirm(row)) add(kinds.Reconcile, () => this.register("Reconcile", [row]));
						if (canPay(row)) add(this.action, () => this.register("Payment", [row]));
						if (row.paid > 0) add(__("Refund"), () => this.register("Refund", [row]));
						if (!row.due_date && row.docstatus === 1) add(__("Set Due Date"), () => this.register("Terms", [row]));
					}
					add(__("Payment Activity"), () => {
						this.filters = {order: row.order_no};
						this.view = "entries";
						this.refresh();
					});
				} else if (this.ctx.can_register && !row.restricted) {
					if (proofKinds.has(row.entry_kind)) add(__("Ledger Proof Files"), () => this.proofDialog(row));
					if (!row.reversed_by && !row.reverses && row.entry_kind !== "Reconcile") add(__("Reverse Entry"), () => this.reverse(row));
				}
			}
		}

		dialog(title, action, save) {
			let busy = false, closed = false;
			const dialog = new frappe.ui.Dialog({
				title, size: "large", fields: [{fieldtype: "HTML", fieldname: "content"}],
				primary_action_label: action,
				primary_action: async () => {
					if (busy || closed) return;
					busy = true;
					dialog.get_primary_btn().prop("disabled", true);
					try {
						if (await save(dialog)) {
							if (!closed) dialog.hide();
							frappe.show_alert({message: __("Order ledger updated."), indicator: "green"});
							if (this.root.is(":visible")) this.refresh();
						}
					} catch (e) {
						if (!closed) error(e);
					} finally {
						busy = false;
						if (!closed) dialog.get_primary_btn().prop("disabled", false);
					}
				},
			});
			dialog.fields_dict.content.$wrapper.addClass("aki-ledger-dialog");
			dialog.$wrapper.one("hide.bs.modal", () => {
				closed = true;
				dialog.$wrapper.find("input[type=file]").val("");
			}).one("hidden.bs.modal", () => dialog.$wrapper.remove());
			dialog.show();
			return dialog;
		}

		register(kind, rows) {
			const {party, currency} = rows[0];
			if (rows.some(row => row.party !== party || row.currency !== currency)) {
				return frappe.msgprint(__("Choose orders for the same company, counterparty and currency."));
			}
			const request_id = id(), args = this.args();
			const title = kind === "Payment" ? this.action : kinds[kind];
			const payment = ["Payment", "Refund"].includes(kind);
			const reconciling = kind === "Reconcile";
			const dialog = this.dialog(title, reconciling ? kinds.Reconcile : __("Confirm Registration"), async () => {
				const lines = rows.map((row, i) => ({order_no: row.order_no, amount: inputs[i]?.val()}));
				if (reconciling) {
					if (!remarks.val().trim()) throw new Error(__("Enter the reason for confirming the order amount change."));
					const row = rows[0];
					Object.assign(lines[0], {previous_total: row.reference_total, order_total: row.total, paid: row.paid ?? 0});
				}
				const payload = {kind, party, currency, date: day ? day.val() : undefined, due_date: due?.val(),
					method: method ? method.val() : undefined, reference: ref?.val(), remarks: remarks.val(), lines,
					amount: total ? total.val() : lines[0].amount};
				await call("register", {...args, request_id, payload: JSON.stringify(payload)}, proof?.[0].files[0]);
				return true;
			});
			const root = dialog.fields_dict.content.$wrapper;
			$("<strong>").text([args.company, rows[0].party_name || party, currency].join(" · ")).appendTo(root);
			if (kind === "Opening") $("<p class='ledger-notice text-muted'>")
				.text(__("Enter the cumulative amount before activation on {0}. Confirm 0 only after checking.", [date(this.ctx.started)])).appendTo(root);
			if (reconciling) $("<p class='ledger-notice text-muted'>")
				.text(__("Check the previous and current order totals. Confirmation keeps all payments and refunds unchanged.")).appendTo(root);
			const top = $("<div class='ledger-inputs'>").appendTo(root);
			const day = payment && field(top, __("Transaction Date"), "date", this.ctx.today).attr({min: this.ctx.started, max: this.ctx.today});
			const method = payment && options(field(top, __("Payment Method"), "select"), methods);
			const due = kind === "Terms" ? field(top, __("Agreed Payment Date"), "date") : null;
			const total = rows.length > 1 ? field(top, __("Transaction Amount"), "number").attr({min: 0, step: "any"}) : null;
			const labels = [__("System Order Number"), __("Order Amount"), this.paid, __("Order Balance")];
			if (reconciling) labels.splice(1, 0, __("Previous Confirmed Order Total"));
			if (payment || kind === "Opening") labels.push(kind === "Opening" ? __("Opening Amount") : __("Allocated Amount"));
			const body = table(root, labels);
			const inputs = rows.map(row => {
				const tr = $("<tr>").appendTo(body);
				td(tr, row.order_no);
				if (reconciling) td(tr, money(row.reference_total, currency));
				for (const key of ["total", "paid", "balance"]) td(tr, money(row[key], currency));
				if (due || reconciling) return null;
				return $("<input type='number' step='any' min='0' class='form-control'>")
					.attr("aria-label", row.order_no).appendTo($("<td>").appendTo(tr));
			});
			const bottom = $("<div class='ledger-inputs'>").appendTo(root);
			const ref = payment ? field(bottom, __("Bank Reference")).attr("maxlength", 140) : null;
			const proof = proofKinds.has(kind)
				? proofPicker(root, kind === "Opening" ? __("Opening Balance Proof (Optional)") : __("Payment Proof")).file
				: null;
			const remarks = field(root, reconciling ? __("Reason for Confirmation") : __("Remarks"))
				.attr("maxlength", 500).prop("required", reconciling);
		}

		async reverse(row) {
			const request_id = id(), args = {...this.args(), entry_id: row.entry_id};
			try {
				const data = await call("review", args);
				const dialog = this.dialog(__("Reverse Entry"), __("Confirm Reversal"), async () => {
					await call("reverse", {...args, reason: reason.val(), request_id});
					return true;
				});
				const root = dialog.fields_dict.content.$wrapper;
				$("<p>").text(__("The entire entry will be reversed, including every allocation below.")).appendTo(root);
				$("<strong>").text([row.entry_id, row.party_name || row.party, kinds[row.entry_kind]].join(" · ")).appendTo(root);
				const body = table(root, [__("System Order Number"), __("Allocated Amount")]);
				for (const line of data) {
					const tr = $("<tr>").appendTo(body);
					td(tr, line.order_no);
					td(tr, money(line.amount, line.currency));
				}
				const reason = field(root, __("Reversal Reason")).attr("maxlength", 500);
			} catch (e) { error(e); }
		}

		proofDialog(row) {
			const args = {...this.args(), entry_id: row.entry_id};
			const uploads = this.proofUploads;
			const pendingUpload = () => uploads.get(row.entry_id);
			let closed = false, listRequest, nextCursor;
			const dialog = new frappe.ui.Dialog({
				title: __("Ledger Proof Files"), size: "large",
				fields: [{fieldtype: "HTML", fieldname: "content"}],
				primary_action_label: __("Upload Proof"),
				primary_action: () => upload(),
			});
			const root = dialog.fields_dict.content.$wrapper.addClass("aki-ledger-dialog");
			const heading = $("<strong>").text(row.entry_id).appendTo(root);
			heading.attr("title", row.order_no);
			const picker = proofPicker(root, __("Supplementary Proof File"));
			const primary = dialog.get_primary_btn().prop("disabled", true);
			const notice = $("<p class='ledger-opening-help text-danger small' role='alert' hidden>").appendTo(root);
			const list = $("<div class='ledger-proof-list' aria-live='polite'>").appendTo(root);
			const more = button(__("More"), () => load(nextCursor)).appendTo(root).hide();
			const retry = button(__("Refresh"), () => load()).appendTo(root).hide();
			picker.file.on("change", () => {
				notice.prop("hidden", true);
				updateUpload();
			});

			function showError(err) {
				if (!closed) notice.text(err.message).prop("hidden", false);
			}

			async function load(cursor = "") {
				listRequest?.abort();
				const request = new AbortController();
				listRequest = request;
				more.hide();
				retry.hide();
				const pending = pendingUpload();
				if (!pending || pending.request) notice.prop("hidden", true);
				if (!cursor) list.text(__("Loading..."));
				try {
					const data = await call("list_proofs", {...args, cursor}, undefined, {signal: request.signal});
					if (closed || listRequest !== request) return;
					if (!cursor) list.empty();
					if (!cursor && !data.rows.length) list.text(__("No proof files have been attached."));
					for (const proof of data.rows) {
						const item = $("<div class='ledger-proof-row'>").appendTo(list);
						const details = $("<div>").appendTo(item);
						$("<div class='ledger-proof-name'>").text(proof.file_name).appendTo(details);
						const origin = proof.scope === "Batch" ? __("Opening Import Batch Proof")
							: proof.scope === "Legacy" ? __("Original Payment Proof") : "";
						const timestamp = proof.uploaded_at ? frappe.datetime.str_to_user(proof.uploaded_at) : "";
						$("<div class='small text-muted'>")
							.text([origin, proof.uploaded_by, timestamp].filter(Boolean).join(" · ")).appendTo(details);
						if (data.can_download) {
							button(__("Download Proof"), () => call("download", {
								...args, kind: "proof", attachment_id: proof.attachment_id,
							}, undefined, {filename: proof.file_name}).catch(showError)).appendTo(item);
						}
					}
					nextCursor = data.next_cursor;
					more.toggle(Boolean(nextCursor));
				} catch (err) {
					if (closed || listRequest !== request) return;
					if (!cursor) list.empty();
					showError(err);
					retry.show();
				}
			}

			function updateUpload() {
				const pending = pendingUpload();
				const file = pending?.file || picker.file[0].files[0];
				const busy = Boolean(pending?.request);
				picker.showSelection(file?.name, !pending);
				picker.actions.prop("disabled", Boolean(pending));
				primary.text(busy ? __("Uploading proof...") : pending ? __("Retry Upload") : __("Upload Proof"))
					.prop("disabled", busy || !file);
				if (pending && !busy) {
					notice.text(__("The proof upload result is unknown. Retry to confirm this file."))
						.prop("hidden", false);
				}
			}

			function followUpload() {
				updateUpload();
				pendingUpload()?.request?.then(() => {
					if (closed) return;
					picker.file.val("").trigger("change");
					load();
				}, err => {
					if (closed) return;
					updateUpload();
					if (!pendingUpload() || err.status === 401 || err.status === 403) showError(err);
				});
			}

			function upload() {
				const pending = pendingUpload();
				const file = pending?.file || picker.file[0].files[0];
				if (closed || pending?.request || !file) return;
				const task = pending || {file, requestId: id()};
				notice.prop("hidden", true);
				task.request = call("upload_proof", {...args, request_id: task.requestId}, file).then(() => {
					uploads.delete(row.entry_id);
					frappe.show_alert({message: __("Proof file uploaded."), indicator: "green"});
				}, err => {
					task.request = null;
					const rejected = [400, 409, 413, 415, 417, 422].includes(err.status);
					const denied = [401, 403, 404].includes(err.status);
					// A denied retry cannot confirm an earlier submission.
					if (rejected || (denied && !pending)) uploads.delete(row.entry_id);
					throw err;
				});
				uploads.set(row.entry_id, task);
				followUpload();
			}
			dialog.$wrapper.one("hide.bs.modal", () => {
				closed = true;
				listRequest?.abort();
				picker.file.val("");
			}).one("hidden.bs.modal", () => dialog.$wrapper.remove());
			dialog.show();
			load();
			followUpload();
		}

		importDialog() {
			const args = this.args();
			let requestId = id();
			let token = "";
			let busy = false, closed = false, previewRequest;
			const dialog = new frappe.ui.Dialog({
				title: __("Import Opening Balances"),
				size: "large",
				fields: [{fieldtype: "HTML", fieldname: "content"}],
				primary_action_label: __("Preview"),
				primary_action: () => submit(),
				secondary_action_label: __("Return to edit"),
				secondary_action: () => {
					if (!busy && !closed) {
						resetPreview();
						choose.trigger("focus");
					}
				},
			});
			dialog.$wrapper.addClass("aki-ledger-opening-dialog");
			const root = dialog.fields_dict.content.$wrapper.addClass("aki-ledger-dialog");
			const primary = dialog.get_primary_btn().prop("disabled", true);
			const back = dialog.get_secondary_btn().hide();
			const template = $("<div class='ledger-opening-template'>");
			if (this.output) {
				const guide = $("<div>").appendTo(template);
				$("<div>").text(__("Enter the opening amounts in the template.")).appendTo(guide);
				if (this.ctx.can_export) {
					$("<p class='small text-muted'>").text(__("The template can include up to 100 orders pending opening review.")).appendTo(guide);
				}
				const download = button(__("Opening Template"), () => call("download", {...args, kind: "template"}).catch(showError)).appendTo(template);
				$(frappe.utils.icon("download", "sm")).attr("aria-hidden", "true").prependTo(download);
				template.appendTo(root);
			}

			$("<div class='ledger-opening-label'>").text(__("Import File")).appendTo(root);
			const picker = $("<div class='ledger-opening-picker'>").appendTo(root);
			const file = $("<input type='file' accept='.xlsx' hidden>").appendTo(picker);
			const helpId = "ledger-opening-help-" + requestId;
			const choose = button(__("Choose File"), () => file[0].click()).attr("aria-describedby", helpId).appendTo(picker);
			const filename = $("<span class='ledger-opening-filename text-muted' role='status'>")
				.text(__("No file selected")).appendTo(picker);
			const help = $("<p class='ledger-opening-help small text-muted'>")
				.attr("id", helpId)
				.text(__("XLSX only, up to 100 rows. Leave the amount blank to skip a row. Enter amounts without formulas.")).appendTo(root);
			const batchProof = proofPicker(root, __("Batch Opening Proof (Optional)"));
			const proofSummary = $("<p class='ledger-opening-help small' hidden>").appendTo(root);
			const actions = primary.add(back).add(choose).add(batchProof.actions);
			const notice = $("<p class='ledger-opening-help text-danger small' role='alert' hidden>").appendTo(root);
			const preview = $("<div>").appendTo(root);
			file.on("change", () => {
				const name = file[0].files[0]?.name;
				filename.text(name || __("No file selected")).attr("title", name || null).toggleClass("text-muted", !name);
				primary.prop("disabled", !name);
				notice.prop("hidden", true);
			});
			batchProof.file.on("change", () => notice.prop("hidden", true));

			function showError(err) {
				if (!closed) notice.text(err.message).prop("hidden", false);
			}

			function resetPreview() {
				token = "";
				requestId = id();
				preview.empty();
				notice.prop("hidden", true);
				choose.show();
				help.show();
				template.show();
				batchProof.section.show();
				proofSummary.prop("hidden", true);
				back.hide();
				file.prop("disabled", false);
				primary.text(__("Preview Again"));
			}

			const submit = async () => {
				const workbook = file[0].files[0];
				if (busy || closed || !workbook) return;
				const confirm = token;
				// A confirmation may already have reached the server. Allow it to
				// finish, and cancel only the read-only preview when closing.
				previewRequest = confirm ? null : new AbortController();
				busy = true;
				actions.prop("disabled", true);
				notice.prop("hidden", true);
				try {
					const data = await call("openings", {...args, request_id: requestId, confirm}, workbook, {
						signal: previewRequest?.signal, proof: batchProof.file[0].files[0],
					});
					if (confirm && data.count) {
						if (!closed) dialog.hide();
						frappe.show_alert({message: __("Order ledger updated."), indicator: "green"});
						if (this.root.is(":visible")) this.refresh();
						return;
					}
					if (closed) return;
					if (confirm || !data.token || !data.preview?.length) {
						throw new Error(__("The ledger request failed. Check access and refresh."));
					}
					const contents = $("<div>");
					const labels = [__("System Order Number"), __("Party Code"), __("Order Amount"), __("Opening Amount")];
					const body = table(contents, labels);
					body.closest("table").addClass("ledger-opening-preview").attr("role", "table");
					body.prev("thead").attr("role", "rowgroup").find("tr").attr("role", "row")
						.find("th").attr({role: "columnheader", scope: "col"});
					body.attr("role", "rowgroup");
					for (const row of data.preview) {
						const tr = $("<tr role='row'>").appendTo(body);
						const values = [row.order_no, row.party, previewMoney(row.total, row.currency), previewMoney(row.amount, row.currency)];
						values.forEach((value, index) => {
							const cell = $("<td role='cell'>").toggleClass("ledger-number", index >= 2).appendTo(tr);
							$("<span class='ledger-opening-cell-label' aria-hidden='true'>").text(labels[index]).appendTo(cell);
							$("<span class='ledger-opening-cell-value'>").text(value ?? "—").appendTo(cell);
						});
					}
					const scroll = body.closest(".ledger-scroll").attr({tabindex: 0, role: "region", "aria-label": __("Opening Balance Preview")});
					preview.empty().append(scroll);
					token = data.token;
					file.prop("disabled", true);
					choose.hide();
					help.hide();
					template.hide();
					batchProof.section.hide();
					if (data.proof_name) {
						proofSummary.text(__("{0} will be shared by the {1} orders in this import.", [data.proof_name, data.preview.length]))
							.prop("hidden", false);
					}
					back.show();
					primary.text(__("Confirm {0} opening balances", [data.preview.length]));
					scroll.trigger("focus");
				} catch (err) {
					if (!closed) {
						// A Frappe validation rejection leaves nothing registered.
						// For a transport failure, retain the token and request ID for a safe retry.
						if (confirm && err.status === 417) resetPreview();
						showError(err);
					}
				} finally {
					previewRequest = null;
					busy = false;
					if (!closed) {
						actions.prop("disabled", false);
						primary.prop("disabled", !file[0].files.length);
					}
				}
			};
			dialog.$wrapper.one("hide.bs.modal", () => {
				closed = true;
				previewRequest?.abort();
				file.val("");
				batchProof.file.val("");
			}).one("hidden.bs.modal", () => dialog.$wrapper.remove());
			dialog.show();
		}
	}

	for (const [page, sales] of [["order-receivables", true], ["order-payables", false]]) {
		const target = frappe.pages[page];
		if (!target || target.on_page_load) continue;
		target.on_page_load = wrapper => { wrapper.order_ledger = new OrderLedger(wrapper, sales); };
		target.on_page_show = wrapper => wrapper.order_ledger.show();
	}
})();
