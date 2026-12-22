### Client Akivision

akivision

### Desk 列表分页

物料表、销售产品表、客户和各类单据列表，以及文件管理、报表构建器、图片、收件箱、地图和甘特图共用 [分页器](client_akivision/public/js/list_pagination.js)。每页可选 20、100、500 条，所选条数保存在当前用户的视图设置中。采购物料表、项目节点超时表和业务表单总表也使用这个分页栏，在当前浏览器按用户和页面记住条数。筛选或排序从第一页开始，翻页后勾选只作用于当前页。

列表按当前筛选和用户权限取数。超过 1,000 条时先显示“1,000+”，点击“查看总数”可取得精确页数。禁用计数的单据类型只显示当前范围，仍可翻页。窄屏点击当前页码即可跳页。

文件管理在当前文件夹内翻页。图片视图在附件加载后一起切换卡片、勾选状态和预览。后台任务和请求记录器先对筛选结果排序，再取当前页。树形结构按节点展开，日历按日期切换，看板按列组织卡片。

报表构建器按展开后的明细行或分组计数。勾选后，导出文件只包含选中的明细组合或分组汇总。未勾选时，可导出当前页或全部匹配行。BOM 报表的三种导出方式均保留页面加载时确定的代表版本。业务表单总表的 CSV 导出包含当前筛选和权限范围内的全部记录。

### 物料主档与库存查询

物料列表用于维护编码、名称、物料组、产品分类、版本和单位等主档。`custom_filters/public/js/item_list.js` 从默认列和旧列配置中移除库存快照、主档预计数量和仓库汇总列。物料列表选中一项或多项后点击“查看库存”，或在已保存的库存物料表单中点击同名按钮，均打开按物料筛选的实时库存。没有报表入口时不显示按钮。销售订单仍可在单内查看授权仓库库存。

基础资料的“产品表”复用原生物料列表，默认显示有权查看的全部启用成品，可切换为可销售成品。主数据岗可以编辑尚未开放销售的成品，保存时保留原销售标记。未取得仓库及库存明细读取权限时，产品详情省略库存数量。从产品表新增时固定使用“成品”物料组。编辑时物料组只读，服务端也会拒绝改组，请在物料表调整分类。翻页、计数、选中导出和筛选结果导出均按此范围处理。原生导出中的“全部记录”和“5 条记录”也采用产品表范围。实现见 `client_akivision/client_akivision/page/sales_products/sales_products.js`、`client_akivision/utils/item_categories.py` 和 `client_akivision/utils/item_product_identity.py`。

库存模块根据当前账号展示入口。`utils/inventory_navigation.py` 在原生模块和权限过滤后处理桌面、侧栏及搜索。普通岗位只保留有权打开的“实时库存”，生产、品质、销售等业务仍在各自模块和关联单据办理。纯只读账号只保留对应的查询入口。仓管（Stock User 或 Stock Manager）和全权限账号保留已授权的库存操作与“库存明细”。`public/js/inventory_navigation.js` 将普通岗位的旧库存首页和 Bin 列表链接转到实时库存，保留精确的物料筛选。原生单据权限继续生效。

“库存明细”使用原生 Bin 逐物料、逐库位显示余额、预留和在途数量。“实时库存”由 `client_akivision/report/realtime_inventory/realtime_inventory.py` 先核验公司、可读物料及仓库范围，再使用 ERPNext Stock Balance 查询已授权叶仓的期初、收发和期末数量。仓库与库位分列，按采购明细的入库位置统计在途。不筛选仓库时，未定仓待购和在途按物料另列一次，待购仅在查询当天时显示。报表不创建库存或总账记录。

`utils/access_policy.py:can_view_inventory_value` 只允许 Administrator 或同时具有 AKI Business Administrator 和 AKI Cost Viewer 的账号查看单位成本及库存金额。此规则独立于负责范围开关，适用于实时库存、导出和 `api/sales_product_item_details.py` 的库存估值及物料详情接口。普通用户的报表和导出均不含这两列。报表只合计可相加的数量和金额，单位成本合计留空。为兼容 Frappe 的导出合计，`valuation_rate` 使用 Data 列元数据并保留数值，页面按货币显示。启用临时金额保护时，`utils/amount_guard.py` 按原始列顺序同步筛选明细、合计和表头。

安装及迁移时，`utils/access_policy_setup.py:ensure_inventory_access` 为 Bin 的两个估值字段保留独立权限级别。优先复用无冲突的现有级别，否则从第 9 级向下选择空闲级别，保留站点已有的其他授权。如果没有空闲级别，安装或迁移会提示管理员处理冲突。存量用户在迁移时同步派生角色 AKI Inventory Value Reader，保存用户时根据实际岗位自动增减。停用、删除或改名任一来源角色时同步撤销派生授权。异常残留的派生角色无法单独读取 Bin 数据。

`utils/stock_sidebar.py` 与 `utils/report_sidebar.py` 在迁移时保持上述标准入口置顶；`utils/workspace_sidebar.py` 在 boot 中重排当前用户已经获授权的库存链接，不增加报表或单据权限。标准入口不携带 `filters`、`route_options` 或 `tab`；带这些参数的自定义库存/实时库存入口保留名称和范围，迁移去重时区分不同路由，不会替代标准入口。`public/js/sidebar_icons.js` 在实际渲染时翻译标准入口，侧栏编辑模式不重命名。基础资料中的标准 Bin 入口显示为“库存明细”，保留原 DocType 名和路由。历史 `custom_live_stock_*` 字段继续保存 Excel 快照和支持原导入映射，默认不进入物料列表；快照数量标签改为 `Inventory Snapshot Quantity`，避免被当作当前库存。

本功能不新增业务表或字段。升级时同步 `client_akivision`、`custom_filters`、`erpnext` 三个 App，执行常规站点迁移与前端资源构建，重启服务并刷新桌面缓存后核对岗位。中文资源位于 `translations/zh.csv`，英文采用源文案。列表相关西班牙语沿用 `custom_filters/translations/es.csv`。

### 手工出入库与期初库存

库存侧栏的「出入库单」打开原生 `Stock Entry`。临时收货等场景可以选择「入库 → 其他入库」，填写入库来源说明、物料、数量和目标库位。明细可以使用表头的默认目标仓。来源说明保存到原生备注，其他入库在提交时记入库存。启用公司待检规则时，收货先进入待检仓，质检完成后从质检单打开并提交放行调拨单。类型和原因由 `utils/stock_entry_types.py` 校验，待检和放行由 `utils/quality_release.py` 校验。

侧栏的「期初库存与调整」打开原生 `Stock Reconciliation`。首次录入库存余额时选择「期初库存」，日常盘点差异使用库存调整。两个入口使用原生单据操作权限。对启用自动履约的公司，库存调整增加可用库位库存后，`utils/automatic_delivery.py` 在事务提交后触发缺货订单重算。

### Desk 页面宽度

`client_akivision/public/css/desk_layout.css` 通过 `hooks.py:app_include_css` 加载，统一将 Desk 页面容器的 `--page-max-width` 设为 `100%`，让表单正文、工作区和树形页面使用侧栏之间的可用空间。布局容器允许收缩，列表、报表和子表继续使用 Frappe 自带的内部滚动；DataTable 滚动视口使用全宽规则覆盖固定布局写入的内联像素宽度，同时适应窗口放大、缩小和侧栏变化，列宽及表头/汇总行滚动仍由原生组件控制。

项目基础信息、项目文件和质检页的宽度上限复用该变量，避免重新限制为固定像素；BOM 专用样式仅维护结构表和操作区。新增页面应复用全局布局变量，需要宽表时使用局部滚动容器，不再给表单正文设置固定的像素上限。

规则限定在 `.content.page-container` 内，登录页、独立打印页及挂在 body 下的弹窗继续使用各自尺寸。此改动仅涉及样式和资源引用，不改变字段、数据、权限或单据流程。

标准表单的右侧信息栏由 `client_akivision/public/js/form_layout.js` 管理。每次打开另一张单据默认收起，点右上角「展开单据信息栏」可查看分配、附件、标签和共享等原生功能。同一单据切换页签或保存刷新保留展开状态。手机沿用原生浮层。新建单据及原本没有信息栏的表单不显示切换按钮。角色勾选区、左侧导航和列表筛选栏保持原来的交互。

完整表单、展开的明细行及快速新建窗口共用字段说明图标。悬停或键盘聚焦可查看，点击固定，再点图标、点空白处或按 Esc 关闭。悬停后按 Esc 会保留原输入焦点。滚动使图标离开可视区域时，提示自动关闭。

普通说明应配置在字段的 `description`，独立的 HTML 说明可参考 `public/js/customer_quick_entry.js` 的 `.aki-field-note`。校验反馈、密码强度和分区说明继续直接显示。页面样式应避免整块隐藏 `.help-box` 或 `.grid-description`。Frappe 会复用这些元素显示校验消息，将说明标记为 `role="alert"` 或设置 `aria-live="assertive"` 时，即使文字不变也会直接显示。

`public/js/list_horizontal_scroll.js` 使用 ResizeObserver 同步报表固定滚动条的位置、显示状态、可滚动范围和当前偏移；表格移除后取消观察并移除对应滚动条。`public/css/data_import.css` 为列表及报表滚动条复用 16px 高度和横向滚动样式。

浏览器回归入口为 `docs/playwright_desk_layout.mjs`，通过环境变量 `ERP_SITE_URL`、`ERP_USER`、`ERP_PASSWORD` 提供测试站点登录信息；可用 `PLAYWRIGHT_MODULE`、`CHROMIUM_EXECUTABLE_PATH` 选择已有工具，`ERP_LAYOUT_RESULT_PATH` 指定结果文件。脚本仅创建浏览器内存中的 45 行表格，覆盖双向缩放、侧栏切换、滚动条显隐、末列可达、表头/汇总行对齐和移除清理，不创建或保存业务单据。

`docs/playwright_form_layout.mjs` 复用上述登录和浏览器环境变量。另用 `ERP_LAYOUT_USER`、`ERP_LAYOUT_SECOND_USER`、`ERP_LAYOUT_CUSTOMER`、`ERP_LAYOUT_ORDER` 指定两个不同的测试用户、一条测试客户和一张带明细的测试销售订单。请使用能打开这些资料和新建销售订单、物料库存汇总清点单、出入库单、生产工单、物料需求的测试账号。测试在浏览器内临时设置字段说明和警告，不保存业务记录。

### 销售订单成交价

销售侧隐藏物料价格入口、物料价格卡片及产品表的固定定价控件。销售主页的卡片由 `utils/inventory_navigation.py:get_desktop_page` 在原生权限判断后筛选。保留已有价目数据和采购取价。通过本 App 的 `manual_sales_order_pricing` 钩子启用订单明细定价。ERPNext 的 `stock/get_item_details.py`、`utilities/transaction_base.py` 和 `public/js/controllers/transaction.js` 在选择物料、切换批次或价目表及保存时跳过订单自动取价和价格回写。修改汇率仍会重算本币金额和税费。未安装本 App 的站点保持原取价流程。

销售订单转送货单或销售发票时，`utils/sales_order_fields.py:keep_target_pricing_policy` 保留目标单据自己的“忽略定价规则”设置。关联订单的行沿用成交价，独立行根据目标单据设置参与明细定价。ERPNext 的 `accounts/doctype/pricing_rule/` 和交易表单同时保护订单行，其他行触发的折扣、赠品或延迟返回的价格不能改写订单行。整单自动促销会分摊到所有行，因此含订单行的送货单和销售发票跳过整单自动促销。

`public/js/sales_order_pricing.js` 在桌面复制订单时清除旧成交价、折扣和报价关联，修订保留原条款。可手填含税单价或明确采用报价。草稿允许空价，桌面提交时列出空价和零价行，确认后可按零元提交。启用临时金额保护或订单待核价时，仍由核价流程校验价格和赠品。导入及接口继续使用明确传入的单价。此改动不修改历史订单，不放宽同一订单重复物料的校验。

### 销售订单客户订单号

`utils/sales_order_fields.py:ensure_sales_order_layout` 在迁移时将原生 `Sales Order.po_no` 放回“详细信息”的客户信息表头，兼容旧 Excel 布局中该字段被排到“更多信息”的情况。`public/js/sales_order_delivery.js` 在表头网格中把现有控件排在客户旁边，并同步原生页签、区块及导航顺序，移除旧区块中的控件引用，保证 Tab、反向 Tab 和字段定位仍能找到表头输入框。旧元数据下也复用同一控件；重复刷新不复制字段，沿用原标签、权限、只读规则和历史值，无新增数据库字段。

回归入口为 `client_akivision/utils/test_sales_order_layout.py`，应在隔离 QA 站点运行，覆盖旧布局修复、字段属性与历史值保留及重复执行不改写布局。

通过销售侧栏的“新增销售订单”进入独立录入页。它复用原生订单表单及保存校验，保存草稿后留在录入页并准备下一单，仅沿用公司。销售订单列表右上角的“操作”在勾选订单后启用。使用说明与代码入口见 [销售订单独立录入页](docs/销售订单独立录入页.md)。

浏览器回归入口为 `docs/playwright_sales_order_header.mjs`，使用 `ERP_SITE_URL`、`ERP_USER`、`ERP_PASSWORD` 登录，或通过 `ERP_SESSION_ID` 提供临时测试会话；工具路径选择与 Desk 布局脚本相同，`ERP_HEADER_RESULT_PATH` 可指定结果文件。脚本分别用当前元数据和浏览器内存中的旧元数据初始化新表单，覆盖原生布局归属、正反向 Tab、字段定位、键盘输入、粘贴和重复刷新，不保存单据或修改站点元数据。

### 销售送货单号

销售送货单在提交时按送货日期取 `AKIYYYYMMDDNNN` 格式的流水号。自动创建、手工制单和 Excel 导入共用该规则。草稿阶段不占流水，旧计数按已有已签发单据接续。已有原单号直接沿用，Excel 源表没有原号时在提交环节取号。号码写入「送货单号」字段 `custom_excel_delivery_no`。原生复制与退货映射不带入发货单号，退货使用退货单自身编号。标准打印与两张原生送货打印模板显示同一业务号码，ERP 内部编号用于单据链接。 [送货编号和打印](client_akivision/utils/delivery_note_number.py)

销售送货单列表统一展示「送货单号」和「客户订单号」。可点击送货单号打开对应单据，也可从同一列查看已核对关联的归档明细。客户订单号按每条送货明细链接到对应的销售订单。 [送货列表](client_akivision/public/js/unified_sales_order_list.js)

### 新增用户

`utils/user_form.py:ensure_schema` 在安装及迁移时通过原生 Property Setter 关闭 User 的快速新增，新增操作直接进入完整表单；不修改 Frappe 核心代码。`public/js/user_form.js` 只为具备 User 权限级别 1 写权限的管理人员，在未保存的新用户上初始化原生 RoleEditor。用户可在「角色与权限」选择具体角色并随首次保存写入，选择角色模板后沿用原生锁定及同步规则；已有账号的编辑流程保持原样。

系统用户的 ModuleEditor 独立于 RoleEditor 初始化。未保存的新用户通过只读接口 `utils/user_form.py:get_module_options` 加载原生 User onload 和扩展钩子的模块列表。接口校验 User 创建权限及权限级别 1 写权限。已有用户复用 `__onload.all_modules`。保存后，模块选择写入原生 `block_modules`。指定「模块集合」时使用该集合，清空后按当前「模块选择方式」处理。重复刷新复用同一编辑器，加载过程中隐藏模块区并锁定旧控件。异步响应会校验当前文档，避免把上一账号的选择带到新表单。

回归入口 `docs/playwright_user_editors.mjs` 默认只读，使用 `ERP_SITE_URL`、`ERP_USER`、`ERP_PASSWORD` 登录，验证保存前模块选项、跨用户切换、重复刷新及慢请求期间的状态隔离。`ERP_TEST_ROLE_PROFILE` 可指定岗位模板，验证自动勾选及切换手工后的批量按钮。仅在隔离 QA 站点设置 `ERP_QA_CREATE_USER=1` 时测试首次保存及重载，`ERP_QA_MODULE_PROFILE` 指定预先准备的模块模板（禁用 Stock）以测试模板清空、锁定及跨用户切换。测试账号使用 `example.test` 邮箱并关闭欢迎邮件。工具路径和结果输出分别使用 `PLAYWRIGHT_MODULE`、`CHROMIUM_EXECUTABLE_PATH` 和 `ERP_USER_EDITORS_RESULT_PATH`。

角色控制操作授权，角色配置文件用于复用岗位模板，模块配置控制入口显示；三者用途不同。两个销售订单财务角色的中文资源由 China Finance App 维护：`Sales Order Finance Editor` 显示为「销售订单财务编辑员」，`Sales Order Finance Reader` 显示为「销售订单财务查看员」。英文内部标识保留，财务核算的读写规则及销售订单自身的访问校验仍由原有服务执行。

### 登录首页与切换岗位

系统用户登录后访问空白入口 `/desk` 时，`utils/job_home.py:extend_bootinfo` 按当前账号的角色、岗位配置文件、允许模块、实际侧栏入口和页面或单据权限计算去向。只有能访问运营指标看板及其汇总接口的管理员，或具备完整业务管理和成本权限且能访问看板的账号，才直达经营总览。财务和总经理使用现有完整权限模板时符合条件。岗位选择只改变首页，不授予权限。

| 普通岗位 | 默认页面 |
| --- | --- |
| 业务、销售主管 | 销售订单 · 待处理 |
| 采购、生产、品质 | 分别进入采购申请、生产工单、质检单的「待我处理」 |
| 仓管 | 库存明细 |
| 仅库存只读且报表可用 | 实时库存 |
| 工程、主数据 | 分别进入项目工作台、物料表 |

相同入口合并。没有待处理任务时可切换到「全部单据」。缺少任务视图权限时打开原列表，没有可用岗位时保留全部模块页。通知、收藏的单据、恢复的会话和内嵌页面保留原去向。登录视图只在首次进入和明确切换岗位时启用，见 `public/js/job_home.js` 和 `public/js/unified_sales_order_list.js`。

从岗位待办打开单据再返回时，`public/js/fulfilment_list.js` 按原公司、搜索词和页码重新查询。若链接或 Desk 路由明确指定了筛选条件，即使复用当前列表，也优先显示「全部单据」，由原生列表应用筛选。

有多个可用入口时，管理员可在「用户 → 角色与权限 → 默认登录岗位」指定该用户已有的岗位。字段 `User.custom_aki_default_job_profile` 由 `utils/user_form.py:ensure_schema` 在安装或迁移时创建，沿用 User 权限级别 1。移除对应岗位时清空失效指定。未指定时首次登录显示岗位选择，之后按账号记住上一次主动选择。点击左上角 AKI 标志可回到「全部模块」并切换岗位。

POST 方法 `client_akivision.utils.job_home.choose_job` 只接受当前会话可选的岗位标识 `profile`，在未指定默认岗位时写入本人默认值 `aki_last_job_profile`。普通菜单访问不会改写偏好。返回值的顶层字段指向本次选择的页面，`home.target`、`home.pinned`、`home.jobs` 分别表示当前登录默认页、管理员是否指定以及可选岗位。每次切换后按服务端结果更新「登录默认」标识。

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch main
bench install-app client_akivision
```

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/client_akivision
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

### 本地采购与发料（2026-11-30）

在 **AKI Setting → 自动履约设置** 中按公司维护「自动生成采购收货与质检草稿」。新公司配齐待检仓、不合格仓及具备公司范围采购来源读取、仓库读取和草稿创建权限的履约服务用户后，默认启用此功能。启用 AKI 负责范围规则时，服务用户需能处理该公司不同采购员的单据。订单有关联供应商地址时，生成草稿的履约服务用户和确认实收的仓管都须能读取该地址。若提示地址权限不足，可按需只读共享对应地址，再从原订单重试生成或在原草稿确认收货。系统不会自动扩大权限。

- 启用自动收货和待检流程后，新提交的普通采购订单按库存物料行生成一张待检收货草稿，跳过供应商直送行。采购员在订单查看已收百分比和关联收货单，仓管在 **采购 → 采购收货** 打开待办。草稿按尚未收货数量预填，仓管核对到货日期、送货单号和实收数量，移除本批未到货的行，保存并提交。分批到货时系统按原订单明细的剩余数量准备下一张草稿。
- 订单同时采购实物和服务时，自动草稿只收实物。对尚未验收的非库存项目，有采购收货创建权限的人员从 **采购订单 → 创建 → 验收服务项目** 核对数量后提交。服务验收计入订单收货进度，不产生库存流水。
- 采购更新订单明细或仓管撤销收货后，后台按订单行重算待收量，优先更新原草稿。保留仓管已填写的实收量和本批移除的行。订单减量导致实收超出余量时，仓管须在原草稿重新核对。提交按最新订单价格计算，不改写已入账收货。
- 同一公司、同一供应商的非空送货单号，在同一采购订单明细行只能提交一次收货，手工补收和自动草稿均适用。不同订单行可共用一张送货单。退货单和已取消的收货单不计入重复检查。
- 直收待办和红点要求仓管能读取来源订单及单据关联的供应商地址，并有采购收货提交权限。仅缺少地址读取权限时，草稿显示在 **采购收货 → 异常**，打开可查看原因。权限恢复后刷新即可继续办理，未读状态按个人保留。
- 首次提交时，采购订单的 `custom_aki_direct_purchase_receipt` 记录本单收货流程。公司原有的同名开关已停用。关闭自动收货后，新订单按需手工创建采购收货单。已采用直收的订单和已生成的历史通知收货草稿继续按原流程处理。历史通知未收完时，从订单打开会沿用对应通知和已有草稿，禁止对同一行另行收货。多张通知待收时，请从对应通知办理。
- 关闭待检流程前须办完待收的直收订单、未收完的通知及待检收货，完成质检并将合格品上架、不合格品隔离。已取消或已关闭订单留下的未过账草稿不会阻止关闭。已入待检仓的数量要等到实际放行或退回供应商，订单收齐或关闭后仍会检查。自动流程未办完时，履约服务用户须有仓管角色及采购收货创建、编辑权限。
- 收料通知单已停止新增，不再显示日常采购菜单、履约任务或未读红点。有读取权限的用户从 **采购订单列表 → 更多 → 历史收料通知单** 核对或办完旧单，原收货、质检及退货关联保留。系统不会批量转换历史订单。对未收货且没有通知、收货、质检记录的旧订单，系统管理员可在核对公司和订单后单独调用 `purchase_receiving_automation.adopt_pending_order(name, company)`，确认生成唯一草稿后再提交事务。
- 草稿不记库存。提交收货后实物进入待检仓，按实收行准备质检，合格品放行至实际库位，不合格品隔离。品质人员点击「开始检验」后带入本人。来源暂停、关闭或取消时，直接收货草稿停止提示和办理。见[采购收货草稿服务](client_akivision/utils/purchase_receiving_automation.py)、[待检与放行](client_akivision/utils/quality_release.py)、[权限范围](client_akivision/utils/access_policy.py)及[回归测试](client_akivision/utils/test_purchase_receiving_automation.py)。

各岗位在原单据列表按「待我处理」「等待上游」「异常」查看本公司有权处理的记录。红点表示未读，打开单据后未完成的业务仍保留在列表。提交、领取、补生成后留在原单，点击有权限的单号才查看后续单据。系统管理员通过 **AKI Setting → 履约异常查询** 按岗位查询异常。见 [列表与表单接口](client_akivision/utils/fulfilment_tasks.py)。

**销售订单 → 备料进度** 显示供应方式、判定依据和关联单据。启用自动备料的公司同步字段后，新提交订单先沿用本条需求的选择，再读取物料指定的供应方式。未指定时，有有效 BOM 且不允许采购的物料按缺口起草工单。五金、镜片、辅材允许采购且无 BOM 时按缺口起草采购申请。成品缺少 BOM 或可同时外购和自制时，由有权限的人员确认。原选方式无效且没有已安排的专用单据时可重新选择。历史订单不补写自动判定标记。见[提交标记](client_akivision/utils/supply_setup.py)、[判定规则](client_akivision/utils/supply_routing.py)和[改选校验](client_akivision/utils/supply_view.py)。

历史订单已在等待人工选择时，暂停恢复、临时不可采购或在途数量暂时覆盖需求都会保留该要求。订单数量或实际缺口变化后，刷新备料进度再确认。关联单据取消后，进度立即扣除失效的安排，等待重算。分批领料时，先核对「本次领料缺口」和「预计补料数量」。后者按整张工单剩余需求扣除可用库存与已安排数量计算。工单恢复后若计划尚未生成，先点击「重新计算备料」，仍需人工选择时再确认供应方式。见[领料缺口](client_akivision/utils/layered_manufacturing.py)和[补料弹窗](client_akivision/public/js/layered_shortage_dialog.js)。

**AKI Setting → 自动履约设置 → 生产与备料** 的「自动生成生产领料及入库草稿」按公司单独启用，默认关闭。启用前同步 [生产草稿字段](client_akivision/utils/production_drafts.py)，启用销售备料、分层组装及待检入库，并核对服务账号的仓库权限和出入库单创建、编辑权限。销售备料工单提交、计划调整或补料放行后，按各原料可用量起草可齐套批次。领料提交后，已领料量扣除已完工量和工艺损耗，再起草完工入库。生产在 **生产 → 生产领料 / 生产入库** 确认实际批次后提交。成品进入待检仓，成品质检与放行草稿由独立开关控制。人工草稿及已编辑的草稿须先处理，系统不会覆盖。

自动制单和提交时都会重算本工单应承担的销售缺口，并保留尚未用完的额外备库量。例如销售 3 件、计划生产 5 件，若现货已交付 2 件，该工单最多再做 3 件，其中 1 件用于交付、2 件用于备库。备库量随入库单逐笔扣减，取消入库只恢复该单使用的额度。分批领料和入库时，原料数量须与本批产量相符，整数单位须满足完整配比。正常领料须转入工单指定的可用车间仓。

采购单的对账状态来源于财务扩展 `china_finance` 的采购跟进单。独立安装时，采购收货和库存统计可正常使用，采购单显示“未对账”。提交关联采购单的发票仍需先启用对账功能并确认对应入库明细。实现见 [采购对账流程](client_akivision/utils/purchase_order_payment_flow.py)。

AKI 运行环境移除 MES 接入后，本 App 承接普通采购及库存辅助：采购申请合并、按同物料库存单位合计数量的阶梯报价、实际到货汇总、本地发料/批量发料、物料具体明细及已发料进度。采购规则继续复用 ERPNext Pricing Rule；现有客户 App 缺料对话框及分层生产入口沿用原实现。

- `utils/material_request_workflow.py`：采购申请映射、本地发料明细校验、缺料查询和批量处理。写入接口 `issue_from_dialog`、`submit_and_issue`、`batch_issue_material_requests` 仅接受 POST；使用原生库存单创建/提交权限、物料需求读取权限和仓库公司范围校验。父单锁和当前读取限制重复/超量发料；不强制允许零估值。批量业务校验失败逐单回滚，数据库死锁/超时完整回滚并抛出。
- `utils/material_issue_status.py`：库存移动提交、取消时，仅对本地发料类型重算物料需求已发数量和状态，独立于任何外部系统开关；普通调拨等原生类型保持 ERPNext 的数量及状态处理。
- `utils/purchase_order_pricing.py`：同物料不同仓库合并数量报价，使用原生采购规则；含仓库、累计等不支持的规则保留原行价并提示。报价数量及查询单价统一按库存单位计算，百分比折扣与其金额表达只应用一次；后端改价后调用原生计算重算金额、税费、大写金额和付款计划。预览校验采购订单写权限及公司、供应商读取权限；实际到货从已提交 Purchase Receipt 读取。
- `utils/local_procurement.py:ensure_schema`、`config/local_procurement_fields.json`：幂等维护 10 个业务扩展字段和本地生产用库存类型，归属 `Client Akivision`。`AKI Material Request Item Detail` 保留旧明细字段 ID，并在退役前复制旧表行及父子关联；重复迁移遇到不一致数据会停止。
- `public/js/material_request_workflow*.js` 和 `purchase_order_pricing.js`：本地发料表单、列表与采购报价提示；对话框辅助通过独立命名空间复用，复用表单脚本时避免重复注册。批量发料忽略本次数量为 0 的明细及整单，只将有效行发往后端；全部跳过时提示且不请求发料。新增标签及消息沿用 Frappe 翻译并补充中文资源。

AKI 两个站点已通过定向 schema 同步和原生 App 卸载移除 MES；`retire_mes_metadata` 为退役时使用的非公开维护入口，删除 9 个专用字段元数据及旧模块限制，物理遗留列按 Frappe 默认机制保留。MES 门户、日志模型、对外接口、回写任务和公司开关均不再参与运行。原生送货单恢复正常控制器，不依赖 CRM。此变更不修改 BOM 成本角色、物料树或 Desk 全局宽度。

回归入口：`utils/test_purchase_order_pricing.py`、`utils/test_material_issue_status.py`、`utils/test_material_request_workflow.py` 共 16 项测试，应在已初始化的 Frappe QA 站点上下文运行；仓库查询测试使用实际权限条件执行只读 SQL，验证公司范围和 Guest 拒绝。`docs/check_local_procurement.py` 需显式设置 `ERP_QA_SITE`（名称含 qa）和 `ERP_QA_WRITE_TEST=1`，使用 AKI QA 的“测试”公司、物料及至少两个仓库验证 17 项业务场景，含普通调拨提交/取消及采购订单折扣、税费、付款计划在保存/重存/提交后的一致性。最终回滚业务写入，并拒绝外部 HTTP 请求。`ERP_QA_RESULT_PATH` 可指定结果文件。

`node docs/check_local_procurement_dialogs.cjs` 在内存中运行实际表单和列表脚本，覆盖批量发料的 7 个场景：跳过零数量行/整单、全零不发请求、超量/缺少来源仓/缺少目标仓拒绝，以及正常多行提交；不创建业务数据。

`docs/playwright_local_procurement.mjs` 只登录、打开未保存表单和空明细弹窗，验证入口与脚本加载，不保存业务单据。登录参数为 `ERP_SITE_URL`、`ERP_USER`、`ERP_PASSWORD`；工具选择沿用 `PLAYWRIGHT_MODULE`、`CHROMIUM_EXECUTABLE_PATH`，结果可通过 `ERP_LOCAL_PROCUREMENT_RESULT_PATH` 输出。

### 销售、质检与生产交接

合同附件、客户订单号、客户送货单模板、型号查询与客户 Excel 表头见[销售订单独立录入页](docs/销售订单独立录入页.md)。目标站点需按常规发布流程同步 DocType、执行迁移、刷新静态资源并使后台任务与调度加载新代码。不要用仅替换前端文件的方式启用。

- **仓库与质检**　收货进待检仓。手工新建质检单默认填写当前用户。系统生成的草稿保留待认领状态，打开、修改数量或保存时均不代填质检员。点“开始检验”认领或填写实际质检员后才能提交。在“不良明细”按物料记录原因、数量和私有凭证。先保存质检单再上传照片。填写明细时，合计必须逐个物料等于不合格量，未填明细保留原有文字流程。见 `utils/inspection_defects.py`、`utils/quality_inspection_layout.py` 和 `public/js/quality_inspection_layout.js`。
- **放行与上架**　提交质检后，自动放行任务在事务提交后优先进入短队列，余量重算和人工重试正常排队。原单自动查询后续草稿。手动重试后最多自动查询 5 次，已有的草稿和旧错误不会提前结束查询。出现新草稿、新错误或需选择库位时立即显示，等待结束仍有相同错误时恢复提示和重试入口。放行草稿仍须仓库核对实际库位并提交。疑似重复时先核对来源单号、明细和本批数量，再刷新查看库存流水。见 `utils/purchase_receiving_automation.py` 和 `public/js/purchase_receiving_drafts.js`。
- **领料与补料**　未见正常领料草稿时，核对需求是否有效、合格品是否已上架、领料仓是否正确及能否齐套。正常领料完成后，在允许额外领料且有剩余额度的工单使用原生“生产补料”，按实物核对额外用料和在制仓。补料、退料草稿不占用正常批次的重试入口。见 `utils/production_drafts.py` 与 `utils/fulfilment_tasks.py`。本次不修改生产设置中的超领比例。
- **到货提醒**　在有效工单点“物料到货提醒”，选择原料及来源库位，填写库存单位下的需求数量。每人、工单、物料及库位各保留一个阈值，可修改或取消。提醒和草稿已读状态独立。提交库存变动后检查该物料，定时任务每 10 分钟复核等待中的记录。按本工单可用量判断，排除待检、不合格、样品仓和其他需求占用。达标后发一次站内通知。工单失效或用户失去范围时停止提醒。删除工单时仅清理该工单的提醒，关联出入库单等业务单据仍按原规则校验。见 `utils/material_watch.py`、`public/js/material_watch.js` 和 `hooks.py`。

回归入口为 `client_akivision/api/test_data_import.py`、`utils/test_access_policy.py`、`utils/test_launch_requirements.py`、`utils/test_purchase_receiving_automation.py`、`utils/test_fulfilment_tasks.py`、`public/js/tests/launch_documents.test.js` 与 `public/js/tests/fulfilment_progress.test.js`。常规测试在隔离站点使用可回滚的业务数据。客户实际打印版式、私有上传和后台积压时的耗时仍需现场验收。

### 基础资料的用户和角色入口

通过「基础资料 → 用户与角色」打开原生用户和角色列表。每项入口要求对应的列表读取权限，个人资料的共享权限可用于查看自己的用户记录。如果「基础资料」可见，用户、构建和组织侧栏中的同路由标准快捷项会收起。若岗位隐藏了「基础资料」，原来可见的快捷项继续提供访问。带筛选或表单标签的链接按各自用途显示，权限和审计可从 DLP Framework 进入。

`utils/workspace_sidebar.py:configure_user_role_sidebar` 基于已通过权限和模块筛选的入口计算展示方式。`public/js/sidebar_icons.js` 用当前侧栏数据生成显示项，工作区更新后继续按同一规则收起重复入口。`custom_filters` 根据这份显示结果定位和记忆侧栏。进入侧栏编辑时使用原有条目，拖拽定位到当前渲染的分组。两个 App 的代码和静态资源更新后，重新加载桌面即可生效。

### AKI 岗位、负责范围与金额权限（2026-12-02）

`AKI Permission Settings`（AKI权限设置）是站点级开关，默认关闭。迁移创建岗位模板和独立能力角色，不按姓名猜测登录账号，也不自动授权客户服务器用户。模块入口、DocType 操作权限、记录负责范围和成本字段权限分别控制；`System Manager` / 原生 Manager 不再构成负责范围或成本的业务豁免。技术 `Administrator` 保留原生维护权限，应单独保管。

| 人员/岗位 | 建议角色配置文件 | 数据与金额边界 |
| --- | --- | --- |
| 吴总 | AKI General Management | 全业务范围，包含 AKI Cost Viewer |
| 史肖文 | AKI Finance | 全业务范围，包含 AKI Cost Viewer |
| 陆小龙、杨玉婷 | AKI Sales Lead | 全部销售订单及金额可读；操作限本人负责客户；其他客户、项目不随之扩大 |
| 文世鹏、李英豪 | AKI Sales | 本人客户和销售单；只看配置的成品物料组及下级组的库存 |
| 杨佳敏及采购岗位 | AKI Purchasing | 采购单/报价/供应商价格按配置范围；可录报价，无库存估值、平均采购成本、BOM/项目成本 |
| 刘世明 | AKI Engineering | 负责项目及相关生产单、库存数量；可执行项目，无成本 |
| 文星 | AKI Production | 本人创建、明确分配或相关项目的生产任务；仅分配仓库的库存数量 |
| 刘恒梅 | AKI Warehouse | 指定仓库的数量与库存业务；无估值金额 |
| 费文辉 | AKI Quality | 本人或明确分配的品质任务，无金额 |
| 后续录入专员 | AKI Master Data | 维护主数据，无默认成本权限 |

业务账号按实际职责分配角色配置文件。`AKI Sales Order Reader` 只授予销售订单读取。`AKI Cost Viewer` 控制成本字段，仍需单据本身的操作权限。采购模板保留原有供应商维护和报价权限。

**物料与产品建档**　给录入员分配「AKI主数据录入岗位」 (`AKI Master Data`)。`utils/access_policy.py:can_maintain_items` 仅允许 `Administrator` 和具有 `AKI Master Data Maintainer` 的账号维护物料，正常保存与导入还需相应单据权限。此规则独立于负责范围及集中新增开关。销售、采购、研发、仓库、财务及总经理等岗位按权限选用已有物料，兼任主数据岗时可以维护。BOM、历史收货、样品等导入发现缺少物料时，普通账号须先联系录入员补档，再重试相关数据。

安装及迁移时，`utils/access_policy_setup.py:ensure_item_maintenance` 移除采购、研发、仓库三个标准模板中的 `AKI Item Creator`，回收能确认由这些岗位带出的旧角色。保留无法确认来源的手工分配和其他模板的授权记录。旧角色本身不再允许建档。上线前后可调用 `utils/access_policy_setup.py:item_maintenance_status` 核对有效维护员数和仍有冲突授权的账号数。没有维护员时由 `Administrator` 保留维护能力，系统记录警告。

**页面与操作**　`utils/inventory_navigation.py` 按当前用户的页面、报表和单据权限过滤桌面、侧栏、工作区卡片和搜索。`public/js/inventory_navigation.js` 将已知的受限旧链接转到岗位首页，没有默认岗位时返回模块页。同一次桌面会话只提示一次，服务端仍会拒绝无权限的请求。项目操作、模板、报价、导出和打印分别检查对应权限。

开启临时金额保护后，列表隐藏普通导入、导出和批量导出入口。单据上单独授权的受控输出仍按原规则办理。常规模式下，`utils/document_export.py` 的明细导出与 `utils/desk_data_export.py` 共用字段读取和筛选权限检查。无权查看的单价、金额列不能导出，也不能用来筛选。明细导出按勾选的单据或当前列表筛选结果处理，先限制本人可导出的范围，再按单据去重。每次最多 500 张，超限提示缩小范围。

`utils/kpi_page_permissions.py` 仅对 `Administrator` 或同时拥有 `AKI Business Administrator` 与 `AKI Cost Viewer` 的账号开放运营指标看板。看板、金额明细和导出还会校验公司范围。项目节点超时表需单独的查看权限和项目读取权限。业务表单总表继续受汇总权限限制。开启临时金额保护时优先执行其限制。

新建系统用户时，在「角色与权限 → 角色配置文件」选择 AKI 岗位，「允许模块」会自动勾选该岗位需要的模块。销售可看到销售、客户关系、库存和项目，采购可看到采购、库存和基础资料。兼岗取并集。撤去一个岗位会收回它独有的角色和模块。撤去最后一个岗位后，自动模式只保留公共模块，管理员可单独勾选仍需保留的角色。没有可使用桌面的角色时，Frappe 会将账号转为网站用户。

复制账号会沿用模块选择方式，换岗后按新选的岗位保存角色和模块。先停用再启用的账号也会应用岗位规则。已有手工模块配置可继续使用，原有账号可在「允许模块 → 模块选择方式」选「按岗位自动选择」并保存。管理员指定的「模块集合」优先，员工不能在个人资料里修改模块集合。自动模式下岗位增加或移除模块后，员工重新加载桌面即可看到变更，明确禁用的侧栏也会隐藏。

岗位角色来源记录在 `Has Role.custom_aki_from_job_profile`。旧账号在撤岗时根据已保存的原岗位角色识别授权来源。已在旧版本中清空岗位、仅剩独立角色的账号需要管理员按实际职责核对。岗位配置与保存逻辑见 `utils/user_form.py`，侧栏过滤见 `utils/custom_module_navigation.py`。列表、单据和金额字段仍按各自的数据权限校验。

启用顺序：

1. 完整备份，核对实际账号和原有角色；在目标站点按正常发布流程迁移。
2. 维护 Customer 的 `custom_responsible_sales_person`，关联 Sales Person → Active Employee → User；不是客户创建人，也不匹配显示姓名。维护 Supplier 的 `custom_responsible_buyer`（User）、Project 负责人/成员及生产任务的原生分配。
3. 为生产、仓库账号建立原生 Warehouse User Permission，可指向虚拟仓/父仓并包含其下级；未分配仓库时不开放库存。公司 User Permission 仍额外生效。
4. 在 AKI权限设置中明确选择成品物料组，不用通用“可销售”标记猜测成品。确认后启用策略。**启用会移除受控单据已有的 DocShare 共享和成本层的旧宽泛授权**，因为当前 Frappe 会在文档钩子拒绝后重新检查共享；改用角色、业务负责人、项目成员及任务分配授权。停用开关不会自动恢复这些授权，请依备份和权限变更记录处理。
5. 当前采购模式选 `Creator`：采购单、报价、价格记录仅创建人；供应商主档按已指定采购人或未指定时的创建人。未来分配供应商后改为 `Supplier`：采购单及历史价格完全跟随供应商现任采购人，原创建人不保留访问权；无负责人则不开放。
6. 如需将客户、供应商、物料组、品牌、单位、仓库、地址和联系人也集中新增，可在分配有效维护员后勾选“集中维护主数据新增”。销售、采购、生产及库存业务单据的新增保持岗位权限。维护员不会自动成为客户或供应商的业务负责人。

普通岗位用 Item 的“供应商价格录入”按钮复用现有规则弹窗及计算引擎，不依赖 Item 主档写权限；仅返回有权访问的供应商及价格版本。主数据新增关闭不影响报价录入。原生库存看板及库存数量接口同样按允许的物料和仓库读取，标量估值响应对无成本权限者返回空值，保存时的服务端估值计算保留。成本保护使用站点字段权限、服务端校验、标准导出过滤、打印与 JSON 响应边界，保留数据库及核算时使用的成本，禁止通过隐藏字段手工写入或通过共享恢复越权。

原生内部记账仅对服务器标记 `ignore_permissions` 的 `GL Entry` / `Payment Ledger Entry` 保留执行能力，不授予操作者读取账务或直接维护凭证的权限；客户端 JSON 中的 `flags` 不作为可信标记。普通岗位保存新建库存单或新增明细时，`access_policy.protect_cost_inputs` 在业务计算前恢复受保护的子表成本及手工定价开关，由原生控制器重新计算；BOM 继续使用既有的定价依据校验。采购物料详情按当前供应商和价格记录权限过滤，供应商转交后，旧负责人不能通过该详情取得历史摘要。标准方法与旧白名单方法均在各自共用的服务入口校验：`sales_product_item_details.get_stock_balance` 对无成本账号仅返回数量，`bom_cost_permissions` 的导出及导入模板同时保护新旧调用地址，不依赖 JSON 输出过滤来保护数组或 CSV。

实时库存的普通岗位视图按公司、允许的仓库及物料先过滤，再统计截止日期的库存数量，逐物料/货位显示，无成本列；完整经营视图保留给全业务且有成本权限的人员。原有全局经营看板、财务报表、跨供应商比价及非标准打印模板需要相应全局/成本权限，普通岗位使用负责范围内的单据列表、标准打印及数量报表。采购自己的单价/金额、允许范围内的销售金额不等同于成本查看权限。

代码入口：`utils/access_policy.py`（范围与写入）、`access_policy_setup.py`（角色/站点字段权限）、`access_policy_output.py`（输出）、`access_policy_pricing.py`（报价录入）、`access_policy_inventory.py`（数量报表）。`hooks.py` 使用原生 deny-only 权限钩子及 API 认证后检查；不修改 Frappe 核心。`project_permissions.ensure_schema` 改用 Custom DocPerm，避免生产关闭 developer_mode 时保存标准 DocType 失败及导出源码。

独立验证站点为 `aki-access-qa.localhost`。回归入口：`bench --site aki-access-qa.localhost execute client_akivision.utils.test_access_policy.run`（保护性限定此 QA 站点；测试数据事务回滚）。覆盖越权读取/写入、主管全单只读、供应商转交、经理角色无豁免、指定仓库、成品范围、成本隔离、标准导出、价格录入与主数据新增收口。补充回归通过原生方法路由、认证后检查和输出钩子验证新旧库存/导出地址，并实际执行后回滚原生总账、付款账、库存单保存/提交和采购订单保存，验证库存与记账可用、采购金额保留、手工成本输入受限及有成本写权限账号与停用策略的兼容性；这些方法路由测试不等同于真实 HTTP 验收。真实 API Token 另核对成本报表/接口/全局看板拒绝及采购价格列表可用。客户服务器账号映射、实际仓库/供应商责任分配和岗位验收需在上线时核对。

2026-12-02 已在本地 `aki.localhost` 定向同步新配置结构与权限元数据、刷新缓存并重载服务，在配置测试账号及负责范围后启用策略；当前采购模式为 `Creator`，集中维护主数据新增关闭。专用 QA 的 33 项回归、12 项既有 BOM 权限测试及 4 个前端场景通过；本地站点另完成 8 个账号的真实登录/Desk 检查、12 个岗位的样例范围核对，以及测试开账库存和借贷平衡校验。保留的 `AKI-TEST-` 样例、数据库备份与运行记录均属于本地测试环境，不随 App 源码提交，也不代表客户服务器已更新或验收。

### 调整期间的临时金额保护

这是可选的站点开关，安装后默认关闭。入口为「AKI权限设置 → AKI 临时金额保护」，也可直接进入 `/desk/aki-temporary-amount-protection`。仅 Administrator 维护名单。站点进入保护期后，管理员查看业务金额也需要逐项授权。

#### 发放账号前

1. 在目标站点核对公司、账号、岗位和可操作的单据。检查「权限核查」中的高权限角色、销售采购权限重叠、授权到期、缺少核价人、公开附件和邮件队列。表中列出角色能力，实际业务还要通过单据、公司、负责范围及字段权限检查。
2. 在临时金额授权表中，每个用户每家公司填一行。展开行设置销售价格、采购价格、成本与估值、财务金额或利润，并按需填写有效期。默认全部不勾选。核价人另勾对应核价权限并保留相应价格查看权限。需要含价输出时再勾「允许含价输出」。先保存名单，确认每家公司有能操作实际单据的复核人。
3. 启用前暂停录单并让用户保存正在编辑的内容。开关和授权改变时系统发布刷新通知。启用后重新登录，用销售、采购、仓库和核价岗位分别核对列表、详情、原单提交和打印。使用测试数据检查业务接口、集成账号及后台任务。未列入允许范围的报表、通用数据接口、批量导入导出、附件下载和打印模板会被限制。实时库存仅输出数量相关列。
4. 清点历史公开文件、外部共享、既有下载和未发送邮件，检查站点外的文件服务和报表。启用前先处理必须送达的邮件，等正在发送的邮件处理完毕。系统无法撤回已发出或正在传送的邮件、已下载文件，也不能拦截由静态服务器直接返回的公开文件。备注、物料名称等自由文本中不要录入价格。库外集成、独立邮件渠道和自定义脚本需另行核对。

#### 保护期间与退出

运营指标看板保留原有岗位和页面权限。启用保护后，Administrator 仍可管理账号和授权。登录时，只有原本能访问看板且至少一家可读公司有可用指标的账号才会进入看板。其他账号进入可用的岗位首页或桌面。只勾选核价或含价输出不会获得看板金额权限。

看板按所选公司核对有效授权和单据读取权限。销售价格对应销售与交付，采购价格对应采购在途金额，成本与估值对应库存估值，财务金额对应回款与应收。业务员业绩需要销售和财务权限。成本页含利润数据，需要同时授权成本、财务和利润。高新合规涉及销售、采购、成本与财务，还需项目财务权限。保护期间不开放看板整表导出或敏感报表下钻。

首页和菜单共用 `utils/kpi_page_permissions.py` 的判断。管理员成功保存保护设置后，当前窗口会重新加载桌面，更新菜单、首页及路由权限。保护期间看板只读接口 `client_akivision/api/operations_kpi_protected.py` 每次按当前账号复核公司并筛选指标。关闭保护后恢复原有看板接口。

普通看板和保护期间看板共用 `client_akivision/api/operations_kpi.py`。统计前按来源单据应用 Frappe 的记录权限，包括客户、供应商和仓库等限制。授权用户看到的汇总可能少于全公司总额。KPI 目标按账号、公司及期间在单次请求内批量读取，依次优先采用月度、季度、年度目标。

看板按所选公司本位币展示金额。采购在途金额按每行未收数量乘以本位币单价 `base_rate`，销售订单、送货和研发采购使用单据保存的本位币金额。收款按每笔分配额乘以收款单的来源汇率并按本位币金额精度舍入。

- 销售、采购人员核对往来单位、物料、数量及日期后保存草稿。无查看权限时服务端保留原单相同物料及单位的已有价格。启用时的旧草稿、新建及系统生成的采购草稿均需要复核。原订单列表点「待核价」，复核人打开原单核价并直接提交。普通明细应有单价，赠品显式标明。单据仍执行原生权限、库存、税费和提交校验。
- 采购人员可在物料需求上接管系统准备的采购草稿，仍需满足原单权限和采购负责范围。提交后修改允许编辑的字段或取消单据时，服务端从原单还原无权编辑的金额。价目表名称、物料属性值、付款条件及回顾订单数等非金额字段按原岗位规则使用。
- Administrator 可进入用户、角色、角色配置、模块配置、用户权限及 AKI 权限设置核对和调整职责。邮件队列仅开放状态等核查信息，隐藏正文、收件人和错误详情，保护期间禁止手动重发。
- 通过「受控输出」按原单打印无价作业单。含价 PDF、Excel 和邮件仅限另行授权且具备原单对应操作权限的用户。固定列输出不渲染自定义模板、备注或附件。邮件任务只携带单据引用、申请人和收件人，发送前复验权限，队列确认发送成功后才记录成功日志。
- 启用时，队列中「未发送」和「部分发送」的邮件转为「错误」（Error）并记录暂缓原因。保护期间新建的普通邮件同样暂缓，包括未关联单据的纯文本通知。系统仅放行通过核验的受控邮件及发给对应用户的欢迎、重置密码、登录验证邮件。关闭保护后，暂缓邮件不会自动补发。管理员需先核对内容、收件人和已发送情况，再决定是否手动重发。
- 关闭前重新检查原岗位和负责范围，核对待核价张数并确认恢复。关闭后新单沿用原规则，遗留草稿仍需指定人员核价提交。保留对应授权直至清零，可在关闭后更换复核人。配置变更通过版本记录核查，核价结果在「AKI 核价记录」查看。无需批量改价、修改角色或重建历史单据。
- 员工操作见《AKI ERP 系统标准操作手册》第 5 章。正式环境单独发布、同步新 DocType、更新两端脚本及服务缓存并用真实岗位验收。测试站的开关、名单和核价记录不应复制到其他站点。

#### 代码和数据边界

- `client_akivision/doctype/aki_temporary_amount_protection` 为单例，`aki_amount_grant` 保存用户与公司授权，`aki_price_review` 以订单类型和编号定位待核价记录，保存公司、复核人及时间。订单本身沿用原生状态。开关切换分批登记草稿，核价与原单提交同一事务。业务入口见 `hooks.py`、`utils/amount_protection.py`、`utils/amount_review.py`。
- `utils/amount_guard.py` 处理认证后的请求范围和出站数据。新增白名单接口前须检查参数、已有权限、普通及压缩响应、错误、下载和异步处理。`utils/amount_fields.py` 保护原单输入及金额字段，包括公司月销售历史、库存估值队列和财务凭证的系统摘要。`utils/amount_output.py` 负责固定列输出、邮件检查和访问日志。受控输出接口为 `client_akivision.utils.amount_output.download` 和 `.email`，均使用 POST。
- `public/js/amount_protection.js`、`public/js/unified_sales_order_list.js`、`public/js/purchase_order_list.js` 负责表单和筛选。销售、项目查询继续执行原有授权，分别见 `client_akivision/api/unified_sales_orders.py`、`utils/project_purchasing.py`。安装 `china_finance` 时，保护期内销售订单暂停调用其财务预览和核算面板。
- `utils/test_amount_protection.py` 仅用于具有本地样例的隔离测试环境，要求临时保护关闭、名单为空。测试结束回滚，不发送真实邮件。

### 2026-12-03 首批模块优化

供应商续编、项目采购未税金额与历史补关联、待检放行、原生库存预留与自动送货、实物发运确认及项目任务选配，见 [实现、配置与本地验收](docs/erp_rollout.md)。新公司的履约开关按各自的条件默认启用。补齐站点、仓库或权限条件后，可在自动履约设置页保存以重试。管理员手动选择过的开关按各自的保存值执行。
