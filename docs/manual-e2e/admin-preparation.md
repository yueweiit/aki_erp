# 第 0 步 管理员准备

目标站点固定为 **aki.localhost**，网页端口 **8010**，公司 **测试**。这一步由管理员在手工演练开始前完成。业务人员完成后续操作，自动履约继续使用现有服务账号。

## 自动履约设置

系统管理员从 **AKI Setting → 自动履约设置** 选择公司，可集中维护自动送货、分层组装、销售备料、待检收货、默认质量仓和履约服务用户。启用条件展示库存预留、部分预留、负库存、销售拆单及履约服务用户的权限检查，其中包括销售订单读取权限。库存和销售的站点级设置通过对应原生入口修改。

新公司的各项履约功能在满足各自的条件后默认开启。分层组装可独立启用，先收货待检需要配置待检仓和不合格仓。管理员手动改动某一项时，系统保留该项的选择，其余待启用项继续按默认规则执行。如果之后才补齐库存、销售或服务账号条件，在自动履约设置页刷新并保存即可重试。

公司选择与当前表单一致后才能保存，保存复用公司单据的校验和变更记录。关闭「有货时自动提交送货单」后，新触发的履约仍可生成备货草稿。历史订单需要重算时，从该销售订单执行「重新生成备货草稿」。备料依赖的字段和数据表同步完成后才可开启备料。页面定义随 Client Akivision 的标准 Page 同步，读取和保存见 [履约设置接口](../../client_akivision/utils/fulfilment_settings.py)。

## 1 已核对的站点配置

2026-12-04 只读检查时，“测试”公司已开启自动送货和待检收货，指定 `aki-fulfilment@example.invalid` 为履约服务用户；库存预留、部分预留开启，负库存关闭。主手册列出的 8 类岗位账号及 A 仓库已存在且启用。

该公司默认销售结算模式为“直接确认应收”，没有客户专属结算规则。本次演练只为新客户建立规则，采用“对账结算后确认应收”和“内部复核”。自动提交销售发票、自动提交采购发票均关闭；当前未启用强制制单审核分离。

最新代码版本基线为 `client_akivision 68c29e8`、`china_finance f6ed364`。基线核对时，主站存在以下待同步项：

| 元数据 | 当前检查结果 | 演练所需 |
| --- | --- | --- |
| Sales Order.custom_china_settlement_mode_source | 缺少 | 添加隐藏来源字段 |
| Sales Order.custom_china_settlement_mode | 默认直接确认应收 | 默认留空，随客户规则解析 |
| 各业务单据三个项目关联字段 | no_copy 为 0 | no_copy 为 1，下游重新选择节点 |

## 2 核对服务与备份

在 WSL 终端执行。以下命令各自独立执行；命令报错就停在该步核对，不继续创建业务单据。

```bash
cd /home/erpnext/frappe_docker/development/aki
docker compose ps
```

确认 `aki-local-frappe-1`、数据库、两个 Redis 正常运行。服务未启动时，在这个目录执行 `docker compose up -d`。

先执行站点备份，保存输出的备份位置：

```bash
docker exec -w /workspace/aki/frappe-bench aki-local-frappe-1 bench --site aki.localhost backup --with-files
```

备份可能包含站点配置与私有文件，保留在现有备份目录，不复制进本手册交付包。

## 3 定向同步所需字段

`tools/prepare_site.py` 默认只检查。先从维护版本目录执行检查：

```bash
cd /home/erpnext/frappe_docker/development/aki/frappe-bench/apps/client_akivision/docs/manual-e2e
docker exec -i -w /workspace/aki/frappe-bench/sites aki-local-frappe-1 /workspace/aki/frappe-bench/env/bin/python - < tools/prepare_site.py
```

输出 `METADATA_PENDING` 表示仍有准备项。确认上一步备份成功，再手动执行：

```bash
docker exec -i -w /workspace/aki/frappe-bench/sites aki-local-frappe-1 /workspace/aki/frappe-bench/env/bin/python - --apply < tools/prepare_site.py
```

脚本从当前 App 代码读取字段定义，只同步销售订单的两个结算字段定义和 10 类业务单据的三个项目关联字段。不会运行全部 App 迁移，也不会重算历史订单或创建演练业务数据。新增数据库列涉及 DDL，不能依赖普通事务撤销；发生异常时保留备份和错误，核对后重新执行幂等脚本。

随后重新运行默认检查，应输出 `METADATA_READY`。已有 Property Setter 与这些字段设置冲突时，脚本会明确终止，应先核实该自定义设置的用途，不自动覆盖。

## 4 加载代码和刷新页面

完成字段同步后，在 AKI Compose 目录重启本地 Frappe 服务，使 Web、Worker 都加载当前代码。此命令会短暂中断 AKI 本地服务。

```bash
cd /home/erpnext/frappe_docker/development/aki
docker compose restart frappe
docker compose ps
```

浏览器重新打开 [登录页](http://aki.localhost:8010/login)，按 Ctrl+F5 刷新。登录后检查“新增销售订单”和“项目工作台”入口可打开。提交业务单据后的后台任务需要 Worker 正常运行；有未处理任务时由管理员查看 RQ Job / Error Log，不重复创建同来源单据。

## 5 开始演练前逐项确认

- [ ] 默认检查输出 METADATA_READY。
- [ ] “测试”公司启用自动送货、待检收货，服务用户启用。
- [ ] 仓管 A 和生产账号的仓库范围包含 AKI-TEST-WH-A - test 及其叶子库位。
- [ ] 项目全流程模板存在，38 项、8 阶段，默认按阶段并行、完成条件校验关闭。
- [ ] 主手册各岗位账号可以独立登录；密码由既有账号管理方式提供。
- [ ] 财务科目 100201 - 基本存款账户 - test 可用；本次记账日期在开放期间，非未来日期。
- [ ] 本次新物料库存为 0，批次号未使用。
- [ ] 新客户的结算规则已由财务建立，保存销售草稿后能解析到本规则。

完成后进入[主操作手册](README.md)。若主站后续升级，以重新检查结果为准；这里的配置快照不自动代表未来状态。
