# aki_erp

AKI 本地测试项目的 Frappe / ERPNext App 源码集合。各 App 使用独立分支，保留原有提交历史；`main` 用于仓库导航和源码版本索引。

| App | 分支 | 用途 |
| --- | --- | --- |
| ERPNext | [erpnext](https://github.com/yueweiit/aki_erp/tree/erpnext) | ERPNext 业务基础 |
| Custom Filters | [custom_filters](https://github.com/yueweiit/aki_erp/tree/custom_filters) | Desk 筛选、命名规则及界面扩展 |
| Client Akivision | [client_akivision](https://github.com/yueweiit/aki_erp/tree/client_akivision) | AKI 客户定制、BOM、用户与模块配置 |
| China Finance | [china_finance](https://github.com/yueweiit/aki_erp/tree/china_finance) | 中国财务功能 |
| DeeplinkERP Branding | [deeplinkerp_branding](https://github.com/yueweiit/aki_erp/tree/deeplinkerp_branding) | 品牌、工作台及客户 Logo 兼容 |
| Draft Notifications | [draft_notifications](https://github.com/yueweiit/aki_erp/tree/draft_notifications) | 草稿通知 |
| MES Integration | [mes_integration](https://github.com/yueweiit/aki_erp/tree/mes_integration) | MES 对接 |

## 获取代码

按 App 的对应分支克隆到各自目录，例如：

```bash
git clone --single-branch --branch client_akivision https://github.com/yueweiit/aki_erp.git client_akivision
```

其余 App 替换分支名和目标目录即可。Frappe 框架使用官方 [frappe/frappe](https://github.com/frappe/frappe) 的 `v16.23.0`；Python 包名、App 名和站点安装名称沿用各分支既有定义。各 App 的许可证见对应分支的许可文件。

## 迁移记录

2026-11-30，从 `Pazuma/ajiERP` 的七个同名分支迁入。包含已完成的 BOM 成本权限、结构展示、全局宽度和用户编辑器修复，以及本地运行已使用的出库 Excel 字段、命名规则静态资源地址、客户 Logo 保留和演示公司银行科目兼容修复。确切提交和原始来源见 [source-map.json](source-map.json)。

本地 Git 远程约定：`origin` 与 Bench 使用的 `upstream` 指向本仓库，`legacy` 保留迁移前来源；各 App 继续跟踪自己的同名分支。站点数据库、凭据及私有文件由运行环境单独管理。此迁移交付源码与历史，运行验证及部署应在各自目标环境执行。
