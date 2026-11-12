import SwiftUI
import SparkCore

private typealias InventoryState<Value> = SwiftUI.State<Value>

struct ModelInventoryView: View {
    @EnvironmentObject var store: AppStore
    @InventoryState private var section = "assets"

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Picker("模型页面", selection: $section) {
                Text("已部署资产").tag("assets")
                Text("部署配方").tag("recipes")
            }.pickerStyle(.segmented)
            if section == "assets" { assets }
            else { ModelRecipesView() }
        }
        .task(id: store.capabilities?.modelInventory) { await store.refreshInventory() }
        .task(id: store.searchSelection?.id) {
            if store.searchSelection?.kind == .recipe { section = "recipes" }
            else if store.searchSelection?.kind == .asset { section = "assets" }
        }
        .onChange(of: section) { _, value in
            if value == "assets" && store.searchSelection?.kind == .recipe || value == "recipes" && store.searchSelection?.kind == .asset { store.clearSearchSelection() }
        }
    }

    private var assets: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("已登记模型与关联容器").font(.title2.bold())
            Text("记录扫描时的模型参数、镜像身份和模型挂载。部署、恢复与存储管理继续开发。").foregroundStyle(.secondary)
            if store.capabilities?.modelInventory != true {
                ContentUnavailableView("管理服务尚未提供资产查询", systemImage: "cube.transparent", description: Text(store.controlError ?? "请连接支持模型资产查询的管理服务。"))
            } else {
                if store.inventoryRefreshing { ProgressView("正在读取已登记资产…") }
                if let error = store.inventoryError { Text("本次扫描未完成：" + error).foregroundStyle(.orange) }
                if let snapshot = store.modelInventory {
                    Text("容器元数据已读取 \(snapshot.inspectedAssetCount) 项 · 容器检查未完成 \(snapshot.unresolvedAssetCount) 项").font(.callout).foregroundStyle(.secondary)
                    Text("模型配置已读取 \(snapshot.configurationReadCount) 组 · 未提供或未读取 \(snapshot.configurationUnavailableCount) 组").font(.callout).foregroundStyle(.secondary)
                    ForEach(snapshot.nodes.keys.filter { store.searchSelection?.kind != .asset || store.searchSelection?.parentId == $0 }.sorted(), id: \.self) { id in
                        if let node = snapshot.nodes[id] { nodeSection(id, node) }
                    }
                    if snapshot.nodes.isEmpty { Text("尚无登记设备，请先配置服务目录。").foregroundStyle(.secondary) }
                } else if !store.inventoryRefreshing && store.inventoryError == nil {
                    Text("尚无资产扫描记录。").foregroundStyle(.secondary)
                }
            }
        }
        .textSelection(.enabled)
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
                    ForEach(assets.keys.filter { store.matchesSearch(.asset, objectId: $0, parentId: id) }.sorted(), id: \.self) { name in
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
                if asset.modelIdentifier != nil { modelConfiguration(asset.modelFiles) }
            }
        }.padding(14).overlay(RoundedRectangle(cornerRadius: 10).stroke(.quaternary))
    }

    private func parameterName(_ key: String) -> String {
        ["max_model_len": "上下文长度", "gpu_memory_utilization": "引擎内存比例", "tensor_parallel_size": "张量并行数",
         "pipeline_parallel_size": "流水并行数", "dtype": "数据类型", "quantization": "量化方式", "revision": "请求的模型修订", "served_model_name": "服务模型名"][key] ?? key
    }

    @ViewBuilder
    private func modelConfiguration(_ files: ModelFileMetadata?) -> some View {
        Divider()
        Text("主机模型配置").font(.subheadline.bold())
        if let files, files.configurationRead {
            let architecture = (files.architectures ?? []).joined(separator: "、")
            LabeledContent("模型类型", value: files.modelType ?? "未知")
            LabeledContent("架构", value: architecture.isEmpty ? "未知" : architecture)
            LabeledContent("配置数据类型", value: files.dtype ?? "未知")
            LabeledContent("配置上下文上限", value: files.maxPositionEmbeddings.map(String.init) ?? "未知")
            LabeledContent("配置声明修订", value: files.declaredRevision ?? "未声明")
            if let quantization = files.quantization, !quantization.isEmpty {
                ForEach(quantization.keys.sorted(), id: \.self) { key in
                    if let value = quantization[key], let display = scalar(value) { LabeledContent("量化 · " + quantizationName(key), value: display) }
                }
            } else { LabeledContent("配置量化方式", value: "未知") }
            if let hash = files.configSha256 { Text("配置 SHA-256 " + hash).font(.caption.monospaced()).foregroundStyle(.secondary) }
            Text("当前核对的是主机配置；权重内容尚未校验。").font(.caption).foregroundStyle(.secondary)
        } else if let files {
            Text(configurationReason(files.reason)).font(.callout).foregroundStyle(.orange)
        } else {
            Text("采集组件尚未提供模型文件信息。").font(.callout).foregroundStyle(.secondary)
        }
    }

    private func quantizationName(_ key: String) -> String {
        ["method": "方法", "algorithm": "算法", "bits": "位数", "group_size": "分组大小"][key] ?? key
    }

    private func configurationReason(_ reason: String?) -> String {
        switch reason {
        case "deployment_identity_unverified": return "部署身份待核对，未读取模型配置。"
        case "model_path_unknown": return "模型路径尚未识别。"
        case "outside_model_mount", "unregistered_model_mount": return "模型配置不在登记挂载范围内。"
        case "config_changed_during_read": return "读取期间配置发生变化，请重新扫描。"
        case "deadline_exceeded": return "本次配置扫描已超时。"
        default: return "模型配置尚未读取，请核对文件或重新扫描。"
        }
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
