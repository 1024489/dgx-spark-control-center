import Foundation
import CryptoKit

private func modelText(_ value: RPCValue?) -> String? { if case let .string(text)? = value { return text }; return nil }
private func modelNumber(_ value: RPCValue?) -> Double? {
    switch value { case let .int(number)?: return Double(number); case let .number(number)?: return number; default: return nil }
}
private func modelObject(_ value: RPCValue?) throws -> [String: RPCValue] {
    guard case let .object(object)? = value else { throw ValidationError("GPU记录缺少完整对象") }; return object
}
private func modelDecode<T: Decodable>(_ value: RPCValue, as type: T.Type) throws -> T {
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    return try decoder.decode(type, from: JSONEncoder().encode(value))
}
private func modelDigest(_ value: String) -> Bool { value.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil }
private func modelSHA(_ value: [String: RPCValue]) throws -> String {
    let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
    return SHA256.hash(data: try encoder.encode(value)).map { String(format: "%02x", $0) }.joined()
}

public struct ModelValidationPlan: Decodable {
    public struct Spec: Decodable {
        public let source: [String: RPCValue]
        public let manifestSha256: String
        public let profile: [String: RPCValue]
        public let expectedBoot: String
        public let transportPin: String
        public let componentDigest: String
    }
    public let version: Int
    public let recipeId: String
    public let revision: Int
    public let recipeSha256: String
    public let runtimeTaskId: String
    public let runtimeSha256: String
    public let runtimePlan: RecipeRuntimePlan
    public let sourceId: String
    public let controlGeneration: String
    public let nodeId: String
    public let spec: Spec
    public let expiresAt: Double
    public let planSha256: String
    public var payload: [String: RPCValue] {
        ["recipe_id": .string(recipeId), "revision": .int(revision), "runtime_task_id": .string(runtimeTaskId), "control_generation": .string(controlGeneration), "plan_sha256": .string(planSha256)]
    }
    public func validateHistory(recipe: ModelRecipe) throws {
        try runtimePlan.validateHistory(recipe: recipe)
        guard version == 1, runtimePlan.version == 2, !recipe.protected, recipe.parameters.count == 1,
              recipeId == recipe.id, revision == recipe.revision, sourceId == recipe.sourceId,
              runtimePlan.recipeSha256 == recipeSha256, runtimePlan.controlGeneration == controlGeneration,
              [runtimeSha256, planSha256, spec.transportPin, spec.componentDigest].allSatisfy(modelDigest), !runtimeTaskId.isEmpty,
              expiresAt.isFinite, expiresAt >= 0, expiresAt <= runtimePlan.expiresAt,
              let target = recipe.parameters[nodeId], let parent = runtimePlan.nodes[nodeId], let member = runtimePlan.assessmentPlan.filePlan.nodes[nodeId],
              spec.source == member.expected, spec.manifestSha256 == member.manifest.manifestSha256,
              spec.expectedBoot == parent.expectedBoot, target["distributed_executor_backend"] == .string("uni"),
              ["tensor_parallel_size", "pipeline_parallel_size"].allSatisfy({ (target[$0] ?? .int(1)) == .int(1) }),
              target["max_model_len"] != nil, let fraction = modelNumber(target["gpu_memory_utilization"]), fraction > 0, fraction <= 1,
              let path = modelText(target["model"]), path.hasPrefix("/"), path != "/", !path.split(separator: "/").contains(".."),
              Set(target.keys).isSubset(of: ["model", "served_model_name", "revision", "max_model_len", "gpu_memory_utilization", "tensor_parallel_size", "pipeline_parallel_size", "dtype", "quantization", "distributed_executor_backend"]) else { throw ValidationError("GPU计划与原配方、来源、父任务或节点能力不符") }
        var args: [String: RPCValue] = ["model": .string("/model"), "max_model_len": target["max_model_len"]!, "gpu_memory_utilization": target["gpu_memory_utilization"]!,
            "tensor_parallel_size": .int(1), "pipeline_parallel_size": .int(1), "distributed_executor_backend": .string("uni"), "dtype": target["dtype"] ?? .string("auto"),
            "trust_remote_code": .bool(false), "enforce_eager": .bool(true), "max_num_seqs": .int(1), "enable_prefix_caching": .bool(false), "limit_mm_per_prompt": .object(["image": .int(0), "video": .int(0)])]
        if let quantization = target["quantization"] { args["quantization"] = quantization }
        let expected: [String: RPCValue] = ["version": .int(1), "node_id": .string(nodeId), "target_parameters": .object(target), "engine_args": .object(args),
            "test": .object(["prompt": .string("1 + 1 ="), "expected": .string("2"), "max_tokens": .int(8), "temperature": .int(0), "seed": .int(0)])]
        guard spec.profile == expected else { throw ValidationError("GPU执行参数与原目标配置不符") }
    }
}

public struct ModelValidationReport: Decodable {
    public let version: Int
    public let planSha256: String
    public let recipeId: String
    public let revision: Int
    public let runtimeTaskId: String
    public let outcome: String
    public let reason: String?
    public let checkedAt: Double
    public let completedAt: Double
    public let expiresAt: Double
    public let node: RPCValue?
    public let modelLoaded: Bool
    public let inferenceConfirmed: Bool
    public let cleanupConfirmed: Bool
    public let entryRestored: Bool
    public let deploymentVerified: Bool
    public let deployable: Bool
}

public struct ModelValidationHistory {
    public let task: ManagedTask
    public let plan: ModelValidationPlan
    public let report: ModelValidationReport?
    public let hasProbeIntent: Bool
    public let probe: [String: RPCValue]?

    public init(task: ManagedTask, checkpoints: [String: RPCValue], recipe: ModelRecipe) throws {
        guard let original = checkpoints["model-plan"] else { throw ValidationError("GPU任务缺少原计划") }
        let plan = try modelDecode(original, as: ModelValidationPlan.self)
        try plan.validateHistory(recipe: recipe)
        guard task.action == "verify_recipe_model", task.payload == plan.payload else { throw ValidationError("GPU任务与原计划不符") }
        var intents: [String: [String: RPCValue]] = [:], records: [String: RPCValue] = [:]
        for (key, value) in checkpoints where key.hasPrefix("model-intent:") {
            let phase = String(key.dropFirst(13)), intent = try modelObject(value), request = try modelObject(intent["request"]), params = try modelObject(request["params"])
            guard ["block", "probe", "open"].contains(phase), Set(intent.keys) == ["request", "started_at"],
                  Set(request.keys) == ["version", "id", "method", "params"], request["version"] == .int(1), modelText(request["id"])?.isEmpty == false,
                  let action = modelText(params["action_id"]), action.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil,
                  let started = modelNumber(intent["started_at"]), started.isFinite, started >= 0 else { throw ValidationError("GPU原意图格式无效") }
            var expected: [String: RPCValue] = ["node_id": .string(plan.nodeId), "generation": .string(plan.controlGeneration), "task_id": .string(task.id), "action_id": .string(action), "expected_boot": .string(plan.spec.expectedBoot)]
            if phase == "probe" { expected.merge(["source": .object(plan.spec.source), "profile": .object(plan.spec.profile), "manifest_sha256": .string(plan.spec.manifestSha256)]) { _, new in new } }
            else { expected.merge(["operation": .string(phase), "target": .string("all"), "require_blocked": .bool(phase == "open")]) { _, new in new } }
            guard params == expected, request["method"] == .string(phase == "probe" ? "model.probe" : "action") else { throw ValidationError("GPU意图与原任务、目标或入口不符") }
            intents[phase] = intent
        }
        var probe: [String: RPCValue]?
        for (key, value) in checkpoints where key.hasPrefix("model-node:") {
            let phase = String(key.dropFirst(11)), record = try modelObject(value)
            guard let intent = intents[phase] else { throw ValidationError("GPU节点回执没有原意图") }
            guard Set(record.keys) == (record["kind"] == .string("rejected") ? ["kind"] : ["kind", "value"]) else { throw ValidationError("GPU节点回执包含未知字段") }
            let request = try modelObject(intent["request"]), params = try modelObject(request["params"])
            if phase == "probe" {
                if record["kind"] == .string("result") {
                    let raw = try modelObject(record["value"]); probe = try Self.validateNode(raw, params: params)
                } else { guard Set(record.keys) == ["kind"], record["kind"] == .string("rejected") else { throw ValidationError("GPU节点回执状态未确认") } }
            } else {
                guard record == ["kind": .string("accepted"), "value": .object(["ok": .bool(true)])] || phase == "block" && record == ["kind": .string("rejected")] else { throw ValidationError("原入口动作未确认") }
            }
            records[phase] = value
        }
        if intents["probe"] != nil {
            let before = try modelObject(checkpoints["model-entry-before"])
            let block = try records["block"].map { try modelObject($0) }
            guard before["boot_id"] == .string(plan.spec.expectedBoot), before["blocked"] == .bool(true) || before["blocked"] == .bool(false) && block?["kind"] == .string("accepted") else { throw ValidationError("GPU原意图缺少已暂停入口证明") }
        }
        let result = try checkpoints["model-result"].map { try modelDecode($0, as: ModelValidationReport.self) }
        if let result {
            let rawNode = try records["probe"].map { try modelObject($0) }, node = try rawNode?["value"].map { try modelObject($0) }
            guard ["succeeded", "failed", "cancelled"].contains(task.status), result.version == 1, result.planSha256 == plan.planSha256,
                  result.recipeId == plan.recipeId, result.revision == plan.revision, result.runtimeTaskId == plan.runtimeTaskId,
                  !result.deployable, !result.deploymentVerified, result.cleanupConfirmed, result.entryRestored,
                  result.node == records["probe"], result.checkedAt.isFinite, result.checkedAt >= 0, result.completedAt.isFinite, result.completedAt >= result.checkedAt,
                  result.expiresAt == result.checkedAt + 600, intents["probe"] == nil || modelNumber(intents["probe"]?["started_at"]) == result.checkedAt,
                  result.modelLoaded == (node?["model_loaded"] == .bool(true)), result.inferenceConfirmed == (node?["inference_confirmed"] == .bool(true)) else { throw ValidationError("GPU完成报告与原回执、时间或验证边界不符") }
            guard Set(intents.keys) == Set(records.keys) else { throw ValidationError("GPU完成报告仍有未确认意图") }
            if let before = checkpoints["model-entry-before"] {
                let entry = try modelObject(before)
                guard case let .bool(blocked)? = entry["blocked"], entry["boot_id"] == .string(plan.spec.expectedBoot) else { throw ValidationError("GPU原入口身份未知") }
                let block = try records["block"].map { try modelObject($0) }
                if blocked || block?["kind"] == .string("accepted") {
                    guard checkpoints["model-entry-restored"] == .object(["blocked": .bool(blocked), "boot_id": .string(plan.spec.expectedBoot)]), blocked || records["open"] != nil else { throw ValidationError("GPU原入口没有恢复证据") }
                }
            } else {
                guard intents.isEmpty, task.status != "succeeded", !result.modelLoaded, !result.inferenceConfirmed else { throw ValidationError("GPU完成报告缺少原入口快照") }
            }
            let passed = node?["status"] == .string("succeeded")
            let expected = task.status == "cancelled" ? "cancelled" : task.status == "succeeded" && passed ? "model_inference_confirmed" : "not_confirmed"
            guard result.outcome == expected, task.status != "succeeded" || passed else { throw ValidationError("GPU结果与任务终态不符") }
        } else { guard task.status != "succeeded" else { throw ValidationError("GPU任务成功却缺少报告") } }
        self.task = task; self.plan = plan; self.report = result; self.hasProbeIntent = intents["probe"] != nil; self.probe = probe
    }

    private static func validateNode(_ value: [String: RPCValue], params: [String: RPCValue]) throws -> [String: RPCValue]? {
        let keys: Set<String> = ["version", "origin", "status", "reason", "action_id", "image_id", "boot_id", "container_id", "cleanup_confirmed", "profile_sha256", "manifest_sha256", "probe", "model_loaded", "inference_confirmed", "deployment_verified", "deployable", "node_id", "generation", "task_id", "source"]
        let source = try modelObject(params["source"]), profile = try modelObject(params["profile"])
        guard Set(value.keys) == keys, value["version"] == .int(1), value["origin"] == .string("isolated_model_validation"),
              ["succeeded", "failed"].contains(modelText(value["status"]) ?? ""), value["cleanup_confirmed"] == .bool(true), value["deployment_verified"] == .bool(false), value["deployable"] == .bool(false),
              ["action_id", "node_id", "generation", "task_id", "source", "manifest_sha256"].allSatisfy({ value[$0] == params[$0] }),
              value["image_id"] == source["image_id"], value["boot_id"] == params["expected_boot"], value["profile_sha256"] == .string(try modelSHA(profile)),
              value["container_id"] == .null || modelText(value["container_id"]).map(modelDigest) == true else { throw ValidationError("GPU节点身份或清理证据无效") }
        let probe: [String: RPCValue]?
        if value["probe"] == .null { probe = nil }
        else { probe = try modelObject(value["probe"]); try validateProbe(probe!, source: source) }
        guard value["model_loaded"] == (probe?["model_loaded"] ?? .bool(false)), value["inference_confirmed"] == (probe?["inference_confirmed"] ?? .bool(false)) else { throw ValidationError("GPU摘要缺少原探针证据") }
        if value["status"] == .string("succeeded") {
            guard probe?["status"] == .string("succeeded"), value["reason"] == .null, value["container_id"] != .null else { throw ValidationError("GPU成功缺少原生成证据") }
        } else {
            let reasons = ["probe_unconfirmed", "source_changed", "resource_pressure", "memory_unconfirmed", "driver_not_started", "interrupted"] + [modelText(probe?["reason"])].compactMap { $0 }
            guard reasons.contains(modelText(value["reason"]) ?? "") else { throw ValidationError("GPU失败原因无效") }
        }
        return probe
    }

    private static func validateProbe(_ value: [String: RPCValue], source: [String: RPCValue]) throws {
        let keys: Set<String> = ["version", "origin", "status", "reason", "error_type", "torch_version", "vllm_version", "device", "engine_device", "model_config_sha256", "gpu_operation_confirmed", "model_loaded", "inference_confirmed", "answer_matches", "answer", "generated_tokens", "deployment_verified", "deployable"]
        guard Set(value.keys) == keys, value["version"] == .int(1), value["origin"] == .string("isolated_model_inference"),
              ["succeeded", "failed"].contains(modelText(value["status"]) ?? ""), value["deployment_verified"] == .bool(false), value["deployable"] == .bool(false),
              value["model_config_sha256"] == source["model_config_sha256"],
              ["gpu_operation_confirmed", "model_loaded", "inference_confirmed", "answer_matches"].allSatisfy({ if case .bool? = value[$0] { return true }; return false }),
              case let .int(tokens)? = value["generated_tokens"], (0...8).contains(tokens) else { throw ValidationError("GPU探针边界或配置身份无效") }
        for key in ["torch_version", "vllm_version"] {
            guard value[key] == .null || modelText(value[key])?.range(of: "^[0-9][A-Za-z0-9.!+_-]{0,95}$", options: .regularExpression) != nil else { throw ValidationError("GPU包版本无效") }
        }
        guard value["engine_device"] == .null || modelText(value["engine_device"])?.range(of: "^[a-z][a-z0-9_]{0,31}$", options: .regularExpression) != nil else { throw ValidationError("GPU引擎设备声明无效") }
        if value["device"] != .null {
            let device = try modelObject(value["device"])
            guard Set(device.keys) == ["name", "capability", "total_bytes", "free_before_bytes"], let name = modelText(device["name"]), !name.isEmpty, name.count <= 96, !name.unicodeScalars.contains(where: { $0.value < 32 }),
                  case let .array(capability)? = device["capability"], capability.count == 2,
                  capability.allSatisfy({ if case let .int(number) = $0 { return (0...99).contains(number) }; return false }), capability[0] != .int(0),
                  case let .int(total)? = device["total_bytes"], case let .int(free)? = device["free_before_bytes"], free > 0, free <= total else { throw ValidationError("GPU设备能力或内存证据无效") }
        }
        guard value["gpu_operation_confirmed"] != .bool(true) || value["device"] != .null else { throw ValidationError("GPU运算缺少设备证据") }
        guard value["model_loaded"] != .bool(true) || value["gpu_operation_confirmed"] == .bool(true) else { throw ValidationError("GPU模型加载缺少实际运算") }
        if value["inference_confirmed"] == .bool(true) {
            guard value["model_loaded"] == .bool(true), value["engine_device"] == .string("cuda"), tokens > 0,
                  value["torch_version"] != .null, value["vllm_version"] != .null, let answer = modelText(value["answer"]), answer.utf8.count <= 256,
                  value["answer_matches"] == .bool(answer.trimmingCharacters(in: .whitespacesAndNewlines).range(of: "^2[.。]?$", options: .regularExpression) != nil) else { throw ValidationError("GPU生成或算术结果不符") }
        } else { guard tokens == 0, value["answer"] == .null, value["answer_matches"] == .bool(false) else { throw ValidationError("未确认GPU推理不能带生成结果") } }
        if value["status"] == .string("succeeded") {
            guard value["inference_confirmed"] == .bool(true), value["answer_matches"] == .bool(true), value["reason"] == .null, value["error_type"] == .null else { throw ValidationError("GPU成功缺少完整生成结论") }
        } else {
            let reasons = ["config_changed", "cuda_unavailable", "gpu_count_unsupported", "memory_unconfirmed", "memory_insufficient", "gpu_operation_failed", "package_version_unconfirmed", "engine_device_unconfirmed", "model_error", "invalid_output", "answer_mismatch"]
            guard reasons.contains(modelText(value["reason"]) ?? ""), modelText(value["error_type"])?.range(of: "^[A-Za-z_][A-Za-z0-9_]{0,79}$", options: .regularExpression) != nil else { throw ValidationError("GPU失败原因或异常类型无效") }
        }
    }
}
