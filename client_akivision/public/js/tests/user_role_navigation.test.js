const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const source = readFileSync(require.resolve("../sidebar_icons.js"), "utf8");
const user = { type: "Link", link_type: "DocType", link_to: "User", label: "用户", child: 1 };
const role = { ...user, link_to: "Role", label: "角色" };

function setup() {
	const boot = {
		aki_user_role_sidebar: { title: "基础资料", section_label: "用户与角色", links: [user, role] },
		workspace_sidebar_item: {
			"基础资料": { label: "基础资料", items: [] },
			users: { label: "Users", items: [user, role] },
		},
	};
	class Sidebar {
		constructor(title, items = []) {
			this.workspace_title = title.toLowerCase();
			this.sidebar_title = title;
			this.workspace_sidebar_items = items;
			this.$items_container = [{ contains: element => element.in_menu }];
			this.standard_item = { wrapper: [{ isConnected: true, in_menu: false }] };
			this.items = [this.standard_item];
			this.editor = {
				edit_mode: false,
				start: () => {
					this.editor.edit_mode = true;
					this.editor.new_sidebar_items = [...this.workspace_sidebar_items];
				},
				stop: () => { this.editor.edit_mode = false; },
			};
		}
		prepare() {}
		set_active_workspace_item() {}
		create_sidebar(items) {
			for (const item of this.items) {
				if (item.wrapper[0].in_menu) item.wrapper[0].isConnected = false;
			}
			this.items.push(...items.map(item => ({ item, wrapper: [{ isConnected: true, in_menu: true }] })));
			this.rendered = items;
		}
		make_sidebar() { this.create_sidebar(this.workspace_sidebar_items); }
	}
	class TypeLink { make() {} }
	const frappe = { boot, ui: { Sidebar, sidebar_item: { TypeLink } } };
	runInNewContext(source, {
		window: { frappe, setTimeout() {} },
		frappe, queueMicrotask, document: {},
		$: () => ({ length: 0, attr() { return this; }, find() { return this; } }),
		MutationObserver: class { observe() {} },
	});
	return { Sidebar, TypeLink, boot };
}

test("a collapsed sidebar can open a fixed section without making it collapsible", () => {
	const { TypeLink } = setup();
	const fixed = new TypeLink();
	fixed.item = Object.freeze({ type: "Section Break", collapsible: 0 });
	fixed.make();
	assert.equal(fixed.$drop_icon.attr("data-state", "opened").find("use").attr("href", "#icon-chevron-down").length, 0);
	const normal = new TypeLink();
	normal.item = { type: "Section Break", collapsible: 1 };
	normal.make();
	assert.equal(normal.$drop_icon, undefined);
});

test("Master Data adds one group and merges an existing group without editing it", () => {
	const { Sidebar, boot } = setup();
	const filtered = { ...user, filters: '{"enabled": 1}' };
	const items = [{ type: "Section Break", label: "用户与角色", nested_items: [user, filtered] }];
	const sidebar = new Sidebar("基础资料", items);
	sidebar.prepare();
	sidebar.make_sidebar();
	assert.equal(sidebar.rendered.length, 1);
	assert.deepEqual(Array.from(sidebar.rendered[0].nested_items, (item) => item.link_to), ["User", "User", "Role"]);
	assert.equal(sidebar.rendered[0].nested_items[0], filtered);
	assert.equal(items[0].nested_items.length, 2);

	boot.aki_user_role_sidebar.links = [role];
	const empty_sidebar = new Sidebar("基础资料");
	empty_sidebar.prepare();
	empty_sidebar.make_sidebar();
	assert.deepEqual(Array.from(empty_sidebar.rendered[0].nested_items, (item) => item.link_to), ["Role"]);
	empty_sidebar.editor.start();
	assert.equal(empty_sidebar.rendered.length, 0);
	assert.equal(empty_sidebar.editor.new_sidebar_items.length, 0);
});

test("legacy shortcuts are rendered and saved from original rows in edit mode", async () => {
	const { Sidebar } = setup();
	const audit = { ...user, link_to: "Activity Log" };
	const items = [user, { type: "Section Break", nested_items: [audit, role] }];
	const sidebar = new Sidebar("Users", items);
	sidebar.prepare();
	sidebar.make_sidebar();
	assert.equal(sidebar.rendered.length, 1);
	assert.equal(sidebar.rendered[0].nested_items.length, 1);
	assert.equal(sidebar.rendered[0].nested_items[0], audit);

	sidebar.editor.start();
	assert.equal(sidebar.rendered, items);
	assert.equal(sidebar.editor.new_sidebar_items[1].nested_items.length, 2);
	sidebar.editor.stop();
	await Promise.resolve();
	assert.equal(sidebar.rendered.length, 1);
	assert.equal(items.length, 2);
	assert.equal(items[1].nested_items.length, 2);
});

test("entering and leaving the editor registers only current menu objects", async () => {
	const { Sidebar } = setup();
	const group = { type: "Section Break", label: "往来与人员", nested_items: [{ ...user, link_to: "Customer" }] };
	const sidebar = new Sidebar("基础资料", [group]);
	sidebar.prepare();
	sidebar.make_sidebar();
	const previous = sidebar.items.find(item => item.item === group);
	sidebar.editor.start();
	const editable = sidebar.items.find(item => item.item === group);
	assert.notEqual(editable, previous);
	assert.equal(editable.wrapper[0].isConnected, true);
	assert.equal(sidebar.items[0], sidebar.standard_item);
	assert.equal(sidebar.editor.new_sidebar_items[0], group);

	sidebar.editor.stop();
	await Promise.resolve();
	assert.notEqual(sidebar.items.find(item => item.item === group), editable);
	assert.equal(sidebar.items.length, 3);
});

test("rendering and routes agree after a workspace refresh replaces the sidebar rows", () => {
	const { Sidebar, boot } = setup();
	const filtered = { ...user, filters: '{"enabled": 1}' };
	const tab = { ...role, navigate_to_tab: "Details" };
	const previous = boot.workspace_sidebar_item;
	boot.workspace_sidebar_item = {
		...previous,
		users: { label: "Users", items: [{ ...user, route_options: "{}" }, { ...role }, filtered, tab] },
		organization: { label: "Organization", items: [user, { ...user, route: "/desk/custom-user" }] },
	};
	const sidebar = new Sidebar("Users", boot.workspace_sidebar_item.users.items);
	sidebar.prepare();
	sidebar.make_sidebar();
	assert.deepEqual(Array.from(sidebar.rendered), [filtered, tab]);

	const view = sidebar.get_sidebar_route_view({ type: "DocType", entity: "User" });
	assert.equal(view.preferred, "基础资料");
	assert.deepEqual(Array.from(view.sidebars.users.items), [filtered, tab]);
	assert.equal(view.sidebars.organization.items[0].route, "/desk/custom-user");
	assert.deepEqual(Array.from(view.sidebars["基础资料"].items), [user, role]);
	assert.equal(boot.workspace_sidebar_item.users.items.length, 4);
	assert.equal(sidebar.get_sidebar_route_view({ type: "Report", entity: "User" }), undefined);

	delete boot.workspace_sidebar_item["基础资料"];
	sidebar.make_sidebar();
	assert.equal(sidebar.rendered, sidebar.workspace_sidebar_items);
	assert.equal(sidebar.get_sidebar_route_view({ type: "DocType", entity: "User" }), undefined);
});
