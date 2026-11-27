### Client Akivision

akivision

### Desk 页面宽度

`client_akivision/public/css/desk_layout.css` 通过 `hooks.py:app_include_css` 加载，统一将 Desk 页面容器的 `--page-max-width` 设为 `100%`，让表单正文、工作区和树形页面使用侧栏之间的可用空间。布局容器允许收缩，列表、报表和子表继续使用 Frappe 自带的内部滚动；DataTable 滚动视口使用全宽规则覆盖固定布局写入的内联像素宽度，同时适应窗口放大、缩小和侧栏变化，列宽及表头/汇总行滚动仍由原生组件控制。

项目基础信息、项目文件和质检页的宽度上限复用该变量，避免重新限制为固定像素；BOM 专用样式仅维护结构表和操作区。新增页面应复用全局布局变量，需要宽表时使用局部滚动容器，不再给表单正文设置固定的像素上限。

规则限定在 `.content.page-container` 内，登录页、独立打印页及挂在 body 下的弹窗继续使用各自尺寸。此改动仅涉及样式和资源引用，不改变字段、数据、权限或单据流程。

`public/js/list_horizontal_scroll.js` 使用 ResizeObserver 同步报表固定滚动条的位置、显示状态、可滚动范围和当前偏移；表格移除后取消观察并移除对应滚动条。`public/css/data_import.css` 为列表及报表滚动条复用 16px 高度和横向滚动样式。

浏览器回归入口为 `docs/playwright_desk_layout.mjs`，通过环境变量 `ERP_SITE_URL`、`ERP_USER`、`ERP_PASSWORD` 提供测试站点登录信息；可用 `PLAYWRIGHT_MODULE`、`CHROMIUM_EXECUTABLE_PATH` 选择已有工具，`ERP_LAYOUT_RESULT_PATH` 指定结果文件。脚本仅创建浏览器内存中的 45 行表格，覆盖双向缩放、侧栏切换、滚动条显隐、末列可达、表头/汇总行对齐和移除清理，不创建或保存业务单据。

### 新增用户

`utils/user_form.py:ensure_schema` 在安装及迁移时通过原生 Property Setter 关闭 User 的快速新增，新增操作直接进入完整表单；不修改 Frappe 核心代码。`public/js/user_form.js` 只为具备 User 权限级别 1 写权限的管理人员，在未保存的新用户上初始化原生 RoleEditor。用户可在「角色与权限」选择具体角色并随首次保存写入，选择角色模板后沿用原生锁定及同步规则；已有账号的编辑流程保持原样。

系统用户的 ModuleEditor 独立检查并初始化，避免提前创建 RoleEditor 后跳过原生模块初始化。未保存的新用户通过只读接口 `utils/user_form.py:get_module_options` 加载原生 User onload 及其扩展钩子的模块列表；接口同时校验 User 创建权限和权限级别 1 写权限，不插入临时账号。已有文档复用 `__onload.all_modules`，勾选状态取自该用户的 `block_modules`，首次保存即写入模块限制；选择模块配置文件时锁定模块操作，清空配置文件后保留当前选择并恢复手工编辑。重复刷新复用同一编辑器；模块元数据加载前隐藏模块区并锁定旧控件，异步响应到达后校验当前文档，避免复制上一账号的选择或覆盖切换后的账号。角色模板事件完成后分别同步角色、模块的批量按钮，防止原生全局按钮选择器交叉影响两者的锁定状态。

回归入口 `docs/playwright_user_editors.mjs` 默认只读，使用 `ERP_SITE_URL`、`ERP_USER`、`ERP_PASSWORD` 登录，验证保存前模块选项实际可见、先新增再打开已有用户、重复刷新及慢请求期间的状态隔离；可用 `ERP_TEST_ROLE_PROFILE` 指定已有角色模板，验证模块批量按钮实际可用。仅在隔离 QA 站点设置 `ERP_QA_CREATE_USER=1` 时测试首次保存及重新加载后保留模块限制，`ERP_QA_MODULE_PROFILE` 指定预先准备的模块模板（禁用 Stock）以测试模板清空、锁定及跨用户切换；测试账号使用 `example.test` 邮箱并关闭欢迎邮件。只读模式只改浏览器中的草稿，不保存账号。工具路径选择与结果输出分别使用 `PLAYWRIGHT_MODULE`、`CHROMIUM_EXECUTABLE_PATH` 和 `ERP_USER_EDITORS_RESULT_PATH`。

角色控制操作授权，角色配置文件用于复用岗位模板，模块配置控制入口显示；三者用途不同。两个销售订单财务角色的中文资源由 China Finance App 维护：`Sales Order Finance Editor` 显示为「销售订单财务编辑员」，`Sales Order Finance Reader` 显示为「销售订单财务查看员」。英文内部标识保留，财务核算的读写规则及销售订单自身的访问校验仍由原有服务执行。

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
