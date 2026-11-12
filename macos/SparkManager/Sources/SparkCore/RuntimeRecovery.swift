import Foundation

public struct RuntimeRecoveryReceipt: Decodable {
    public let actor: String
    public let requestKey: String
    public let taskId: String
    public let generation: String
    public let status: String
    public let at: Double
}

public struct RuntimeRecoveryLookup: Decodable {
    public let recovery: RuntimeRecoveryReceipt?
    public let withdrawn: Bool
    public var isAccepted: Bool { recovery != nil && !withdrawn }
    public func validate(operation: OperationSubmission) throws {
        guard operation.action.recoveryNamespace != nil, recovery == nil || !withdrawn else { throw ValidationError("原恢复请求查询或撤销结果相互矛盾") }
        try operation.validate()
        if let recovery { try operation.validateRecoveryReceipt(recovery) }
    }
}

extension OperationSubmission {
    public init(recoveryOf task: ManagedTask, plan: RecipeRuntimePlan, identity: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        try plan.validateStructure()
        guard task.action == "verify_recipe_runtime", task.status == "needs_attention", task.payload == plan.payload,
              (0...120).contains(now.timeIntervalSince(receivedAt)) else { throw ValidationError("原隔离任务或确认已变化，请刷新原任务后再申请清理") }
        self.key = UUID().uuidString; self.action = .recoverRecipeRuntime
        self.payload = ["task_id": .string(task.id), "control_generation": .string(plan.controlGeneration)]
        self.identity = identity; self.controller = controller; self.createdAt = now; self.catalogRevision = nil; self.runtimePlanVersion = nil
        self.modelPlanVersion = nil
        try validate()
    }
    public func validateRecoveryReceipt(_ receipt: RuntimeRecoveryReceipt) throws {
        try validate()
        guard action.recoveryNamespace != nil, receipt.actor == identity, receipt.requestKey == key,
              payload["task_id"] == .string(receipt.taskId), payload["control_generation"] == .string(receipt.generation),
              ["queued", "running", "completed"].contains(receipt.status), receipt.at.isFinite, receipt.at >= 0 else { throw ValidationError("原清理恢复回执与申请身份、编号、任务或代际不符") }
    }
}
