import Foundation

private let ingressSHA = "^[0-9a-f]{64}$", ingressID = "^[0-9a-f]{32}$", ingressNode = "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", ingressBoot = "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
private let ingressConfigurations: Set<String> = ["qwen", "deepseek", "embedding", "embedding-head", "embedding-production"]
private let ingressFalse: Set<String> = ["mutations_available", "runtime_config_confirmed", "services_restored", "business_verified"]
private func imRequire(_ condition: Bool) throws { guard condition else { throw ValidationError("入口迁移的原范围、来源或状态不一致") } }
private func imObject(_ value: RPCValue?) throws -> [String: RPCValue] { guard case let .object(value)? = value else { throw ValidationError("入口迁移缺少完整对象") }; return value }
private func imFields(_ value: [String: RPCValue], _ fields: Set<String>) throws { try imRequire(Set(value.keys) == fields) }
private func imText(_ value: RPCValue?, _ pattern: String? = nil) throws -> String {
    guard case let .string(text)? = value, !text.isEmpty, text.count <= 200, !text.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 }), pattern == nil || text.range(of: pattern!, options: .regularExpression) != nil else { throw ValidationError("入口迁移文本、摘要或身份无效") }; return text
}
private func imInt(_ value: RPCValue?) throws -> Int { guard case let .int(n)? = value, (0...Int(Int32.max)).contains(n) else { throw ValidationError("迁移命令序号无效") }; return n }
private func imTime(_ value: RPCValue?) throws -> Double {
    let number: Double
    switch value { case let .int(n)?: number = Double(n); case let .number(n)?: number = n; default: throw ValidationError("迁移确认时间无效") }
    try imRequire(number.isFinite && (0...253402300799).contains(number)); return number
}
private func imNullableSHA(_ value: RPCValue?) throws -> String? { value == .null ? nil : try imText(value, ingressSHA) }
private func imFresh(_ created: Double, _ expires: Double, _ now: Date) -> Bool { now.timeIntervalSince1970.isFinite && (created - 5...expires).contains(now.timeIntervalSince1970) }

public struct IngressMigrationPlan: Decodable {
    public let raw: [String: RPCValue], spec: [String: RPCValue], previewID: String, migrationID: String, actor: String, direction: String, nodeID: String, controlGeneration: String, sha256: String, expectedBoot: String, currentBoot: String
    public let nodePlanSHA256: String?, schemaVersion: Int, commandRevision: Int, createdAt: Double, expiresAt: Double, requiredLocks: [String], configurationNames: [String]
    public var payload: [String: RPCValue] { ["preview_id": .string(previewID), "plan_sha256": .string(sha256), "control_generation": .string(controlGeneration)] }
    public init(from decoder: Decoder) throws { try self.init(raw: decoder.singleValueContainer().decode([String: RPCValue].self)) }
    public init(raw: [String: RPCValue]) throws {
        schemaVersion = try imInt(raw["schema_version"]); try imRequire([1, 2].contains(schemaVersion))
        var fields: Set<String> = ["schema_version", "preview_id", "actor", "spec", "direction", "migration_id", "current_boot", "node_plan_sha256", "command_revision", "origin_spec_sha256", "required_locks", "control_generation", "created_at", "expires_at", "plan_sha256"]
        if schemaVersion == 2 { fields.formUnion(["predecessor", "predecessor_spec_sha256"]) }; try imFields(raw, fields)
        previewID = try imText(raw["preview_id"], ingressID); migrationID = try imText(raw["migration_id"], ingressID)
        actor = try imText(raw["actor"]); direction = try imText(raw["direction"]); try imRequire(["apply", "rollback"].contains(direction))
        controlGeneration = try imText(raw["control_generation"], ingressNode); sha256 = try imText(raw["plan_sha256"], ingressSHA); _ = try imText(raw["origin_spec_sha256"], ingressSHA)
        currentBoot = try imText(raw["current_boot"], ingressBoot); nodePlanSHA256 = try imNullableSHA(raw["node_plan_sha256"]); commandRevision = try imInt(raw["command_revision"])
        if schemaVersion == 2 {
            let predecessor = try imObject(raw["predecessor"]); try imFields(predecessor, ["migration_id", "source_sha256", "command_revision", "ledger_sha256"])
            try imRequire(try imText(predecessor["migration_id"], ingressID) != migrationID && imInt(predecessor["command_revision"]) == commandRevision && commandRevision > 0 && direction == "apply" && nodePlanSHA256 == nil)
            for key in ["source_sha256", "ledger_sha256"] { _ = try imText(predecessor[key], ingressSHA) }; _ = try imText(raw["predecessor_spec_sha256"], ingressSHA)
        }
        createdAt = try imTime(raw["created_at"]); expiresAt = try imTime(raw["expires_at"]); try imRequire(expiresAt == createdAt + 120)
        spec = try imObject(raw["spec"]); try imFields(spec, ["node_id", "generation", "component_version", "component_digest", "transport_pin", "control_sha256", "source_sha256", "expected_boot", "source"])
        nodeID = try imText(spec["node_id"], ingressNode); expectedBoot = try imText(spec["expected_boot"], ingressBoot)
        for key in ["component_digest", "transport_pin", "control_sha256", "source_sha256"] { _ = try imText(spec[key], ingressSHA) }
        try imRequire(spec["generation"] == .string(controlGeneration) && ["0.14.0", "0.15.0", "0.16.0"].contains(try imText(spec["component_version"])))
        let source = try imObject(spec["source"])
        try imFields(source, Set<String>(["protocol_version", "scope", "node_id", "generation", "boot_id", "protected_sha256", "containers", "writer", "component_version", "component_digest", "source_sha256", "active_mode", "configurations", "checked_at", "host_sources_verified", "legacy_adapter_update_required", "permission_review_required", "permission_findings_count", "source_write_guards_satisfied", "migration_ready", "installed", "ingress_migration_protocol"]).union(ingressFalse))
        try imRequire(source["protocol_version"] == .int(1) && source["ingress_migration_protocol"] == .int(2) && source["scope"] == .string("ingress_migration_precheck"))
        for key in ["node_id", "generation", "component_version", "component_digest", "source_sha256"] { try imRequire(source[key] == spec[key]) }
        _ = try imText(source["protected_sha256"], ingressSHA)
        try imRequire(source["boot_id"] == .string(expectedBoot) && ["head", "production"].contains(try imText(source["active_mode"])))
        try imRequire(source["writer"] == .object(["prepared": .bool(true), "owner": .string("handoff"), "generation": .string(controlGeneration)]))
        for key in ["host_sources_verified", "legacy_adapter_update_required", "source_write_guards_satisfied"] { try imRequire(source[key] == .bool(true)) }
        for key in ingressFalse.union(["permission_review_required", "migration_ready", "installed"]) { try imRequire(source[key] == .bool(false)) }
        try imRequire(source["permission_findings_count"] == .int(0)); let sampled = try imTime(source["checked_at"])
        if direction == "apply" && nodePlanSHA256 == nil { try imRequire(currentBoot == expectedBoot); if commandRevision == 0 || schemaVersion == 2 { try imRequire((-5...30).contains(createdAt - sampled)) } }
        let containers = try imObject(source["containers"]); try imFields(containers, ["qwen", "deepseek", "embedding"]); var ids = Set<String>()
        for (name, value) in containers {
            let item = try imObject(value); try imFields(item, ["id", "image", "config_sha256", "running", "bind_sha256", "bind_kind"])
            let id = try imText(item["id"], ingressSHA); try imRequire(ids.insert(id).inserted)
            _ = try imText(item["image"], "^sha256:[0-9a-f]{64}$"); for key in ["config_sha256", "bind_sha256"] { _ = try imText(item[key], ingressSHA) }
            try imRequire(item["running"] == .bool(false) && item["bind_kind"] == .string(name == "embedding" ? "directory" : "file"))
        }
        let configurations = try imObject(source["configurations"]); try imFields(configurations, ingressConfigurations)
        for value in configurations.values { let item = try imObject(value); try imFields(item, ["before_sha256", "after_sha256", "candidate_sha256"]); for hash in item.values { _ = try imText(hash, ingressSHA) } }
        configurationNames = configurations.keys.sorted(); requiredLocks = ["entry:managed", "node:" + nodeID]; try imRequire(raw["required_locks"] == .array(requiredLocks.map(RPCValue.string)))
        // 原摘要由认证协调端持久保存并复核；不把Python浮点JSON重编码当作授权摘要。
        self.raw = raw
    }
    public func isFresh(at now: Date) -> Bool { imFresh(createdAt, expiresAt, now) }
    public func validate(direction: String, identity: String, now: Date = Date()) throws { try imRequire(self.direction == direction && actor == identity && isFresh(at: now)) }
}

public struct IngressMigrationObservation {
    public let raw: [String: RPCValue], found: Bool, phase: String?, planSHA256: String?, currentBoot: String?, commandRevision: Int
    public var servicesRestored: Bool { false }
    public var businessVerified: Bool { false }
    public init(raw: [String: RPCValue], original: IngressMigrationPlan) throws {
        try imFields(raw, ["protocol_version", "node_id", "generation", "component_digest", "migration_id", "source_sha256", "found", "status", "command", "revoked_without_plan"])
        try imRequire(raw["protocol_version"] == .int(2) && raw["migration_id"] == .string(original.migrationID))
        for key in ["node_id", "generation", "component_digest", "source_sha256"] { try imRequire(raw[key] == original.spec[key]) }
        guard case let .bool(found)? = raw["found"] else { throw ValidationError("原迁移查询状态无效") }; self.found = found
        var command: [String: RPCValue]?
        if raw["command"] == .null { commandRevision = 0 }
        else {
            let value = try imObject(raw["command"]), operation = try imText(value["operation"]); try imRequire(["prepare", "apply", "rollback"].contains(operation))
            var fields: Set<String> = ["node_id", "generation", "component_digest", "migration_id", "source_sha256", "command_revision", "command_key", "operation", "expected_boot"]
            if value["unprepared_source_sha256"] != nil {
                fields.insert("unprepared_source_sha256"); _ = try imText(value["unprepared_source_sha256"], ingressSHA)
                try imRequire(operation == "rollback" && value["plan_sha256"] == .null && !found)
            }
            if value["predecessor"] != nil {
                fields.insert("predecessor")
                try imRequire(original.schemaVersion == 2 && value["predecessor"] == original.raw["predecessor"] && (operation == "prepare" || operation == "rollback" && value["plan_sha256"] == .null))
            }
            if original.schemaVersion == 2 && (operation == "prepare" || operation == "rollback" && value["plan_sha256"] == .null) { try imRequire(value["predecessor"] == original.raw["predecessor"]) }
            if operation != "prepare" { fields.insert("plan_sha256") }; try imFields(value, fields)
            for key in ["node_id", "generation", "component_digest", "source_sha256"] { try imRequire(value[key] == original.spec[key]) }
            try imRequire(value["migration_id"] == .string(original.migrationID)); _ = try imText(value["command_key"], ingressID); _ = try imText(value["expected_boot"], ingressBoot)
            commandRevision = try imInt(value["command_revision"]); try imRequire(commandRevision > 0 && (original.schemaVersion != 2 || commandRevision > original.commandRevision))
            if operation != "prepare" { let sha = try imNullableSHA(value["plan_sha256"]); try imRequire(sha != nil || operation == "rollback") }; command = value
        }
        let revoked = !found && command?["operation"] == .string("rollback") && command?["plan_sha256"] == .null
        try imRequire(raw["revoked_without_plan"] == .bool(revoked))
        if !found { try imRequire(raw["status"] == .null); phase = nil; planSHA256 = nil; currentBoot = nil }
        else {
            guard let command else { throw ValidationError("原完整迁移计划缺少持久命令") }
            let status = try imObject(raw["status"]); try imFields(status, Set<String>(["migration_id", "plan_sha256", "phase", "installed", "original_boot", "current_boot", "target_hashes"]).union(ingressFalse))
            let phase = try imText(status["phase"]); try imRequire(["prepared", "needs_attention", "installed_closed", "rolled_back"].contains(phase))
            self.phase = phase; planSHA256 = try imText(status["plan_sha256"], ingressSHA); currentBoot = try imText(status["current_boot"], ingressBoot)
            if let known = original.nodePlanSHA256 { try imRequire(planSHA256 == known) }
            try imRequire(status["migration_id"] == .string(original.migrationID) && status["original_boot"] == .string(original.expectedBoot) && status["installed"] == .bool(phase == "installed_closed"))
            if command["operation"] != .string("prepare") { try imRequire(command["plan_sha256"] == status["plan_sha256"]) }
            for key in ingressFalse { try imRequire(status[key] == .bool(false)) }
            let targets = try imObject(status["target_hashes"]); try imFields(targets, ingressConfigurations.union(["implementation", "entry", "manifest", "readonly_policy", "control_policy", "takeover", "writer"]))
            for hash in targets.values { _ = try imText(hash, ingressSHA) }
            let configurations = try imObject(imObject(original.spec["source"])["configurations"])
            for name in ingressConfigurations { let item = try imObject(configurations[name]); try imRequire(targets[name] == item["after_sha256"]) }
        }
        self.raw = raw
    }
}

public struct IngressRecoveryPlan {
    public let raw: [String: RPCValue], previewID: String, actor: String, parentTaskID: String, migrationID: String, direction: String, currentBoot: String, controlGeneration: String, sha256: String, nodePlanSHA256: String?
    public let schemaVersion: Int, commandRevision: Int, createdAt: Double, expiresAt: Double, unpreparedSourceSHA256: String?
    public var payload: [String: RPCValue] { ["preview_id": .string(previewID), "plan_sha256": .string(sha256), "control_generation": .string(controlGeneration)] }
    public init(raw: [String: RPCValue], original: IngressMigrationPlan, taskID: String) throws {
        schemaVersion = try imInt(raw["schema_version"]); try imRequire([1, 2, 3].contains(schemaVersion) && (original.schemaVersion == 2 ? schemaVersion == 3 : schemaVersion != 3))
        var fields: Set<String> = ["schema_version", "preview_id", "actor", "parent_task_id", "migration_id", "direction", "current_boot", "node_plan_sha256", "command_revision", "observed_command_revision", "observation", "origin_spec_sha256", "control_generation", "created_at", "expires_at", "plan_sha256"]
        if schemaVersion == 2 { fields.insert("unprepared_spec") }; if schemaVersion == 3 { fields.formUnion(["unprepared_spec", "predecessor"]) }; try imFields(raw, fields)
        if schemaVersion == 3 { try imRequire(raw["predecessor"] == original.raw["predecessor"]) }
        previewID = try imText(raw["preview_id"], ingressID); actor = try imText(raw["actor"]); parentTaskID = try imText(raw["parent_task_id"], ingressID); migrationID = try imText(raw["migration_id"], ingressID)
        direction = try imText(raw["direction"]); currentBoot = try imText(raw["current_boot"], ingressBoot); controlGeneration = try imText(raw["control_generation"], ingressNode); sha256 = try imText(raw["plan_sha256"], ingressSHA); _ = try imText(raw["origin_spec_sha256"], ingressSHA)
        nodePlanSHA256 = try imNullableSHA(raw["node_plan_sha256"]); commandRevision = try imInt(raw["command_revision"]); let observedRevision = try imInt(raw["observed_command_revision"])
        createdAt = try imTime(raw["created_at"]); expiresAt = try imTime(raw["expires_at"])
        let observation = try IngressMigrationObservation(raw: imObject(raw["observation"]), original: original)
        try imRequire(parentTaskID == taskID && migrationID == original.migrationID && controlGeneration == original.controlGeneration && ["apply", "rollback"].contains(direction) && commandRevision >= original.commandRevision && observedRevision <= commandRevision && observedRevision == observation.commandRevision && nodePlanSHA256 == observation.planSHA256 && expiresAt == createdAt + 120)
        if schemaVersion == 3 { try imRequire(commandRevision > original.commandRevision) }
        if schemaVersion == 2 || schemaVersion == 3 && raw["unprepared_spec"] != .null {
            try imRequire(direction == "rollback" && !observation.found && nodePlanSHA256 == nil && original.nodePlanSHA256 == nil)
            let spec = try imObject(raw["unprepared_spec"])
            for key in ["node_id", "generation", "component_version", "component_digest", "transport_pin", "control_sha256"] { try imRequire(spec[key] == original.spec[key]) }
            // 复用完整来源校验；此临时对象只校验数据，不产生迁移授权或替换原计划。
            var validation = original.raw; validation["spec"] = .object(spec); validation["direction"] = .string("rollback"); validation["current_boot"] = .string(currentBoot); validation["node_plan_sha256"] = .null
            if original.schemaVersion == 2 { validation["schema_version"] = .int(1); validation.removeValue(forKey: "predecessor"); validation.removeValue(forKey: "predecessor_spec_sha256") }
            validation["created_at"] = raw["created_at"]; validation["expires_at"] = raw["expires_at"]
            let checked = try IngressMigrationPlan(raw: validation)
            let source = try imObject(spec["source"]), sampled = try imTime(source["checked_at"])
            try imRequire(checked.expectedBoot == currentBoot && (-5...30).contains(createdAt - sampled))
            unpreparedSourceSHA256 = try imText(spec["source_sha256"], ingressSHA)
        } else { try imRequire(currentBoot == (observation.currentBoot ?? original.expectedBoot)); unpreparedSourceSHA256 = nil }
        self.raw = raw
    }
    public func validate(direction: String, identity: String, taskID: String, now: Date = Date()) throws { try imRequire(self.direction == direction && actor == identity && parentTaskID == taskID && imFresh(createdAt, expiresAt, now)) }
}

public struct IngressPreviewStatus: Decodable {
    public let plan: IngressMigrationPlan, expired: Bool, executionAvailable: Bool, taskID: String?
    public init(from decoder: Decoder) throws { try self.init(raw: decoder.singleValueContainer().decode([String: RPCValue].self)) }
    public init(raw: [String: RPCValue]) throws {
        try imFields(raw, ["plan", "expired", "execution_available", "task_id"]); plan = try IngressMigrationPlan(raw: imObject(raw["plan"]))
        guard case let .bool(expired)? = raw["expired"], case let .bool(available)? = raw["execution_available"] else { throw ValidationError("迁移当前确认状态无效") }; self.expired = expired; executionAvailable = available
        taskID = raw["task_id"] == .null ? nil : try imText(raw["task_id"], ingressID)
    }
}

public struct IngressRecoveryPreviewStatus {
    public let plan: IngressRecoveryPlan, expired: Bool, executionAvailable: Bool, requestID: String?
    public init(raw: [String: RPCValue], original: IngressMigrationPlan, taskID: String) throws {
        try imFields(raw, ["plan", "expired", "execution_available", "request_id"]); plan = try IngressRecoveryPlan(raw: imObject(raw["plan"]), original: original, taskID: taskID)
        guard case let .bool(expired)? = raw["expired"], case let .bool(available)? = raw["execution_available"] else { throw ValidationError("恢复当前确认状态无效") }; self.expired = expired; executionAvailable = available
        requestID = raw["request_id"] == .null ? nil : try imText(raw["request_id"], ingressID)
    }
}

extension ControllerCapabilities {
    public var allowsIngressPreview: Bool { role == "admin" && ingressTasks == true && ingressHistoryPlans == true && ingressMigrationProtocol == 2 && ingressPlanVersions?.contains(1) == true && ingressRecoveryPlanVersions?.contains(1) == true }
    public func allowsIngressSubmit(_ action: ManagedOperation) -> Bool { allowsIngressPreview && action.isIngressOperation && ingressMigration == true && ingressActions?.contains(action.rawValue) == true && (action != .migrateIngressSuccessor || ingressPlanVersions?.contains(2) == true) }
    public func allowsIngressRecovery(_ plan: IngressRecoveryPlan) -> Bool { allowsIngressSubmit(.recoverIngress) && ingressRecoveryPlanVersions?.contains(plan.schemaVersion) == true }
}

extension OperationSubmission {
    public init(migration plan: IngressMigrationPlan, direction: String, identity: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        try plan.validate(direction: direction, identity: identity, now: now); try imRequire((0...120).contains(now.timeIntervalSince(receivedAt)))
        key = UUID().uuidString; action = plan.schemaVersion == 2 ? .migrateIngressSuccessor : .migrateIngress; payload = plan.payload; self.identity = identity; self.controller = controller; createdAt = now; catalogRevision = nil; runtimePlanVersion = nil; modelPlanVersion = nil; try validate()
    }
    public init(ingressRecovery plan: IngressRecoveryPlan, direction: String, identity: String, taskID: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        try plan.validate(direction: direction, identity: identity, taskID: taskID, now: now); try imRequire((0...120).contains(now.timeIntervalSince(receivedAt)))
        key = UUID().uuidString; action = .recoverIngress; payload = plan.payload; self.identity = identity; self.controller = controller; createdAt = now; catalogRevision = nil; runtimePlanVersion = nil; modelPlanVersion = nil; try validate()
    }
    public func validateIngressPreview(_ status: IngressPreviewStatus, now: Date = Date()) throws {
        try validate(); try imRequire(action == (status.plan.schemaVersion == 2 ? .migrateIngressSuccessor : .migrateIngress) && payload == status.plan.payload && identity == status.plan.actor && status.plan.isFresh(at: now) && !status.expired && status.executionAvailable && status.taskID == nil)
    }
    public func validateIngressRecoveryPreview(_ status: IngressRecoveryPreviewStatus, now: Date = Date()) throws {
        try validate(); let plan = status.plan; try imRequire(action == .recoverIngress && payload == plan.payload && identity == plan.actor && imFresh(plan.createdAt, plan.expiresAt, now) && !status.expired && status.executionAvailable && status.requestID == nil)
    }
}

private func imTask(_ task: ManagedTask, action: String, actor: String, payload: [String: RPCValue], reference: ManagedTask?) throws {
    _ = try imText(.string(task.id), ingressID); _ = try imText(task.idemKey.map(RPCValue.string))
    try imRequire(task.action == action && task.actor == actor && task.payload == payload)
    if let reference { try imRequire(task.id == reference.id && task.actor == reference.actor && task.action == reference.action && task.idemKey == reference.idemKey && task.payload == reference.payload) }
}

extension IngressMigrationPlan {
    public func validateTask(_ task: ManagedTask, reference: ManagedTask? = nil) throws {
        try imTask(task, action: schemaVersion == 2 ? "migrate_ingress_successor" : "migrate_ingress", actor: actor, payload: payload, reference: reference)
        if schemaVersion == 2 { try imRequire(task.id == migrationID) }
    }
}

extension IngressRecoveryPlan {
    public func validateTask(_ task: ManagedTask, reference: ManagedTask? = nil) throws {
        try imTask(task, action: "recover_ingress", actor: actor, payload: payload, reference: reference); try imRequire(task.id != parentTaskID)
    }
}

public struct IngressMigrationResult {
    public let raw: [String: RPCValue], direction: String, recoveryRequestID: String?, observation: IngressMigrationObservation
    public init(raw: [String: RPCValue], original: IngressMigrationPlan, task: ManagedTask, recovery: IngressRecoveryPlan? = nil) throws {
        let request = raw["recovery_request_id"]
        var fields: Set<String> = ["schema_version", "direction", "migration_id", "observation"]
        if request != nil { fields.insert("recovery_request_id") }; try imFields(raw, fields)
        try imRequire(raw["schema_version"] == .int(1) && raw["migration_id"] == .string(original.migrationID))
        direction = try imText(raw["direction"]); try imRequire(["apply", "rollback"].contains(direction)); recoveryRequestID = request == nil ? nil : try imText(request, ingressID)
        if task.action == "migrate_ingress" || task.action == "migrate_ingress_successor" {
            try original.validateTask(task)
            if recoveryRequestID == nil { try imRequire(direction == original.direction) } else { try imRequire(recoveryRequestID != task.id) }
        } else {
            guard let recovery else { throw ValidationError("恢复结果缺少原确认计划") }; try recovery.validateTask(task)
            try imRequire(recoveryRequestID == task.id && direction == recovery.direction)
        }
        observation = try IngressMigrationObservation(raw: imObject(raw["observation"]), original: original)
        let command = try imObject(observation.raw["command"])
        try imRequire(command["operation"] == .string(direction))
        if direction == "apply" { try imRequire(observation.phase == "installed_closed") }
        else { try imRequire(observation.phase == "rolled_back" || observation.raw["revoked_without_plan"] == .bool(true)) }
        if !observation.found { try imRequire(original.nodePlanSHA256 == nil) }
        if let recovery { try imRequire(command["expected_boot"] == .string(recovery.currentBoot) && (observation.currentBoot == recovery.currentBoot || !observation.found && recovery.direction == "rollback")) }
        if let hash = recovery?.unpreparedSourceSHA256 { try imRequire(command["unprepared_source_sha256"] == .string(hash)) }
        else if recoveryRequestID == nil { try imRequire(command["expected_boot"] == .string(original.currentBoot)) }
        self.raw = raw
    }
}
