import Foundation
import SparkCore

func recoveryModeApprovalChecks() throws {
    let crossLanguage: [String: RPCValue] = ["id": .string("mode-A.2"), "revision": .int(7), "catalog_revision": .int(3), "name": .string("中文/😀"), "description": .string("换行符号\u{2028}与引号\"和反斜杠\\"), "scope": .array([.string("worker"), .string("head")]), "desired": .object(["service2": .string("running"), "service10": .string("stopped"), "A": .string("running"), "a": .string("stopped"), "x.y": .string("running"), "x:y": .string("stopped")])]
    let crossLanguageDigest = try recoveryModeDigest(raw: crossLanguage)
    expect(crossLanguageDigest == "7ed403c875be7458cd7f25bf3bc5c9765acee036148198b7a7bd0902e3f06344", "模式摘要与 Python 规范排序和转义一致")
    let json = """
    {"mode":{"id":"mode-4","revision":2,"catalog_revision":5,"name":"新增模式","description":"","scope":["head"],"desired":{"chat":"running"}},"mode_sha256":"0498f25c06e22fc80171de6a8698fe446d517540e24df5ffdc23bdb83237bcb4","catalog_revision":5,"approval":null,"approval_version":0,"execution_available":false}
    """
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let preview = try decoder.decode(RecoveryModeApprovalPreview.self, from: Data(json.utf8))
    try preview.validate(modeID: "mode-4", revision: 2, catalogRevision: 5)
    expect(preview.approval == nil && !preview.executionAvailable, "恢复审批不会执行模式")
    rejects("不能替换原模式") { try preview.validate(modeID: "other", revision: 2, catalogRevision: 5) }
    rejects("不能替换目录") { try preview.validate(modeID: "mode-4", revision: 2, catalogRevision: 6) }
    let altered = json.replacingOccurrences(of: "\"running\"", with: "\"stopped\"")
    let alteredPreview = try decoder.decode(RecoveryModeApprovalPreview.self, from: Data(altered.utf8))
    rejects("预览正文不能与原模式不同") { try alteredPreview.validate(modeID: "mode-4", revision: 2, catalogRevision: 5, expectedMode: preview.mode) }
    let invalidState = json.replacingOccurrences(of: "\"running\"", with: "\"unknown\"")
    let invalidPreview = try decoder.decode(RecoveryModeApprovalPreview.self, from: Data(invalidState.utf8))
    rejects("不能把未知目标显示为停止") { try invalidPreview.validate(modeID: "mode-4", revision: 2, catalogRevision: 5) }
    let response = """
    {"receipt":{"approval_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","purpose":"maintenance_recovery","mode_id":"mode-4","revision":2,"mode_sha256":"0498f25c06e22fc80171de6a8698fe446d517540e24df5ffdc23bdb83237bcb4","catalog_revision":5,"approved_by":"uid:501","status":"approved"},"receipt_is_historical":true,"execution_available":false}
    """
    let receipt = try decoder.decode(RecoveryModeApprovalReceipt.self, from: Data(response.utf8))
    try receipt.validate(preview: preview, status: "approved", identity: "uid:501")
    rejects("批准回执须绑定原身份") { try receipt.validate(preview: preview, status: "approved", identity: "uid:502") }
    let fenceData = Data("{\"mode_id\":\"mode-4\",\"revision\":2,\"approval_version\":1}".utf8)
    let fence = try decoder.decode(RecoveryModeApprovalFence.self, from: fenceData)
    try fence.validate(preview: preview)
    let badFence = try decoder.decode(RecoveryModeApprovalFence.self, from: Data("{\"mode_id\":\"mode-4\",\"revision\":2,\"approval_version\":2}".utf8))
    rejects("屏障不能跳过原审批状态") { try badFence.validate(preview: preview) }
    if let path = ProcessInfo.processInfo.environment["SPARK_RECOVERY_APPROVAL_WIRE"] {
        let data = try Data(contentsOf: URL(fileURLWithPath: path))
        guard let wrapper = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let envelope = wrapper["envelope"], let modeID = wrapper["mode_id"] as? String,
              let revision = wrapper["revision"] as? Int, let catalog = wrapper["catalog_revision"] as? Int else {
            throw ValidationError("隔离协调回执夹具无效")
        }
        let wire = try JSONSerialization.data(withJSONObject: envelope)
        let real: RecoveryModeApprovalPreview = try RPCCodec.decode(wire, requestID: "swift-wire")
        try real.validate(modeID: modeID, revision: revision, catalogRevision: catalog)
        expect(real.mode.name == "隔离模式5" && real.approvalVersion == 3 && real.approval == nil && !real.executionAvailable, "原生协议读取隔离协调服务的真实审批回执")
    }
    let bad = json.replacingOccurrences(of: "\"execution_available\":false", with: "\"execution_available\":true")
    let invalid = try decoder.decode(RecoveryModeApprovalPreview.self, from: Data(bad.utf8))
    rejects("审批预览不能授权执行") { try invalid.validate(modeID: "mode-4", revision: 2, catalogRevision: 5) }
}
