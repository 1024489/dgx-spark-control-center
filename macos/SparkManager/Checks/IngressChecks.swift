import Foundation
import SparkCore

func ingressChecks() throws {
    let fixture = URL(fileURLWithPath: #filePath).deletingLastPathComponent().appendingPathComponent("Fixtures/ingress-migration.json")
    let document = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: fixture))
    guard case let .object(raw)? = document["plan"], case let .object(recoveryRaw)? = document["recovery"], case let .object(completeRaw)? = document["complete"] else { fatalError("合成迁移夹具不完整") }
    let plan = try IngressMigrationPlan(raw: raw), now = Date(timeIntervalSince1970: 1002)
    let recovery = try IngressRecoveryPlan(raw: recoveryRaw, original: plan, taskID: plan.migrationID)
    let complete = try IngressMigrationObservation(raw: completeRaw, original: plan)
    let successorFixture = fixture.deletingLastPathComponent().appendingPathComponent("ingress-successor.json")
    let successorDocument = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: successorFixture))
    guard case let .object(successorRaw)? = successorDocument["plan"], case let .object(successorRecoveryRaw)? = successorDocument["recovery"], case let .object(predecessor)? = successorRaw["predecessor"] else { fatalError("继任真实协议夹具不完整") }
    func nodeVersion(_ raw: [String: RPCValue], _ version: String) -> [String: RPCValue] {
        var result = raw
        if case var .object(spec)? = result["spec"], case var .object(source)? = spec["source"] {
            spec["component_version"] = .string(version); source["component_version"] = .string(version)
            spec["source"] = .object(source); result["spec"] = .object(spec)
        } else { fatalError("迁移节点夹具缺失") }
        return result
    }
    _ = try IngressMigrationPlan(raw: nodeVersion(raw, "0.15.0"))
    _ = try IngressMigrationPlan(raw: nodeVersion(successorRaw, "0.15.0"))
    _ = try IngressMigrationPlan(raw: nodeVersion(raw, "0.16.0"))
    rejects("未知迁移节点版本仍拒绝") { _ = try IngressMigrationPlan(raw: nodeVersion(raw, "0.17.0")) }
    let successor = try IngressMigrationPlan(raw: successorRaw)
    let successorRecovery = try IngressRecoveryPlan(raw: successorRecoveryRaw, original: successor, taskID: successor.migrationID)
    expect(successorRecovery.schemaVersion == 3 && successor.commandRevision > 0, "继任恢复沿原任务和前驱确认")
    for key in ["migration_id", "source_sha256", "ledger_sha256", "command_revision"] {
        var badPredecessor = predecessor; badPredecessor[key] = key == "command_revision" ? .int(successor.commandRevision + 1) : .string("bad")
        var bad = successorRaw; bad["predecessor"] = .object(badPredecessor)
        rejects("继任前驱字段不能更换：" + key) { _ = try IngressMigrationPlan(raw: bad) }
    }
    var wrongPredecessor = predecessor; wrongPredecessor["ledger_sha256"] = .string(String(repeating: "f", count: 64))
    var wrongRecovery = successorRecoveryRaw; wrongRecovery["predecessor"] = .object(wrongPredecessor)
    rejects("恢复确认不能切换到另一前驱屏障") { _ = try IngressRecoveryPlan(raw: wrongRecovery, original: successor, taskID: successor.migrationID) }
    var equalRecovery = successorRecoveryRaw; equalRecovery["command_revision"] = .int(successor.commandRevision)
    rejects("继任恢复命令序号必须越过前驱屏障") { _ = try IngressRecoveryPlan(raw: equalRecovery, original: successor, taskID: successor.migrationID) }
    guard case var .object(pendingObservation)? = successorRecoveryRaw["observation"] else { fatalError("继任观察夹具缺失") }
    var prepare: [String: RPCValue] = [:]
    for key in ["node_id", "generation", "component_digest", "source_sha256"] { prepare[key] = successor.spec[key] }
    prepare["migration_id"] = .string(successor.migrationID); prepare["command_revision"] = .int(successor.commandRevision + 1)
    prepare["command_key"] = .string(String(repeating: "a", count: 32)); prepare["operation"] = .string("prepare"); prepare["expected_boot"] = .string(successor.expectedBoot); prepare["predecessor"] = .object(predecessor)
    pendingObservation["command"] = .object(prepare)
    _ = try IngressMigrationObservation(raw: pendingObservation, original: successor)
    prepare.removeValue(forKey: "predecessor"); pendingObservation["command"] = .object(prepare)
    rejects("继任准备命令必须携带前驱屏障") { _ = try IngressMigrationObservation(raw: pendingObservation, original: successor) }
    expect(plan.direction == "apply" && plan.requiredLocks == ["entry:managed", "node:head"], "迁移范围为固定入口和原Node锁")
    expect(plan.nodeID == "head" && plan.configurationNames.count == 5 && plan.commandRevision == 0, "完整五配置和未发出原意图分开")
    expect(recovery.parentTaskID == plan.migrationID && recovery.nodePlanSHA256 != nil && recovery.commandRevision == 1, "恢复保留原任务和原备份计划")
    expect(complete.phase == "installed_closed" && complete.commandRevision == 2 && !complete.servicesRestored && !complete.businessVerified, "完整文件组不等于恢复服务和业务")
    try plan.validate(direction: "apply", identity: "admin", now: now)
    try recovery.validate(direction: "apply", identity: "admin", taskID: plan.migrationID, now: now)
    let operation = try OperationSubmission(migration: plan, direction: "apply", identity: "admin", controller: node(), receivedAt: now, now: now)
    let resume = try OperationSubmission(ingressRecovery: recovery, direction: "apply", identity: "admin", taskID: plan.migrationID, controller: node(), receivedAt: now, now: now)
    expect(operation.action == .migrateIngress && resume.action == .recoverIngress && resume.action.recoveryNamespace == nil, "迁移与恢复均走统一task协议")
    expect(operation.payload == plan.payload && resume.payload == recovery.payload && operation.catalogRevision == nil, "只提交原预览ID摘要和控制代次，不混入目录")
    expect(tryPendingRoundTrip(operation) == operation && tryPendingRoundTrip(resume) == resume, "迁移与恢复journal编码保留原键和完整参数")
    func capabilities(_ extra: [String: RPCValue] = [:]) throws -> ControllerCapabilities {
        var raw: [String: RPCValue] = ["protocol_version": .int(1), "server_version": .string("0.49.0"), "identity": .string("admin"), "role": .string("admin"), "author_modes": .bool(false), "execute_modes": .bool(false), "inspect": .bool(false), "ingress_tasks": .bool(true), "ingress_history_plans": .bool(true), "ingress_migration_protocol": .int(2), "ingress_migration": .bool(true), "ingress_plan_versions": .array([.int(1)]), "ingress_recovery_plan_versions": .array([.int(1)]), "ingress_actions": .array([.string("migrate_ingress"), .string("recover_ingress")])]
        raw.merge(extra) { _, new in new }; let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(ControllerCapabilities.self, from: JSONEncoder().encode(raw))
    }
    let allowed = try capabilities(), closed = try capabilities(["ingress_migration": .bool(false), "ingress_actions": .array([])])
    let successorNow = Date(timeIntervalSince1970: successor.createdAt + 1)
    let successorOperation = try OperationSubmission(migration: successor, direction: successor.direction, identity: successor.actor, controller: node(), receivedAt: successorNow, now: successorNow)
    expect(successorOperation.action.rawValue == "migrate_ingress_successor", "继任提交使用独立动作")
    let successorCaps = try capabilities(["ingress_plan_versions": .array([.int(1), .int(2)]), "ingress_recovery_plan_versions": .array([.int(1), .int(3)]), "ingress_actions": .array([.string("migrate_ingress"), .string("migrate_ingress_successor"), .string("recover_ingress")])])
    expect(successorOperation.permitsSubmit(successorCaps) && !successorOperation.permitsSubmit(allowed), "继任提交必须同时拥有独立动作和计划版本能力")
    let successorStatus = try IngressPreviewStatus(raw: ["plan": .object(successorRaw), "expired": .bool(false), "execution_available": .bool(true), "task_id": .null])
    try successorOperation.validateIngressPreview(successorStatus, now: successorNow)
    let successorTaskRaw: [String: RPCValue] = ["id": .string(successor.migrationID), "actor": .string(successor.actor), "action": .string("migrate_ingress_successor"), "status": .string("needs_attention"), "created_at": .int(Int(successor.createdAt)), "payload": .object(successor.payload), "idem_key": .string("original")]
    let successorTaskDecoder = JSONDecoder(); successorTaskDecoder.keyDecodingStrategy = .convertFromSnakeCase
    let successorTask = try successorTaskDecoder.decode(ManagedTask.self, from: JSONEncoder().encode(successorTaskRaw))
    try successor.validateTask(successorTask)
    var foreignSuccessorTask = successorTaskRaw; foreignSuccessorTask["id"] = .string(String(repeating: "f", count: 32))
    let foreignTask = try successorTaskDecoder.decode(ManagedTask.self, from: JSONEncoder().encode(foreignSuccessorTask))
    rejects("继任计划不能绑定另一条任务") { try successor.validateTask(foreignTask) }
    expect(successorTask.canRequestCancel, "继任任务沿原任务请求停止")
    expect(operation.permitsSubmit(allowed) && resume.permitsSubmit(allowed), "管理员的独立迁移能力不依赖模式写开关")
    expect(!operation.permitsSubmit(closed) && operation.permitsWithdrawal(closed) && resume.permitsWithdrawal(closed), "关闭后只可沿原键撤销或查询")
    for change in [["role": RPCValue.string("operator")], ["role": .string("viewer")], ["identity": .string("other")], ["ingress_tasks": .bool(false)], ["ingress_history_plans": .bool(false)], ["ingress_migration_protocol": .int(1)], ["ingress_plan_versions": .array([])], ["ingress_actions": .array([])]] {
        let caps = try capabilities(change); expect(!operation.permitsSubmit(caps), "缺能力或换身份拒绝新迁移")
    }
    rejects("普通payload构造不能绕过已确认迁移计划") { _ = try OperationSubmission(action: .migrateIngress, payload: plan.payload, identity: "admin", controller: node(), now: now) }
    rejects("普通payload构造不能绕过恢复计划") { _ = try OperationSubmission(action: .recoverIngress, payload: recovery.payload, identity: "admin", controller: node(), now: now) }
    rejects("原迁移不能换方向") { try plan.validate(direction: "rollback", identity: "admin", now: now) }
    rejects("原迁移不能换身份") { try plan.validate(direction: "apply", identity: "other", now: now) }
    rejects("迁移窗口过期拒绝") { try plan.validate(direction: "apply", identity: "admin", now: Date(timeIntervalSince1970: 1121)) }
    rejects("未来迁移窗口拒绝") { try plan.validate(direction: "apply", identity: "admin", now: Date(timeIntervalSince1970: 990)) }
    rejects("恢复确认必须同一原task") { _ = try IngressRecoveryPlan(raw: recoveryRaw, original: plan, taskID: String(repeating: "f", count: 32)) }
    rejects("恢复接收时间不能倒退") { _ = try OperationSubmission(ingressRecovery: recovery, direction: "apply", identity: "admin", taskID: plan.migrationID, controller: node(), receivedAt: now.addingTimeInterval(1), now: now) }
    let status = try IngressPreviewStatus(raw: ["plan": .object(raw), "expired": .bool(false), "execution_available": .bool(true), "task_id": .null])
    try operation.validateIngressPreview(status, now: now)
    let recoveryStatus = try IngressRecoveryPreviewStatus(raw: ["plan": .object(recoveryRaw), "expired": .bool(false), "execution_available": .bool(true), "request_id": .null], original: plan, taskID: plan.migrationID)
    try resume.validateIngressRecoveryPreview(recoveryStatus, now: now)
    for change in [["expired": RPCValue.bool(true)], ["execution_available": .bool(false)], ["task_id": .string(String(repeating: "a", count: 32))]] {
        var value: [String: RPCValue] = ["plan": .object(raw), "expired": .bool(false), "execution_available": .bool(true), "task_id": .null]; value.merge(change) { _, new in new }
        rejects("已过期/受理或关闭不能重提迁移") { try operation.validateIngressPreview(IngressPreviewStatus(raw: value), now: now) }
    }
    for key in ["preview_id", "migration_id", "plan_sha256", "origin_spec_sha256", "control_generation", "current_boot", "required_locks", "command_revision", "extra"] {
        var bad = raw
        bad[key] = key == "command_revision" ? .bool(false) : key == "required_locks" ? .array([.string("node:head")]) : .string("bad")
        rejects("原迁移固定字段不能损坏：" + key) { _ = try IngressMigrationPlan(raw: bad) }
    }
    for key in ["mutations_available", "services_restored", "business_verified", "runtime_config_confirmed", "migration_ready", "installed", "host_sources_verified", "permission_review_required"] {
        var bad = raw
        if case var .object(spec)? = bad["spec"], case var .object(source)? = spec["source"] { source[key] = .bool(key != "host_sources_verified"); spec["source"] = .object(source); bad["spec"] = .object(spec) }
        rejects("原来源护栏不能绕过：" + key) { _ = try IngressMigrationPlan(raw: bad) }
    }
    for key in ["parent_task_id", "migration_id", "node_plan_sha256", "observed_command_revision", "extra"] {
        var bad = recoveryRaw; bad[key] = key == "observed_command_revision" ? .int(0) : .string("bad")
        rejects("明确恢复原关联不能改变：" + key) { _ = try IngressRecoveryPlan(raw: bad, original: plan, taskID: plan.migrationID) }
    }
    var knownRaw = raw; knownRaw["node_plan_sha256"] = recoveryRaw["node_plan_sha256"]; knownRaw["command_revision"] = .int(2)
    let known = try IngressMigrationPlan(raw: knownRaw)
    var acknowledged = recoveryRaw; acknowledged["command_revision"] = .int(2); acknowledged["observed_command_revision"] = .int(2); acknowledged["observation"] = .object(completeRaw)
    let knownRecovery = try IngressRecoveryPlan(raw: acknowledged, original: known, taskID: known.migrationID)
    expect(knownRecovery.nodePlanSHA256 == known.nodePlanSHA256, "原Node计划已知时仍接受同一摘要的完整结果")
    var replaced = completeRaw
    let otherSHA = RPCValue.string(String(repeating: "f", count: 64))
    if case var .object(command)? = replaced["command"] { command["plan_sha256"] = otherSHA; replaced["command"] = .object(command) }
    if case var .object(status)? = replaced["status"] { status["plan_sha256"] = otherSHA; replaced["status"] = .object(status) }
    acknowledged["node_plan_sha256"] = otherSHA; acknowledged["observation"] = .object(replaced)
    rejects("命令和状态同步自洽也不能替换原已知完整计划") { _ = try IngressRecoveryPlan(raw: acknowledged, original: known, taskID: known.migrationID) }
    rejects("独立原观察也必须核原已知完整计划") { _ = try IngressMigrationObservation(raw: replaced, original: known) }
    func task(_ action: String, payload: [String: RPCValue], actor: String = "admin", key: String = "original", status: String = "needs_attention") throws -> ManagedTask {
        let raw: [String: RPCValue] = ["id": .string(action == "recover_ingress" ? String(repeating: "c", count: 32) : plan.migrationID), "actor": .string(actor), "action": .string(action), "status": .string(status), "created_at": .int(1001), "payload": .object(payload), "idem_key": .string(key)]
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(ManagedTask.self, from: JSONEncoder().encode(raw))
    }
    let parentTask = try task("migrate_ingress", payload: plan.payload), requestTask = try task("recover_ingress", payload: recovery.payload)
    try plan.validateTask(parentTask); try recovery.validateTask(requestTask)
    expect(true, "原迁移和恢复控制任务分别绑定完整确认参数")
    rejects("任务不能换原actor") { try plan.validateTask(task("migrate_ingress", payload: plan.payload, actor: "other")) }
    rejects("任务不能换同ID原幂等键") { try plan.validateTask(task("migrate_ingress", payload: plan.payload, key: "changed"), reference: parentTask) }
    rejects("恢复控制任务不能借父task正文") { try recovery.validateTask(parentTask) }
    for status in ["running", "needs_attention", "queued", "checking", "verifying", "waiting_drain", "rolling_back", "succeeded", "failed", "cancelled", "rolled_back"] {
        let primary = try task("migrate_ingress", payload: plan.payload, status: status), request = try task("recover_ingress", payload: recovery.payload, status: status)
        expect(primary.canRequestCancel == ["queued", "checking", "running", "needs_attention"].contains(status), "原迁移按真实持久阶段请求停止：" + status)
        expect(request.canRequestCancel == ["queued", "running", "needs_attention"].contains(status), "恢复申请按真实持久阶段请求停止：" + status)
    }
    let resultFrame: [String: RPCValue] = ["schema_version": .int(1), "direction": .string("apply"), "migration_id": .string(plan.migrationID), "observation": .object(completeRaw)]
    let primaryResult = try IngressMigrationResult(raw: resultFrame, original: plan, task: parentTask)
    expect(primaryResult.recoveryRequestID == nil && primaryResult.observation.phase == "installed_closed", "初始迁移完整结果不伪装为恢复申请")
    var recoveryFrame = resultFrame; recoveryFrame["recovery_request_id"] = .string(requestTask.id)
    let ownResult = try IngressMigrationResult(raw: recoveryFrame, original: plan, task: requestTask, recovery: recovery)
    expect(ownResult.recoveryRequestID == requestTask.id && ownResult.direction == recovery.direction, "本恢复结果须绑定原控制申请和方向")
    let parentResult = try IngressMigrationResult(raw: recoveryFrame, original: plan, task: parentTask)
    expect(parentResult.recoveryRequestID == requestTask.id, "父迁移允许由明确恢复完成，并保留该申请编号")
    for change in [["recovery_request_id": RPCValue.string(String(repeating: "d", count: 32))], ["direction": .string("rollback")], ["migration_id": .string(String(repeating: "e", count: 32))], ["schema_version": .bool(true)], ["extra": .string("unknown")]] {
        var frame = recoveryFrame; frame.merge(change) { _, new in new }
        rejects("同父迁移也不能收养其他申请结果或错误封套") { _ = try IngressMigrationResult(raw: frame, original: plan, task: requestTask, recovery: recovery) }
    }
    var noPlanRaw = recoveryRaw
    guard case var .object(unprepared)? = noPlanRaw["observation"], case var .object(revokeCommand)? = unprepared["command"] else { fatalError("未准备撤销夹具缺原命令") }
    unprepared["found"] = .bool(false); unprepared["status"] = .null; unprepared["revoked_without_plan"] = .bool(false)
    noPlanRaw["direction"] = .string("rollback"); noPlanRaw["node_plan_sha256"] = .null; noPlanRaw["observation"] = .object(unprepared)
    let noPlan = try IngressRecoveryPlan(raw: noPlanRaw, original: plan, taskID: parentTask.id), revokeTask = try task("recover_ingress", payload: noPlan.payload)
    revokeCommand["operation"] = .string("rollback"); revokeCommand["command_revision"] = .int(2); revokeCommand["command_key"] = .string(String(repeating: "e", count: 32)); revokeCommand["plan_sha256"] = .null
    unprepared["command"] = .object(revokeCommand); unprepared["revoked_without_plan"] = .bool(true)
    var revokedFrame: [String: RPCValue] = ["schema_version": .int(1), "direction": .string("rollback"), "migration_id": .string(plan.migrationID), "recovery_request_id": .string(revokeTask.id), "observation": .object(unprepared)]
    let revokedResult = try IngressMigrationResult(raw: revokedFrame, original: plan, task: revokeTask, recovery: noPlan)
    expect(!revokedResult.observation.found, "无计划回退仍可沿本次明确启动身份确认撤销屏障")
    revokeCommand["expected_boot"] = .string("aaaaaaaa-1111-4111-8111-111111111111"); unprepared["command"] = .object(revokeCommand); revokedFrame["observation"] = .object(unprepared)
    rejects("无计划撤销回执不能换成本次未确认的另一个启动身份") { _ = try IngressMigrationResult(raw: revokedFrame, original: plan, task: revokeTask, recovery: noPlan) }
    var wrong = completeRaw
    if case var .object(status)? = wrong["status"] { status["business_verified"] = .bool(true); wrong["status"] = .object(status) }
    rejects("文件迁移回执不能伪造业务恢复") { _ = try IngressMigrationObservation(raw: wrong, original: plan) }
    let revokeFixture = fixture.deletingLastPathComponent().appendingPathComponent("ingress-unprepared-revoke.json")
    let revokeDocument = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: revokeFixture))
    guard case let .object(originalRaw)? = revokeDocument["plan"], case let .object(reconfirmedRaw)? = revokeDocument["recovery"], case let .object(reconfirmedResult)? = revokeDocument["result"], case let .object(reconfirmedTask)? = revokeDocument["task"] else { fatalError("重新确认撤销夹具不完整") }
    let oldPlan = try IngressMigrationPlan(raw: originalRaw)
    let reconfirmed = try IngressRecoveryPlan(raw: reconfirmedRaw, original: oldPlan, taskID: oldPlan.migrationID)
    expect(reconfirmed.currentBoot != oldPlan.expectedBoot && reconfirmed.nodePlanSHA256 == nil, "明确新来源只撤销未准备旧意图，不重新绑定原计划")
    let legacyRecoveryCaps = try capabilities()
    expect(!legacyRecoveryCaps.allowsIngressRecovery(reconfirmed), "旧能力不能受理新来源确认计划")
    let v2Caps = try capabilities(["ingress_recovery_plan_versions": .array([.int(1), .int(2)])])
    expect(v2Caps.allowsIngressRecovery(reconfirmed), "仅明确声明v2的管理员可提交新来源撤销")
    var hadBackup = originalRaw; hadBackup["node_plan_sha256"] = .string(String(repeating: "a", count: 64))
    let backedUp = try IngressMigrationPlan(raw: hadBackup)
    rejects("原确认已有备份时不能以无计划新来源绕过") { _ = try IngressRecoveryPlan(raw: reconfirmedRaw, original: backedUp, taskID: backedUp.migrationID) }
    let taskDecoder = JSONDecoder(); taskDecoder.keyDecodingStrategy = .convertFromSnakeCase
    let newTask = try taskDecoder.decode(ManagedTask.self, from: JSONEncoder().encode(reconfirmedTask))
    let result = try IngressMigrationResult(raw: reconfirmedResult, original: oldPlan, task: newTask, recovery: reconfirmed)
    expect(!result.observation.found && !result.observation.servicesRestored, "新来源撤销回执不伪装文件回退或服务恢复")
    for change in [["direction": RPCValue.string("apply")], ["schema_version": .int(1)], ["current_boot": .string(oldPlan.expectedBoot)], ["node_plan_sha256": .string(String(repeating: "a", count: 64))], ["extra": .bool(true)]] {
        var bad = reconfirmedRaw; bad.merge(change) { _, new in new }
        rejects("新来源不能继续旧意图或改变确切确认范围") { _ = try IngressRecoveryPlan(raw: bad, original: oldPlan, taskID: oldPlan.migrationID) }
    }
    guard case let .object(currentSpec)? = reconfirmedRaw["unprepared_spec"] else { fatalError("当前来源缺失") }
    for key in ["node_id", "generation", "component_version", "component_digest", "transport_pin", "control_sha256"] {
        var spec = currentSpec; spec[key] = key.hasSuffix("sha256") || key == "component_digest" || key == "transport_pin" ? .string(String(repeating: "f", count: 64)) : .string("other")
        var bad = reconfirmedRaw; bad["unprepared_spec"] = .object(spec)
        rejects("重新确认不能更换原身份或控制组件：" + key) { _ = try IngressRecoveryPlan(raw: bad, original: oldPlan, taskID: oldPlan.migrationID) }
    }
    guard case var .object(revokedObservation)? = reconfirmedResult["observation"], case var .object(boundCommand)? = revokedObservation["command"] else { fatalError("撤销回执缺命令") }
    boundCommand["unprepared_source_sha256"] = .string(String(repeating: "f", count: 64)); revokedObservation["command"] = .object(boundCommand)
    var badResult = reconfirmedResult; badResult["observation"] = .object(revokedObservation)
    rejects("本次结果不能借用其他来源的撤销屏障") { _ = try IngressMigrationResult(raw: badResult, original: oldPlan, task: newTask, recovery: reconfirmed) }
    var rollbackRaw = originalRaw; rollbackRaw["direction"] = .string("rollback"); rollbackRaw["node_plan_sha256"] = .string(String(repeating: "a", count: 64))
    let knownRollback = try IngressMigrationPlan(raw: rollbackRaw)
    guard case var .object(rollbackTaskRaw)? = revokeDocument["parent"] else { fatalError("撤销夹具缺父任务") }
    rollbackTaskRaw["payload"] = .object(knownRollback.payload)
    let rollbackTask = try taskDecoder.decode(ManagedTask.self, from: JSONEncoder().encode(rollbackTaskRaw))
    boundCommand.removeValue(forKey: "unprepared_source_sha256"); boundCommand["expected_boot"] = .string(knownRollback.currentBoot); revokedObservation["command"] = .object(boundCommand)
    let vanishedBackup: [String: RPCValue] = ["schema_version": .int(1), "direction": .string("rollback"), "migration_id": .string(knownRollback.migrationID), "observation": .object(revokedObservation)]
    rejects("已有原备份的初始回退结果不能变成未准备撤销成功") { _ = try IngressMigrationResult(raw: vanishedBackup, original: knownRollback, task: rollbackTask) }
}

private func tryPendingRoundTrip(_ operation: OperationSubmission) -> OperationSubmission? {
    do { return try JSONDecoder().decode(OperationSubmission.self, from: JSONEncoder().encode(operation)) }
    catch { return nil }
}
