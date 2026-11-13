import Foundation
import SparkCore

func diagnosticAccessChecks() throws {
    func caps(role: String = "admin", enabled: Bool = true, operations: [String]? = ["result_read"]) throws -> ControllerCapabilities {
        var raw: [String: RPCValue] = ["protocol_version": .int(1), "server_version": .string("0.21.0"), "identity": .string("uid:501"),
            "role": .string(role), "inspect": .bool(false), "author_modes": .bool(false), "execute_modes": .bool(false), "diagnostic_access_audit": .bool(enabled)]
        if let operations { raw["diagnostic_access_operations"] = .array(operations.map(RPCValue.string)) }
        return try RPCCodec.decode(JSONEncoder().encode(RPCValue.object(["version": .int(1), "id": .string("a"), "ok": .bool(true), "result": .object(raw)])), requestID: "a")
    }
    let legacy = try diagnosticCapabilities()
    let admin = try caps()
    expect(!legacy.canReadDiagnosticAccessAudit, "旧服务缺少审计能力时不猜测开放入口")
    expect(admin.canReadDiagnosticAccessAudit, "管理员且明确声明结果读取审计才可查询")
    let unavailable = try [caps(role: "operator"), caps(role: "viewer"), caps(enabled: false), caps(operations: nil), caps(operations: ["export_saved"])]
    for value in unavailable {
        expect(!value.canReadDiagnosticAccessAudit, "其他角色、缺能力和未支持的审计种类不开放查询")
    }
    func row(_ seq: Int) -> [String: Any] {
        ["seq": seq, "actor": "uid:501", "role": "admin", "operation": "result_read", "task_id": String(repeating: "a", count: 32),
         "at": 100.0, "content_sha256": String(repeating: "b", count: 64)]
    }
    func page(_ rows: [[String: Any]], schema: Int = 1, next: Int? = nil) throws -> DiagnosticAccessPage {
        let raw: [String: Any] = ["version": 1, "id": "a", "ok": true,
            "result": ["schema_version": schema, "items": rows, "next_before": next as Any? ?? NSNull()]]
        return try RPCCodec.decode(JSONSerialization.data(withJSONObject: raw), requestID: "a")
    }
    let valid = try page([row(3), row(2)], next: 2)
    try valid.validate(limit: 2, before: nil)
    expect(valid.items[0].id == 3 && valid.items[0].taskId == String(repeating: "a", count: 32) && valid.items[0].contentSha256.count == 64, "审计保留原服务序号、原任务引用和原摘要")
    try page([]).validate(limit: 100, before: nil)
    for (field, value) in [("seq", 0), ("actor", ""), ("actor", "name\nvalue"), ("actor", String(repeating: "x", count: 201)),
                           ("role", "outside"), ("operation", "export_saved"), ("task_id", "wrong"), ("at", -1),
                           ("at", 253402300800 as Int), ("content_sha256", String(repeating: "B", count: 64))] as [(String, Any)] {
        var changed = row(3); changed[field] = value
        rejects("无效审计字段被拒绝：" + field) { try page([changed]).validate(limit: 100, before: nil) }
    }
    rejects("未知审计版本不能当成当前格式") { try page([row(3)], schema: 2).validate(limit: 100, before: nil) }
    rejects("重复审计序号不能冒充多次访问") { try page([row(3), row(3)]).validate(limit: 100, before: nil) }
    rejects("逆序审计不能跨页混排") { try page([row(2), row(3)]).validate(limit: 100, before: nil) }
    rejects("游标必须关联当前页末项") { try page([row(3), row(2)], next: 1).validate(limit: 2, before: nil) }
    rejects("不完整页不能声称还有后页") { try page([row(3)], next: 3).validate(limit: 100, before: nil) }
    rejects("空页不能继续翻页") { try page([], next: 3).validate(limit: 100, before: nil) }
    rejects("旧页不得混入起点之后的新访问") { try valid.validate(limit: 2, before: 3) }
    rejects("审计条数不得超过请求上限") { try valid.validate(limit: 1, before: nil) }
    rejects("请求审计范围必须有界") { try valid.validate(limit: 201, before: nil) }
    rejects("审计起点必须为正序号") { try valid.validate(limit: 2, before: 0) }
}
