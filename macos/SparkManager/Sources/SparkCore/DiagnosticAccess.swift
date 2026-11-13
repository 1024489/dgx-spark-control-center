import Foundation

extension ControllerCapabilities {
    public var canReadDiagnosticAccessAudit: Bool {
        protocolVersion == 1 && role == "admin" && diagnosticAccessAudit == true && diagnosticAccessOperations?.contains("result_read") == true
    }
}

public struct DiagnosticAccessRecord: Decodable, Identifiable {
    public let seq: Int
    public var id: Int { seq }
    public let actor: String
    public let role: String
    public let operation: String
    public let taskId: String
    public let at: Double
    public let contentSha256: String

    fileprivate func validate() throws {
        guard seq > 0, !actor.isEmpty, actor.unicodeScalars.count <= 200,
              !actor.unicodeScalars.contains(where: { $0.value < 32 }),
              ["admin", "operator", "viewer"].contains(role), operation == "result_read",
              taskId.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil,
              at.isFinite, (0...253402300799).contains(at),
              contentSha256.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil else { throw ValidationError("诊断访问记录身份、种类、时间或内容摘要无效") }
    }
}

public struct DiagnosticAccessPage: Decodable {
    public let schemaVersion: Int
    public let items: [DiagnosticAccessRecord]
    public let nextBefore: Int?

    public func validate(limit: Int, before: Int?) throws {
        guard schemaVersion == 1, (1...200).contains(limit), before == nil || before! > 0,
              items.count <= limit, zip(items, items.dropFirst()).allSatisfy({ $0.seq > $1.seq }),
              items.allSatisfy({ before == nil || $0.seq < before! }),
              nextBefore == nil || (items.count == limit && nextBefore == items.last?.seq) else { throw ValidationError("诊断访问分页格式、顺序或游标不一致") }
        for item in items { try item.validate() }
    }
}
