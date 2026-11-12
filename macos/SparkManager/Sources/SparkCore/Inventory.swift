import Foundation

public struct ModelInventorySnapshot: Codable {
    public let registryRevision: Int?
    public let nodes: [String: InventoryNode]

    private var assetItems: [InventoryAsset] { nodes.values.flatMap { $0.assets.map { Array($0.values) } ?? [] } }
    public var inspectedAssetCount: Int { assetItems.filter(\.metadataInspected).count }
    public var unresolvedAssetCount: Int { assetItems.filter { !$0.metadataInspected }.count }
    public var configurationReadCount: Int { assetItems.filter { $0.modelFiles?.configurationRead == true }.count }
    public var configurationUnavailableCount: Int { assetItems.filter { $0.modelIdentifier != nil && $0.modelFiles?.configurationRead != true }.count }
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

    public let modelFiles: ModelFileMetadata?

    public var metadataInspected: Bool {
        exists == true && containerId?.isEmpty == false && imageId?.isEmpty == false && identityMatches != nil && error == nil
    }

    public var modelIdentifier: String? {
        guard case let .string(value) = parameters?["model"] else { return nil }
        return value
    }
}

public struct ModelFileMetadata: Codable {
    public struct FileIdentity: Codable {
        public let device: UInt64
        public let inode: UInt64
        public let size: Int
        public let mtimeNs: Int64
    }
    public let status: String
    public let origin: String
    public let weightsVerified: Bool
    public let reason: String?
    public let resolvedModelPath: String?
    public let configSha256: String?
    public let fileIdentity: FileIdentity?
    public let modelType: String?
    public let architectures: [String]?
    public let dtype: String?
    public let maxPositionEmbeddings: Int?
    public let declaredRevision: String?
    public let quantization: [String: RPCValue]?

    public var configurationRead: Bool {
        status == "read" && origin == "host_model_config" && configSha256?.count == 64 && configSha256?.allSatisfy(\.isHexDigit) == true &&
        (fileIdentity?.size ?? 0) > 0 && resolvedModelPath?.hasPrefix("/") == true
    }
}
