import Foundation

private let nodeStorageCountKeys: Set<String> = ["observed_logical_bytes", "observed_allocated_bytes", "observed_files"]
private let nodeStorageKinds: Set<String> = ["model_weights", "node_logs", "node_caches"]
private func nsObject(_ value: RPCValue?) throws -> [String: RPCValue] {
    guard case let .object(v) = value else { throw ValidationError("节点存储对象缺失") }; return v
}
private func nsFields(_ raw: [String: RPCValue], _ keys: Set<String>) throws {
    guard Set(raw.keys) == keys else { throw ValidationError("节点存储字段缺失或当前应用不支持") }
}
private func nsInt(_ value: RPCValue?, maximum: Int = Int.max) throws -> Int {
    guard case let .int(n) = value, n >= 0, n <= maximum else { throw ValidationError("节点存储整数无效") }; return n
}
private func nsBool(_ value: RPCValue?) throws -> Bool {
    guard case let .bool(v) = value else { throw ValidationError("节点存储状态格式无效") }; return v
}
private func nsText(_ value: RPCValue?, pattern: String) throws -> String {
    guard case let .string(s) = value, s.range(of: pattern, options: .regularExpression) != nil else { throw ValidationError("节点存储标识无效") }; return s
}
private func nsArray(_ value: RPCValue?, maximum: Int) throws -> [RPCValue] {
    guard case let .array(v) = value, v.count <= maximum else { throw ValidationError("节点存储列表缺失或超限") }; return v
}
private func nsLabels(_ value: RPCValue?) throws -> [String] {
    let labels = try nsArray(value, maximum: 32).map { try nsText($0, pattern: "^[a-z][a-z0-9_]{0,127}$") }
    guard Set(labels).count == labels.count else { throw ValidationError("节点存储原因重复") }; return labels
}
private func nsTime(_ value: RPCValue?) throws -> Double {
    let n: Double
    switch value { case let .int(v): n = Double(v); case let .number(v): n = v; default: throw ValidationError("节点存储时间格式无效") }
    guard n.isFinite, (0...253_402_300_799).contains(n) else { throw ValidationError("节点存储时间无效") }; return n
}
private func nsRequire(_ condition: Bool) throws {
    guard condition else { throw ValidationError("节点容量与状态、登记目录或统计范围不一致") }
}

public struct NodeStorageCounts {
    public let logicalBytes: Int?, allocatedBytes: Int?, files: Int?
    fileprivate init(_ raw: [String: RPCValue], unknown: Bool) throws {
        if unknown {
            try nsRequire(nodeStorageCountKeys.allSatisfy { raw[$0] == .null })
            logicalBytes = nil; allocatedBytes = nil; files = nil
        } else {
            logicalBytes = try nsInt(raw["observed_logical_bytes"]); allocatedBytes = try nsInt(raw["observed_allocated_bytes"]); files = try nsInt(raw["observed_files"], maximum: 20_000)
            try nsRequire(files != 0 || (logicalBytes == 0 && allocatedBytes == 0))
        }
    }
    fileprivate func validate(members: [NodeStorageCounts]) throws {
        for (value, parts) in [(logicalBytes, members.compactMap(\.logicalBytes)), (allocatedBytes, members.compactMap(\.allocatedBytes)), (files, members.compactMap(\.files))] {
            let sum = parts.reduce(0) { current, next in let (n, overflow) = current.addingReportingOverflow(next); return overflow ? Int.max : n }
            guard let value, let largest = parts.max(), largest <= value, value <= sum else { throw ValidationError("去重容量超出已观察目录范围") }
        }
    }
}

public struct NodeStorageRoot {
    public let category: String, path: String, status: String, reasons: [String], device: Int
    public let complete: Bool, overlapDetected: Bool, counts: NodeStorageCounts
    fileprivate init(_ raw: [String: RPCValue]) throws {
        try nsFields(raw, nodeStorageCountKeys.union(["category", "path", "identity", "status", "complete", "reasons", "overlap_detected"]))
        category = try nsText(raw["category"], pattern: "^[a-z_]+$"); try nsRequire(nodeStorageKinds.contains(category))
        guard case let .string(p)? = raw["path"], p.count <= 4096, p.hasPrefix("/"), p.count > 1, !p.unicodeScalars.contains(where: { $0.value < 32 }), p.dropFirst().components(separatedBy: "/").allSatisfy({ !["", ".", ".."].contains($0) }) else { throw ValidationError("登记存储路径不是规范绝对目录") }; path = p
        let identity = try nsObject(raw["identity"]); try nsFields(identity, ["device", "inode"]); device = try nsInt(identity["device"]); _ = try nsInt(identity["inode"])
        status = try nsText(raw["status"], pattern: "^(available|partial|unavailable)$"); complete = try nsBool(raw["complete"]); overlapDetected = try nsBool(raw["overlap_detected"]); reasons = try nsLabels(raw["reasons"])
        try nsRequire(complete == (status == "available") && complete == reasons.isEmpty)
        counts = try NodeStorageCounts(raw, unknown: status == "unavailable")
    }
}

public struct NodeStorageCategory {
    public let status: String, complete: Bool, rootCount: Int, counts: NodeStorageCounts
    fileprivate init(_ raw: [String: RPCValue], roots: [NodeStorageRoot]) throws {
        try nsFields(raw, nodeStorageCountKeys.union(["status", "complete", "root_count"]))
        let available = roots.filter { $0.status != "unavailable" }
        let expected = roots.isEmpty ? "not_configured" : available.isEmpty ? "unavailable" : roots.allSatisfy(\.complete) ? "available" : "partial"
        status = try nsText(raw["status"], pattern: "^[a-z_]+$"); complete = try nsBool(raw["complete"]); rootCount = try nsInt(raw["root_count"], maximum: 128)
        try nsRequire(status == expected && complete == (expected == "available") && rootCount == roots.count)
        counts = try NodeStorageCounts(raw, unknown: available.isEmpty)
        if !available.isEmpty { try counts.validate(members: available.map(\.counts)) }
    }
}

public struct NodeStorageFilesystem: Identifiable {
    public let id: Int, totalBytes: Int, availableBytes: Int
    fileprivate init(_ raw: [String: RPCValue]) throws {
        try nsFields(raw, ["device", "total_bytes", "available_bytes"])
        id = try nsInt(raw["device"]); totalBytes = try nsInt(raw["total_bytes"]); availableBytes = try nsInt(raw["available_bytes"], maximum: totalBytes)
    }
}

public struct NodeStorageImage: Identifiable {
    public let id: String, logicalBytes: Int, sharedBytes: Int?, uniqueBytes: Int?, containerReferences: Int?
    fileprivate init(_ raw: [String: RPCValue], complete: Bool) throws {
        try nsFields(raw, ["id", "logical_bytes", "shared_bytes", "unique_bytes", "container_references"])
        id = try nsText(raw["id"], pattern: "^sha256:[0-9a-f]{64}$"); logicalBytes = try nsInt(raw["logical_bytes"])
        if raw["shared_bytes"] == .null {
            try nsRequire(raw["unique_bytes"] == .null && !complete); sharedBytes = nil; uniqueBytes = nil
        } else {
            sharedBytes = try nsInt(raw["shared_bytes"], maximum: logicalBytes); uniqueBytes = try nsInt(raw["unique_bytes"])
            try nsRequire(uniqueBytes == logicalBytes - sharedBytes!)
        }
        if raw["container_references"] == .null { try nsRequire(!complete); containerReferences = nil }
        else { containerReferences = try nsInt(raw["container_references"]) }
    }
}

public struct NodeStorageInventory {
    public let sampledAt: Double, supported: Bool, complete: Bool, roots: [String: NodeStorageRoot], categories: [String: NodeStorageCategory], filesystems: [NodeStorageFilesystem]
    public let uniqueCounts: NodeStorageCounts?, nonexclusiveFiles: Int?, overlapDetected: Bool?
    public let dockerStatus: String, layersBytes: Int?, images: [NodeStorageImage], limitations: [String]
    fileprivate init(_ raw: [String: RPCValue]) throws {
        try nsFields(raw, ["schema_version", "scope", "sampled_at", "supported", "complete", "roots", "categories", "filesystems", "unique_registered_files", "docker_images", "limitations"])
        try nsRequire(raw["schema_version"] == .int(1) && raw["scope"] == .string("registered_roots_and_docker_images"))
        sampledAt = try nsTime(raw["sampled_at"]); supported = try nsBool(raw["supported"]); complete = try nsBool(raw["complete"]); limitations = try nsLabels(raw["limitations"]); try nsRequire(!limitations.isEmpty)
        let rootObjects = try nsObject(raw["roots"]), categoryObjects = try nsObject(raw["categories"])
        try nsRequire(rootObjects.count <= 128)
        roots = try rootObjects.mapValues { try NodeStorageRoot(nsObject($0)) }
        for key in roots.keys { _ = try nsText(.string(key), pattern: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$") }
        filesystems = try nsArray(raw["filesystems"], maximum: 128).map { try NodeStorageFilesystem(nsObject($0)) }
        let docker = try nsObject(raw["docker_images"]); try nsFields(docker, ["status", "layers_bytes", "items", "complete"])
        dockerStatus = try nsText(docker["status"], pattern: "^(available|partial|unavailable|unsupported)$")
        let dockerComplete = try nsBool(docker["complete"]); try nsRequire(dockerComplete == (dockerStatus == "available"))
        layersBytes = docker["layers_bytes"] == .null ? nil : try nsInt(docker["layers_bytes"])
        images = try nsArray(docker["items"], maximum: 4096).map { try NodeStorageImage(nsObject($0), complete: dockerComplete) }
        try nsRequire(Set(images.map(\.id)).count == images.count && (!dockerComplete || layersBytes != nil))
        if ["unavailable", "unsupported"].contains(dockerStatus) { try nsRequire(images.isEmpty && layersBytes == nil) }
        if !supported {
            try nsRequire(roots.isEmpty && categoryObjects.isEmpty && filesystems.isEmpty && raw["unique_registered_files"] == .null && dockerStatus == "unsupported" && !complete)
            categories = [:]; uniqueCounts = nil; nonexclusiveFiles = nil; overlapDetected = nil; return
        }
        try nsRequire(Set(categoryObjects.keys) == nodeStorageKinds && dockerStatus != "unsupported")
        let categoryRoots = roots.values
        categories = try categoryObjects.reduce(into: [:]) { result, item in result[item.key] = try NodeStorageCategory(nsObject(item.value), roots: categoryRoots.filter { $0.category == item.key }) }
        let available = roots.values.filter { $0.status != "unavailable" }, devices = Set(filesystems.map(\.id))
        try nsRequire(devices.count == filesystems.count && devices.isSubset(of: Set(available.map(\.device))) && available.filter(\.complete).allSatisfy { devices.contains($0.device) })
        if available.isEmpty { try nsRequire(raw["unique_registered_files"] == .null); uniqueCounts = nil; nonexclusiveFiles = nil; overlapDetected = nil }
        else {
            let total = try nsObject(raw["unique_registered_files"]); try nsFields(total, nodeStorageCountKeys.union(["overlap_detected", "nonexclusive_files"]))
            let counts = try NodeStorageCounts(total, unknown: false); try counts.validate(members: available.map(\.counts))
            try counts.validate(members: categories.values.filter { ["available", "partial"].contains($0.status) }.map(\.counts)); uniqueCounts = counts
            nonexclusiveFiles = try nsInt(total["nonexclusive_files"], maximum: counts.files!); overlapDetected = try nsBool(total["overlap_detected"])
        }
        try nsRequire(complete == (roots.values.allSatisfy(\.complete) && dockerComplete))
    }
}

public struct NodeStorageReport: Decodable {
    public let nodeID: String, registryRevision: Int, status: String, receivedAt: Double, inventory: NodeStorageInventory?
    public init(raw: [String: RPCValue]) throws {
        try nsFields(raw, ["schema_version", "registry_revision", "node_id", "status", "received_at", "storage"]); try nsRequire(raw["schema_version"] == .int(1))
        nodeID = try nsText(raw["node_id"], pattern: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"); registryRevision = try nsInt(raw["registry_revision"]); try nsRequire(registryRevision > 0)
        receivedAt = try nsTime(raw["received_at"]); status = try nsText(raw["status"], pattern: "^(available|partial|unavailable|unsupported)$")
        if status == "unavailable" { try nsRequire(raw["storage"] == .null); inventory = nil }
        else {
            let value = try NodeStorageInventory(nsObject(raw["storage"])); inventory = value
            try nsRequire(status == (!value.supported ? "unsupported" : value.complete ? "available" : "partial"))
        }
    }
    public init(from decoder: Decoder) throws { try self.init(raw: nsObject(RPCValue(from: decoder))) }
    public func validate(nodeID: String, registryRevision: Int) throws {
        try nsRequire(self.nodeID == nodeID && self.registryRevision == registryRevision)
    }
}

public extension ControllerCapabilities {
    var allowsNodeStorageRead: Bool { nodeStorage == true && role == "admin" }
}

public struct NodeStorageRequest {
    public let nodeID: String, registryRevision: Int, identity: String
    public var parameters: [String: RPCValue] { ["node_id": .string(nodeID), "registry_revision": .int(registryRevision)] }
    public init(nodeID: String, catalog: ServiceCatalog, capabilities: ControllerCapabilities) throws {
        guard capabilities.allowsNodeStorageRead, !capabilities.identity.isEmpty else { throw ValidationError("节点私有容量需要管理员及明确读取能力") }
        guard let revision = catalog.registryRevision, revision > 0, catalog.nodes[nodeID]?.role == "spark" else { throw ValidationError("请选择有效登记修订中的Spark节点") }
        self.nodeID = try nsText(.string(nodeID), pattern: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"); registryRevision = revision; identity = capabilities.identity
    }
    public func read(fetch: ([String: RPCValue]) async throws -> NodeStorageReport) async throws -> NodeStorageReport {
        try Task.checkCancellation()
        let value = try await fetch(parameters)
        try Task.checkCancellation(); try value.validate(nodeID: nodeID, registryRevision: registryRevision)
        return value
    }
}

public extension NodeStorageReport {
    func isFresh(at now: Date) -> Bool {
        guard let inventory, inventory.supported else { return false }
        let date = now.timeIntervalSince1970
        return date.isFinite && (-5...60).contains(date - inventory.sampledAt) && (-5...60).contains(date - receivedAt)
    }
}
