import Foundation
import SparkCore

func maintenanceChecks() throws {
    let fixture = URL(fileURLWithPath: #filePath).deletingLastPathComponent().appendingPathComponent("Fixtures/maintenance-plan-v2.json")
    let raw = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: fixture))
    let plan = try MaintenancePlan(raw: raw), now = Date(timeIntervalSince1970: 1001)
    var node015 = raw
    if case var .object(nodes)? = node015["nodes"], case var .object(preparation)? = node015["preparation"], case var .object(preparedNodes)? = preparation["nodes"] {
        for key in nodes.keys {
            if case var .object(value)? = nodes[key] { value["component_version"] = .string("0.15.0"); nodes[key] = .object(value) }
        }
        for key in preparedNodes.keys {
            if case var .object(value)? = preparedNodes[key] { value["component_version"] = .string("0.15.0"); preparedNodes[key] = .object(value) }
        }
        preparation["nodes"] = .object(preparedNodes); node015["nodes"] = .object(nodes); node015["preparation"] = .object(preparation)
        _ = try MaintenancePlan(raw: node015)
    } else { fatalError("维护节点夹具缺失") }
    let recoveryFixture = fixture.deletingLastPathComponent().appendingPathComponent("maintenance-recovery-preflight.json")
    let recoveryDocument = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: recoveryFixture))
    guard case let .object(recoveryPlanRaw)? = recoveryDocument["plan"], case let .object(preflightRaw)? = recoveryDocument["preflight"], case let .string(parentID)? = recoveryDocument["task_id"] else { fatalError("维护恢复真实协议夹具缺失") }
    let recoveryPlan = try MaintenancePlan(raw: recoveryPlanRaw)
    let draftFixture = fixture.deletingLastPathComponent().appendingPathComponent("maintenance-recovery-draft.json")
    let draftDocument = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: draftFixture))
    guard case let .object(draftPlanRaw)? = draftDocument["plan"], case let .object(envelope)? = draftDocument["response"], case let .object(receiptRaw)? = envelope["result"], case let .string(draftTask)? = draftDocument["task_id"] else { fatalError("隔离草案回执夹具缺失") }
    let draftPlan = try MaintenancePlan(raw: draftPlanRaw)
    let candidateFixture = fixture.deletingLastPathComponent().appendingPathComponent("maintenance-recovery-plan.json")
    let candidateDocument = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: candidateFixture))
    guard case let .object(candidateOriginalRaw)? = candidateDocument["original"], case let .object(candidateDraft)? = candidateDocument["draft"], case let .object(candidateHistoryRaw)? = candidateDocument["history"], case let .object(candidateRaw)? = candidateDocument["candidate"], case let .string(candidateTask)? = candidateDocument["task_id"], case let .object(candidateChoice)? = candidateDraft["choice"], case let .string(candidateKey)? = candidateDraft["request_key"] else { fatalError("隔离恢复候选夹具缺失") }
    let candidateOriginal = try MaintenancePlan(raw: candidateOriginalRaw)
    let candidateRequest = try RecoveryDraftRequest(taskID: candidateTask, originalPlanSHA: candidateOriginal.sha256, identity: "uid:501", controller: node(), choice: candidateChoice, key: candidateKey)
    let draftHistory = try MaintenanceRecoveryDraftHistory(raw: candidateHistoryRaw, original: candidateOriginal, taskID: candidateTask)
    expect(draftHistory.drafts.count == 1 && draftHistory.drafts[0].modeName == "第四种模式", "原生读取原任务的已保存草案摘要")
    var unicodeHistory = candidateHistoryRaw
    if case let .array(rows)? = unicodeHistory["drafts"], case var .object(row) = rows[0] { row["request_key"] = .string("请求 1"); unicodeHistory["drafts"] = .array([.object(row)]) }
    let unicodeDrafts = try MaintenanceRecoveryDraftHistory(raw: unicodeHistory, original: candidateOriginal, taskID: candidateTask)
    expect(unicodeDrafts.drafts[0].requestKey == "请求 1", "草案历史兼容服务端允许的中文编号")
    _ = try RecoveryDraftRequest(taskID: candidateTask, originalPlanSHA: candidateOriginal.sha256, identity: "uid:501", controller: node(), choice: candidateChoice, key: "请求 1")
    let composed = try RecoveryDraftRequest(taskID: candidateTask, originalPlanSHA: candidateOriginal.sha256, identity: "uid:501", controller: node(), choice: candidateChoice, key: "é", createdAt: now)
    let decomposed = try RecoveryDraftRequest(taskID: candidateTask, originalPlanSHA: candidateOriginal.sha256, identity: "uid:501", controller: node(), choice: candidateChoice, key: "e\u{301}", createdAt: now)
    expect(composed != decomposed, "服务端字节不同的原请求编号不能合并")
    if case let .array(rows)? = candidateHistoryRaw["drafts"], case var .object(first) = rows[0] {
        var second = first; first["request_key"] = .string("é"); second["request_key"] = .string("e\u{301}"); second["draft_id"] = .string(String(repeating: "a", count: 32))
        var two = candidateHistoryRaw; two["drafts"] = .array([.object(first), .object(second)])
        let both = try MaintenanceRecoveryDraftHistory(raw: two, original: candidateOriginal, taskID: candidateTask)
        expect(both.drafts.count == 2, "规范等价但原字节不同的草案编号均可查询")
    }
    let readinessFixture = fixture.deletingLastPathComponent().appendingPathComponent("maintenance-recovery-readiness.json")
    let readinessDocument = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: readinessFixture))
    guard case let .object(readinessPlanRaw)? = readinessDocument["original"], case let .object(readinessDraft)? = readinessDocument["draft"], case let .object(readinessRaw)? = readinessDocument["result"], case let .string(readinessTask)? = readinessDocument["task_id"], case let .object(readinessChoice)? = readinessDraft["choice"], case let .string(readinessKey)? = readinessDraft["request_key"] else { fatalError("隔离恢复准备夹具缺失") }
    let readinessPlan = try MaintenancePlan(raw: readinessPlanRaw)
    let readinessRequest = try RecoveryDraftRequest(taskID: readinessTask, originalPlanSHA: readinessPlan.sha256, identity: "uid:501", controller: node(), choice: readinessChoice, key: readinessKey)
    let readiness = try MaintenanceRecoveryReadiness(raw: readinessRaw, original: readinessPlan, request: readinessRequest, draft: readinessDraft)
    expect(!readiness.executionAvailable && readiness.candidate.steps.count > 0, "恢复准备关联原候选并保留不可执行边界")
    for key in ["execution_available", "services_restored", "business_verified"] {
        var bad = readinessRaw; bad[key] = .bool(true)
        rejects("恢复准备不能伪称成功：" + key) { _ = try MaintenanceRecoveryReadiness(raw: bad, original: readinessPlan, request: readinessRequest, draft: readinessDraft) }
    }
    var badReadiness = readinessRaw; badReadiness["evidence_sha256"] = .string("bad")
    rejects("恢复准备摘要必须完整") { _ = try MaintenanceRecoveryReadiness(raw: badReadiness, original: readinessPlan, request: readinessRequest, draft: readinessDraft) }
    if case var .object(runtime)? = readinessRaw["runtime"], case var .object(boots)? = runtime["current_boot_ids"] {
        boots["head"] = .string("ffffffff-1111-4111-8111-111111111111"); runtime["current_boot_ids"] = .object(boots); badReadiness = readinessRaw; badReadiness["runtime"] = .object(runtime)
        rejects("恢复准备不能更换节点启动身份") { _ = try MaintenanceRecoveryReadiness(raw: badReadiness, original: readinessPlan, request: readinessRequest, draft: readinessDraft) }
    }
    badReadiness = readinessRaw; badReadiness["blockers"] = .array([])
    rejects("恢复准备不能隐去阻碍") { _ = try MaintenanceRecoveryReadiness(raw: badReadiness, original: readinessPlan, request: readinessRequest, draft: readinessDraft) }
    let candidateResult = try MaintenanceRecoveryCandidate(raw: candidateRaw, original: candidateOriginal, request: candidateRequest, draft: candidateDraft)
    expect(candidateResult.steps.map(\.service) == ["embedding", "replica", "route"] && !candidateResult.executionAvailable, "原生候选展示受批准模式约束的步骤，不授权执行")
    for key in ["parent_task_id", "original_plan_sha256", "draft_id", "mode_id"] {
        var bad = candidateRaw; bad[key] = .string("forged")
        rejects("恢复候选不能切换原任务、草案或模式：" + key) { _ = try MaintenanceRecoveryCandidate(raw: bad, original: candidateOriginal, request: candidateRequest, draft: candidateDraft) }
    }
    var badCandidate = candidateRaw; badCandidate["execution_available"] = .bool(true)
    rejects("候选不能授予恢复执行") { _ = try MaintenanceRecoveryCandidate(raw: badCandidate, original: candidateOriginal, request: candidateRequest, draft: candidateDraft) }
    badCandidate = candidateRaw; badCandidate["additional_locks"] = .array([])
    rejects("候选不能隐去新增资源锁") { _ = try MaintenanceRecoveryCandidate(raw: badCandidate, original: candidateOriginal, request: candidateRequest, draft: candidateDraft) }
    badCandidate = candidateRaw; badCandidate["steps"] = .array([])
    rejects("候选不能隐去同次采样中有差异的服务步骤") { _ = try MaintenanceRecoveryCandidate(raw: badCandidate, original: candidateOriginal, request: candidateRequest, draft: candidateDraft) }
    badCandidate = candidateRaw
    if case let .array(blockers)? = badCandidate["blockers"] { badCandidate["blockers"] = .array(blockers.filter { $0 != .string("pending_power:worker") }) }
    rejects("候选不能隐去本次电源联锁阻断") { _ = try MaintenanceRecoveryCandidate(raw: badCandidate, original: candidateOriginal, request: candidateRequest, draft: candidateDraft) }
    if case var .object(preflight)? = candidateRaw["preflight"], case var .object(interlocks)? = preflight["power_interlocks"], case var .object(nodes)? = interlocks["nodes"], case var .object(worker)? = nodes["worker"] {
        worker["state"] = .string("released"); worker["current_boot"] = .string("99999999-1111-4111-8111-111111111111"); nodes["worker"] = .object(worker); interlocks["nodes"] = .object(nodes); preflight["power_interlocks"] = .object(interlocks)
        badCandidate = candidateRaw; badCandidate["preflight"] = .object(preflight)
        if case let .array(blockers)? = badCandidate["blockers"] { badCandidate["blockers"] = .array(blockers.filter { $0 != .string("pending_power:worker") }) }
        rejects("联锁启动身份必须匹配本次节点观察") { _ = try MaintenanceRecoveryCandidate(raw: badCandidate, original: candidateOriginal, request: candidateRequest, draft: candidateDraft) }
    }
    badCandidate = candidateRaw
    if case let .array(locks)? = badCandidate["required_locks"] { badCandidate["required_locks"] = .array(locks.filter { $0 != .string("service:chat") }) }
    badCandidate["additional_locks"] = .array([]); badCandidate["outside_impact_services"] = .array([])
    if case let .array(blockers)? = badCandidate["blockers"] { badCandidate["blockers"] = .array(blockers.filter { $0 != .string("additional_locks_required") && $0 != .string("outside_impact_recheck_required") }) }
    rejects("候选不能联动隐去目标依赖的锁与阻断") { _ = try MaintenanceRecoveryCandidate(raw: badCandidate, original: candidateOriginal, request: candidateRequest, draft: candidateDraft) }
    var badHistory = candidateHistoryRaw; badHistory["parent_task_id"] = .string(String(repeating: "f", count: 32))
    rejects("草案历史不能指向其他原任务") { _ = try MaintenanceRecoveryDraftHistory(raw: badHistory, original: candidateOriginal, taskID: candidateTask) }
    let draftWireRequest = try RecoveryDraftRequest(taskID: draftTask, originalPlanSHA: draftPlan.sha256, identity: "uid:501", controller: node(), choice: ["policy": .string("manual")], key: "wire-fixture")
    expect(draftWireRequest.parameters["expected_actor"] == .string("uid:501"), "草案写入在服务端绑定原管理员身份")
    var renamed = node(); renamed.label = "新名称"
    expect(draftWireRequest.matchesController(renamed), "修改设备名称不阻断原草案查询")
    renamed.host = "other.example"
    expect(!draftWireRequest.matchesController(renamed), "原草案不能切换管理目标")
    let receipt = try MaintenanceRecoveryDraftReceipt(raw: receiptRaw, original: draftPlan, request: draftWireRequest)
    expect(!receipt.executionAvailable && !receipt.complete, "历史草案回执绑定原请求，且不代表恢复完成")
    let withdrawnRaw: [String: RPCValue] = ["task_id": .string(draftTask), "key": .string("wire-fixture"), "actor": .string("uid:501"), "withdrawn": .bool(true), "draft": .null]
    let withdrawn = try MaintenanceRecoveryDraftWithdrawal(raw: withdrawnRaw, original: draftPlan, request: draftWireRequest)
    expect(withdrawn.withdrawn && withdrawn.receipt == nil, "封存回执确认原请求未保存且编号已封存")
    var acceptedRaw = withdrawnRaw; acceptedRaw["withdrawn"] = .bool(false); acceptedRaw["draft"] = .object(receiptRaw)
    let accepted = try MaintenanceRecoveryDraftWithdrawal(raw: acceptedRaw, original: draftPlan, request: draftWireRequest)
    expect(!accepted.withdrawn && accepted.receipt?.draftID == receipt.draftID, "已有草案时保留并校验原草案")
    for key in ["task_id", "key", "actor"] {
        var forged = withdrawnRaw; forged[key] = .string("other")
        rejects("封存回执不能替换原身份或编号：" + key) { _ = try MaintenanceRecoveryDraftWithdrawal(raw: forged, original: draftPlan, request: draftWireRequest) }
    }
    var ambiguous = withdrawnRaw; ambiguous["draft"] = .object(receiptRaw)
    rejects("封存与已有草案不能同时成立") { _ = try MaintenanceRecoveryDraftWithdrawal(raw: ambiguous, original: draftPlan, request: draftWireRequest) }
    for key in ["actor", "request_key", "parent_task_id", "original_plan_sha256", "draft_id"] {
        var altered = receiptRaw; altered[key] = .string("forged")
        rejects("草案回执不能替换原身份、请求或任务：" + key) { _ = try MaintenanceRecoveryDraftReceipt(raw: altered, original: draftPlan, request: draftWireRequest) }
    }
    for key in ["complete", "execution_available", "services_restored", "business_verified"] {
        var altered = receiptRaw; altered[key] = .bool(true)
        rejects("草案回执不能伪称执行或恢复：" + key) { _ = try MaintenanceRecoveryDraftReceipt(raw: altered, original: draftPlan, request: draftWireRequest) }
    }
    var wrongChoice = receiptRaw; wrongChoice["choice"] = .object(["policy": .string("other")])
    rejects("草案回执不能替换原选择") { _ = try MaintenanceRecoveryDraftReceipt(raw: wrongChoice, original: draftPlan, request: draftWireRequest) }
    if case var .object(preflight)? = receiptRaw["preflight"] {
        preflight["schema_version"] = .int(1); preflight.removeValue(forKey: "power_interlocks")
        var downgraded = receiptRaw; downgraded["preflight"] = .object(preflight)
        rejects("草案回执不能降级预检查") { _ = try MaintenanceRecoveryDraftReceipt(raw: downgraded, original: draftPlan, request: draftWireRequest) }
    }
    if case let .number(created)? = receiptRaw["created_at"] {
        var extended = receiptRaw; extended["expires_at"] = .number(created + 30)
        rejects("草案回执不能超过最早采样截止时间") { _ = try MaintenanceRecoveryDraftReceipt(raw: extended, original: draftPlan, request: draftWireRequest) }
    }
    if let path = ProcessInfo.processInfo.environment["SPARK_RECOVERY_MODES_WIRE"] {
        let data = try Data(contentsOf: URL(fileURLWithPath: path))
        guard let wrapper = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let envelope = wrapper["envelope"], let planObject = wrapper["plan"],
              let task = wrapper["task_id"] as? String else { throw ValidationError("隔离恢复模式回执夹具无效") }
        let planData = try JSONSerialization.data(withJSONObject: planObject)
        let rawPlan = try JSONDecoder().decode([String: RPCValue].self, from: planData)
        let original = try MaintenancePlan(raw: rawPlan)
        let wire = try JSONSerialization.data(withJSONObject: envelope)
        let raw: [String: RPCValue] = try RPCCodec.decode(wire, requestID: "candidate-wire")
        let candidates = try MaintenanceRecoveryModes(raw: raw, original: original, taskID: task)
        expect(original.registryRevision == 2 && candidates.lockMode == "parent" && candidates.modes.count == 1 && candidates.modes[0].mode.name == "新目录模式", "原生协议读取真实隔离目录升级后的恢复候选")
    }
    let recoveryPreflight = try MaintenanceRecoveryPreflight(raw: preflightRaw, original: recoveryPlan, taskID: parentID)
    let modeID = "new-mode-4", approvalID = String(repeating: "b", count: 32)
    let desired = Dictionary(uniqueKeysWithValues: recoveryPlan.services.map { ($0.id, RPCValue.string("running")) })
    let modeRaw: [String: RPCValue] = ["id": .string(modeID), "revision": .int(1), "catalog_revision": .int(recoveryPlan.registryRevision), "name": .string("扩展模式"), "description": .string(""), "scope": .array(recoveryPlan.affectedNodes.map(RPCValue.string)), "desired": .object(desired)]
    let digest = try recoveryModeDigest(raw: modeRaw)
    let approvalRaw: [String: RPCValue] = ["approval_id": .string(approvalID), "purpose": .string("maintenance_recovery"), "mode_id": .string(modeID), "revision": .int(1), "mode_sha256": .string(digest), "catalog_revision": .int(recoveryPlan.registryRevision), "approved_by": .string("uid:501"), "status": .string("approved")]
    let candidate: [String: RPCValue] = ["mode": .object(modeRaw), "approval": .object(approvalRaw), "affected_services_not_specified": .array([]), "additional_services": .array([]), "additional_nodes": .array([])]
    let modesRaw: [String: RPCValue] = ["schema_version": .int(1), "parent_task_id": .string(parentID), "original_plan_sha256": .string(recoveryPlan.sha256), "lock_mode": .string("parent"), "modes": .array([.object(candidate)]), "execution_available": .bool(false), "services_restored": .bool(false), "business_verified": .bool(false)]
    let modes = try MaintenanceRecoveryModes(raw: modesRaw, original: recoveryPlan, taskID: parentID)
    expect(modes.modes.count == 1 && modes.modes[0].mode.name == "扩展模式", "已批准新增模式按原维护展示")
    var approvedMode = modeRaw
    approvedMode["catalog_revision"] = .int(draftPlan.registryRevision)
    approvedMode["scope"] = .array(draftPlan.affectedNodes.map(RPCValue.string))
    approvedMode["desired"] = .object(Dictionary(uniqueKeysWithValues: draftPlan.services.map { ($0.id, RPCValue.string("running")) }))
    let approvedDigest = try recoveryModeDigest(raw: approvedMode)
    var approvedApproval = approvalRaw; approvedApproval["catalog_revision"] = .int(draftPlan.registryRevision); approvedApproval["mode_sha256"] = .string(approvedDigest)
    let approvedChoice: [String: RPCValue] = ["policy": .string("approved_mode"), "mode_id": .string(modeID), "revision": .int(1), "approval_id": .string(approvalID), "mode_sha256": .string(approvedDigest)]
    let approvedRequest = try RecoveryDraftRequest(taskID: draftTask, originalPlanSHA: draftPlan.sha256, identity: "uid:501", controller: node(), choice: approvedChoice, key: "approved-wire")
    var approvedReceipt = receiptRaw
    approvedReceipt["draft_id"] = .string(String(try recoveryModeDigest(raw: ["actor": .string("uid:501"), "key": .string("approved-wire")]).prefix(32)))
    approvedReceipt["request_key"] = .string("approved-wire")
    approvedReceipt["choice"] = .object(approvedChoice); approvedReceipt["mode"] = .object(approvedMode); approvedReceipt["approval"] = .object(approvedApproval)
    _ = try MaintenanceRecoveryDraftReceipt(raw: approvedReceipt, original: draftPlan, request: approvedRequest)
    expect(true, "已批准模式草案回执复核模式正文和原批准")
    var forgedReceipt = approvedReceipt; forgedReceipt["mode"] = .object([:])
    rejects("草案回执不能替换已批准模式正文") { _ = try MaintenanceRecoveryDraftReceipt(raw: forgedReceipt, original: draftPlan, request: approvedRequest) }
    var badModes = modesRaw; badModes["parent_task_id"] = .string(String(repeating: "f", count: 32))
    rejects("恢复模式不能换原任务") { _ = try MaintenanceRecoveryModes(raw: badModes, original: recoveryPlan, taskID: parentID) }
    badCandidate = candidate; badCandidate["additional_services"] = .array([.string("forged")]); badModes = modesRaw; badModes["modes"] = .array([.object(badCandidate)])
    rejects("恢复范围差异不能伪造") { _ = try MaintenanceRecoveryModes(raw: badModes, original: recoveryPlan, taskID: parentID) }
    var alteredMode = modeRaw, alteredDesired = desired
    if let service = desired.keys.sorted().first { alteredDesired[service] = .string("stopped") }
    alteredMode["desired"] = .object(alteredDesired); badCandidate = candidate; badCandidate["mode"] = .object(alteredMode); badModes = modesRaw; badModes["modes"] = .array([.object(badCandidate)])
    rejects("已批准模式的正文不能与批准摘要不符") { _ = try MaintenanceRecoveryModes(raw: badModes, original: recoveryPlan, taskID: parentID) }

    badModes = modesRaw; badModes["execution_available"] = .bool(true)
    rejects("候选不能提供执行授权") { _ = try MaintenanceRecoveryModes(raw: badModes, original: recoveryPlan, taskID: parentID) }
    var badApproval = approvalRaw; badApproval["mode_id"] = .string("other")
    badCandidate = candidate; badCandidate["approval"] = .object(badApproval); badModes = modesRaw; badModes["modes"] = .array([.object(badCandidate)])
    rejects("批准不能绑定其他模式") { _ = try MaintenanceRecoveryModes(raw: badModes, original: recoveryPlan, taskID: parentID) }
    badModes = modesRaw; badModes["modes"] = .array([.object(candidate), .object(candidate)])
    rejects("模式候选不能重复") { _ = try MaintenanceRecoveryModes(raw: badModes, original: recoveryPlan, taskID: parentID) }
    let interlockFixture = fixture.deletingLastPathComponent().appendingPathComponent("maintenance-recovery-interlocks.json")
    let interlockDocument = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: interlockFixture))
    guard case let .object(interlockPlanRaw)? = interlockDocument["plan"], case let .object(interlockRaw)? = interlockDocument["preflight"], case let .string(interlockTask)? = interlockDocument["task_id"] else { fatalError("联锁预检查真实协议夹具缺失") }
    let interlockPlan = try MaintenancePlan(raw: interlockPlanRaw)
    let interlockPreflight = try MaintenanceRecoveryPreflight(raw: interlockRaw, original: interlockPlan, taskID: interlockTask)
    expect(!interlockPreflight.executionAvailable, "包含电源联锁的预检查仍不能执行")
    if case var .object(interlocks)? = interlockRaw["power_interlocks"] {
        interlocks["parent_task_id"] = .string(String(repeating: "f", count: 32)); var bad = interlockRaw; bad["power_interlocks"] = .object(interlocks)
        rejects("联锁查询不能换原维护任务") { _ = try MaintenanceRecoveryPreflight(raw: bad, original: interlockPlan, taskID: interlockTask) }
    }
    for state in ["completion_required", "released"] {
        var bad = interlockRaw
        if case var .object(interlocks)? = bad["power_interlocks"], case var .object(nodes)? = interlocks["nodes"], case var .object(worker)? = nodes["worker"] {
            worker["state"] = .string(state); nodes["worker"] = .object(worker); interlocks["nodes"] = .object(nodes); bad["power_interlocks"] = .object(interlocks)
        }
        rejects("原启动不能显示联锁已准备收尾或已解除：" + state) { _ = try MaintenanceRecoveryPreflight(raw: bad, original: interlockPlan, taskID: interlockTask) }
    }
    expect(recoveryPreflight.lockMode == "parent" && recoveryPreflight.executionAvailable == false, "恢复预检查绑定原任务且不授权执行")
    var oldSample = preflightRaw
    if case var .object(impact)? = oldSample["current_impact"], case var .object(observations)? = impact["node_observations"], case var .object(node)? = observations["head"] {
        node["sampled_at"] = .number(recoveryPreflight.checkedAt - 29); observations["head"] = .object(node); impact["node_observations"] = .object(observations); oldSample["current_impact"] = .object(impact)
    }
    let aged = try MaintenanceRecoveryPreflight(raw: oldSample, original: recoveryPlan, taskID: parentID)
    expect(!aged.isFresh(at: Date(timeIntervalSince1970: aged.checkedAt + 8)), "恢复预检查不能把过期节点采样显示为新鲜")
    expect(aged.nodes.first(where: { $0.id == "head" })?.status(at: Date(timeIntervalSince1970: aged.checkedAt + 8)) == "stale", "节点按自身采样时间过期")
    var unknownSample = preflightRaw
    if case var .object(impact)? = unknownSample["current_impact"], case var .object(observations)? = impact["node_observations"], case var .object(node)? = observations["business"] {
        node["status"] = .string("unknown"); node["sampled_at"] = .null; observations["business"] = .object(node); impact["node_observations"] = .object(observations); unknownSample["current_impact"] = .object(impact)
    }
    let unknown = try MaintenanceRecoveryPreflight(raw: unknownSample, original: recoveryPlan, taskID: parentID)
    expect(unknown.nodes.first(where: { $0.id == "business" })?.status(at: Date(timeIntervalSince1970: unknown.checkedAt + 60)) == "unknown", "无采样不能误报为采样过期")
    for key in ["parent_task_id", "original_plan_sha256", "execution_available", "business_verified"] {
        var bad = preflightRaw; bad[key] = key == "execution_available" || key == "business_verified" ? .bool(true) : .string("bad")
        rejects("恢复预检查固定边界不能损坏：" + key) { _ = try MaintenanceRecoveryPreflight(raw: bad, original: recoveryPlan, taskID: parentID) }
    }
    func sourceVersion(_ version: String) -> [String: RPCValue] {
        var result = raw
        if case var .object(nodes)? = result["nodes"] {
            for (node, value) in nodes { if case var .object(spec) = value { spec["component_version"] = .string(version); nodes[node] = .object(spec) } }
            result["nodes"] = .object(nodes)
        }
        if case var .object(prep)? = result["preparation"], case var .object(nodes)? = prep["nodes"] {
            for (node, value) in nodes { if case var .object(spec) = value { spec["component_version"] = .string(version); nodes[node] = .object(spec) } }
            prep["nodes"] = .object(nodes); result["preparation"] = .object(prep)
        }
        return result
    }
    do { let current = try MaintenancePlan(raw: sourceVersion("0.14.0")); expect(current.schemaVersion == 2 && current.recoveryPolicy == "manual", "0.14完整三角色计划沿用手动恢复边界") }
    catch { expect(false, "0.14完整三角色计划应被接受：\(error)") }
    _ = try MaintenancePlan(raw: sourceVersion("0.16.0"))
    for version in ["0.14.1", "0.17.0", "99.0.0"] {
        rejects("未登记Node版本仍拒绝：" + version) { _ = try MaintenancePlan(raw: sourceVersion(version)) }
    }
    let catalogData = Data(#"{"nodes":{"head":{"label":"Spark-1","role":"spark","online":true},"worker":{"label":"Spark-2","role":"spark","online":true},"business":{"label":"业务保护","role":"guard","online":true}},"services":{},"registry_revision":1}"#.utf8)
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let catalog = try decoder.decode(ServiceCatalog.self, from: catalogData)
    func caps(_ role: String = "admin", extra: [String: RPCValue] = [:]) throws -> ControllerCapabilities {
        var value: [String: RPCValue] = ["protocol_version": .int(1), "server_version": .string("0.41.0"), "identity": .string("admin"), "role": .string(role), "author_modes": .bool(false), "execute_modes": .bool(false), "inspect": .bool(false), "maintenance_tasks": .bool(true), "maintenance_previews": .bool(true), "maintenance_plan_versions": .array([.int(1), .int(2)]), "maintenance_actions": .array([.string("maintain_power")])]
        value.merge(extra) { _, new in new }; return try decoder.decode(ControllerCapabilities.self, from: JSONEncoder().encode(value))
    }
    let allowed = try caps(), closed = try caps(extra: ["maintenance_actions": .array([])])
    let historyCaps = try caps(extra: ["maintenance_recovery_draft_history": .bool(true), "maintenance_recovery_plans": .bool(true), "maintenance_recovery_readiness": .bool(true)])
    expect(historyCaps.maintenanceRecoveryDraftHistory == true && historyCaps.maintenanceRecoveryPlans == true && historyCaps.maintenanceRecoveryReadiness == true && allowed.maintenanceRecoveryReadiness == nil && allowed.maintenanceRecoveryDraftHistory == nil, "草案历史与候选能力按版本协商")
    let recoveryCaps = try caps(extra: ["maintenance_recovery_preflight": .bool(true), "maintenance_recovery_preflight_versions": .array([.int(1), .int(2)])])
    expect(recoveryCaps.maintenanceRecoveryPreflightVersions == [1, 2] && allowed.maintenanceRecoveryPreflightVersions == nil, "恢复预检查协议显式协商并兼容旧版")
    let selection = try MaintenanceSelection(action: "reboot", nodes: ["worker"], catalog: catalog)
    expect(selection.parameters == ["action": .string("reboot"), "nodes": .array([.string("worker")]), "registry_revision": .int(1)], "维护只提交登记设备和确切目录修订")
    try plan.validate(selection: selection, identity: "admin", now: now)
    expect(plan.powerNodes == ["worker"] && plan.powerOrder == ["worker"] && plan.guardNodes == ["business"], "单节点电源与跨节点业务影响分开")
    expect(plan.affectedNodes.contains("head") && !plan.coordinatorTargeted && !plan.services.isEmpty, "单节点维护仍显示分布式服务影响")
    expect(plan.recoveryPolicy == "manual" && !plan.businessVerified && !plan.powerConfirmed, "预览不宣称执行或业务成功")
    expect(allowed.allowsMaintenanceSubmit && !closed.allowsMaintenanceSubmit, "维护能力独立于模式开关")
    let viewer = try caps("viewer"), operatorCaps = try caps("operator")
    expect(!viewer.allowsMaintenancePreview && !operatorCaps.allowsMaintenanceSubmit, "维护须明确管理员身份")
    rejects("guard不能成为电源目标") { _ = try MaintenanceSelection(action: "poweroff", nodes: ["business"], catalog: catalog) }
    rejects("设备范围不能为空或重复") { _ = try MaintenanceSelection(action: "reboot", nodes: ["worker", "worker"], catalog: catalog) }
    rejects("不接受任意动作") { _ = try MaintenanceSelection(action: "shutdown now", nodes: ["worker"], catalog: catalog) }
    rejects("确认计划绑定原动作") { try plan.validate(selection: MaintenanceSelection(action: "poweroff", nodes: ["worker"], catalog: catalog), identity: "admin", now: now) }
    rejects("确认计划绑定原身份") { try plan.validate(selection: selection, identity: "other", now: now) }
    rejects("确认计划不能过期") { try plan.validate(selection: selection, identity: "admin", now: Date(timeIntervalSince1970: 1121)) }
    rejects("未来计划不能发送") { try plan.validate(selection: selection, identity: "admin", now: Date(timeIntervalSince1970: 990)) }
    let op = try OperationSubmission(maintenance: plan, selection: selection, identity: "admin", controller: node(), receivedAt: now, now: now)
    expect(op.action == .maintainPower && op.payload == plan.payload && op.catalogRevision == 1, "维护绑定持久预览ID摘要代次")
    for change in ["missing-description", "description-disabled", "bad-component", "future-spec", "bad-boot", "swapped-role", "future-description"] {
        var bad = raw
        if case var .object(prep)? = bad["preparation"], case var .object(specs)? = prep["nodes"], case var .object(head)? = specs["head"] {
            if change == "missing-description" { head.removeValue(forKey: "description") }
            if change == "bad-component" { head["component_digest"] = .string("bad") }
            if change == "future-spec" { head["extra"] = .bool(true) }
            if change == "description-disabled", case var .object(description)? = head["description"] { description["enabled"] = .bool(false); head["description"] = .object(description) }
            if change == "future-description", case var .object(description)? = head["description"] { description["extra"] = .bool(true); head["description"] = .object(description) }
            if change == "bad-boot", case var .object(boots)? = prep["boot_ids"] { boots["head"] = .string("bad"); prep["boot_ids"] = .object(boots); if case var .object(impact)? = bad["impact"] { impact["node_boot_ids"] = .object(boots); bad["impact"] = .object(impact) } }
            if change == "swapped-role", case var .object(roles)? = prep["roles"] { roles["worker"] = .string("business"); roles["business"] = .string("worker"); prep["roles"] = .object(roles) }
            specs["head"] = .object(head); prep["nodes"] = .object(specs); bad["preparation"] = .object(prep)
        }
        rejects("完整三角色准备来源不能损坏：" + change) { _ = try MaintenancePlan(raw: bad) }
    }
    expect(op.permitsSubmit(allowed) && !op.permitsSubmit(closed) && op.permitsWithdrawal(closed), "关闭后可撤原未受理请求，不能新增维护")
    rejects("任意正文不能构造电源提交") { _ = try OperationSubmission(action: .maintainPower, payload: plan.payload, identity: "admin", controller: node(), now: now) }
    func current(_ changes: [String: RPCValue] = [:]) throws -> MaintenancePreviewStatus {
        var raw: [String: RPCValue] = ["plan": .object(plan.raw), "expired": .bool(false), "execution_available": .bool(true), "task_id": .null]
        raw.merge(changes) { _, new in new }; return try MaintenancePreviewStatus(raw: raw)
    }
    try op.validateMaintenancePreview(current(), now: now)
    for changes in [["expired": RPCValue.bool(true)], ["execution_available": .bool(false)], ["task_id": .string("accepted")]] {
        rejects("当前预览过期/关闭/已消费不能补发") { try op.validateMaintenancePreview(current(changes), now: now) }
    }
    var changed = raw; changed["plan_sha256"] = .string(String(repeating: "f", count: 64))
    rejects("不能更换原计划摘要") { try op.validateMaintenancePreview(current(["plan": .object(changed)]), now: now) }
    for (key,value) in [("schema_version", RPCValue.bool(true)), ("schema_version", .int(3)), ("preview_id", .string("x")), ("actor", .string("bad\n")), ("expires_at", .int(1000)), ("extra", .int(1))] {
        var bad = raw; bad[key] = value
        rejects("拒绝损坏或未知维护字段：" + key) { _ = try MaintenancePlan(raw: bad) }
    }
    for key in ["power_nodes", "affected_nodes", "guard_nodes", "power_order", "required_locks", "services"] {
        var bad = raw
        if case var .object(impact)? = bad["impact"] { impact[key] = .array([]); bad["impact"] = .object(impact) }
        rejects("不能省略原维护影响：" + key) { _ = try MaintenancePlan(raw: bad) }
    }
    var old = raw; old["schema_version"] = .int(1); old.removeValue(forKey: "preparation")
    let legacy = try MaintenancePlan(raw: old)
    rejects("v1仅可读，不能作为完整维护确认") { _ = try OperationSubmission(maintenance: legacy, selection: selection, identity: "admin", controller: node(), receivedAt: now, now: now) }
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("maintenance-journal-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700]); defer { try? FileManager.default.removeItem(at: root) }
    let journal = SubmissionJournal(directory: root); try journal.saveOperation(op)
    let completionURL = fixture.deletingLastPathComponent().appendingPathComponent("maintenance-completion.json")
    let completionData = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: completionURL))
    guard case let .object(completionOriginalRaw)? = completionData["original"], case let .object(completionRaw)? = completionData["preview"], case let .object(replacementRaw)? = completionData["replacement_preview"], case let .object(completionIntent)? = completionData["intent"], case let .object(originalPowerIntent)? = completionData["original_intent"], case let .string(completionTask)? = completionData["task_id"] else { fatalError("原收尾协议夹具缺失") }
    let completionOriginal = try MaintenancePlan(raw: completionOriginalRaw)
    let completion = try MaintenanceCompletionPreview(raw: completionRaw, original: completionOriginal, taskID: completionTask, identity: "uid:501", nodeID: "worker", originalIntents: ["worker": originalPowerIntent])
    var differentPowerIntent = originalPowerIntent
    if case var .object(request)? = differentPowerIntent["request"], case var .object(params)? = request["params"] { params["action_id"] = .string(String(repeating: "f", count: 32)); request["params"] = .object(params); differentPowerIntent["request"] = .object(request) }
    rejects("候选动作必须匹配原任务持久意图") { _ = try MaintenanceCompletionPreview(raw: completionRaw, original: completionOriginal, taskID: completionTask, identity: "uid:501", nodeID: "worker", originalIntents: ["worker": differentPowerIntent]) }
    let dualURL = fixture.deletingLastPathComponent().appendingPathComponent("maintenance-completion-dual.json")
    let dualData = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: dualURL))
    guard case let .object(dualOriginalRaw)? = dualData["original"], case let .object(dualRaw)? = dualData["preview"], case let .object(dualIntentsRaw)? = dualData["intents"], case let .object(headIntent)? = dualIntentsRaw["head"], case let .object(workerIntent)? = dualIntentsRaw["worker"], case let .string(dualTask)? = dualData["task_id"] else { fatalError("双节点原收尾夹具缺失") }
    let dualOriginal = try MaintenancePlan(raw: dualOriginalRaw), dualIntents = ["head": headIntent, "worker": workerIntent]
    _ = try MaintenanceCompletionPreview(raw: dualRaw, original: dualOriginal, taskID: dualTask, identity: "uid:501", nodeID: "worker", originalIntents: dualIntents)
    var otherIntent = headIntent
    if case var .object(request)? = otherIntent["request"], case var .object(params)? = request["params"] { params["action_id"] = .string(String(repeating: "e", count: 32)); request["params"] = .object(params); otherIntent["request"] = .object(request) }
    rejects("其他节点观察也必须绑定各自原电源意图") { _ = try MaintenanceCompletionPreview(raw: dualRaw, original: dualOriginal, taskID: dualTask, identity: "uid:501", nodeID: "worker", originalIntents: ["head": otherIntent, "worker": workerIntent]) }
    rejects("不能隐去已有另一节点原意图") { _ = try MaintenanceCompletionPreview(raw: dualRaw, original: dualOriginal, taskID: dualTask, identity: "uid:501", nodeID: "worker", originalIntents: ["worker": workerIntent]) }
    var staggered = dualRaw
    if case var .object(observation)? = staggered["observation"], case var .object(samples)? = observation["samples"], case let .array(headSamples)? = samples["head"] {
        samples["head"] = .array(headSamples.map { sample in
            guard case var .object(item) = sample, case let .number(at)? = item["received_at"] else { fatalError("双节点采样时间夹具缺失") }
            item["received_at"] = .number(at - 5); return .object(item)
        })
        observation["samples"] = .object(samples); staggered["observation"] = .object(observation)
        rejects("候选不能超过其他节点采样时效") { _ = try MaintenanceCompletionPreview(raw: staggered, original: dualOriginal, taskID: dualTask, identity: "uid:501", nodeID: "worker", originalIntents: dualIntents) }
        if case let .number(expires)? = staggered["expires_at"] { staggered["expires_at"] = .number(expires - 5) } else { fatalError("双节点截止时间夹具缺失") }
        _ = try MaintenanceCompletionPreview(raw: staggered, original: dualOriginal, taskID: dualTask, identity: "uid:501", nodeID: "worker", originalIntents: dualIntents)
    } else { fatalError("双节点采样夹具缺失") }
    for key in ["actor", "parent_task_id", "node_id", "original_action_id", "original_plan_sha256", "recovery_boot", "transport_pin"] {
        var altered = completionRaw; altered[key] = .string("forged")
        rejects("收尾候选不能改变原来源：" + key) { _ = try MaintenanceCompletionPreview(raw: altered, original: completionOriginal, taskID: completionTask, identity: "uid:501", nodeID: "worker", originalIntents: ["worker": originalPowerIntent]) }
    }
    var incomplete = completionRaw
    if case var .object(observation)? = incomplete["observation"] { observation["samples"] = .object([:]); incomplete["observation"] = .object(observation) }
    rejects("缺少原节点双读不能用于确认") { _ = try MaintenanceCompletionPreview(raw: incomplete, original: completionOriginal, taskID: completionTask, identity: "uid:501", nodeID: "worker", originalIntents: ["worker": originalPowerIntent]) }
    for (field, badValue) in [("nodes", RPCValue.object([:])), ("boots", .object([:])), ("power_confirmed", .string("unknown"))] {
        var bad = completionRaw
        if case var .object(observation)? = bad["observation"] { observation[field] = badValue; bad["observation"] = .object(observation) }
        rejects("原收尾观察派生字段不能改变：" + field) { _ = try MaintenanceCompletionPreview(raw: bad, original: completionOriginal, taskID: completionTask, identity: "uid:501", nodeID: "worker", originalIntents: ["worker": originalPowerIntent]) }
    }
    expect(completion.isFresh(at: Date(timeIntervalSince1970: completion.createdAt)) && !completion.isFresh(at: Date(timeIntervalSince1970: completion.expiresAt + 1)), "收尾候选按原时限失效")
    let completionRequest = try MaintenanceCompletionRequest(preview: completion, identity: "uid:501", controller: node(), key: "request-one", createdAt: Date(timeIntervalSince1970: completion.createdAt))
    rejects("过期候选不能生成待发送请求") { _ = try MaintenanceCompletionRequest(preview: completion, identity: "uid:501", controller: node(), createdAt: Date(timeIntervalSince1970: completion.expiresAt + 1)) }
    let completionReceipt = try MaintenanceCompletionReceipt(raw: completionIntent, request: completionRequest)
    expect(completionReceipt.state == "accepted" && completionReceipt.requestID != nil, "原收尾受理绑定任务、原候选与编号")
    var forgedCompletion = completionIntent
    if case var .object(value)? = forgedCompletion["intent"] { value["node_id"] = .string("head"); forgedCompletion["intent"] = .object(value) }
    rejects("不同节点的收尾回执不能清除原请求") { _ = try MaintenanceCompletionReceipt(raw: forgedCompletion, request: completionRequest) }
    try journal.saveCompletion(completionRequest)
    let reopenedCompletion = try SubmissionJournal(directory: root).loadCompletion()
    expect(reopenedCompletion == completionRequest, "重开保留原收尾请求与控制来源")
    let differentCompletion = try MaintenanceCompletionRequest(preview: completion, identity: "uid:501", controller: node(), key: "different", createdAt: Date(timeIntervalSince1970: completion.createdAt))
    rejects("不能覆盖未确认的原收尾请求") { try journal.saveCompletion(differentCompletion) }
    rejects("不能清除其他原收尾请求") { try journal.clearCompletion(differentCompletion, receipt: completionReceipt) }
    rejects("受理状态尚未核对完成，不能清除原请求") { try journal.clearCompletion(completionRequest, receipt: completionReceipt) }
    let nilCompletion = try MaintenanceCompletionReceipt(raw: ["intent": .null], request: completionRequest)
    expect(nilCompletion.state == nil && nilCompletion.requestID == nil, "未找到原请求时不能推断已执行")
    let initiallyMissing = try MaintenanceCompletionResolution.decide(request: completionRequest, result: ["intent": .null], previous: nil, allowSubmit: false, writeAvailable: true, now: Date(timeIntervalSince1970: completion.createdAt))
    expect(initiallyMissing == .notFound, "只查询时找不到原请求不能自动发送")
    let freshSubmission = try MaintenanceCompletionResolution.decide(request: completionRequest, result: ["intent": .null], previous: nil, allowSubmit: true, writeAvailable: true, now: Date(timeIntervalSince1970: completion.createdAt))
    expect(freshSubmission == .submit, "明确确认且原候选有效时才可提交")
    rejects("过期后不能自动补发") { _ = try MaintenanceCompletionResolution.decide(request: completionRequest, result: ["intent": .null], previous: nil, allowSubmit: true, writeAvailable: true, now: Date(timeIntervalSince1970: completion.expiresAt + 1)) }
    let acceptedDecision = try MaintenanceCompletionResolution.decide(request: completionRequest, result: completionIntent, previous: nil, allowSubmit: true, writeAvailable: true, now: Date(timeIntervalSince1970: completion.createdAt))
    expect(acceptedDecision == .accepted, "受理不代表完成，不再次提交")
    let replacementPreview = try MaintenanceCompletionPreview(raw: replacementRaw, original: completionOriginal, taskID: completionTask, identity: "uid:501", nodeID: "worker", originalIntents: ["worker": originalPowerIntent])
    let replacementRequest = try MaintenanceCompletionRequest(preview: replacementPreview, identity: "uid:501", controller: node(), key: "request-two", createdAt: Date(timeIntervalSince1970: replacementPreview.createdAt), replaceRequestID: completionReceipt.requestID, replacing: completionRequest)
    var sendingIntent = completionIntent
    if case var .object(value)? = sendingIntent["intent"] { value["state"] = .string("sending"); sendingIntent["intent"] = .object(value) }
    let sendingReceipt = try MaintenanceCompletionReceipt(raw: sendingIntent, request: completionRequest)
    let sendingDecision = try MaintenanceCompletionResolution.decide(request: completionRequest, result: sendingIntent, previous: nil, allowSubmit: true, writeAvailable: true, now: Date(timeIntervalSince1970: completion.createdAt))
    expect(sendingDecision == .sending, "领取后只查询，不重发")
    rejects("已领取的旧请求不能替换") { try journal.replaceCompletion(replacementRequest, replacing: completionRequest, receipt: sendingReceipt, now: Date(timeIntervalSince1970: replacementPreview.createdAt)) }
    let previousState = try replacementRequest.previousState(completionIntent)
    expect(previousState == "accepted", "替换请求能够严格回查原编号和候选")
    let previousSnapshot = try replacementRequest.previousRequest()
    expect(previousSnapshot == completionRequest, "替换请求保留完整旧请求以便撤回后恢复")
    let replacementDecision = try MaintenanceCompletionResolution.decide(request: replacementRequest, result: ["intent": .null], previous: completionIntent, allowSubmit: true, writeAvailable: true, now: Date(timeIntervalSince1970: replacementPreview.createdAt))
    expect(replacementDecision == .submit, "替换前按原编号确认旧请求仍未领取")
    rejects("已领取的旧请求不能作为替换依据") { _ = try MaintenanceCompletionResolution.decide(request: replacementRequest, result: ["intent": .null], previous: sendingIntent, allowSubmit: true, writeAvailable: true, now: Date(timeIntervalSince1970: replacementPreview.createdAt)) }
    var wrongPrevious = completionIntent
    if case var .object(value)? = wrongPrevious["intent"] { value["plan_sha256"] = .string(String(repeating: "e", count: 64)); wrongPrevious["intent"] = .object(value) }
    rejects("替换请求不能接受其他旧候选回执") { _ = try replacementRequest.previousState(wrongPrevious) }
    try journal.replaceCompletion(replacementRequest, replacing: completionRequest, receipt: completionReceipt, now: Date(timeIntervalSince1970: replacementPreview.createdAt))
    let reloadedReplacement = try SubmissionJournal(directory: root).loadCompletion()
    expect(reloadedReplacement == replacementRequest && reloadedReplacement?.replacedPreviewID == completion.previewID && reloadedReplacement?.replacedPlanSHA == completion.sha256, "替换后重开仍保留原请求候选和摘要")
    rejects("旧请求不能清除新的替换记录") { try journal.clearCompletion(completionRequest, receipt: completionReceipt) }
    let withdrawalRaw: [String: RPCValue] = ["withdrawn": .bool(true), "task_id": .string(replacementRequest.taskID), "key": .string(replacementRequest.key), "preview_id": .string(replacementRequest.previewID), "plan_sha256": .string(replacementRequest.planSHA), "actor": .string(replacementRequest.identity), "intent": .null]
    let completionWithdrawal = try MaintenanceCompletionWithdrawal(raw: withdrawalRaw, request: replacementRequest)
    try journal.finishCompletionWithdrawal(replacementRequest, receipt: completionWithdrawal)
    let restoredOld = try journal.loadCompletion()
    expect(restoredOld == completionRequest, "替换未受理撤回后恢复完整旧请求")
    try journal.replaceCompletion(replacementRequest, replacing: completionRequest, receipt: completionReceipt, now: Date(timeIntervalSince1970: replacementPreview.createdAt))
    var replacementConfirmed = completionIntent
    if case var .object(value)? = replacementConfirmed["intent"] {
        value["request_key"] = .string(replacementRequest.key); value["request_id"] = .string(String(repeating: "c", count: 32)); value["preview_id"] = .string(replacementRequest.previewID); value["plan_sha256"] = .string(replacementRequest.planSHA); value["created_at"] = .number(replacementRequest.createdAt.timeIntervalSince1970); value["state"] = .string("confirmed"); replacementConfirmed["intent"] = .object(value)
    }
    let replacementReceipt = try MaintenanceCompletionReceipt(raw: replacementConfirmed, request: replacementRequest)
    try journal.clearCompletion(replacementRequest, receipt: replacementReceipt)
    try journal.saveCompletion(completionRequest)
    var confirmedIntent = completionIntent
    if case var .object(value)? = confirmedIntent["intent"] { value["state"] = .string("confirmed"); confirmedIntent["intent"] = .object(value) }
    let confirmedReceipt = try MaintenanceCompletionReceipt(raw: confirmedIntent, request: completionRequest)
    try journal.clearCompletion(completionRequest, receipt: confirmedReceipt)
    let clearedCompletion = try journal.loadCompletion()
    expect(clearedCompletion == nil, "原收尾记录可按同一请求清除")
    let failingCompletionJournal = SubmissionJournal(directory: root, syncDirectoryDescriptor: { _ in -1 })
    rejects("收尾记录目录同步失败不能确认持久保存") { try failingCompletionJournal.saveCompletion(completionRequest) }
    let uncertainCompletion = try journal.loadCompletion()
    expect(uncertainCompletion == completionRequest, "同步未确认时保留已出现的原请求供重查")
    rejects("同步仍失败时不能获得发送资格") { try failingCompletionJournal.confirmCompletionDurable(completionRequest) }
    try journal.confirmCompletionDurable(completionRequest)
    try journal.clearCompletion(completionRequest, receipt: confirmedReceipt)
    expect(tryLoadMaintenance(journal) == .operation(op), "重开维护保留同一原键，不另建电源任务")
    let draftRequest = try RecoveryDraftRequest(taskID: parentID, originalPlanSHA: recoveryPlan.sha256, identity: "uid:501", controller: node(), choice: ["policy": .string("manual")], createdAt: now)
    try journal.saveRecoveryDraft(draftRequest)
    let reopenedDraft = try SubmissionJournal(directory: root).loadRecoveryDraft()
    expect(reopenedDraft == draftRequest, "重开仍保留草案原编号和身份")
    let otherDraft = try RecoveryDraftRequest(taskID: parentID, originalPlanSHA: recoveryPlan.sha256, identity: "uid:501", controller: node(), choice: ["policy": .string("manual")], createdAt: now)
    rejects("草案未确认前不能替换原请求") { try journal.saveRecoveryDraft(otherDraft) }
    rejects("不能用其他请求清除原草案") { try journal.clearRecoveryDraft(otherDraft) }
    try journal.clearRecoveryDraft(draftRequest)
    let clearedDraft = try journal.loadRecoveryDraft()
    expect(clearedDraft == nil, "确认草案后可清除原请求")
    try journal.saveRecoveryDraft(otherDraft)
    var syncAttempts = 0
    let failingJournal = SubmissionJournal(directory: root, syncDirectoryDescriptor: { _ in syncAttempts += 1; return -1 })
    rejects("目录同步失败不能确认草案清除") { try failingJournal.clearRecoveryDraft(otherDraft) }
    rejects("文件已删但目录仍未同步时不能确认清除") { try failingJournal.clearRecoveryDraft(otherDraft) }
    expect(syncAttempts == 2, "清除重试必须再次同步目录")
    rejects("目录漂移禁止原确认补发") { try op.validateCatalogRevision(2) }
    try op.validateCatalogRevision(1)
    var taskRaw: [String: RPCValue] = ["id": .string("maintenance-task"), "actor": .string("admin"), "idem_key": .string(op.key), "action": .string("maintain_power"), "payload": .object(op.payload), "created_at": .int(1001), "status": .string("needs_attention")]
    let task = try decoder.decode(ManagedTask.self, from: JSONEncoder().encode(taskRaw)); try op.validateAccepted(task, identity: "admin")
    expect(task.canRequestCancel && task.displayName == "计划维护", "维护待核查提供原取消且任务名称准确")
    taskRaw["payload"] = .object([:])
    rejects("错误维护回执不能清本地原记录") { try op.validateAccepted(decoder.decode(ManagedTask.self, from: JSONEncoder().encode(taskRaw)), identity: "admin") }
}

private func tryLoadMaintenance(_ journal: SubmissionJournal) -> PendingSubmission? { try? journal.loadPending() }
