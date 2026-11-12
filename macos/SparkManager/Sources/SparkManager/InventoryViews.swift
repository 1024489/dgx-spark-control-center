import SwiftUI
import SparkCore

struct ModelInventoryView: View {
    @EnvironmentObject var store: AppStore

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("已登记模型与关联容器").font(.title2.bold())
            Text("记录扫描时的模型参数、镜像身份和模型挂载。部署、恢复与存储管理继续开发。").foregroundStyle(.secondary)
            if store.capabilities?.modelInventory != true {
                ContentUnavailableView("管理服务尚未提供资产查询", systemImage: "cube.transparent", description: Text(store.controlError ?? "请连接支持模型资产查询的管理服务。"))
            } else {
                if store.inventoryRefreshing { ProgressView("正在读取已登记资产…") }
                if let error = store.inventoryError { Text("本次扫描未完成：" + error).foregroundStyle(.orange) }
                if let snapshot = store.modelInventory {
                    Text("已读取元数据 \(snapshot.inspectedAssetCount) 项 · 检查未完成 \(snapshot.unresolvedAssetCount) 项").font(.callout).foregroundStyle(.secondary)
                    ForEach(snapshot.nodes.keys.sorted(), id: \.self) { id in
                        if let node = snapshot.nodes[id] { nodeSection(id, node) }
                    }
                    if snapshot.nodes.isEmpty { Text("尚无登记设备，请先配置服务目录。").foregroundStyle(.secondary) }
                } else if !store.inventoryRefreshing && store.inventoryError == nil {
                    Text("尚无资产扫描记录。").foregroundStyle(.secondary)
                }
            }
        }
        .textSelection(.enabled)
        .task(id: store.capabilities?.modelInventory) { await store.refreshInventory() }
    }

    @ViewBuilder
    private func nodeSection(_ id: String, _ node: InventoryNode) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(store.serviceCatalog?.nodes[id]?.label ?? id).font(.title3.bold())
            if !node.online {
                Label("节点清单读取失败，资产状态未知", systemImage: "questionmark.circle").foregroundStyle(.orange)
            } else if node.supported == false {
                Text("该节点不提供模型资产扫描。").foregroundStyle(.secondary)
            } else {
                if let time = node.observedAt { Text("扫描时间 " + Date(timeIntervalSince1970: time).formatted(date: .abbreviated, time: .standard)).font(.caption).foregroundStyle(.secondary) }
                if node.complete == false { Text("部分对象检查未完成，请刷新后核对。").foregroundStyle(.orange) }
                if let assets = node.assets {
                    ForEach(assets.keys.sorted(), id: \.self) { name in
                        if let asset = assets[name] { assetCard(name, asset) }
                    }
                    if assets.isEmpty { Text("已登记范围内未发现容器资产。").foregroundStyle(.secondary) }
                }
            }
        }.padding(18).frame(maxWidth: .infinity, alignment: .leading).background(.background, in: RoundedRectangle(cornerRadius: 14))
    }

    private func assetCard(_ name: String, _ asset: InventoryAsset) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 3) {
                    Text(asset.modelIdentifier ?? name).font(.headline)
                    if asset.modelIdentifier != nil { Text(name).font(.caption).foregroundStyle(.secondary) }
                }
                Spacer()
                Text(asset.state == "running" ? "扫描时运行" : asset.state == "stopped" ? "扫描时停止" : "状态未知").font(.caption)
            }
            HStack {
                Text(asset.registration == "observer" ? "仅观察" : "现有部署登记")
                Text(asset.identityMatches == true ? "部署身份匹配" : asset.identityMatches == false ? "部署身份有变化，请核对" : "部署身份未知")
                    .foregroundStyle(asset.identityMatches == true ? Color.secondary : Color.orange)
            }.font(.caption)
            if asset.error != nil {
                Text("此对象检查未完成。").foregroundStyle(.orange)
            } else {
                LabeledContent("镜像", value: asset.imageRef ?? "未知")
                LabeledContent("模型源路径", value: asset.sourceModelPath ?? "未识别")
                if let image = asset.imageId { Text("镜像身份 " + image).font(.caption.monospaced()).foregroundStyle(.secondary) }
                ForEach((asset.parameters ?? [:]).keys.filter { $0 != "model" }.sorted(), id: \.self) { key in
                    if let value = asset.parameters?[key], let display = scalar(value) { LabeledContent(parameterName(key), value: display) }
                }
            }
        }.padding(14).overlay(RoundedRectangle(cornerRadius: 10).stroke(.quaternary))
    }

    private func parameterName(_ key: String) -> String {
        ["max_model_len": "上下文长度", "gpu_memory_utilization": "引擎内存比例", "tensor_parallel_size": "张量并行数",
         "pipeline_parallel_size": "流水并行数", "dtype": "数据类型", "quantization": "量化方式", "revision": "请求的模型修订", "served_model_name": "服务模型名"][key] ?? key
    }

    private func scalar(_ value: RPCValue) -> String? {
        switch value {
        case let .string(text): return text
        case let .int(number): return String(number)
        case let .number(number): return String(number)
        case let .bool(value): return value ? "是" : "否"
        default: return nil
        }
    }
}
