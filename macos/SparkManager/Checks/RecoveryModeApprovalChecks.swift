import Foundation
import SparkCore

func recoveryModeApprovalChecks() throws {
    let json = """
    {"mode":{"id":"mode-4","revision":2,"catalog_revision":5,"name":"新增模式","description":"","scope":["head"],"desired":{"chat":"running"}},"mode_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","catalog_revision":5,"approval":null,"approval_version":0,"execution_available":false}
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
    {"receipt":{"approval_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","purpose":"maintenance_recovery","mode_id":"mode-4","revision":2,"mode_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","catalog_revision":5,"approved_by":"uid:501","status":"approved"},"receipt_is_historical":true,"execution_available":false}
    """
    let receipt = try decoder.decode(RecoveryModeApprovalReceipt.self, from: Data(response.utf8))
    try receipt.validate(preview: preview, status: "approved", identity: "uid:501")
    rejects("批准回执须绑定原身份") { try receipt.validate(preview: preview, status: "approved", identity: "uid:502") }
    let fenceData = Data("{\"mode_id\":\"mode-4\",\"revision\":2,\"approval_version\":1}".utf8)
    let fence = try decoder.decode(RecoveryModeApprovalFence.self, from: fenceData)
    try fence.validate(preview: preview)
    let badFence = try decoder.decode(RecoveryModeApprovalFence.self, from: Data("{\"mode_id\":\"mode-4\",\"revision\":2,\"approval_version\":2}".utf8))
    rejects("屏障不能跳过原审批状态") { try badFence.validate(preview: preview) }
    let bad = json.replacingOccurrences(of: "\"execution_available\":false", with: "\"execution_available\":true")
    let invalid = try decoder.decode(RecoveryModeApprovalPreview.self, from: Data(bad.utf8))
    rejects("审批预览不能授权执行") { try invalid.validate(modeID: "mode-4", revision: 2, catalogRevision: 5) }
}
