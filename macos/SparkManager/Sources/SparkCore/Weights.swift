import Foundation

private func weightDigest(_ value: String) -> Bool {
    value.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil
}

private func weightTotal(_ values: [Int]) throws -> Int {
    try values.reduce(0) { total, value in
        let (sum, overflow) = total.addingReportingOverflow(value)
        guard value > 0, !overflow else { throw ValidationError("文件大小或合计超出支持范围") }
        return sum
    }
}

public struct WeightFile: Codable, Equatable, Identifiable {
    public var id: String { name }
    public let name: String
    public let size: Int
    public let identity: [String: Int]

    func validate() throws {
        guard name.range(of: "^[A-Za-z0-9][A-Za-z0-9_.-]{0,190}\\.safetensors$", options: .regularExpression) != nil,
              size > 0, Set(identity.keys) == ["device", "inode", "size", "mtime_ns", "ctime_ns"],
              identity.values.allSatisfy({ $0 >= 0 }), identity["size"] == size else { throw ValidationError("权重文件名、大小或实际身份不完整") }
    }
}

public struct WeightIndex: Codable, Equatable {
    public let name: String
    public let sha256: String
    public let identity: [String: Int]
    public let tensorCount: Int
}

public struct WeightManifest: Codable, Equatable {
    public let version: Int
    public let format: String
    public let source: [String: RPCValue]
    public let index: WeightIndex?
    public let files: [WeightFile]
    public let totalBytes: Int
    public let weightsVerified: Bool
    public let trustedSource: Bool
    public let manifestSha256: String

    func validate(expected: [String: RPCValue]) throws {
        guard version == 1, !weightsVerified, !trustedSource, source == expected, weightDigest(manifestSha256),
              (1...4096).contains(files.count), Set(files.map(\.name)).count == files.count else { throw ValidationError("完整文件清单格式或来源不符") }
        for file in files { try file.validate() }
        guard try weightTotal(files.map(\.size)) == totalBytes else { throw ValidationError("文件清单字节数不符") }
        if let index {
            guard format == "safetensors_sharded", index.name == "model.safetensors.index.json", weightDigest(index.sha256),
                  (1...1_000_000).contains(index.tensorCount), Set(index.identity.keys) == ["device", "inode", "size", "mtime_ns", "ctime_ns"],
                  index.identity.values.allSatisfy({ $0 >= 0 }), (1...16*1024*1024).contains(index.identity["size"] ?? 0) else { throw ValidationError("分片索引身份不完整") }
        } else if format != "safetensors_single" || files.count != 1 { throw ValidationError("多分片清单缺少受支持索引") }
    }
}

public struct WeightCheckPlan: Codable {
    public struct Member: Codable {
        public let binding: String
        public let expected: [String: RPCValue]
        public let manifest: WeightManifest
        public let transportPin: String
    }
    public let version: Int
    public let recipeId: String
    public let revision: Int
    public let sourceId: String
    public let sourceRevision: Int
    public let serviceId: String
    public let sourceFingerprint: String
    public let catalogRevision: Int
    public let mode: String
    public let baselineTaskId: String?
    public let nodes: [String: Member]
    public let totalBytes: Int
    public let trustedSource: Bool
    public let planSha256: String
    public var fileCount: Int { nodes.values.reduce(0) { $0 + $1.manifest.files.count } }

    public func validateStructure() throws {
        guard version == 1, !recipeId.isEmpty, revision > 0, !sourceId.isEmpty, sourceRevision > 0, !serviceId.isEmpty,
              weightDigest(sourceFingerprint), catalogRevision > 0, !trustedSource, weightDigest(planSha256), (1...32).contains(nodes.count),
              (mode == "capture" && baselineTaskId == nil) || (mode == "compare" && baselineTaskId?.isEmpty == false) else { throw ValidationError("完整文件计划的身份或范围无效") }
        for (node, spec) in nodes {
            guard !node.isEmpty, !spec.binding.isEmpty, weightDigest(spec.transportPin) else { throw ValidationError("文件参与节点或连接身份无效") }
            try spec.manifest.validate(expected: spec.expected)
        }
        guard try weightTotal(nodes.values.map { $0.manifest.totalBytes }) == totalBytes else { throw ValidationError("所有节点文件合计不符") }
    }

    public func validate(recipe: ModelRecipe, catalogRevision current: Int?, baselineTaskID: String?) throws {
        try validateStructure()
        guard version == 1, recipeId == recipe.id, revision == recipe.revision, sourceId == recipe.sourceId,
              sourceRevision == recipe.sourceRevision, serviceId == recipe.serviceId, sourceFingerprint == recipe.source.fingerprint,
              catalogRevision == current, catalogRevision == recipe.source.registryRevision, !trustedSource, weightDigest(planSha256),
              (1...32).contains(nodes.count), Set(nodes.keys) == Set(recipe.source.members.keys),
              baselineTaskId == baselineTaskID, mode == (baselineTaskID == nil ? "capture" : "compare") else { throw ValidationError("文件预览与配方、来源、目录或所选基线不符，请重新检查") }
        for (node, spec) in nodes {
            guard let source = recipe.source.members[node], spec.binding == source.binding, weightDigest(spec.transportPin),
                  spec.expected["container_id"] == .string(source.containerId), spec.expected["image_id"] == .string(source.imageId),
                  spec.expected["container_config_sha256"] == .string(source.containerConfigSha256) else { throw ValidationError("文件预览参与节点或部署身份不符") }
        }
    }
}

public struct WeightBaselineSummary: Codable, Identifiable {
    public var id: String { taskId }
    public let taskId: String
    public let sourceId: String
    public let sourceRevision: Int
    public let sourceFingerprint: String
    public let mode: String
    public let totalBytes: Int
    public let completedAt: Double
    public let complete: Bool
    public let trustedSource: Bool
    public let matchesBaseline: Bool?

    public func validate(recipe: ModelRecipe) throws {
        guard !taskId.isEmpty, taskId.count <= 128, sourceId == recipe.sourceId, sourceRevision == recipe.sourceRevision,
              sourceFingerprint == recipe.source.fingerprint, complete, !trustedSource, totalBytes > 0,
              completedAt.isFinite, completedAt >= 0, (mode == "capture" && matchesBaseline == nil) || (mode == "compare" && matchesBaseline == true) else { throw ValidationError("该记录不是此来源的完整可用本地基线") }
    }
}

public struct WeightCheckResult: Codable {
    public struct FileHash: Codable {
        public let manifestSha256: String
        public let fileIndex: Int
        public let file: WeightFile
        public let sha256: String
        public let bytesHashed: Int
        public let trustedSource: Bool
    }
    public let version: Int
    public let planSha256: String
    public let recipeId: String
    public let revision: Int
    public let sourceId: String
    public let sourceRevision: Int
    public let sourceFingerprint: String
    public let mode: String
    public let baselineTaskId: String?
    public let totalBytes: Int
    public let complete: Bool
    public let trustedSource: Bool
    public let matchesBaseline: Bool?
    public let nodes: [String: [FileHash]]
    public let indexes: [String: WeightIndex?]
    public let completedAt: Double
    public var fileCount: Int { nodes.values.reduce(0) { $0 + $1.count } }

    public func validate(plan: WeightCheckPlan) throws {
        try plan.validateStructure()
        guard version == 1, complete, !trustedSource, completedAt.isFinite, completedAt >= 0,
              planSha256 == plan.planSha256, recipeId == plan.recipeId, revision == plan.revision, sourceId == plan.sourceId,
              sourceRevision == plan.sourceRevision, sourceFingerprint == plan.sourceFingerprint, mode == plan.mode,
              baselineTaskId == plan.baselineTaskId, totalBytes == plan.totalBytes, Set(nodes.keys) == Set(plan.nodes.keys),
              indexes == plan.nodes.mapValues({ $0.manifest.index }), (mode == "capture" && matchesBaseline == nil) || (mode == "compare" && matchesBaseline != nil) else { throw ValidationError("完整校验回执与原计划不符") }
        for (node, spec) in plan.nodes {
            guard let records = nodes[node], records.count == spec.manifest.files.count else { throw ValidationError("校验回执缺少文件") }
            for (index, record) in records.enumerated() {
                guard record.fileIndex == index, record.file == spec.manifest.files[index], record.manifestSha256 == spec.manifest.manifestSha256,
                      record.bytesHashed == record.file.size, weightDigest(record.sha256), !record.trustedSource else { throw ValidationError("文件回执不是完整内容摘要") }
            }
        }
    }
}

public struct WeightTaskResult: Decodable {
    public let weightPlan: WeightCheckPlan
    public let weightResult: WeightCheckResult?
    private enum CodingKeys: String, CodingKey { case weightPlan = "weight-plan", weightResult = "weight-result" }
    public func validatedResult(for task: ManagedTask) throws -> WeightCheckResult? {
        guard task.action == "verify_model_files", task.payload["recipe_id"] == .string(weightPlan.recipeId),
              task.payload["revision"] == .int(weightPlan.revision), task.payload["plan_sha256"] == .string(weightPlan.planSha256),
              task.payload["baseline_task_id"] == weightPlan.baselineTaskId.map(RPCValue.string) else { throw ValidationError("文件结果与所选原任务不符") }
        if let weightResult { try weightResult.validate(plan: weightPlan) }
        return weightResult
    }
}
