import Foundation
import SparkCore

func recoveryModeApprovalChecks() throws {
    let json = """
    {"mode":{"id":"mode-4","revision":2,"catalog_revision":5,"name":"新增模式","description":"","scope":["head"],"desired":{"chat":"running"}},"mode_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","catalog_revision":5,"approval":null,"execution_available":false}
    """
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let preview = try decoder.decode(RecoveryModeApprovalPreview.self, from: Data(json.utf8))
    try preview.validate(modeID: "mode-4", revision: 2, catalogRevision: 5)
    expect(preview.approval == nil && !preview.executionAvailable, "恢复审批不会执行模式")
    rejects("不能替换原模式") { try preview.validate(modeID: "other", revision: 2, catalogRevision: 5) }
    rejects("不能替换目录") { try preview.validate(modeID: "mode-4", revision: 2, catalogRevision: 6) }
    let bad = json.replacingOccurrences(of: "\"execution_available\":false", with: "\"execution_available\":true")
    let invalid = try decoder.decode(RecoveryModeApprovalPreview.self, from: Data(bad.utf8))
    rejects("审批预览不能授权执行") { try invalid.validate(modeID: "mode-4", revision: 2, catalogRevision: 5) }
}
