import Foundation

private func runtimeID(_ value: String) -> Bool { value.range(of: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", options: .regularExpression) != nil }
private func runtimeDigest(_ value: String) -> Bool { value.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil }
private func runtimeDecode<T: Decodable>(_ value: RPCValue, as type: T.Type) throws -> T {
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    return try decoder.decode(type, from: JSONEncoder().encode(value))
}
private extension RPCValue {
    var runtimeText: String? { if case .string(let value) = self { return value }; return nil }
}

public struct RuntimeRequirements: Codable, Equatable {
    public struct Node: Codable, Equatable {
        public let backend: String
        public let requiredPackages: [String]
        public let optionalPackages: [String]
    }
    public let rulesVersion: Int
    public let nodes: [String: Node]

    static func expected(_ parameters: [String: [String: RPCValue]]) throws -> Self? {
        guard !parameters.isEmpty else { throw ValidationError("配方缺少执行节点") }
        if parameters.values.allSatisfy({ $0["distributed_executor_backend"] == nil }) { return nil }
        let backends = parameters.values.compactMap { $0["distributed_executor_backend"]?.runtimeText }
        guard backends.count == parameters.count, Set(backends).count == 1, let backend = backends.first, ["uni", "mp", "ray"].contains(backend),
              backend == "ray" || parameters.count == 1 else { throw ValidationError("配方执行后端或多机参数尚未受支持") }
        if backend == "uni" {
            guard parameters.values.allSatisfy({ member in ["tensor_parallel_size", "pipeline_parallel_size"].allSatisfy { (member[$0] ?? .int(1)) == .int(1) } }) else { throw ValidationError("uni并行参数必须为1") }
        }
        let node = Node(backend: backend, requiredPackages: ["vllm", "torch", "transformers"] + (backend == "ray" ? ["ray"] : []), optionalPackages: backend == "ray" ? [] : ["ray"])
        return Self(rulesVersion: 1, nodes: parameters.mapValues { _ in node })
    }
    func validate(nodes expectedNodes: Set<String>) throws {
        guard rulesVersion == 1, Set(nodes.keys) == expectedNodes, Set(nodes.values.map(\.backend)).count == 1 else { throw ValidationError("隔离依赖规则或参与节点无效") }
        let parameters = nodes.mapValues { ["distributed_executor_backend": RPCValue.string($0.backend)] }
        guard try Self.expected(parameters) == self else { throw ValidationError("隔离依赖清单与受支持后端不符") }
    }
}

public struct RecipeRuntimePlan: Codable {
    public struct Node: Codable {
        public let source: [String: RPCValue]
        public let expectedBoot: String
        public let transportPin: String
        public let componentDigest: String
    }
    public let version: Int
    public let recipeId: String
    public let revision: Int
    public let recipeSha256: String
    public let assessmentTaskId: String
    public let assessmentSha256: String
    public let assessmentPlan: RecipeAssessmentPlan
    public let sourceId: String
    public let controlGeneration: String
    public let nodes: [String: Node]
    public let expiresAt: Double
    public let planSha256: String
    public let requirements: RuntimeRequirements?

    public var payload: [String: RPCValue] { ["recipe_id": .string(recipeId), "revision": .int(revision), "assessment_task_id": .string(assessmentTaskId), "control_generation": .string(controlGeneration), "plan_sha256": .string(planSha256)] }
    public func validateStructure() throws {
        try assessmentPlan.validateStructure()
        guard [1, 2].contains(version), runtimeID(recipeId), revision > 0, runtimeID(assessmentTaskId), runtimeID(sourceId), runtimeID(controlGeneration),
              [recipeSha256, assessmentSha256, planSha256].allSatisfy(runtimeDigest), expiresAt.isFinite, expiresAt >= 0,
              assessmentPlan.rulesVersion == 2, assessmentPlan.recipeId == recipeId, assessmentPlan.revision == revision,
              assessmentPlan.recipeSha256 == recipeSha256, assessmentPlan.filePlan.sourceId == sourceId,
              Set(nodes.keys) == Set(assessmentPlan.filePlan.nodes.keys), (version == 2) == (requirements != nil) else { throw ValidationError("运行时计划的版本、原平台或来源身份无效") }
        if let requirements { try requirements.validate(nodes: Set(nodes.keys)) }
        for (node, spec) in nodes {
            let original = assessmentPlan.filePlan.nodes[node]!.expected.filter { ["container_id", "image_id", "container_config_sha256"].contains($0.key) }
            guard runtimeID(node), spec.source == original, runtimeID(spec.expectedBoot), runtimeDigest(spec.transportPin), runtimeDigest(spec.componentDigest) else { throw ValidationError("隔离节点来源、启动身份或连接固定信息无效") }
        }
    }
    public func validateHistory(recipe: ModelRecipe) throws {
        try validateStructure(); try assessmentPlan.validateHistory(recipe: recipe)
        guard recipeId == recipe.id, revision == recipe.revision, sourceId == recipe.sourceId,
              try requirements == RuntimeRequirements.expected(recipe.parameters) else { throw ValidationError("隔离计划与原配方修订或明确后端不符") }
    }
    public func validate(recipe: ModelRecipe, catalogRevision: Int?, assessmentTaskID: String, now: Date = Date()) throws {
        try validateHistory(recipe: recipe)
        guard assessmentPlan.filePlan.catalogRevision == catalogRevision, assessmentTaskId == assessmentTaskID, now.timeIntervalSince1970 <= expiresAt else { throw ValidationError("运行时预览的目录、平台任务已变化或证据已过期") }
    }
}

extension OperationSubmission {
    public init(runtime: RecipeRuntimePlan, recipe: ModelRecipe, catalogRevision: Int?, assessmentTaskID: String, identity: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        try runtime.validate(recipe: recipe, catalogRevision: catalogRevision, assessmentTaskID: assessmentTaskID, now: now)
        guard (0...120).contains(now.timeIntervalSince(receivedAt)) else { throw ValidationError("运行时确认已过期，请重新预览") }
        self.key = UUID().uuidString; self.action = .verifyRecipeRuntime; self.payload = runtime.payload
        self.identity = identity; self.controller = controller; self.createdAt = now; self.catalogRevision = catalogRevision; self.runtimePlanVersion = runtime.version
        try validate()
    }
    public func validateRuntimePreview(_ plan: RecipeRuntimePlan, now: Date = Date()) throws {
        try validate(); try plan.validateStructure()
        guard action == .verifyRecipeRuntime, runtimePlanVersion == plan.version, payload == plan.payload, catalogRevision == plan.assessmentPlan.filePlan.catalogRevision,
              now.timeIntervalSince1970 <= plan.expiresAt else { throw ValidationError("原隔离预览、控制权或平台有效期已变化，保留原请求供查询或撤销") }
    }
}

public struct RuntimeDependencyCheck: Codable, Equatable {
    public let status: String
    public let probeStatus: String?
    public let requiredUnavailable: [String]?
    public let optionalUnavailable: [String]?
}

public struct RuntimeNodeResult: Codable, Equatable {
    public struct Package: Decodable {
        public let imported: Bool
        public let version: String?
        public let moduleFile: String?
        public let error: String?
    }
    public let raw: [String: RPCValue]
    public var status: String { raw["status"]?.runtimeText ?? "unknown" }
    public var reason: String? { raw["reason"]?.runtimeText }
    public var python: String? { raw["python"]?.runtimeText }
    public var torchCUDA: String? { raw["torch_cuda"]?.runtimeText }
    public var packages: [String: Package] { (try? raw["packages"].map { try runtimeDecode($0, as: [String: Package].self) }) ?? [:] }
    public init(from decoder: Decoder) throws { raw = try decoder.singleValueContainer().decode([String: RPCValue].self) }
    public func encode(to encoder: Encoder) throws { var value = encoder.singleValueContainer(); try value.encode(raw) }

    func validate(params: [String: RPCValue]) throws {
        let required: Set<String> = ["version", "origin", "status", "reason", "action_id", "image_id", "boot_id", "container_id", "cleanup_confirmed", "model_loaded", "deployment_verified", "deployable", "node_id", "generation", "task_id", "source"]
        let metadata: Set<String> = ["python", "torch_cuda", "packages"]
        guard Set(raw.keys) == required || Set(raw.keys) == required.union(metadata), raw["version"] == .int(1), raw["origin"] == .string("isolated_image_imports"),
              ["succeeded", "failed"].contains(status), raw["cleanup_confirmed"] == .bool(true),
              ["model_loaded", "deployment_verified", "deployable"].allSatisfy({ raw[$0] == .bool(false) }),
              ["action_id", "node_id", "generation", "task_id", "source"].allSatisfy({ raw[$0] == params[$0] }),
              case let .object(source)? = params["source"], raw["image_id"] == source["image_id"], raw["boot_id"] == params["expected_boot"],
              raw["container_id"] == .null || raw["container_id"]?.runtimeText.map(runtimeDigest) == true else { throw ValidationError("原隔离回执身份、清理或验证边界无效") }
        if raw["packages"] != nil {
            guard python?.range(of: "^3\\.[0-9]+\\.[0-9]+$", options: .regularExpression) != nil,
                  raw["torch_cuda"] == .null || torchCUDA?.range(of: "^[0-9]+(?:\\.[0-9]+){1,2}$", options: .regularExpression) != nil,
                  case let .object(entries)? = raw["packages"], Set(entries.keys) == ["vllm", "torch", "transformers", "ray"], packages.count == 4 else { throw ValidationError("隔离Python、CUDA或包元数据不完整") }
            for (name, entry) in entries {
                guard case let .object(fields) = entry, Set(fields.keys) == ["imported", "version", "module_file", "error"], let package = packages[name] else { throw ValidationError("隔离包字段无效") }
                if package.imported {
                    guard fields["error"] == .null, fields["version"] == .null || package.version?.range(of: "^[0-9][A-Za-z0-9.!+_-]{0,95}$", options: .regularExpression) != nil,
                          fields["module_file"] == .null || package.moduleFile.map({ $0.hasPrefix("/") && $0.count <= 512 && !$0.unicodeScalars.contains(where: { $0.value < 32 }) }) == true else { throw ValidationError("导入包版本或位置无效") }
                } else {
                    guard fields["version"] == .null, fields["module_file"] == .null,
                          package.error?.range(of: "^[A-Za-z_][A-Za-z0-9_]{0,79}$", options: .regularExpression) != nil else { throw ValidationError("失败包只允许异常类型") }
                }
            }
        }
        if status == "succeeded" {
            guard packages.count == 4, packages.values.allSatisfy({ $0.imported && $0.version?.isEmpty == false && $0.moduleFile?.isEmpty == false }), torchCUDA != nil,
                  raw["reason"] == .null, raw["container_id"] != .null else { throw ValidationError("隔离成功缺少完整导入证据") }
        } else if !["imports_incomplete", "probe_unconfirmed", "interrupted"].contains(reason ?? "") { throw ValidationError("隔离失败原因无效") }
    }
    static func dependencyCheck(_ value: Self?, requirement: RuntimeRequirements.Node) -> RuntimeDependencyCheck {
        guard let value, value.raw["packages"] != nil else { return RuntimeDependencyCheck(status: "not_confirmed", probeStatus: value?.status, requiredUnavailable: nil, optionalUnavailable: nil) }
        let unavailable = Set(value.packages.filter { !$0.value.imported || $0.value.version?.isEmpty != false || $0.value.moduleFile?.isEmpty != false }.keys)
        let required = requirement.requiredPackages.filter { unavailable.contains($0) }, optional = requirement.optionalPackages.filter { unavailable.contains($0) }
        let confirmed = value.raw["container_id"] != .null && value.torchCUDA != nil && (value.status == "succeeded" || value.reason == "imports_incomplete" && !unavailable.isEmpty)
        return RuntimeDependencyCheck(status: confirmed ? (required.isEmpty ? "passed" : "failed") : "not_confirmed", probeStatus: value.status, requiredUnavailable: required, optionalUnavailable: optional)
    }
}

public struct RuntimeNodeRecord: Codable, Equatable {
    public let kind: String
    public let value: RuntimeNodeResult?
}
public struct RecipeRuntimeReport: Codable {
    public let version: Int
    public let planSha256: String
    public let recipeId: String
    public let revision: Int
    public let assessmentTaskId: String
    public let outcome: String
    public let reason: String?
    public let checkedAt: Double
    public let expiresAt: Double
    public let nodes: [String: RuntimeNodeRecord]
    public let requirements: RuntimeRequirements?
    public let dependencyChecks: [String: RuntimeDependencyCheck]?
    public let modelLoaded: Bool
    public let deploymentVerified: Bool
    public let deployable: Bool
    public func isExpired(now: Date = Date()) -> Bool { now.timeIntervalSince1970 > expiresAt }
}

public struct RecipeRuntimeTaskResult: Decodable {
    public struct Intent: Decodable {
        public struct Request: Decodable {
            public let version: Int
            public let id: String
            public let method: String
            public let params: [String: RPCValue]
        }
        public let request: Request
        public let startedAt: Double
    }
    public let plan: RecipeRuntimePlan
    public let result: RecipeRuntimeReport?
    public let intents: [String: Intent]
    public let nodeRecords: [String: RuntimeNodeRecord]
    public init(from decoder: Decoder) throws {
        let values = try decoder.singleValueContainer().decode([String: RPCValue].self)
        guard let original = values["runtime-plan"] else { throw ValidationError("隔离任务缺少原计划") }
        plan = try runtimeDecode(original, as: RecipeRuntimePlan.self)
        result = try values["runtime-result"].map { try runtimeDecode($0, as: RecipeRuntimeReport.self) }
        var intended: [String: Intent] = [:], records: [String: RuntimeNodeRecord] = [:]
        for (key, value) in values {
            if key.hasPrefix("runtime-intent:") { intended[String(key.dropFirst(15))] = try runtimeDecode(value, as: Intent.self) }
            if key.hasPrefix("runtime-node:") { records[String(key.dropFirst(13))] = try runtimeDecode(value, as: RuntimeNodeRecord.self) }
        }
        intents = intended; nodeRecords = records
    }
    public func validatedResult(for task: ManagedTask) throws -> RecipeRuntimeReport? {
        try plan.validateStructure()
        guard task.action == "verify_recipe_runtime", task.payload == plan.payload,
              Set(intents.keys).isSubset(of: Set(plan.nodes.keys)), Set(nodeRecords.keys).isSubset(of: Set(intents.keys)) else { throw ValidationError("隔离任务回执与原任务或节点范围不符") }
        for (node, intent) in intents {
            let spec = plan.nodes[node]!, request = intent.request
            guard request.version == 1, runtimeID(request.id), request.method == "runtime.probe", intent.startedAt.isFinite, intent.startedAt >= 0,
                  Set(request.params.keys) == ["node_id", "generation", "task_id", "action_id", "expected_boot", "source"],
                  request.params["node_id"] == .string(node), request.params["generation"] == .string(plan.controlGeneration), request.params["task_id"] == .string(task.id),
                  request.params["expected_boot"] == .string(spec.expectedBoot), request.params["source"] == .object(spec.source),
                  request.params["action_id"]?.runtimeText?.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil else { throw ValidationError("隔离原动作意图与节点、任务或控制权不符") }
            if let record = nodeRecords[node] {
                if record.kind == "result", let value = record.value { try value.validate(params: request.params) }
                else if record.kind != "rejected" || record.value != nil { throw ValidationError("隔离节点状态未确认") }
            }
        }
        guard let result else {
            guard task.status != "succeeded" else { throw ValidationError("隔离任务成功却缺少完整报告") }
            return nil
        }
        guard ["succeeded", "failed", "cancelled"].contains(task.status), result.version == plan.version, result.planSha256 == plan.planSha256,
              result.recipeId == plan.recipeId, result.revision == plan.revision, result.assessmentTaskId == plan.assessmentTaskId,
              !result.modelLoaded, !result.deploymentVerified, !result.deployable, result.nodes == nodeRecords, Set(result.nodes.keys) == Set(intents.keys),
              result.checkedAt.isFinite, result.checkedAt >= 0, result.expiresAt.isFinite, result.expiresAt == min(result.checkedAt + 600, plan.expiresAt),
              intents.isEmpty || intents.values.map(\.startedAt).min() == result.checkedAt, result.requirements == plan.requirements else { throw ValidationError("隔离报告与原节点记录、时间或验证边界不符") }
        var confirmed: Bool
        if let requirements = plan.requirements {
            let checks = requirements.nodes.mapValues { _ in RuntimeDependencyCheck(status: "not_confirmed", probeStatus: nil, requiredUnavailable: nil, optionalUnavailable: nil) }
            let expected = checks.mapValues { $0 }.merging(Dictionary(uniqueKeysWithValues: requirements.nodes.map { node, spec in (node, RuntimeNodeResult.dependencyCheck(result.nodes[node]?.value, requirement: spec)) })) { _, new in new }
            guard result.dependencyChecks == expected else { throw ValidationError("隔离依赖结论与原导入结果不符") }
            confirmed = expected.values.allSatisfy { $0.status == "passed" }
        } else {
            guard result.dependencyChecks == nil else { throw ValidationError("历史四包报告不能带新依赖结论") }
            confirmed = result.nodes.values.allSatisfy { $0.kind == "result" && $0.value?.status == "succeeded" }
        }
        confirmed = confirmed && result.nodes.count == plan.nodes.count && result.reason == nil
        let expectedOutcome = task.status == "cancelled" ? "cancelled" : task.status == "succeeded" && confirmed ? (plan.version == 2 ? "required_imports_confirmed" : "imports_confirmed") : "not_confirmed"
        guard result.outcome == expectedOutcome, task.status != "succeeded" || confirmed else { throw ValidationError("隔离任务终态与依赖层结论不符") }
        return result
    }
}
