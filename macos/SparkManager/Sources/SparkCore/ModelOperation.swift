import Foundation

extension ModelValidationPlan {
    public func validate(recipe: ModelRecipe, catalogRevision: Int?, runtimeTaskID: String, now: Date = Date()) throws {
        try validateHistory(recipe: recipe)
        guard runtimeTaskId == runtimeTaskID, runtimePlan.assessmentPlan.filePlan.catalogRevision == catalogRevision,
              now.timeIntervalSince1970 <= expiresAt else { throw ValidationError("GPU预览的原导入任务、目录或有效期已变化") }
    }
}

extension OperationSubmission {
    public init(model: ModelValidationPlan, recipe: ModelRecipe, catalogRevision: Int?, runtimeTaskID: String, identity: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        try model.validate(recipe: recipe, catalogRevision: catalogRevision, runtimeTaskID: runtimeTaskID, now: now)
        guard (0...120).contains(now.timeIntervalSince(receivedAt)) else { throw ValidationError("GPU验证确认已过期，请重新预览") }
        self.key = UUID().uuidString; self.action = .verifyRecipeModel; self.payload = model.payload
        self.identity = identity; self.controller = controller; self.createdAt = now; self.catalogRevision = catalogRevision
        self.runtimePlanVersion = nil; self.modelPlanVersion = model.version
        try validate()
    }
    public func validateModelPreview(_ plan: ModelValidationPlan, recipe: ModelRecipe, now: Date = Date()) throws {
        try validate(); try plan.validateHistory(recipe: recipe)
        guard action == .verifyRecipeModel, modelPlanVersion == plan.version, payload == plan.payload,
              catalogRevision == plan.runtimePlan.assessmentPlan.filePlan.catalogRevision,
              now.timeIntervalSince1970 <= plan.expiresAt else { throw ValidationError("原GPU预览、父证据或控制权已变化，保留原请求供查询或撤销") }
    }
    public init(recoveryOfModel history: ModelValidationHistory, identity: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        guard history.task.status == "needs_attention", (0...120).contains(now.timeIntervalSince(receivedAt)) else { throw ValidationError("原GPU任务或恢复确认已变化，请重新核对") }
        self.key = UUID().uuidString; self.action = .recoverRecipeModel
        self.payload = ["task_id": .string(history.task.id), "control_generation": .string(history.plan.controlGeneration)]
        self.identity = identity; self.controller = controller; self.createdAt = now; self.catalogRevision = nil
        self.runtimePlanVersion = nil; self.modelPlanVersion = nil
        try validate()
    }
}
