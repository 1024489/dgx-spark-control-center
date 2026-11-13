import Foundation
import SparkCore

func nodeStorageFixture() -> [String: RPCValue] {
    let counts: [String: RPCValue] = ["observed_logical_bytes": .int(7), "observed_allocated_bytes": .int(4096), "observed_files": .int(1)]
    var root = counts
    root.merge(["category": .string("model_weights"), "path": .string("/tmp/models"), "identity": .object(["device": .int(1), "inode": .int(2)]), "status": .string("available"), "complete": .bool(true), "reasons": .array([]), "overlap_detected": .bool(false)]) { _, b in b }
    var configured = counts; configured.merge(["status": .string("available"), "complete": .bool(true), "root_count": .int(1)]) { _, b in b }
    let unknown: [String: RPCValue] = ["status": .string("not_configured"), "complete": .bool(false), "root_count": .int(0), "observed_logical_bytes": .null, "observed_allocated_bytes": .null, "observed_files": .null]
    var total = counts; total["overlap_detected"] = .bool(false); total["nonexclusive_files"] = .int(0)
    let inventory: [String: RPCValue] = ["schema_version": .int(1), "scope": .string("registered_roots_and_docker_images"), "sampled_at": .number(100), "supported": .bool(true), "complete": .bool(true), "roots": .object(["models": .object(root)]), "categories": .object(["model_weights": .object(configured), "node_logs": .object(unknown), "node_caches": .object(unknown)]), "filesystems": .array([.object(["device": .int(1), "total_bytes": .int(1_000_000), "available_bytes": .int(500_000)])]), "unique_registered_files": .object(total), "docker_images": .object(["status": .string("available"), "layers_bytes": .int(150), "complete": .bool(true), "items": .array([.object(["id": .string("sha256:"+String(repeating: "a", count: 64)), "logical_bytes": .int(100), "shared_bytes": .int(50), "unique_bytes": .int(50), "container_references": .int(1)])])]), "limitations": .array([.string("metadata_is_not_atomic_snapshot"), .string("image_sizes_include_shared_layers")])]
    return ["schema_version": .int(1), "registry_revision": .int(4), "node_id": .string("head"), "status": .string("available"), "received_at": .number(101), "storage": .object(inventory)]
}

func nodeStorageChecks() throws {
    let raw = nodeStorageFixture(), report = try NodeStorageReport(raw: raw)
    try report.validate(nodeID: "head", registryRevision: 4)
    expect(report.inventory?.categories["model_weights"]?.counts.logicalBytes == 7, "节点权重容量保持实际观察值")
    expect(report.inventory?.categories["node_logs"]?.counts.logicalBytes == nil, "未登记日志目录保持未知")
    expect(report.inventory?.images.first?.uniqueBytes == 50 && report.inventory?.layersBytes == 150, "共享层与镜像独占估计分开")
    expect(report.inventory?.roots["models"]?.counts.allocatedBytes == 4096, "逻辑大小与实际分配大小分别保留")
    rejects("节点容量不能套用到另一台设备") { try report.validate(nodeID: "worker", registryRevision: 4) }
    rejects("节点容量不能套用到另一个目录修订") { try report.validate(nodeID: "head", registryRevision: 5) }
    let encoded = try JSONEncoder().encode(RPCValue.object(raw))
    let decoded = try JSONDecoder().decode(NodeStorageReport.self, from: encoded)
    expect(decoded.nodeID == "head" && decoded.registryRevision == 4, "真实JSON协议可解码节点身份")
    var newlineNode = raw; newlineNode["node_id"] = .string("head\n")
    rejects("节点身份末尾换行不能被正则结束锚点接受") { _ = try NodeStorageReport(raw: newlineNode) }
    var missing = raw; missing["status"] = .string("unavailable"); missing["storage"] = .null
    let missingReport = try NodeStorageReport(raw: missing)
    expect(missingReport.inventory == nil, "旧节点和连接失败不能转为零容量")
    for (key, value) in [("schema_version", RPCValue.int(2)), ("registry_revision", .bool(true)), ("node_id", .string("../head")), ("status", .string("healthy")), ("received_at", .number(.infinity)), ("unknown", .bool(true)), ("storage", .null)] {
        var bad = raw; bad[key] = value
        rejects("节点容量拒绝错误外层字段："+key) { _ = try NodeStorageReport(raw: bad) }
    }
    guard case let .object(original)? = raw["storage"] else { fatalError("夹具缺少存储对象") }
    func rejecting(_ description: String, _ mutate: (inout [String: RPCValue]) -> Void) {
        var inventory = original; mutate(&inventory); var bad = raw; bad["storage"] = .object(inventory)
        rejects(description) { _ = try NodeStorageReport(raw: bad) }
    }
    for (key, value) in [("scope", RPCValue.string("whole_disk")), ("sampled_at", .int(-1)), ("supported", .int(1)), ("complete", .int(1)), ("limitations", .array([])), ("filesystems", .array([])), ("unique_registered_files", .null), ("categories", .object([:])), ("unknown", .bool(true))] {
        rejecting("节点容量拒绝缺失或错误统计范围："+key) { $0[key] = value }
    }
    rejecting("去重总量不能把已知非空目录归零") { inventory in
        if case var .object(total)? = inventory["unique_registered_files"] { for key in ["observed_logical_bytes", "observed_allocated_bytes", "observed_files"] { total[key] = .int(0) }; inventory["unique_registered_files"] = .object(total) }
    }
    rejecting("分类汇总不能低于任何成员目录") { inventory in
        if case var .object(categories)? = inventory["categories"], case var .object(category)? = categories["model_weights"] { category["observed_logical_bytes"] = .int(0); categories["model_weights"] = .object(category); inventory["categories"] = .object(categories) }
    }
    for target in ["category", "total"] {
        rejecting("节点总量必须与同分类多根的并集一致："+target) { inventory in
            if case var .object(roots)? = inventory["roots"], case var .object(root)? = roots["models"] {
                root["path"] = .string("/tmp/models2"); root["identity"] = .object(["device": .int(1), "inode": .int(3)]); roots["models2"] = .object(root); inventory["roots"] = .object(roots)
            }
            if case var .object(categories)? = inventory["categories"], case var .object(category)? = categories["model_weights"] {
                category["root_count"] = .int(2)
                if target == "category" { category["observed_logical_bytes"] = .int(14); category["observed_allocated_bytes"] = .int(8192); category["observed_files"] = .int(2) }
                categories["model_weights"] = .object(category); inventory["categories"] = .object(categories)
            }
            if target == "total", case var .object(total)? = inventory["unique_registered_files"] { total["observed_logical_bytes"] = .int(14); total["observed_allocated_bytes"] = .int(8192); total["observed_files"] = .int(2); inventory["unique_registered_files"] = .object(total) }
        }
    }
    rejecting("文件系统设备必须匹配登记目录") { $0["filesystems"] = .array([.object(["device": .int(2), "total_bytes": .int(100), "available_bytes": .int(50)])]) }
    rejecting("文件系统可用空间不能超过总量") { $0["filesystems"] = .array([.object(["device": .int(1), "total_bytes": .int(100), "available_bytes": .int(101)])]) }
    rejecting("未知共享量不能同时报告独占空间") { inventory in
        if case var .object(images)? = inventory["docker_images"], case let .array(items)? = images["items"], case var .object(image) = items[0] { image["shared_bytes"] = .null; images["items"] = .array([.object(image)]); inventory["docker_images"] = .object(images) }
    }
    rejecting("镜像身份不能包含末尾控制字符") { inventory in
        if case var .object(images)? = inventory["docker_images"], case let .array(items)? = images["items"], case var .object(image) = items[0] { image["id"] = .string("sha256:"+String(repeating: "a", count: 64)+"\n"); images["items"] = .array([.object(image)]); inventory["docker_images"] = .object(images) }
    }
    rejecting("目录路径不能包含上级跳转") { inventory in
        if case var .object(roots)? = inventory["roots"], case var .object(root)? = roots["models"] { root["path"] = .string("/tmp/../models"); roots["models"] = .object(root); inventory["roots"] = .object(roots) }
    }
    var partial = original
    if case var .object(images)? = partial["docker_images"], case let .array(items)? = images["items"], case var .object(image) = items[0] { image["shared_bytes"] = .null; image["unique_bytes"] = .null; images["items"] = .array([.object(image)]); images["status"] = .string("partial"); images["complete"] = .bool(false); partial["docker_images"] = .object(images) }
    partial["complete"] = .bool(false)
    var partialRaw = raw; partialRaw["status"] = .string("partial"); partialRaw["storage"] = .object(partial)
    let partialReport = try NodeStorageReport(raw: partialRaw)
    expect(partialReport.inventory?.images.first?.uniqueBytes == nil, "共享量缺失时部分结果仍可读且独占量未知")
    let unsupported: [String: RPCValue] = ["schema_version": .int(1), "scope": .string("registered_roots_and_docker_images"), "sampled_at": .number(100), "supported": .bool(false), "complete": .bool(false), "roots": .object([:]), "categories": .object([:]), "filesystems": .array([]), "unique_registered_files": .null, "docker_images": .object(["status": .string("unsupported"), "layers_bytes": .null, "items": .array([]), "complete": .bool(false)]), "limitations": .array([.string("node_kind_unsupported")])]
    var unsupportedRaw = raw; unsupportedRaw["status"] = .string("unsupported"); unsupportedRaw["storage"] = .object(unsupported)
    let unsupportedReport = try NodeStorageReport(raw: unsupportedRaw)
    expect(unsupportedReport.inventory?.supported == false, "不支持节点保留明确能力边界")
    func caps(_ role: String, _ enabled: Bool?) throws -> ControllerCapabilities {
        var result: [String: Any] = ["protocol_version": 1, "server_version": "0.25.0", "identity": "uid:501", "role": role, "author_modes": false, "execute_modes": false, "inspect": true]
        if let enabled { result["node_storage"] = enabled }
        return try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "s", "ok": true, "result": result]), requestID: "s")
    }
    let adminCaps = try caps("admin", true)
    expect(adminCaps.allowsNodeStorageRead, "节点存储仅在明确能力与管理员身份下开放")
    for cap in [try caps("admin", nil), try caps("admin", false), try caps("viewer", true), try caps("operator", true)] { expect(!cap.allowsNodeStorageRead, "旧协议和非管理员不读取节点私有路径") }
}

func nodeStorageCandidateChecksIfRequested() throws {
    guard let path = ProcessInfo.processInfo.environment["SPARK_NODE_STORAGE_CANDIDATE"] else { return }
    let bytes = try Data(contentsOf: URL(fileURLWithPath: path))
    guard let replies = try JSONSerialization.jsonObject(with: bytes) as? [String: Any] else { throw ValidationError("候选进程回执缺失") }
    let before = checks
    for (key, state) in [("available", "available"), ("partial", "partial"), ("unavailable", "partial")] {
        guard let raw = replies[key] else { throw ValidationError("候选回执缺少实际执行场景") }
        let report: NodeStorageReport = try RPCCodec.decode(JSONSerialization.data(withJSONObject: raw), requestID: "isolated-storage")
        try report.validate(nodeID: "head", registryRevision: 1)
        expect(report.status == state, "实际候选回执保留完整、部分与Docker故障状态："+key)
        expect(report.inventory?.categories["model_weights"]?.counts.logicalBytes == 1_048_576 + "isolated-weights".utf8.count, "实际稀疏文件与权重逻辑量解码一致："+key)
        expect(report.inventory?.categories["node_logs"]?.counts.logicalBytes == 12, "实际日志字节数解码一致："+key)
        expect(report.inventory?.categories["node_caches"]?.counts.logicalBytes == nil, "实际未配置缓存保持未知："+key)
        expect(report.inventory?.nonexclusiveFiles == 1 && report.inventory?.filesystems.count == 1, "实际硬链接与文件系统去重证据一致："+key)
    }
    print("节点完整包独立进程回执原生解码通过：\(checks-before)项；Docker为合成注入，未查询正式节点。")
}
