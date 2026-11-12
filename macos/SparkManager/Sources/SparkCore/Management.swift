import Foundation

public enum RPCValue: Codable, Sendable {
    case string(String), int(Int), number(Double), bool(Bool), object([String: RPCValue]), array([RPCValue]), null
    public init(from decoder: Decoder) throws {
        let value = try decoder.singleValueContainer()
        if value.decodeNil() { self = .null }
        else if let v = try? value.decode(Bool.self) { self = .bool(v) }
        else if let v = try? value.decode(Int.self) { self = .int(v) }
        else if let v = try? value.decode(Double.self) { self = .number(v) }
        else if let v = try? value.decode(String.self) { self = .string(v) }
        else if let v = try? value.decode([String: RPCValue].self) { self = .object(v) }
        else { self = .array(try value.decode([RPCValue].self)) }
    }
    public func encode(to encoder: Encoder) throws {
        var value = encoder.singleValueContainer()
        switch self {
        case .string(let v): try value.encode(v)
        case .int(let v): try value.encode(v)
        case .number(let v): try value.encode(v)
        case .bool(let v): try value.encode(v)
        case .object(let v): try value.encode(v)
        case .array(let v): try value.encode(v)
        case .null: try value.encodeNil()
        }
    }
}

public struct ControllerCapabilities: Decodable {
    public let protocolVersion: Int
    public let serverVersion: String
    public let identity: String
    public let role: String
    public let authorModes: Bool
    public let executeModes: Bool
    public let inspect: Bool
}

public struct ModeRevision: Decodable, Identifiable {
    public let id: String
    public let name: String
    public let description: String
    public let scope: [String]
    public let desired: [String: String]
    public let revision: Int
}

public struct ManagedTask: Decodable, Identifiable {
    public let id: String
    public let actor: String
    public let action: String
    public let status: String
    public let createdAt: Double
    public let payload: [String: RPCValue]
}

public struct TaskEvent: Decodable, Identifiable {
    public var id: Int { seq }
    public let seq: Int
    public let status: String
    public let message: String
    public let at: Double
}

public struct ModePlan: Decodable {
    public struct Step: Decodable, Identifiable {
        public var id: String { service + ":" + action }
        public let service: String
        public let node: String
        public let action: String
    }
    public let steps: [Step]
    public let estimatedMemoryGib: [String: Double]
    public let scope: [String]
}

public enum RPCCodec {
    private struct Envelope<T: Decodable>: Decodable {
        struct Failure: Decodable { let code: String; let message: String }
        let version: Int
        let id: String?
        let ok: Bool
        let result: T?
        let error: Failure?
    }
    private struct Request: Encodable {
        let version = 1
        let id: String
        let method: String
        let params: [String: RPCValue]
    }
    public static func request(id: String, method: String, params: [String: RPCValue]) throws -> Data {
        let data = try JSONEncoder().encode(Request(id: id, method: method, params: params))
        guard data.count <= 1024 * 1024 else { throw ValidationError("管理请求超过限制") }
        return data
    }
    public static func decode<T: Decodable>(_ data: Data, requestID: String) throws -> T {
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let response = try decoder.decode(Envelope<T>.self, from: data)
        guard response.version == 1 else { throw ValidationError("管理协议版本不兼容") }
        if !response.ok { throw ValidationError(response.error?.message ?? "管理服务拒绝请求") }
        guard response.id == requestID, let result = response.result else { throw ValidationError("管理响应与请求不匹配或结果缺失") }
        return result
    }
}

public struct ManagementClient {
    public let node: NodeConnection
    public init(node: NodeConnection) { self.node = node }
    public func call<T: Decodable>(_ method: String, _ params: [String: RPCValue] = [:], as type: T.Type = T.self) async throws -> T {
        let id = UUID().uuidString
        let request = try RPCCodec.request(id: id, method: method, params: params)
        let response = try await SSHTransport.exchange(arguments: SSHCommand.control(node), input: request)
        return try RPCCodec.decode(response, requestID: id)
    }
}
