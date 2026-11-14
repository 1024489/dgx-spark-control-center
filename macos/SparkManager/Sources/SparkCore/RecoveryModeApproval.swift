import Foundation

public struct RecoveryModeApproval: Decodable {
    public let approvalId: String
    public let purpose: String
    public let modeId: String
    public let revision: Int
    public let modeSha256: String
    public let catalogRevision: Int
    public let approvedBy: String
    public let status: String
}

public struct RecoveryModeApprovalPreview: Decodable {
    public let mode: ModeRevision
    public let modeSha256: String
    public let catalogRevision: Int
    public let approval: RecoveryModeApproval?
    public let executionAvailable: Bool
    public let approvalVersion: Int

    public func validate(modeID: String, revision: Int, catalogRevision: Int, expectedMode: ModeRevision? = nil) throws {
        try mode.validateEditable()
        guard mode.id == modeID, mode.revision == revision, revision > 0,
              mode.catalogRevision == catalogRevision, self.catalogRevision == catalogRevision, catalogRevision > 0,
              modeSha256.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil,
              approvalVersion >= 0, !mode.scope.isEmpty, Set(mode.scope).count == mode.scope.count,
              !mode.desired.isEmpty, mode.desired.values.allSatisfy({ $0 == "running" || $0 == "stopped" }),
              !executionAvailable else { throw ValidationError("恢复审批预览与原模式、目录或执行边界不符") }
        if let expectedMode {
            guard mode.id == expectedMode.id, mode.revision == expectedMode.revision,
                  mode.catalogRevision == expectedMode.catalogRevision, mode.name == expectedMode.name,
                  mode.description == expectedMode.description, mode.scope == expectedMode.scope,
                  mode.desired == expectedMode.desired, expectedMode.unsupportedFields.isEmpty else {
                throw ValidationError("恢复预览正文与所选模式不一致")
            }
        }
        if let approval {
            guard approval.approvalId.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil,
                  approval.purpose == "maintenance_recovery", approval.modeId == modeID,
                  approval.revision == revision, approval.modeSha256 == modeSha256,
                  approval.catalogRevision == catalogRevision, approval.status == "approved",
                  !approval.approvedBy.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                throw ValidationError("恢复批准记录与原模式不符")
            }
        }
    }
}

public struct RecoveryModeApprovalFence: Decodable {
    public let modeId: String
    public let revision: Int
    public let approvalVersion: Int
    public func validate(preview: RecoveryModeApprovalPreview) throws {
        guard modeId == preview.mode.id, revision == preview.mode.revision,
              preview.approvalVersion < Int.max, approvalVersion == preview.approvalVersion + 1 else {
            throw ValidationError("审批同步屏障与原模式或版本不符")
        }
    }
}

public struct RecoveryModeApprovalReceipt: Decodable {
    public let receipt: RecoveryModeApproval
    public let receiptIsHistorical: Bool
    public let executionAvailable: Bool
    public func validate(preview: RecoveryModeApprovalPreview, status: String, identity: String) throws {
        guard receiptIsHistorical, !executionAvailable, receipt.modeId == preview.mode.id,
              receipt.revision == preview.mode.revision, receipt.modeSha256 == preview.modeSha256,
              receipt.catalogRevision == preview.catalogRevision, receipt.purpose == "maintenance_recovery",
              receipt.status == status, receipt.approvalId.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil else {
            throw ValidationError("审批回执与原确认不符")
        }
        if status == "approved", receipt.approvedBy != identity { throw ValidationError("批准回执不是原管理身份") }
        if status == "revoked", (receipt.approvalId != preview.approval?.approvalId || receipt.approvedBy != preview.approval?.approvedBy) { throw ValidationError("撤销回执不是原批准") }
    }
}
