# DGX Spark 管理中心

## 项目简介

面向 NVIDIA DGX Spark 集群的管理工具，用于替代手工 SSH 运维：在一个原生应用里完成设备监控、运行模式配置与切换、任务编排、服务目录与模型资产管理、维护恢复与备份。设计上坚持**默认只读**——所有写入和执行动作都需要显式的授权交接，保证观察与控制的边界始终清晰。

项目由三部分组成：

| 组成 | 说明 | 位置 |
|---|---|---|
| **macOS 应用** | SwiftUI 原生界面：总览驾驶舱（CPU/GPU/内存/磁盘圆弧仪表、温度/功耗/网络）、运行模式、任务中心、服务目录、模型资产、告警诊断、存储备份、维护更新 | `macos/SparkManager` |
| **协调端** | Python 守护进程：持久任务、模式注册表、维护恢复编排、备份与告警，经 SSH RPC 与 Mac 应用和节点通信 | `controller/` |
| **节点控制组件** | 部署在每台 DGX 上：只读探针（采样/清单）与受控动作（模型/电源/维护），受 writer 代次守卫约束 | `core/` `agents/` |

## 部署条件

**Mac 应用**
- macOS 14.0 及以上，Swift 5.9 工具链（Xcode 15+ 或独立 toolchain）
- 访问协调节点的 SSH 凭据（由系统 `ssh` 与密钥管理，应用不保存密码）

**协调端**
- 运行于集群内一台 Spark 的用户目录（systemd 用户服务），Python 3.9 及以上（测试在 3.9 与 3.12 下均全量通过）
- 到各节点的 SSH 免密访问；安装使用 `scripts/deploy-controller.py`，只装受控源码包，**不带入连接配置或密钥**

**节点**
- DGX Spark（Linux）+ 普通用户账号即可完成只读接入；模型/维护类动作按能力协商逐步授权
- 模型运行依赖节点上的 Docker；写配置类动作需要完成控制权交接（writer@generation）

## 安装与构建

```bash
# Mac 应用（构建产物 build/Spark 管理中心.app，手动 ditto 到 /Applications）
bash scripts/build-macos.sh

# 原生合约检查（1586 项）
swift run --package-path macos/SparkManager SparkCoreChecks

# Python 全量测试（2264 项，系统 python3 3.9 与 3.12 均通过，约 5 分钟）
python3 -m unittest discover -s tests

# 以上两项一次跑完
sh scripts/check.sh

# 协调端：把受控源码包安装到选定 Spark 的用户目录（会改动目标节点）
python3 scripts/deploy-controller.py --config <连接配置.json> --node <节点标识>
```

已投入运行的协调端不能直接重装：须先关闭执行开关、停止服务并备份库，安装后重新核验与接管，流程与门禁见 [正式收尾与协调0.72升级验收](docs/正式收尾与协调072升级验收-20261117.md)。

## 目录结构

| 目录 | 内容 |
|---|---|
| `macos/SparkManager/` | SwiftPM 包：`SparkCore`（域模型/RPC/采样）、`SparkManager`（视图）、`Checks`（合约检查） |
| `controller/` | 协调端守护与 RPC、任务/模式/恢复/备份/告警模块 |
| `core/` `agents/` | 节点侧核心库与控制动作（探针、writer 守卫、模型/电源/维护） |
| `tests/` | Python 全量测试与验收桥接夹具 |
| `docs/` | 验收记录（按主题+日期命名）、实施进度流水 |
| `scripts/` | `build-macos.sh`、`deploy-controller.py`、应用图标生成 |
| `设计方案/` | 架构分析、完整实施计划、各子系统实施规格 |

## 文档

- **迭代流水**：[docs/实施进度.md](docs/实施进度.md) —— 每轮版本号、要点与验收链接
- **验收记录**：`docs/` 按主题与日期命名（含正式环境操作证据与回执编号）
- **设计**：`设计方案/` 下的分析与实施规格

## 安全与运维边界

- 默认只读：探针与清单随时可用；写配置需节点控制权交接（writer@generation），执行模式切换需协调端接管（execute_modes），两类开关独立、可归还
- 正式环境操作记录（任务回执、升级备份、接管凭证）保存在操作者本机 `~/Library/Application Support/SparkManager/`，`*.local.json` 不入库；`.gitignore` 同时排除 `build/`、`*.key`
- 协调端升级走门禁：执行开关全关 → 库一致性备份 → 受控安装 → 只读核验 → 重新接管

## 当前状态

- Mac 应用 **0.46.4 / build 66**（正式环境日常使用中）
- 协调端 **0.72.0** · 节点控制组件 **0.7.0** · 只读节点 **0.8.0**
- 版本历史与验收证据见 [docs/实施进度.md](docs/实施进度.md)
