import Foundation

public struct ModelInventorySnapshot: Codable {
    public let registryRevision: Int?
    public let nodes: [String: InventoryNode]
}

public struct InventoryNode: Codable {
    public let nodeId: String?
    public let online: Bool
    public let observedAt: Double?
    public let supported: Bool?
    public let complete: Bool?
    public let assets: [String: InventoryAsset]?
    public let error: String?
}

public struct InventoryAsset: Codable {
    public struct Mount: Codable {
        public let source: String
        public let destination: String
        public let readOnly: Bool
    }
    public let registration: String
    public let exists: Bool?
    public let state: String
    public let identityMatches: Bool?
    public let containerId: String?
    public let imageId: String?
    public let imageRef: String?
    public let parameters: [String: RPCValue]?
    public let sourceModelPath: String?
    public let modelMount: Mount?
    public let restartCount: Int?
    public let error: String?

    public var modelIdentifier: String? {
        guard case let .string(value) = parameters?["model"] else { return nil }
        return value
    }
}
