import Foundation

public enum ManagedOperation: String, Codable {
    case migrateIngress = "migrate_ingress"
    case migrateIngressSuccessor = "migrate_ingress_successor"
    case recoverIngress = "recover_ingress"
    case maintainPower = "maintain_power"
    case downloadModel = "download_model"
    case pauseDownload = "pause_download"
    case resumeDownload = "resume_download"
    case cleanupBackup = "cleanup_backup"
    case createBackup = "create_backup"
    case verifyBackup = "verify_backup"
    case inspect = "inspect"
    case scheduleSave = "schedule_save"
    case scheduleArchive = "schedule_archive"
    case applyMode = "apply_mode"
    case modeSave = "mode_save"
    case modeClone = "mode_clone"
    case modeArchive = "mode_archive"
    case registrySave = "registry_save"
    case alertRuleSave = "alert_rule_save"
    case alertAcknowledge = "alert_acknowledge"
    case alertSilence = "alert_silence"
    case recipeSave = "recipe_save"
    case recipeClone = "recipe_clone"
    case recipeArchive = "recipe_archive"
    case verifyModelFiles = "verify_model_files"
    case assessRecipe = "assess_recipe"
    case verifyRecipeRuntime = "verify_recipe_runtime"
    case recoverRecipeRuntime = "recover_recipe_runtime"
    case verifyRecipeModel = "verify_recipe_model"
    case recoverRecipeModel = "recover_recipe_model"

    public var recoveryNamespace: String? {
        switch self { case .recoverRecipeRuntime: return "recipes.runtime"; case .recoverRecipeModel: return "recipes.model"; default: return nil }
    }

    public var isIngressOperation: Bool { [.migrateIngress, .migrateIngressSuccessor, .recoverIngress].contains(self) }
    public var isDownloadOperation: Bool { [.downloadModel, .pauseDownload, .resumeDownload].contains(self) }
    public var isBackupOperation: Bool { [.createBackup, .verifyBackup].contains(self) }
    public var isModeConfiguration: Bool { [.modeSave, .modeClone, .modeArchive].contains(self) }
    public var isAlertOperation: Bool { [.alertRuleSave, .alertAcknowledge, .alertSilence].contains(self) }
    public var isScheduleConfiguration: Bool { [.scheduleSave, .scheduleArchive].contains(self) }

    public var displayName: String {
        switch self {
        case .migrateIngress: return "迁移入口保护配置"
        case .migrateIngressSuccessor: return "继任迁移入口保护配置"
        case .recoverIngress: return "明确恢复原入口迁移"
        case .maintainPower: return "计划维护"
        case .downloadModel: return "下载模型文件"
        case .pauseDownload: return "申请暂停原下载"
        case .resumeDownload: return "申请续传原下载"
        case .cleanupBackup: return "清理管理备份归档"
        case .createBackup: return "创建管理备份"
        case .verifyBackup: return "核验备份离线恢复"
        case .inspect: return "管理节点只读诊断"
        case .scheduleSave: return "保存预约配置"
        case .scheduleArchive: return "归档预约配置"
        case .applyMode: return "应用运行模式"
        case .modeSave: return "保存模式配置"
        case .modeClone: return "复制模式配置"
        case .modeArchive: return "归档模式配置"
        case .registrySave: return "保存登记目录"
        case .alertRuleSave: return "保存告警规则"
        case .alertAcknowledge: return "确认告警"
        case .alertSilence: return "设置告警静默"
        case .recipeSave: return "保存模型配方"
        case .recipeClone: return "复制模型配方"
        case .recipeArchive: return "归档模型配方"
        case .verifyModelFiles: return "校验模型文件"
        case .assessRecipe: return "检查配方平台"
        case .verifyRecipeRuntime: return "验证运行时依赖"
        case .recoverRecipeRuntime: return "申请原隔离清理恢复"
        case .verifyRecipeModel: return "验证GPU模型与最小推理"
        case .recoverRecipeModel: return "申请原GPU清理与入口恢复"
        }
    }
}

public func sameController(_ left: NodeConnection, _ right: NodeConnection) -> Bool {
    left.id == right.id && left.host.lowercased() == right.host.lowercased() && left.user == right.user &&
    left.sshAlias == right.sshAlias && left.sshPort == right.sshPort && left.identityFile == right.identityFile && left.python == right.python && left.sshConfigFile == right.sshConfigFile
}

public struct OperationSubmission: Codable, Equatable, Identifiable {
    public var id: String { key }
    public let key: String
    public let action: ManagedOperation
    public let payload: [String: RPCValue]
    public let identity: String
    public let controller: NodeConnection
    public let createdAt: Date
    public let catalogRevision: Int?
    public let runtimePlanVersion: Int?
    public let modelPlanVersion: Int?

    public init(action: ManagedOperation, payload: [String: RPCValue], identity: String, controller: NodeConnection, now: Date = Date()) throws {
        guard ![.migrateIngress, .migrateIngressSuccessor, .recoverIngress, .maintainPower, .downloadModel, .resumeDownload, .cleanupBackup, .applyMode, .verifyModelFiles, .assessRecipe, .verifyRecipeRuntime, .recoverRecipeRuntime, .verifyRecipeModel, .recoverRecipeModel].contains(action) else { throw ValidationError("执行或恢复操作须从已核对的原计划创建") }
        self.key = UUID().uuidString; self.action = action
        // 固定与落盘、网络传输及服务端回执一致的数值表示。
        self.payload = try JSONDecoder().decode([String: RPCValue].self, from: JSONEncoder().encode(payload))
        self.identity = identity; self.controller = controller; self.createdAt = now; self.catalogRevision = nil; self.runtimePlanVersion = nil
        self.modelPlanVersion = nil
        try validate()
    }

    public init(mode: ModeSubmission, identity: String) throws {
        try mode.validate()
        self.key = mode.key; self.action = .applyMode; self.payload = mode.payload; self.identity = identity
        self.controller = mode.controller; self.createdAt = mode.createdAt; self.catalogRevision = nil; self.runtimePlanVersion = nil
        self.modelPlanVersion = nil
        try validate()
    }

    public init(weights: WeightCheckPlan, recipe: ModelRecipe, catalogRevision: Int?, baselineTaskID: String?, identity: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        try weights.validate(recipe: recipe, catalogRevision: catalogRevision, baselineTaskID: baselineTaskID)
        guard (0...120).contains(now.timeIntervalSince(receivedAt)) else { throw ValidationError("文件校验确认已过期，请重新预览") }
        self.key = UUID().uuidString; self.action = .verifyModelFiles
        var payload: [String: RPCValue] = ["recipe_id": .string(weights.recipeId), "revision": .int(weights.revision), "plan_sha256": .string(weights.planSha256)]
        if let baselineTaskID { payload["baseline_task_id"] = .string(baselineTaskID) }
        self.payload = payload; self.identity = identity; self.controller = controller; self.createdAt = now; self.catalogRevision = catalogRevision; self.runtimePlanVersion = nil
        self.modelPlanVersion = nil
        try validate()
    }

    public var parameters: [String: RPCValue] {
        if action.recoveryNamespace != nil { return payload.merging(["key": .string(key)]) { _, new in new } }
        return ["key": .string(key), "action": .string(action.rawValue), "payload": .object(payload)]
    }
    public func matchesController(_ current: NodeConnection) -> Bool { sameController(controller, current) }

    public func permitsSubmit(_ capabilities: ControllerCapabilities) -> Bool {
        guard capabilities.identity == identity else { return false }
        if action.isIngressOperation { return capabilities.allowsIngressSubmit(action) }
        if action == .maintainPower { return capabilities.allowsMaintenanceSubmit }
        if action == .inspect { return capabilities.inspect && ["admin", "operator"].contains(capabilities.role) }
        if action.isDownloadOperation { return capabilities.allowsDownload(action) }
        if action == .cleanupBackup { return capabilities.allowsStorageCleanup }
        if action.isBackupOperation { return capabilities.allowsBackup(action) }
        if action.isScheduleConfiguration { return capabilities.allowsScheduleConfiguration(action, payload: payload) }
        if action.isAlertOperation { return capabilities.allowsAlertOperation(action) }
        if action == .registrySave { return capabilities.allowsConfiguration(action) }
        if action.isModeConfiguration { return capabilities.allowsModeConfiguration(action) }
        if action == .applyMode {
            return capabilities.executeModes && payload["control_generation"] == capabilities.controlGeneration.map(RPCValue.string)
        }
        if action == .verifyModelFiles { return capabilities.verifyModelFiles == true && capabilities.role == "admin" }
        if action == .assessRecipe { return capabilities.assessRecipes == true && capabilities.role == "admin" }
        if action == .verifyRecipeRuntime { return capabilities.runtimeVerifications == true && capabilities.verifyRecipeRuntime == true && capabilities.role == "admin" && runtimePlanVersion.map { capabilities.runtimePlanVersions?.contains($0) == true } == true }
        if action == .recoverRecipeRuntime { return capabilities.runtimeRecoveryRequests == true && capabilities.recoverRecipeRuntime == true && capabilities.role == "admin" }
        // GPU代际绑定原预览和原任务；模式关闭时不提供模式代际能力字段。
        if action == .verifyRecipeModel { return capabilities.modelVerifications == true && capabilities.verifyRecipeModel == true && capabilities.role == "admin" }
        if action == .recoverRecipeModel { return capabilities.modelRecoveryRequests == true && capabilities.recoverRecipeModel == true && capabilities.role == "admin" }
        if action == .recipeSave {
            guard case .object(let document)? = payload["document"], case .object(let overrides)? = document["overrides"] else { return false }
            for value in overrides.values {
                guard case .object(let fields) = value else { return false }
                if let value = fields["distributed_executor_backend"] {
                    guard case .string(let backend) = value, capabilities.recipeExecutionBackends?.contains(backend) == true else { return false }
                }
            }
        }
        return capabilities.authorRecipes == true && capabilities.role == "admin"
    }

    public func permitsWithdrawal(_ capabilities: ControllerCapabilities) -> Bool {
        guard capabilities.identity == identity else { return false }
        if action.isIngressOperation { return capabilities.role == "admin" && capabilities.ingressTasks == true && capabilities.ingressMigrationProtocol == 2 }
        if action == .maintainPower { return capabilities.role == "admin" && capabilities.maintenanceTasks == true }
        if action == .inspect { return false }
        if action.isDownloadOperation { return capabilities.allowsDownload(action, withdrawal: true) }
        if action == .cleanupBackup { return capabilities.allowsStorageCleanup }
        if action.isBackupOperation { return capabilities.allowsBackup(action) }
        if action.isScheduleConfiguration { return capabilities.schedules == true && capabilities.role == "admin" && capabilities.scheduleTaskActions?.contains(action.rawValue) == true }
        if action.isAlertOperation { return capabilities.allowsAlertOperation(action) }
        if action == .registrySave { return capabilities.allowsConfiguration(action) }
        if action.isModeConfiguration { return capabilities.allowsModeConfiguration(action) }
        if action == .verifyModelFiles { return capabilities.verifyModelFiles == true && capabilities.role == "admin" }
        if action == .assessRecipe { return capabilities.assessRecipes == true && capabilities.role == "admin" }
        if action == .verifyRecipeRuntime { return capabilities.runtimeVerifications == true && capabilities.role == "admin" }
        if action == .recoverRecipeRuntime { return capabilities.runtimeRecoveryRequests == true && capabilities.role == "admin" }
        if action == .verifyRecipeModel { return capabilities.modelVerifications == true && capabilities.role == "admin" }
        if action == .recoverRecipeModel { return capabilities.modelRecoveryRequests == true && capabilities.role == "admin" }
        return action == .applyMode ? capabilities.inspect && ["admin", "operator"].contains(capabilities.role) : capabilities.authorRecipes == true && capabilities.role == "admin"
    }

    public func validateCatalogRevision(_ current: Int?) throws {
        if action == .maintainPower { guard current != nil, catalogRevision == current else { throw ValidationError("维护登记范围已变化，请查询原请求或重新预览") } }
        if action == .alertRuleSave { guard payload["catalog_revision"] == current.map(RPCValue.int) else { throw ValidationError("告警规则绑定目录已变化，请重新核对") } }
        if action == .registrySave { guard payload["expected_revision"] == .int(current ?? 0) else { throw ValidationError("登记目录已变化，请重新读取原目录") } }
        if action == .modeSave {
            guard payload["catalog_revision"] == current.map(RPCValue.int) else { throw ValidationError("登记目录已变化或未知，请重新核对模式配置") }
        }
        if [.verifyModelFiles, .assessRecipe, .verifyRecipeRuntime, .verifyRecipeModel].contains(action) {
            guard let current, catalogRevision == current else { throw ValidationError("登记目录已变化或未知，请重新预览文件校验") }
        }
        if action == .recipeSave {
            guard let current, payload["catalog_revision"] == .int(current) else { throw ValidationError("登记目录已变化或未知，请重新核对模型来源") }
        }
    }

    public func validate() throws {
        try controller.validate()
        func text(_ value: RPCValue?, maximum: Int, empty: Bool = false) throws -> String {
            guard case let .string(string) = value, string.count <= maximum, (empty || !string.trimmingCharacters(in: .whitespaces).isEmpty),
                  !string.unicodeScalars.contains(where: { $0.value < 32 }) else { throw ValidationError("提交记录文本无效") }
            return string
        }
        func identifier(_ value: RPCValue?) throws {
            let value = try text(value, maximum: 128)
            guard value.range(of: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", options: .regularExpression) != nil else { throw ValidationError("提交记录对象身份无效") }
        }
        func revision(_ value: RPCValue?) throws {
            guard case let .int(number) = value, (1...Int(Int32.max)).contains(number) else { throw ValidationError("提交记录修订无效") }
        }
        func fields(_ object: [String: RPCValue], required: Set<String>, optional: Set<String> = []) throws {
            guard required.isSubset(of: Set(object.keys)), Set(object.keys).isSubset(of: required.union(optional)) else { throw ValidationError("提交记录字段缺失或不支持") }
        }
        try identifier(.string(key)); _ = try text(.string(identity), maximum: 200)
        guard createdAt.timeIntervalSince1970.isFinite, createdAt.timeIntervalSince1970 >= 0 else { throw ValidationError("提交记录时间无效") }
        guard action == .verifyRecipeRuntime ? runtimePlanVersion.map({ [1, 2].contains($0) }) == true : runtimePlanVersion == nil else { throw ValidationError("提交记录缺少或错误携带运行时计划版本") }
        guard action == .verifyRecipeModel ? modelPlanVersion == 1 : modelPlanVersion == nil else { throw ValidationError("提交记录缺少或错误携带GPU计划版本") }
        switch action {
        case .migrateIngress, .migrateIngressSuccessor, .recoverIngress:
            try fields(payload, required: ["preview_id", "plan_sha256", "control_generation"])
            let id = try text(payload["preview_id"], maximum: 32), digest = try text(payload["plan_sha256"], maximum: 64)
            try identifier(payload["control_generation"])
            guard id.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil, digest.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil, catalogRevision == nil else { throw ValidationError("原入口迁移确认参数无效") }
        case .maintainPower:
            try fields(payload, required: ["preview_id", "plan_sha256", "control_generation"])
            let id = try text(payload["preview_id"], maximum: 32), digest = try text(payload["plan_sha256"], maximum: 64)
            try identifier(payload["control_generation"])
            guard id.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil, digest.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil, let catalogRevision, catalogRevision > 0 else { throw ValidationError("维护原计划或目录修订无效") }
        case .downloadModel, .pauseDownload, .resumeDownload:
            try checkDownloadPayload(action, payload)
            guard catalogRevision == nil else { throw ValidationError("下载确认不能另外携带目录修订") }
        case .cleanupBackup:
            try checkStoragePayload(payload)
            guard catalogRevision == nil else { throw ValidationError("清理归档不能携带目录修订") }
        case .createBackup:
            try fields(payload, required: [])
            guard catalogRevision == nil else { throw ValidationError("备份不能携带目录修订") }
        case .verifyBackup:
            try fields(payload, required: ["backup_id", "sha256"])
            let id = try text(payload["backup_id"], maximum: 32), digest = try text(payload["sha256"], maximum: 64)
            guard id.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil, digest.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil, catalogRevision == nil else { throw ValidationError("备份核验身份或摘要无效") }
        case .inspect:
            try fields(payload, required: [])
            guard catalogRevision == nil else { throw ValidationError("只读诊断不能携带目录修订") }
        case .scheduleSave, .scheduleArchive:
            try checkScheduleConfigurationPayload(action, payload)
            guard catalogRevision == nil else { throw ValidationError("预约配置不能额外携带目录修订") }
        case .alertRuleSave, .alertAcknowledge, .alertSilence: try checkAlertPayload(action, payload)
        case .registrySave: _ = try RegistryDraft(payload: payload)
        case .modeSave, .modeClone, .modeArchive:
            try checkModeConfigurationPayload(action, payload)
        case .recoverRecipeRuntime, .recoverRecipeModel:
            try fields(payload, required: ["task_id", "control_generation"])
            try identifier(payload["task_id"]); try identifier(payload["control_generation"])
            guard catalogRevision == nil else { throw ValidationError("原隔离清理不能绑定新目录修订") }
        case .verifyRecipeModel:
            try fields(payload, required: ["recipe_id", "revision", "runtime_task_id", "control_generation", "plan_sha256"])
            try identifier(payload["recipe_id"]); try revision(payload["revision"]); try identifier(payload["runtime_task_id"]); try identifier(payload["control_generation"])
            let fingerprint = try text(payload["plan_sha256"], maximum: 64)
            guard fingerprint.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil, let catalogRevision, catalogRevision > 0 else { throw ValidationError("GPU预览指纹或目录修订无效") }
        case .verifyRecipeRuntime:
            try fields(payload, required: ["recipe_id", "revision", "assessment_task_id", "control_generation", "plan_sha256"])
            try identifier(payload["recipe_id"]); try revision(payload["revision"]); try identifier(payload["assessment_task_id"]); try identifier(payload["control_generation"])
            let fingerprint = try text(payload["plan_sha256"], maximum: 64)
            guard fingerprint.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil, let catalogRevision, catalogRevision > 0 else { throw ValidationError("运行时预览指纹或目录修订无效") }
        case .assessRecipe:
            try fields(payload, required: ["recipe_id", "revision", "baseline_task_id", "plan_sha256"])
            try identifier(payload["recipe_id"]); try revision(payload["revision"]); try identifier(payload["baseline_task_id"])
            let fingerprint = try text(payload["plan_sha256"], maximum: 64)
            guard fingerprint.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil, let catalogRevision, catalogRevision > 0 else { throw ValidationError("平台检查指纹或目录修订无效") }
        case .verifyModelFiles:
            try fields(payload, required: ["recipe_id", "revision", "plan_sha256"], optional: ["baseline_task_id"])
            try identifier(payload["recipe_id"]); try revision(payload["revision"])
            let fingerprint = try text(payload["plan_sha256"], maximum: 64)
            guard fingerprint.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil, let catalogRevision, catalogRevision > 0 else { throw ValidationError("文件校验指纹或目录修订无效") }
            if payload["baseline_task_id"] != nil { try identifier(payload["baseline_task_id"]) }
        case .applyMode:
            try fields(payload, required: ["mode_id", "revision", "control_generation"])
            try identifier(payload["mode_id"]); try revision(payload["revision"]); try identifier(payload["control_generation"])
        case .recipeClone:
            try fields(payload, required: ["recipe_id", "revision", "name"])
            try identifier(payload["recipe_id"]); try revision(payload["revision"]); _ = try text(payload["name"], maximum: 80)
        case .recipeArchive:
            try fields(payload, required: ["recipe_id", "expected_revision"])
            try identifier(payload["recipe_id"]); try revision(payload["expected_revision"])
        case .recipeSave:
            try fields(payload, required: ["service_id", "catalog_revision", "source_fingerprint", "document"], optional: ["recipe_id", "expected_revision"])
            try identifier(payload["service_id"]); try revision(payload["catalog_revision"])
            let fingerprint = try text(payload["source_fingerprint"], maximum: 64)
            guard fingerprint.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil else { throw ValidationError("来源指纹无效") }
            guard (payload["recipe_id"] == nil) == (payload["expected_revision"] == nil) else { throw ValidationError("编辑配方需要明确ID及修订") }
            if payload["recipe_id"] != nil { try identifier(payload["recipe_id"]); try revision(payload["expected_revision"]) }
            guard case let .object(document) = payload["document"] else { throw ValidationError("配方文档无效") }
            try fields(document, required: ["name", "description", "overrides"])
            _ = try text(document["name"], maximum: 80); _ = try text(document["description"], maximum: 2000, empty: true)
            guard case let .object(overrides) = document["overrides"], overrides.count <= 32 else { throw ValidationError("配方参与节点无效") }
            for (node, value) in overrides {
                try identifier(.string(node))
                guard case let .object(values) = value else { throw ValidationError("逐节点参数无效") }
                try fields(values, required: [], optional: ["max_model_len", "gpu_memory_utilization", "distributed_executor_backend"])
                if let backend = values["distributed_executor_backend"] {
                    guard case let .string(value) = backend, ["uni", "mp", "ray"].contains(value) else { throw ValidationError("执行后端参数无效") }
                }
                if let context = values["max_model_len"] {
                    guard case let .int(number) = context, (1...100_000_000).contains(number) else { throw ValidationError("上下文参数无效") }
                }
                if let memory = values["gpu_memory_utilization"] {
                    switch memory {
                    case .int(1): break
                    case let .number(value) where value.isFinite && value > 0 && value <= 1: break
                    default: throw ValidationError("引擎内存比例无效")
                    }
                }
            }
        }
    }

    public func validateForRetry(identity current: String, now: Date = Date()) throws {
        try validate()
        guard current == identity else { throw ValidationError("认证身份已变化，请切回原身份查询此次提交") }
        // 空参数只读采集可继续查原键并重试；其他操作仍需要120秒内确认。
        guard now.timeIntervalSince1970.isFinite, now.timeIntervalSince(createdAt) >= 0, action == .inspect || now.timeIntervalSince(createdAt) <= 120 else { throw ValidationError("提交确认已过期，请查询原任务或撤销未受理请求") }
    }

    public func validateAccepted(_ task: ManagedTask, identity current: String) throws {
        try validate()
        guard current == identity, task.actor == identity, task.idemKey == key, task.action == action.rawValue, task.payload == payload else {
            throw ValidationError("返回任务与原身份、操作或参数不匹配，保留待确认记录")
        }
    }
}

public enum PendingSubmission: Codable, Equatable {
    case operation(OperationSubmission)
    case legacyMode(ModeSubmission)

    private enum CodingKeys: String, CodingKey { case formatVersion, operation }
    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        if container.contains(.formatVersion) {
            guard try container.decode(Int.self, forKey: .formatVersion) == 1 else { throw ValidationError("提交记录版本不支持") }
            self = .operation(try container.decode(OperationSubmission.self, forKey: .operation))
        } else { self = .legacyMode(try ModeSubmission(from: decoder)) }
        try validate()
    }
    public func encode(to encoder: Encoder) throws {
        switch self {
        case .legacyMode(let mode): try mode.encode(to: encoder)
        case .operation(let operation):
            var container = encoder.container(keyedBy: CodingKeys.self)
            try container.encode(1, forKey: .formatVersion); try container.encode(operation, forKey: .operation)
        }
    }
    public var key: String { switch self { case .operation(let value): value.key; case .legacyMode(let value): value.key } }
    public var payload: [String: RPCValue] { switch self { case .operation(let value): value.payload; case .legacyMode(let value): value.payload } }
    public var controller: NodeConnection { switch self { case .operation(let value): value.controller; case .legacyMode(let value): value.controller } }
    public var identity: String? { if case .operation(let value) = self { return value.identity }; return nil }
    public var action: ManagedOperation { if case .operation(let value) = self { return value.action }; return .applyMode }
    public var parameters: [String: RPCValue] { switch self { case .operation(let value): value.parameters; case .legacyMode(let value): value.parameters } }
    public func matchesController(_ current: NodeConnection) -> Bool { sameController(controller, current) }
    public func permitsSubmit(_ capabilities: ControllerCapabilities) -> Bool {
        if case .operation(let value) = self { return value.permitsSubmit(capabilities) }; return false
    }
    public func permitsWithdrawal(_ capabilities: ControllerCapabilities) -> Bool {
        if case .operation(let value) = self { return value.permitsWithdrawal(capabilities) }; return false
    }
    public func validateCatalogRevision(_ current: Int?) throws {
        if case .operation(let value) = self { try value.validateCatalogRevision(current) }
    }
    public func validate() throws { switch self { case .operation(let value): try value.validate(); case .legacyMode(let value): try value.validate() } }
    public func validateForRetry(identity: String, now: Date = Date()) throws {
        guard case .operation(let value) = self else { throw ValidationError("旧记录缺少原认证身份，仅可查询，不自动重发或撤销") }
        try value.validateForRetry(identity: identity, now: now)
    }
    public func validateAccepted(_ task: ManagedTask, identity: String) throws {
        switch self {
        case .operation(let value): try value.validateAccepted(task, identity: identity)
        case .legacyMode(let value):
            guard task.actor == identity else { throw ValidationError("原任务与当前查询身份不匹配") }
            try value.validateAccepted(task)
        }
    }
}
