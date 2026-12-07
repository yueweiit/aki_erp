# 全流程 ER 图与字段对照

这三张图描述 AKI 当前实现中与本次演练有关的实体、子表及来源关系。它们用于理解单据怎样串联，**不是数据库 DDL，也不是完整数据库表清单**。同名实体跨图表示同一 DocType。

## 1 读图方法

| 图中符号或字段 | 含义 |
| --- | --- |
| `name PK` | Frappe 文档或子表行的主键；不同 DocType 可以使用不同编号规则 |
| 实线、`parent` | 主单与子表的归属关系；同时由 parenttype、parentfield 区分所属类型和字段 |
| 虚线 | Link、Dynamic Link 或保存行编号的逻辑引用，不表示数据库物理外键约束 |
| 一端 `||` | 恰好一个 |
| 一端 `o|` | 零或一个，可不关联 |
| 一端 `o{` | 零到多个；草稿可能尚未填写明细，提交时仍需满足业务校验 |
| `Data` 行编号 | 保存的是来源子表的 name，例如 so_detail；不能用物料编码替代 |
| `Dynamic Link` | 需要同时看类型字段和名称字段，才能确定具体引用哪种单据 |

图中的 `float` 是便于阅读的数量/金额分类；真实存储精度、货币及小数处理以 DocType、站点精度和原生计算为准。这里没有把所有金额列展开。

## 2 项目与 BOM

![项目与 BOM ER 图](diagrams/02-project-bom.svg)

[打开原尺寸 SVG](diagrams/02-project-bom.svg) · [PNG 图片](diagrams/02-project-bom.png) · [Mermaid 源文件](diagrams/02-project-bom.mmd)

项目的 38 个执行事项保存在 `Project Progress Item`，并非 38 条独立 Task。模板事项复制为项目事项后，可以独立分派负责人。`Project User` 是参与人范围，节点的 `responsible_user` 决定当前事项由谁操作，两者用途不同。

`Project Progress Reference` 保存节点与业务单据的关联。图上仅展开 BOM 示例；销售订单、采购订单、收货、工单等也可通过该实体关联节点。`progress_item` 是节点行编号 Data，`reference_name` 按 `reference_doctype` 动态指向业务单据。没有绑定记录时，不能根据相同项目号推断某张单据已经绑定某个节点。

BOM 的真实父子关系来自 `BOM Item.bom_no`。BOM 主单的 item 是生产物料，BOM Item.item_code 是直接组件；只有填了子 BOM，才存在可继续展开的下一层。`Item.default_bom` 指定默认版本，历史工单仍保留自己的 bom_no，不会仅因默认版本变化自动换版。

## 3 采购 生产与质检

![采购生产质检 ER 图](diagrams/03-procurement-production-quality.svg)

[打开原尺寸 SVG](diagrams/03-procurement-production-quality.svg) · [PNG 图片](diagrams/03-procurement-production-quality.png) · [Mermaid 源文件](diagrams/03-procurement-production-quality.mmd)

采购申请、采购订单、收料通知和采购收货是不同单据。创建下游时应从上游映射，保留申请行、采购行引用。收料通知不增加库存，采购收货提交后才生成待检库存。

本手册第 7 步采用普通手工采购申请，它的工单字段只读且可空，来源工单通过描述和记录表对照。图中的可选 work_order 关系表示模型允许该来源，不表示手工填写申请就会自动建立关系。缺料分配流程还使用 `custom_shortage_source_work_order`、`custom_layered_work_order` 等专用来源字段，本次普通申请不启用该分支。

工单关联 BOM 和销售订单行。领料、生产入库、质检放行都使用 `Stock Entry`，由 purpose、work_order、custom_quality_inspection 和明细来源区分：

| 单据用途 | 来源 | 目标/结果 | 本案例数量 |
| --- | --- | --- | --- |
| 制造领料 Material Transfer for Manufacture | 原料可用仓 | 在制仓 | 6 原料 |
| 生产制造 Manufacture | 在制仓原料 | 待检仓成品 | 消耗 6，产出 3 |
| 质检放行 Material Transfer | 待检仓 | 合格可用仓或不合格仓 | 原料 6；成品先 1 再 2 |

质量检验的 `reference_name` 可指向采购收货或生产入库；`custom_aki_source_row` 进一步锁定来源行。同名物料可能在单据中出现多行，不能只按物料编码放行。放行凭证的 `custom_quality_inspection` 回指检验单，明细记录来源行及合格/不合格种类。

`Bin` 提供物料在仓库中的当前数量；`Stock Ledger Entry` 保存库存变化来源。同一个库存凭证的多行、多个库位可以产生多条流水，所以不能按凭证头数推算库存数量。图上未展开所有 Item→明细、Company→单据关系，字段对照见第 5 节。

## 4 销售 对账与收付款

![销售结算收付款 ER 图](diagrams/04-sales-settlement-payments.svg)

[打开原尺寸 SVG](diagrams/04-sales-settlement-payments.svg) · [PNG 图片](diagrams/04-sales-settlement-payments.png) · [Mermaid 源文件](diagrams/04-sales-settlement-payments.mmd)

一条销售订单明细可分多次送货；每次送货行通过 so_detail 回到原订单行。送货提交扣库存，确认实物发运更新发运事实，两次动作不会各扣一次库存。

本例选择“对账结算后确认应收”：客户对账单按送货行汇总，确认后生成销售结算草稿，提交结算生成并提交销售发票。图中多对一来源允许分批、草稿和取消历史；本次操作只应有一份有效结算和一张正式发票，不能因为有可选来源字段就重复开票。

采购侧使用 `Purchase Follow Up` 归集收货行并移交财务；采购发票必须有有效收货和采购对账依据。供应商对账与客户对账不是同一个 DocType。

一张发票可由多笔 Payment Entry 核销，一笔 Payment Entry 也可有多条核销明细。本次为便于核对，每笔仅分配给本批次一张发票。发票余额归零应以 `Payment Entry Reference.allocated_amount` 的实际生效分配为依据，而不能只看收付款表头金额。

## 5 跨图与精确来源字段

| 关联方向 | 关键字段 | 说明 |
| --- | --- | --- |
| 公司 → 主要业务主单、仓库 | company | 校验同公司；部分客户/供应商主数据是跨公司资料，另由权限范围控制 |
| 客户 → 销售订单 | Sales Order.customer | 客户责任业务员决定销售可见范围 |
| 供应商 → 采购订单、采购对账、采购发票 | supplier | 采购负责人及创建范围单独控制权限 |
| 项目 → 业务单据 | 通常 project；MR 使用 custom_progress_project | 项目号与节点关联不是同一个字段 |
| 项目节点 → 业务单据 | custom_progress_milestone_code | 每种下游单据重新选择适配节点，no_copy=1 |
| BOM → 工单 | Work Order.bom_no | 工单实际使用的 BOM 版本 |
| 销售订单 → 工单 | Work Order.sales_order / sales_order_item | 前者 Link 到主单，后者 Data 到订单行 |
| 物料 → 业务明细 | item_code；工单主单用 production_item | 同物料可出现在多张单据、多行、不同项目中 |
| 申请 → 采购行 | material_request / material_request_item | 前者 Link，后者 Data 行编号 |
| 采购订单 → 收货行 | purchase_order / purchase_order_item | 两者共同保留来源 |
| 销售订单 → 送货行 | against_sales_order / so_detail | 两者共同保留来源 |
| 送货行 → 客户对账行 | voucher_type / voucher_no / source_detail_name | Delivery 口径指向 Delivery Note 及其明细 |
| 送货行 → 结算行 | delivery_note / delivery_note_item | 保留数量与金额结算来源 |
| 送货行 → 销售发票行 | delivery_note / dn_detail | 同时可保留 sales_order / so_detail |
| 收货行 → 采购对账行 | source_type / source_name / source_detail | 本例 source_type 为 Purchase Receipt |
| 收货行 → 采购发票行 | purchase_receipt / pr_detail | 同时可保留 purchase_order / po_detail |
| 发票 → 收付款核销行 | reference_doctype / reference_name | 本例分别为 Sales Invoice、Purchase Invoice |
| 送货 → 库存流水 | voucher_type / voucher_no / voucher_detail_no | 与采购收货、库存凭证一样，使用按来源类型解释的凭证引用 |

## 6 状态不能混为一谈

- `docstatus` 0/1/2 是草稿/已提交/已取消，Project 等非提交型资料不靠 docstatus 判断完成。
- 工单完成表示生产入库已达到数量，不代表检验放行或客户已收货。
- 销售订单 Completed 通常表示交付和开票条件满足，不等于应收已结清。
- 项目进度 100% 后仍需检查项目最终结项状态。
- 客户对账 Confirmed 表示确认口径与金额，不等于已经收到款项。

返回[主操作手册](README.md)或查看[来源与验证说明](verification.md)。
