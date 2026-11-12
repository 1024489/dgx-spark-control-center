import Foundation
import CryptoKit

private func assessmentDigest(_ value: String) -> Bool { value.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil }
private func assessmentID(_ value: String) -> Bool { value.range(of: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", options: .regularExpression) != nil }

public struct RecipeAssessmentPlan: Codable {
    public let version: Int
    public let rulesVersion: Int
    public let recipeId: String
    public let revision: Int
    public let recipeSha256: String
    public let baselineTaskId: String
    public let baselineSha256: String
    public let filePlan: WeightCheckPlan
    public let planSha256: String

    public func validateStructure() throws {
        try filePlan.validateStructure()
        guard version == 1, (1...2).contains(rulesVersion), assessmentID(recipeId), revision > 0,
              assessmentID(baselineTaskId), [recipeSha256, baselineSha256, planSha256].allSatisfy(assessmentDigest),
              filePlan.recipeId == recipeId, filePlan.revision == revision, filePlan.mode == "compare", filePlan.baselineTaskId == baselineTaskId else { throw ValidationError("平台计划身份、规则或完整基线无效") }
        for member in filePlan.nodes.values {
            let expected = member.expected
            guard Set(expected.keys) == ["container_id", "image_id", "container_config_sha256", "model_config_sha256", "model_config_file_identity"],
                  case let .string(container) = expected["container_id"], assessmentDigest(container),
                  case let .string(image) = expected["image_id"], image.range(of: "^sha256:[0-9a-f]{64}$", options: .regularExpression) != nil,
                  case let .string(config) = expected["container_config_sha256"], assessmentDigest(config),
                  case let .string(model) = expected["model_config_sha256"], assessmentDigest(model),
                  case let .object(identity) = expected["model_config_file_identity"], Set(identity.keys) == ["device", "inode", "size", "mtime_ns"],
                  identity.values.allSatisfy({ if case let .int(value) = $0 { return value >= 0 }; return false }),
                  case let .int(size) = identity["size"], (1...1024*1024).contains(size) else { throw ValidationError("平台计划缺少精确的模型配置文件身份") }
        }
    }

    public func validate(recipe: ModelRecipe, catalogRevision: Int?, baselineTaskID: String) throws {
        guard rulesVersion == 2, filePlan.catalogRevision == catalogRevision, baselineTaskId == baselineTaskID else { throw ValidationError("平台预览与目录、所选基线或当前检查规则不符") }
        try validateHistory(recipe: recipe)
    }

    public func validateHistory(recipe: ModelRecipe) throws {
        try validateStructure()
        guard recipeId == recipe.id, revision == recipe.revision else { throw ValidationError("平台历史与原配方修订不符") }
        try filePlan.validate(recipe: recipe, catalogRevision: recipe.source.registryRevision, baselineTaskID: baselineTaskId)
        for (node, member) in filePlan.nodes {
            guard let model = recipe.source.members[node]?.model, member.expected["model_config_sha256"] == .string(model.configSha256),
                  member.expected["model_config_file_identity"] == .object(model.fileIdentity.mapValues(RPCValue.int)) else { throw ValidationError("平台预览与原模型配置身份不符") }
        }
    }
}

public struct RecipeAssessmentSummary: Codable, Identifiable {
    public var id: String { taskId }
    public let taskId: String
    public let recipeId: String
    public let revision: Int
    public let baselineTaskId: String
    public let status: String
    public let createdAt: Double
    public let outcome: String?
    public let checkedAt: Double?
    public let expiresAt: Double?
    public let expired: Bool?

    public func validate(recipe: ModelRecipe) throws {
        guard assessmentID(taskId), assessmentID(baselineTaskId), recipeId == recipe.id, revision == recipe.revision,
              ["queued", "checking", "running", "verifying", "needs_attention", "succeeded", "failed", "cancelled"].contains(status),
              createdAt.isFinite, createdAt >= 0 else { throw ValidationError("平台检查历史身份或状态无效") }
        if status == "succeeded" {
            guard let outcome, ["blocked", "requires_validation"].contains(outcome), let checkedAt, checkedAt.isFinite, checkedAt >= 0,
                  let expiresAt, expiresAt.isFinite, expiresAt - checkedAt == 600, expired != nil else { throw ValidationError("已完成的平台历史缺少结论或有效时间") }
        } else if outcome != nil || checkedAt != nil || expiresAt != nil || expired != nil { throw ValidationError("未完成的平台历史不能带有成功报告") }
    }
}

extension OperationSubmission {
    public init(assessment: RecipeAssessmentPlan, recipe: ModelRecipe, catalogRevision: Int?, baselineTaskID: String, identity: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        try assessment.validate(recipe: recipe, catalogRevision: catalogRevision, baselineTaskID: baselineTaskID)
        guard (0...120).contains(now.timeIntervalSince(receivedAt)) else { throw ValidationError("平台检查确认已过期，请重新预览") }
        self.key = UUID().uuidString; self.action = .assessRecipe; self.identity = identity; self.controller = controller; self.createdAt = now; self.catalogRevision = catalogRevision; self.runtimePlanVersion = nil
        self.modelPlanVersion = nil
        self.payload = ["recipe_id": .string(assessment.recipeId), "revision": .int(assessment.revision), "baseline_task_id": .string(assessment.baselineTaskId), "plan_sha256": .string(assessment.planSha256)]
        try validate()
    }
}

public struct RecipeAssessmentReport: Codable {
    public struct Check: Codable, Identifiable {
        public var id: String { (node ?? "") + ":" + key }
        public let key: String
        public let node: String?
        public let status: String
        public let title: String
        public let detail: String
        private enum CodingKeys: String, CodingKey { case key = "id", node, status, title, detail }
    }
    public let rulesVersion: Int
    public let outcome: String
    public let deployable: Bool
    public let deploymentVerified: Bool
    public let checks: [Check]
    public let references: [String]

    func validate(nodes: Set<String>, rules: Int) throws {
        let expected = Set(nodes.flatMap { node in ["host_platform", "image_platform", "gpu_target", "cuda_driver", "package_declarations", "declared_context"].map { node + ":" + $0 } } + [":isolated_validation"] + (nodes.count > 1 ? [":distributed_environment"] : []))
        guard rulesVersion == rules, !deployable, !deploymentVerified, ["blocked", "requires_validation"].contains(outcome),
              checks.count == expected.count, Set(checks.map(\.id)) == expected, references.count <= 16,
              checks.allSatisfy({ ["passed", "blocked", "unknown"].contains($0.status) && !$0.title.isEmpty && $0.title.count <= 160 && !$0.detail.isEmpty && $0.detail.count <= 4000 }),
              checks.first(where: { $0.key == "isolated_validation" && $0.node == nil })?.status == "unknown",
              outcome == (checks.contains(where: { $0.status == "blocked" }) ? "blocked" : "requires_validation") else { throw ValidationError("平台报告缺项、规则不符或错误提高了部署资格") }
    }
}

public struct RecipeAssessmentResult: Codable {
    public let version: Int
    public let recipeId: String
    public let revision: Int
    public let recipeSha256: String
    public let planSha256: String
    public let baselineTaskId: String
    public let baselineSha256: String
    public let checkedAt: Double
    public let expiresAt: Double
    public let runtimes: [String: [String: RPCValue]]
    public let report: RecipeAssessmentReport
    public let deployable: Bool
    public let deploymentVerified: Bool
    public let taskId: String?
    public let expired: Bool?

    public func isExpired(now: Date = Date()) -> Bool { expired == true || now.timeIntervalSince1970 > expiresAt }
    public func declaredVersion(node: String, package: String, field: String = "version") -> String? {
        guard case let .object(components) = runtimes[node]?["components"], case let .object(component) = components[package], case let .string(value) = component[field] else { return nil }
        return value
    }

    func validate(plan: RecipeAssessmentPlan, confirmations: [String: RecipeAssessmentConfirmation]) throws {
        try plan.validateStructure()
        let nodes = Set(plan.filePlan.nodes.keys)
        guard version == 1, recipeId == plan.recipeId, revision == plan.revision, recipeSha256 == plan.recipeSha256, planSha256 == plan.planSha256,
              baselineTaskId == plan.baselineTaskId, baselineSha256 == plan.baselineSha256, !deployable, !deploymentVerified,
              checkedAt.isFinite, checkedAt >= 0, expiresAt.isFinite, expiresAt - checkedAt == 600,
              Set(runtimes.keys) == nodes, Set(confirmations.keys) == nodes else { throw ValidationError("平台结果与原计划、基线、节点或有效时间不符") }
        try report.validate(nodes: nodes, rules: plan.rulesVersion)
        for (node, member) in plan.filePlan.nodes {
            guard let runtime = runtimes[node], let confirmation = confirmations[node],
                  Set(runtime.keys) == ["version", "origin", "source", "host", "image", "model", "components", "complete", "deployment_verified"],
                  runtime["version"] == .int(1), runtime["origin"] == .string("registered_container_literal_files"),
                  runtime["source"] == .object(member.expected), runtime["deployment_verified"] == .bool(false),
                  case .bool = runtime["complete"], case let .object(image) = runtime["image"], image["id"] == member.expected["image_id"],
                  case let .object(model) = runtime["model"], model["config_sha256"] == member.expected["model_config_sha256"],
                  confirmation.checkedAt.isFinite, confirmation.checkedAt >= checkedAt, confirmation.checkedAt <= expiresAt,
                  assessmentDigest(confirmation.sha256) else { throw ValidationError("平台结果缺少原来源或节点最终确认") }
            let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
            let encoded = try encoder.encode(runtime)
            let actual = SHA256.hash(data: encoded).map { String(format: "%02x", $0) }.joined()
            guard actual == confirmation.sha256 else { throw ValidationError("平台证据内容与最终确认指纹不符") }
        }
        guard confirmations.values.map(\.checkedAt).min() == checkedAt else { throw ValidationError("平台有效时间没有绑定最早节点确认") }
    }
}

public struct RecipeAssessmentConfirmation: Codable {
    public let sha256: String
    public let checkedAt: Double
}

public struct RecipeAssessmentTaskResult: Decodable {
    public let plan: RecipeAssessmentPlan
    public let result: RecipeAssessmentResult?
    public let confirmations: [String: RecipeAssessmentConfirmation]
    public init(from decoder: Decoder) throws {
        // checkpoint名称包含原节点ID；字典键必须绕过蛇形字段名转换。
        let values = try decoder.singleValueContainer().decode([String: RPCValue].self)
        func read<T: Decodable>(_ key: String, as type: T.Type) throws -> T {
            guard let value = values[key] else { throw ValidationError("平台检查缺少固定回执：" + key) }
            let data = try JSONEncoder().encode(value)
            let typed = JSONDecoder(); typed.keyDecodingStrategy = .convertFromSnakeCase
            return try typed.decode(type, from: data)
        }
        plan = try read("assessment-plan", as: RecipeAssessmentPlan.self)
        result = values["assessment-result"] == nil || values["assessment-result"] == .null ? nil : try read("assessment-result", as: RecipeAssessmentResult.self)
        var confirmed: [String: RecipeAssessmentConfirmation] = [:]
        for key in values.keys where key.hasPrefix("assessment-confirmed:") {
            confirmed[String(key.dropFirst("assessment-confirmed:".count))] = try read(key, as: RecipeAssessmentConfirmation.self)
        }
        confirmations = confirmed
    }
    public func validatedResult(for task: ManagedTask) throws -> RecipeAssessmentResult? {
        try plan.validateStructure()
        let expected: [String: RPCValue] = ["recipe_id": .string(plan.recipeId), "revision": .int(plan.revision), "baseline_task_id": .string(plan.baselineTaskId), "plan_sha256": .string(plan.planSha256)]
        guard task.action == "assess_recipe", task.payload == expected else { throw ValidationError("平台检查回执与所选原任务不符") }
        if let result {
            guard result.taskId == nil || result.taskId == task.id else { throw ValidationError("平台结果的任务身份不符") }
            try result.validate(plan: plan, confirmations: confirmations)
        }
        return result
    }
}
