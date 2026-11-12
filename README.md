# Spark 管理中心

按已审阅的完整计划开发 DGX Spark 原生 Mac 管理应用。当前为 0.3.0 开发版本，独立管理服务已部署，支持真实服务目录、动态模式模板和只读诊断；生产模型控制尚未接管，正式验收以实施记录为准。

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


显式验证已安装的协调服务及只读诊断（会创建并归档临时模板）：

```sh
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks --rpc-live /path/to/connections.local.json
```
