import Foundation

public struct ModelSourceSnapshot: Codable {
    public struct Member: Codable {
        public struct ModelIdentity: Codable {
            public let configSha256: String
            public let fileIdentity: [String: Int]
        }
        public let binding: String
        public let container: String
        public let containerId: String
        public let imageId: String
        public let containerConfigSha256: String
        public let parameters: [String: RPCValue]
        public let model: ModelIdentity?
    }
    public let registryRevision: Int
    public let serviceId: String
    public let fingerprint: String
    public let `protected`: Bool
    public let members: [String: Member]
    public let observations: [String: Double]
    public let weightsVerified: Bool
    public let deployable: Bool
}

public struct ModelRecipe: Codable, Identifiable {
    public let id: String
    public let revision: Int
    public let name: String
    public let description: String
    public let serviceId: String
    public let sourceId: String
    public let sourceRevision: Int
    public let source: ModelSourceSnapshot
    public let sourceConfirmedAt: Double
    public let `protected`: Bool
    public let status: String
    public let weightsVerified: Bool
    public let deployable: Bool
    public let parameters: [String: [String: RPCValue]]
    public let overrides: [String: [String: RPCValue]]?

    public var requiresValidation: Bool { status != "usable" || !weightsVerified || !deployable }
}

public struct RecipeDraft {
    public let name: String
    public let description: String
    public let overrides: [String: [String: RPCValue]]

    public init(name: String, description: String, overrides: [String: [String: RPCValue]]) {
        self.name = name; self.description = description; self.overrides = overrides
    }

    public static func editorBackend(original: [String: [String: RPCValue]], source: ModelSourceSnapshot) throws -> String {
        guard Set(original.keys).isSubset(of: Set(source.members.keys)) else { throw ValidationError("原覆盖参数包含不再参与的设备，请核对或明确清除覆盖") }
        var backends = Set<String>()
        for values in original.values {
            guard Set(values.keys).isSubset(of: ["max_model_len", "gpu_memory_utilization", "distributed_executor_backend"]) else { throw ValidationError("原配方包含当前表单不支持的参数，请升级应用或明确清除全部覆盖") }
            if let value = values["distributed_executor_backend"] {
                guard case .string(let backend) = value, ["uni", "mp", "ray"].contains(backend) else { throw ValidationError("原执行后端不受当前表单支持，请升级应用或明确清除覆盖") }
                backends.insert(backend)
            }
        }
        guard backends.count <= 1 else { throw ValidationError("原配方的参与节点后端不一致，请核对或清除覆盖") }
        return backends.first ?? ""
    }

    public static func editorOverrides(source: ModelSourceSnapshot, original: [String: [String: RPCValue]], contexts: [String: String], fractions: [String: String], backend: String) throws -> [String: [String: RPCValue]] {
        _ = try editorBackend(original: original, source: source)
        let activeNodes = Set(contexts.filter { !$0.value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }.keys)
            .union(fractions.filter { !$0.value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }.keys)
        guard !source.members.isEmpty, activeNodes.isSubset(of: Set(source.members.keys)) else { throw ValidationError("参数包含来源之外的设备") }
        let backend = backend.trimmingCharacters(in: .whitespacesAndNewlines)
        guard backend.isEmpty || ["uni", "mp", "ray"].contains(backend) else { throw ValidationError("目标执行后端不受支持") }
        if ["uni", "mp"].contains(backend), source.members.count != 1 { throw ValidationError("当前配方尚未支持多节点uni/mp参数，请选择已支持的后端") }
        if backend == "uni" {
            guard source.members.values.allSatisfy({ member in ["tensor_parallel_size", "pipeline_parallel_size"].allSatisfy { (member.parameters[$0] ?? .int(1)) == .int(1) } }) else { throw ValidationError("单进程后端要求张量和流水线并行均为1") }
        }
        var result: [String: [String: RPCValue]] = [:]
        for node in source.members.keys {
            var values: [String: RPCValue] = [:]
            let context = (contexts[node] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if !context.isEmpty {
                guard let value = Int(context), (1...100_000_000).contains(value) else { throw ValidationError("上下文长度须为1到100000000的整数") }
                values["max_model_len"] = .int(value)
            }
            let fraction = (fractions[node] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if !fraction.isEmpty {
                guard let value = Double(fraction), value.isFinite && value > 0 && value <= 1 else { throw ValidationError("引擎内存比例须大于0且不超过1") }
                values["gpu_memory_utilization"] = .number(value)
            }
            if !backend.isEmpty { values["distributed_executor_backend"] = .string(backend) }
            if !values.isEmpty { result[node] = values }
        }
        guard !source.protected || result.isEmpty else { throw ValidationError("受保护服务不能通过配方覆盖参数") }
        return result
    }

    public func payload(source: ModelSourceSnapshot, editing: ModelRecipe? = nil) throws -> [String: RPCValue] {
        guard !source.members.isEmpty, Set(overrides.keys).isSubset(of: Set(source.members.keys)) else { throw ValidationError("覆盖参数包含来源之外的设备") }
        guard !source.protected || !overrides.values.contains(where: { !$0.isEmpty }) else { throw ValidationError("受保护服务不能通过配方覆盖参数") }
        var payload: [String: RPCValue] = ["service_id": .string(source.serviceId), "catalog_revision": .int(source.registryRevision),
            "source_fingerprint": .string(source.fingerprint), "document": .object(["name": .string(name), "description": .string(description),
                "overrides": .object(overrides.mapValues(RPCValue.object))])]
        if let editing {
            guard editing.serviceId == source.serviceId else { throw ValidationError("已有配方不能重绑其他服务") }
            payload["recipe_id"] = .string(editing.id); payload["expected_revision"] = .int(editing.revision)
        }
        return payload
    }
}
