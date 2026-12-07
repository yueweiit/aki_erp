# 来源范围与交付验证

本资料供人在本地测试站点逐步操作。文档核对日期：**2026-12-04**。目标是 `aki.localhost:8010` 的“测试”公司；没有把其他 Bench、演示公司或客户服务器当作本次环境。

## 1 代码与现场基线

| 仓库/对象 | 核对基线 |
| --- | --- |
| client_akivision | 分支 client_akivision，提交 68c29e8 |
| china_finance | 分支 china_finance，提交 f6ed364 |
| App 所在目录 | /home/erpnext/frappe_docker/development/aki/frappe-bench/apps |
| 本地容器 | aki-local-frappe-1，内部 Bench /workspace/aki/frappe-bench |
| 自动履约、质检模式 | “测试”公司均已开启，服务账号已配置 |
| 项目模板 | 项目全流程（8阶段38事项），同阶段并行、完成条件检查默认关闭 |
| 最新修复的字段配置 | 主站仍待定向同步，默认检查返回 METADATA_PENDING；见第 0 步 |

现场只读检查使用数据库只读事务，结束后回滚并关闭连接。未运行本次主案例的业务单据创建、库存提交或财务记账；也未执行准备脚本的 `--apply`。演练中全部实际单号和通过结果应由操作者记录。

## 2 业务步骤与代码入口

下表路径以对应 App 根目录为起点。代码路径用于维护人员定位；交付包不复制应用源码，普通用户可直接按手册操作。

| 业务范围 | App 与代码入口 | 本手册核对重点 |
| --- | --- | --- |
| 独立销售录入 | client_akivision：client_akivision/client_akivision/page/sales_order_entry/ | 保存生成草稿、准备下一单、打开已保存订单 |
| 销售关联项目与履约 | client_akivision：client_akivision/utils/rollout_selling.py、automatic_delivery.py | 缺货工单、分批送货、仓管实物确认、重复处理 |
| 质量库存隔离 | client_akivision：client_akivision/utils/quality_release.py、public/js/erp_rollout.js | 待检收货、来源行质检、放行调拨和按钮条件 |
| 来料通知 | client_akivision：client_akivision/public/js/purchase_quality_flow.js；Purchase Receiving Notice 及其明细 JSON | 采购订单创建通知、通知创建待检收货 |
| 生产入库 | client_akivision：client_akivision/public/js/work_order.js；erpnext：erpnext/manufacturing/doctype/work_order/ | Start 领料、完成产生入库草稿、提交后完工 |
| 普通采购申请 | erpnext：erpnext/stock/doctype/material_request/；client_akivision：client_akivision/public/js/material_request.js | 来源工单字段只读；普通申请从页面新建并从申请映射采购订单 |
| 项目模板和节点 | client_akivision：client_akivision/utils/project_lifecycle.py、project_progress.py、project_workbench.py | 8 阶段 38 事项、5 个可关联节点、手工确认与阶段依赖 |
| BOM 结构与用量 | erpnext：erpnext/manufacturing/doctype/bom/、bom_item/；client_akivision：client_akivision/utils/bom_version.py | 组件 qty、子 BOM、工单固化 BOM 版本 |
| 价格及岗位边界 | client_akivision：client_akivision/utils/access_policy.py、access_policy_setup.py、access_policy_output.py | 主数据、销售、采购、生产、质量、仓库、财务分工 |
| 客户结算规则 | china_finance：china_finance/setup/install.py、services/sales_settlement.py | 销售草稿默认留空、规则解析及模式来源 |
| 送货对账与结算 | china_finance：china_finance/china_finance/doctype/china_reconciliation_statement/、china_sales_settlement/ | Delivery 明细、确认后生成结算草稿、结算生成正式应收 |
| 采购对账与付款前置 | china_finance：china_finance/china_finance/doctype/purchase_follow_up/、public/js/purchase_follow_up.js；client_akivision：client_akivision/utils/purchase_order_payment_flow.py | 采购收货、对账移交、财务接收、来源校验 |
| 原生收付款核销 | erpnext：erpnext/accounts/doctype/payment_entry/、payment_entry_reference/ | Receive / Pay、发票引用、分配金额和未结余额 |

## 3 图与实际模型的对应

ER 图的 159 个字段条目已与目标站点 DocType 元数据核对，未发现缺失字段；关联方向另按原生 JSON、定制字段定义和映射代码检查。相同字段在不同图中可能重复出现，159 不是唯一字段数量。

图中没有将 Data 行编号伪装成数据库物理外键。采购收货/生产入库的质检来源、客户/供应商发票的核销来源分别按类型字段解释。多条历史或草稿关联与“只能有一条当前有效业务结果”分开说明。

项目事项清单由当前代码的 STAGES 常量生成，并检查 38 个节点编码无重复、5 个业务节点类型与主手册一致。岗位是本次演练的安排，未批量改写现有项目负责人。

## 4 文档检查与业务验收的边界

| 检查范围 | 本次处理 |
| --- | --- |
| 源码与只读站点检查 | 核对字段、按钮入口、角色配置、仓库、结算配置和模板 |
| 准备工具 | 语法、当前源码字段提取、默认只读检查及保护参数检查；未执行 --apply |
| Mermaid 图 | 4 张：流程图 1、ER 图 3；导出 SVG 和 PNG，检查中文、边标签及显示 |
| 离线 HTML | 6 页本地阅读和链接检查通过；1440px 桌面、390px 手机宽度无页面级横向溢出；图片及章节锚点可用 |
| 交付副本 | 与维护版本逐文件校验内容一致 |
| 真实岗位全流程 | 交给操作者按本手册执行，使用 run-record 记录实际结果 |

此前已有的 QA 记录见 App 的 `docs/erp_rollout.md` 及对应测试记录。那些记录与本次新批次、主站字段状态、实际页面操作不完全相同，不能直接填成本次演练“通过”。本次没有为纯文档交付运行会写入站点的 Bench 测试。

主案例覆盖项目、BOM、常规采购、待检/放行、生产、分批发运、客户结算及双方收付款。零星采购、委外、借样归还、退货红字、外币税费、序列号和完整询比价属于独立业务分支，不在本例的 300/120 元核对范围内。

## 5 文件与维护方式

- 首先打开 `index.html`；所有 HTML、图、样式都在交付目录内，离线阅读不加载 CDN。
- Markdown 文件保留为可编辑文稿；Mermaid 的 `.mmd` 文件保留为图源。
- 图使用 Mermaid 11.12.0 在本地 Chromium 中渲染，中文采用 CJK 字体；HTML 使用 marked 15.0.12 转换。渲染依赖只位于临时工具目录，没有写入业务 App 的依赖清单。
- PNG 可直接粘贴到演示文稿；SVG 适合放大查看；分发时应复制整个交付文件夹，保持相对链接。
- `tools/prepare_site.py` 仅供第 0 步管理员使用，默认检查，显式 `--apply` 才同步字段。
- Windows 交付目录：`C:\Users\JT\Desktop\17交接文档\AKI全流程手工演练\`。
- WSL 维护目录：`/home/erpnext/frappe_docker/development/aki/frappe-bench/apps/client_akivision/docs/manual-e2e/`。

返回[主手册](README.md)、[ER 图](data-model.md)或[演练记录](run-record.md)。
