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
