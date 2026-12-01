### Custom Filters

custom filters

### AKI 物料与库存列表

`custom_filters/public/js/item_list.js` 保留物料主档列和物料组树筛选，从默认列及旧列配置中移除 `custom_live_stock_*`、`total_projected_qty`、仓库库存汇总和安全库存列；原字段数据、物料导入和导出能力保留。列表不再预加载库存余额，具备 Bin 读取权限的用户可选中物料，通过“查看库存”进入携带物料筛选的原生 Bin。

`public/js/bin_list.js` 仅在普通列表中将 Bin 展示为“库存明细”并补充单位、库存金额及公司列；报告视图保留原生列模型和筛选。查询、分页、公司和仓库权限沿用原生实现；公司变化、清除筛选或从物料重新进入时，同步清理仓库输入和旧的异步请求，手动修改仓库筛选也会同步输入框。物料与库存列表的结果区支持横向滚动，表头、数据同步移动，窄屏仍可读取末尾字段。仓库组过滤继续使用 `custom_filters/warehouse.py:get_leaf_warehouses`，该方法先检查根仓库读取权限，再按公司和用户权限查询下级叶仓库；无权访问时返回原生权限错误，不存在的仓库返回原生不存在错误，不再返回无权限的仓库名称。

新增操作和标题使用英文翻译键，中文、西班牙语维护于 `translations/zh.csv`、`translations/es.csv`。库存入口及历史快照字段的安装/迁移配置由 AKI 的 `client_akivision` 维护。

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
