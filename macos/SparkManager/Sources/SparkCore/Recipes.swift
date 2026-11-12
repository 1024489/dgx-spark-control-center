import Foundation

public struct ModelSourceSnapshot: Codable {
    public struct Member: Codable {
        public let binding: String
        public let container: String
        public let containerId: String
        public let imageId: String
        public let containerConfigSha256: String
        public let parameters: [String: RPCValue]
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

    public var requiresValidation: Bool { status != "usable" || !weightsVerified || !deployable }
}
