### Custom Filters

custom filters

### AKI 物料与库存列表

`custom_filters/public/js/item_list.js` 保留物料主档列和物料组树筛选，从默认列及旧列配置中移除 `custom_live_stock_*`、`total_projected_qty`、仓库库存汇总和安全库存列；原字段数据、物料导入和导出能力保留。列表不再预加载库存余额。AKI 站点依据 `frappe.boot.aki_inventory.report` 显示“查看库存”，选中的一个或多个物料会带入实时库存。未配置该策略的站点沿用 Bin 读取权限并跳转原生 Bin。

`public/js/bin_list.js` 在普通列表中将 Bin 展示为“库存明细”，仓库、库位和实际库存分列显示。当 AKI 返回 `aki_inventory.values=false` 时，默认列和旧列配置都排除库存金额及单位成本。服务端字段权限由 `client_akivision/utils/access_policy_setup.py` 维护。按库位记账时，仓库列取 ERPNext 默认总仓下的第一级仓库组或独立的根仓，库位列显示实际入账位置。直接按仓库记账时，库位列显示横线。仅有库位读取权限时，仓库列显示横线，库位列仍显示库位。按仓库列排序时，`custom_filters/warehouse.py` 根据可见仓库名称排序后分页。公司通过顶部筛选选择。列设置同步隐藏公司列，打开设置时忽略旧配置中的公司项。报告视图保留原生列模型和筛选。查询沿用原生公司和仓库权限。切换公司、清除筛选或从物料重新进入时同步清理仓库输入和旧的异步请求，手动修改仓库筛选也会同步输入框。结果区支持横向滚动。仓库组过滤继续使用 `custom_filters/warehouse.py:get_leaf_warehouses`，该方法先检查根仓库读取权限，再按公司和用户权限查询下级叶仓库。

仓库列使用具备读取权限的仓库业务名称 `Warehouse.warehouse_name` 显示和排序。未选定单一公司时，仓库列同时显示仓库编号以区分同名仓库。仓库候选同时应用库存明细和仓库档案的用户权限，完整编号和名称优先于部分匹配，最终按仓库编号查询库存。

库存明细按同一物料、同一入账位置计算“库存总数”和“预计可用库存”。库存总数等于实际库存加在途数量，预计可用库存等于库存总数减去销售预留数量（Bin 的 `reserved_qty`）。预计可用库存为负数时，负数的绝对值表示预计缺口。在途数量取自已提交采购和委外订单的待收货余额。

新增操作和标题使用英文翻译键，中文、西班牙语维护于 `translations/zh.csv`、`translations/es.csv`。库存入口及历史快照字段的安装/迁移配置由 AKI 的 `client_akivision` 维护。

### 供应商报价与采购单价

`custom_filters/item_supplier_pricing.py` 保存物料供应商报价版本并同步定价规则。`custom_filters/quote_pricing.py` 在供应商报价单提交时发布价格。同步失败会撤回本次发布的价格变动，报价单保留同步失败状态。阶梯规则按公司、供应商、币种、物料、计价单位及自动生成来源匹配。报价对比按可读的历史单据和传入的公司筛选，见 `custom_filters/supplier_quotation_price_check.py`。

启用 `company_scoped_supplier_prices` 的 AKI 站点在单公司和多公司下统一用采购 Pricing Rule 发布固定价和阶梯价。固定价的起订量为零。两种来源的自动规则同时适用时，最近发布的一方优先。单公司站点仅当采购价目表启用且币种一致时才另外同步固定价到供应商专属 Item Price。其他币种的报价保留原币种，不按价目表币种直接套用数值。

取消供应商报价单时仅撤销其关联价格。回退限于受影响的物料和计价单位，在同公司、供应商、币种和价目表中查找仍有效且未同步失败的报价。AKI 还会比较报价单的最后修改时间与物料供应商价格版本的创建时间，恢复两者中较新的有效价。采购订单手工议价仅在本单生效。岗位和临时金额保护规则见 `client_akivision/README.md` 的「采购单价录入」。

### 侧栏刷新恢复

`public/js/desk_tabs.js` 支持应用在 Desk 启动前注册 `window.custom_filters_open_desk_home()`。注册后，关闭最后一个标签时由应用打开首页，标签栏按实际路由建标签。首页回调需触发路由更新，当前页已经是首页时也需触发。未注册的站点沿用原来的桌面标签。

应用可以在 Desk 启动前注册两个可选回调。`window.custom_filters_is_desk_home(route)` 识别唯一剩下的个人首页，隐藏关闭按钮并禁用对应关闭操作。`window.custom_filters_resolve_desk_tab_route(route)` 根据现有访问规则返回可用路由数组，明确不可用时返回 `null`。检查时不跳转、不读取或修改筛选条件。标签组件只负责选择可用页面，服务端仍执行原有权限校验。

标签按站点和账号保存，启动时优先读取 `frappe.boot.user.name`。恢复时先迁移旧版自动固定标记，再移除已失效的页面及已注册应用首页时的旧 `desktop` 标签。相同页面按路由合并，保留手动固定状态，不合并同名单据或不同视图。未保存的新表单只在当前会话保留，保存后按 Frappe 的改名记录更新标签。关闭时立即保存剩余标签，按最终路由选中页面。回归入口为 `node --test custom_filters/public/js/tests/desk_tabs_home.test.js`。

连续关闭时，后续操作等待路由解析完成。浏览器地址已经变化时，单据类型仍可能在加载。若当前表单的 `frappe.desk.form.load.getdoc` 明确返回 403 权限拒绝，系统移除对应标签和浏览器里保存的标签记录，在用户关闭原生提示后转到相邻标签或首页。过期响应、会话失效、网络错误和仍有未保存修改的表单不会触发此清理。识别新单优先使用模型的 `__islocal` 标记，已保存的 `new-` 开头编号可正常保留。

`public/js/sidebar_navigation.js` 通过 App 资源扩展原生 Sidebar 的选择与记忆方法，按站点、用户及内部路由类型/名称记录最近使用的侧栏；物料的列表、表单和报告视图共用稳定的 DocType 标识，不以翻译后的菜单文字作为键。刷新时仅恢复当前 boot 中仍然可见、且包含该路由入口的侧栏，保留当前模块内的连续导航及用户主动切换模块的行为；库存/采购物料列表 URL 的 `item_view` 参数也参与入口匹配，详情表单继承该物料最近使用的模块。

已适配路由不再读取旧版 `sidebar_item_map`：旧记录没有账号和站点归属，无法可靠迁入当前用户的偏好；旧数据保持原样，新记忆只从当前站点、当前用户的独立键读取。没有有效偏好时，按原生规则先按 App 过滤候选，再回退到当前模块；过滤后的候选为空时不选用其他 App 的入口。损坏或不可用的浏览器存储不会阻止导航。记录最多保留 128 条，不新增业务权限、数据库字段或 Frappe 核心补丁。脚本由 `hooks.py:app_include_js` 在导航栏资源前加载；回归入口为 `node custom_filters/public/js/tests/sidebar_navigation.test.js`。

使用 `data-frappe-embedded-desk` 标记的同源内嵌 Desk 保留表单操作，外层 Desk 负责持久化工作标签和最近使用的侧栏。

定制侧栏可以通过 `Sidebar.get_sidebar_route_view(identity)` 返回当前路由的可见侧栏和默认入口。侧栏定位与记忆共用这份视图，现有模块内的导航和有效的用户偏好优先。AKI 用它把用户和角色入口定位到基础资料。

### 左侧图标文件夹

`public/js/right_sidebar.js` 使用当前用户可见的桌面图标和子入口。悬停或点击会计等文件夹均可展开菜单，鼠标点击时在菜单顶部显示悬停提示。菜单超出窗口可在内部滚动。应用图标的配置首页与可见的子工作区匹配时，鼠标点击图标直接进入首页，菜单内也会展示该首页入口，例如 DLP 的「构建首页」。

使用键盘打开菜单时焦点进入首个子项。按 Tab 或 Shift+Tab 会收起菜单并继续图标栏的焦点顺序，按 Esc 返回触发菜单的图标。焦点位于菜单内时，鼠标离开仍可继续使用键盘。

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch main
bench install-app custom_filters
```

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/custom_filters
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier
- pyupgrade
### CI

This app can use GitHub Actions for CI. The following workflows are configured:

- CI: Installs this app and runs unit tests on every push to `develop` branch.
- Linters: Runs [Frappe Semgrep Rules](https://github.com/frappe/semgrep-rules) and [pip-audit](https://pypi.org/project/pip-audit/) on every pull request.


### License

mit
