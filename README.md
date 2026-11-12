# Spark 管理中心

按已审阅的完整计划开发 DGX Spark 原生 Mac 管理应用。当前Mac构建包为0.13.0，协调服务为0.14.0，三台只读节点为0.8.0。支持真实服务目录、动态模式模板、只读诊断、模型资产与配方管理；原生文件校验入口含基线选择、完整读取预览、统一持久提交和任务结果。配方新建、编辑、复制、归档及平台检查使用同一待确认槽位，绑定认证身份及完整请求。原生配置与文件任务均已完成跨进程恢复实连检查。生产模型控制、实际部署恢复及完整v1.0尚未验收。

原生用量筛选、趋势、明细及CSV/覆盖说明导出已接入正式服务。六组真实日统计、两日100条分页与结束边界通过ManagementClient对账；原生按钮导出的9行CSV与独立参考逐字节一致。已部署后端549项Python全量及89%合计行覆盖率通过；当前195项Swift合约通过，正式用量对账此前已在0.13.1实连通过。0.12.1保留整个所选日期范围中的未知空白。模型页已分为资产和配方两个分区，四个动态模板、新建模式表单、文件基线预览及配方按钮名称已在真实界面核对。详见[原生界面验收](docs/原生用量与配置界面验收-20261112.md)及[正式用量接入与数据库恢复](docs/正式用量接入与数据库恢复-20261112.md)。

约334GB双机DeepSeek原任务已完成96/96文件，两机各48分片、索引和模型配置摘要一致；目前共有4条完整本地基线，配方仍待平台兼容和部署恢复验证。协调升级前的稳定数据库已另存Mac，含在途状态的此前快照也完成隔离恢复读取。旧驾驶舱仍为千问＋视频可用，本应用的设备控制保持关闭。

只读节点0.8提供固定本机Docker的镜像和包文件元数据查询，两节点×两模型的四样本已通过受限身份实连；停止的容器也能查询。部分版本仍未确认，全部保留deployment_verified=false，不能据此宣称模型兼容或可部署。节点阶段详见[运行时元数据验收](docs/运行时元数据读取接入与验收-20261112.md)。

协调0.13.1新增绑定配方修订、完整权重基线及连接身份的平台检查任务。三项正式配方均已按原编号完成并独立回验，结论均为仍需验证；Docker不同存储后端的本地镜像ID差异不会单独认定内容不兼容。25项任务与6份平台检查结果的阶段快照已稳定备份到Mac，17张表及全部行的隔离恢复读取通过。Mac0.13已接入基线选择、检查预览、历史规则报告与任务终态报告；双机检查已由真实GUI提交并完成，确认超时及原主记录跨进程恢复通过。后续运行时接入阶段独立回读现为28项任务、9份平台报告、无在途任务及资源锁，控制保护不变。详情和未完成边界见[配方平台检查验收](docs/配方平台检查任务接入与验收-20261112.md)及[原生平台检查验收](docs/原生平台检查接入与验收-20261112.md)。

固定镜像隔离导入驱动已接入独立节点控制RPC。三台控制组件0.6已实际关闭升级，仍为legacy归属、runtime_probes=false；9份源码逐节点独立重算摘要一致，四类保护文件与原操作记录不变，该节点升级阶段管理数据库为27任务且无在途或资源锁。协调0.14已接入持久运行时任务、预览及显式恢复，正式预览与关闭拒绝通过；当前549项Python全量通过，合计行覆盖率89%，协调运行时任务95%、传输97%。19表、28任务、9平台报告、4完整基线的稳定备份已隔离恢复读取。实际包导入、模型加载和推理尚未验证，配方仍不可部署；详见[协调运行时任务验收](docs/协调运行时任务与关闭接入验收-20261112.md)；见[驱动阶段记录](docs/隔离运行时验证驱动与验收-20261112.md)及[控制通道与关闭升级验收](docs/运行时控制通道与关闭升级验收-20261112.md)。

真实CPU隔离容器已运行并清理，正式任务按当前四包规则为failed：vLLM、Torch、Transformers导入成功，Ray为ModuleNotFoundError，尚未定位具体缺失模块。关闭后原回执可读，三节点已归还legacy，旧千问＋视频可用。当前30任务、10平台报告、1运行时引用、无在途/资源锁；协调19表及head两份原动作库均已备份到Mac并隔离恢复。详见[实机隔离导入与关闭归还](docs/实机隔离导入与关闭归还验收-20261112.md)。下一步按明确配方后端区分必需/可选依赖；Mac运行时入口、GPU模型验证和完整v1.0继续实施。

- [完整计划](设计方案/DGX%20Spark%20管理应用完整实施计划.md)
- [实施进度](docs/实施进度.md)
- [当前基线](docs/现状基线-20261112.md)
- [真实管理服务接入](docs/管理服务接入与验收-20261112.md)

## 本地构建与检查

```sh
sh scripts/check.sh
sh scripts/build-macos.sh
open 'build/Spark 管理中心.app'
```

SwiftPM 工程支持 Command Line Tools 构建。开发包采用本机 ad-hoc 签名，不代表已取得 Developer ID 或公证。连接配置导入后存放于用户应用支持目录，只保留 SSH 密钥引用；主机指纹需事先核对。

Python 核心测试使用临时数据库，不连接生产；Swift 合约默认不连接设备。显式实机采样可运行：

```sh
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks --live /path/to/connections.local.json agents/readonly_probe.py
```

应用和设备配置、运行数据、密钥、权重及生成媒体不应提交到版本库。

三台节点的只读目录、专用受限身份和四种模板接入情况见 [节点目录接入与验收](docs/节点目录接入与验收-20261112.md)。模式保存与设备变更分开，服务目录变化后需要保存并检查新的模式修订。

三台独立控制组件为0.6.0并已准备控制权保护，当前归属legacy、新控制关闭。专用SSH、原实现保留、撤销和重新准备已实测，早期0.5阶段见[控制权保护与恢复验收](docs/控制权保护准备与恢复验收-20261112.md)，最新0.6见[关闭升级验收](docs/运行时控制通道与关闭升级验收-20261112.md)。协调服务已接入配置驱动的执行工厂，当前execute_modes=false；原生确认、重启恢复、查询和未受理提交撤销已实测，见[原生提交流程验收](docs/原生模式提交流程验收-20261112.md)。

旧Mac CLI及HTTP现已安装持久写入归属保护，准备、撤销、重新准备与三节点控制权往返均已实测。最终仍为legacy归属，协调执行关闭；本次没有提交模式任务。详见[控制权往返与旧Mac入口验收](docs/控制权往返与旧Mac入口保护验收-20261112.md)。

来源预览阶段（三台只读0.6.0）已实际读回11个登记容器资产及6组主机模型配置，并按固定服务绑定解析4项模型来源。配置SHA-256不等于权重校验，清单不自动授予管理权限；见[模型来源预览验收](docs/模型来源预览接入与验收-20261112.md)及[模型文件识别与配方规格](设计方案/模型文件识别与配方实施规格.md)。当前只读0.7升级仍保留保护策略原字节。

协调0.9.0已登记千问单机、DeepSeek双机两项草稿，实际完成复制、参数修订、差异查询和归档；同编号重试复用原任务。模型均未部署，见[配方修订与任务验收](docs/模型配方修订与任务验收-20261112.md)。

原生0.10已通过主记录真实落盘、进程退出、另一进程精确恢复及5项临时配置任务验收；临时草稿已归档，原有两项草稿保留，见[统一提交与配方编辑验收](docs/原生统一提交与配方编辑验收-20261112.md)。

协调0.10已接入完整文件校验持久任务，包含读取进度、文件边界取消、断线后的请求关闭确认、原连接固定和原子完整基线。第一次本地摘要不代表官方来源或部署兼容认证；实际整文件任务、回读和剩余范围见[完整权重文件任务验收](docs/完整权重文件任务验收-20261112.md)。

原生0.11已完成文件计划/基线/回执实连查询、原主记录跨进程恢复、排队取消和阶段断点恢复检查。千问3分片约21.9GB已建立完整本地基线，双机DeepSeek的96文件任务仍在运行；见[原生文件校验与大模型基线](docs/原生文件校验与大模型基线-20261112.md)。

下一版用量核心已具备区间筛选、缺失状态、冻结分页/CSV和批准源隔离读取；六组真实日统计与旧驾驶舱同源对账一致。当前仅在独立验证目录运行，正式协调0.11尚未接入，原生用量页面继续实施；见[API用量冻结查询与对账](docs/API用量冻结查询与同源对账-20261112.md)。

## 后续增加或调整模式

现有三种模式是初始模板，数量和名称不写死。已有服务的分工调整，可在“运行模式”中复制或新建模板、选择设备与服务目标、保存新修订并检查影响。旧修订和已提交任务保留原配置；保存模板不会改变设备。当前应用已具备模板管理和预检查，真实模型切换仍待接管。

新增引擎或服务类型需先具备对应部署配方、停启驱动、健康检查和恢复规则，再供模式引用。这一类接入可能需要更新管理组件；单纯增加现有服务组合不需要重新打包Mac应用。完整规则见[计划第3.4节](设计方案/DGX%20Spark%20管理应用完整实施计划.md#34-模式扩展与变更管理)。


显式验证已安装的协调服务及只读诊断（会创建并归档临时模板）：

```sh
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks --rpc-live /path/to/connections.local.json
```

显式实连查询模型资产（只读，不创建任务）：

```sh
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks --inventory-live /path/to/connections.local.json
```

实连核对主机模型配置与来源（同样只读）：

```sh
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks --model-files-live /path/to/connections.local.json
```

原生配方只读实连检查（要求已有单机和双机草稿，不创建配置或部署模型）：

```sh
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks --recipes-live /path/to/connections.local.json
```

原生文件计划、基线和完整回执只读实连检查（需要已有单机/双机及向量基线）：

```sh
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks --weights-live /path/to/connections.local.json
```

开发阶段的原生文件提交恢复验收会创建一次完整向量对比请求；需有其他长任务使其保持排队，随后另一进程按原主记录恢复并取消此测试请求。再次恢复只查询原任务，不生成新编号：

```sh
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks --weight-submit-live /path/to/connections.local.json
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks --weight-recover-live /path/to/connections.local.json
```

开发阶段的跨进程配置验收：第一条命令创建临时草稿并保留待确认记录，第一进程正常结束后再运行第二条恢复、修订、复制和归档；需要管理员，只在设备执行关闭时运行，不部署模型。已有验收记录时不会重新生成请求。

```sh
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks --recipe-submit-live /path/to/connections.local.json
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks --recipe-recover-live /path/to/connections.local.json
```
