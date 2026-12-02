const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const hint = "Manual completion; business condition checks are disabled.";
const zh = fs.readFileSync(path.join(__dirname, "../../../translations/zh.csv"), "utf8")
	.split(/\r?\n/).find(line => line.startsWith(hint + ",")).slice(hint.length + 1);

function setup(language) {
	const context = {
		__: value => language === "zh" && value === hint ? zh : value,
		flt: value => Number(value) || 0,
		frappe: {
			ui: {form: {on: () => {}}},
			utils: {escape_html: value => String(value).replace(/[&<>"']/g, char => ({
				"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
			}[char]))},
		},
	};
	vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../project_progress.js"), "utf8"), context);
	return context;
}

test("disabled-check overview uses the Chinese viewer's language instead of cached English", () => {
	const context = setup("zh");
	const row = {subject: "<node>", weight: 100, business_summary: hint};
	const html = context.build_progress_reference_summary_html([row], false);
	assert.match(html, new RegExp(zh));
	assert(!html.includes(hint));
	assert(html.includes("&lt;node&gt;"));
	assert.equal(row.business_summary, hint);
});

test("disabled-check overview also switches back to English without rewriting saved rows", () => {
	const context = setup("en");
	const row = {weight: 100, business_summary: zh};
	const html = context.build_progress_reference_summary_html([row], false);
	assert(html.includes(hint));
	assert(!html.includes(zh));
	assert.equal(row.business_summary, zh);
});

test("enabled checks preserve actual business progress text", () => {
	const context = setup("zh");
	const html = context.build_progress_reference_summary_html([{business_summary: "PO-001: received 80%"}], true);
	assert(html.includes("PO-001: received 80%"));
	assert(!html.includes(zh));
});
