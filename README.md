### Client Akivision

akivision

### Desk 页面宽度

`client_akivision/public/css/desk_layout.css` 通过 `hooks.py:app_include_css` 加载，统一将 Desk 页面容器的 `--page-max-width` 设为 `100%`，让表单正文、工作区和树形页面使用侧栏之间的可用空间。布局容器允许收缩，列表、报表和子表继续使用 Frappe 自带的内部滚动；DataTable 滚动视口使用全宽规则覆盖固定布局写入的内联像素宽度，同时适应窗口放大、缩小和侧栏变化，列宽及表头/汇总行滚动仍由原生组件控制。

项目基础信息、项目文件和质检页的宽度上限复用该变量，避免重新限制为固定像素；BOM 专用样式仅维护结构表和操作区。新增页面应复用全局布局变量，需要宽表时使用局部滚动容器，不再给表单正文设置固定的像素上限。

规则限定在 `.content.page-container` 内，登录页、独立打印页及挂在 body 下的弹窗继续使用各自尺寸。此改动仅涉及样式和资源引用，不改变字段、数据、权限或单据流程。

`public/js/list_horizontal_scroll.js` 使用 ResizeObserver 同步报表固定滚动条的位置、显示状态、可滚动范围和当前偏移；表格移除后取消观察并移除对应滚动条。`public/css/data_import.css` 为列表及报表滚动条复用 16px 高度和横向滚动样式。

浏览器回归入口为 `docs/playwright_desk_layout.mjs`，通过环境变量 `ERP_SITE_URL`、`ERP_USER`、`ERP_PASSWORD` 提供测试站点登录信息；可用 `PLAYWRIGHT_MODULE`、`CHROMIUM_EXECUTABLE_PATH` 选择已有工具，`ERP_LAYOUT_RESULT_PATH` 指定结果文件。脚本仅创建浏览器内存中的 45 行表格，覆盖双向缩放、侧栏切换、滚动条显隐、末列可达、表头/汇总行对齐和移除清理，不创建或保存业务单据。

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
