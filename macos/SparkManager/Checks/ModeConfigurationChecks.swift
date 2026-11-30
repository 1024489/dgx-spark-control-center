import Foundation
import SparkCore

func modeConfigurationChecks(catalog: ServiceCatalog, mode: ModeRevision) throws {
    func caps(_ actions: [String]?, role: String = "admin", identity: String = "uid:501") throws -> ControllerCapabilities {
        var value: [String: Any] = ["protocol_version": 1, "server_version": "0.19.0", "identity": identity, "role": role,
            "author_modes": role == "admin", "execute_modes": false, "inspect": true]
        if let actions { value["configuration_task_actions"] = actions }
        return try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "c", "ok": true, "result": value]), requestID: "c")
    }
    func task(_ operation: OperationSubmission, status: String = "succeeded") throws -> ManagedTask {
        let payload = try JSONSerialization.jsonObject(with: JSONEncoder().encode(operation.payload))
        return try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "c", "ok": true, "result": [
            "id": "configuration-task", "actor": operation.identity, "idem_key": operation.key, "action": operation.action.rawValue,
            "created_at": 100, "status": status, "payload": payload]]), requestID: "c")
    }
    func modeValue(_ id: String = "m", revision: Int, name: String = "配置") -> RPCValue {
        .object(["id": .string(id), "revision": .int(revision), "name": .string(name), "description": .string(""),
            "scope": .array([.string("head")]), "desired": .object(["vector": .string("running")]), "catalog_revision": .int(4)])
    }
    let draft = ModeDraft(name: "配置", description: "", scope: ["head"], desired: ["vector": "running"])
    let payload = try draft.parameters(editing: mode, catalog: catalog)
    let save = try OperationSubmission(action: .modeSave, payload: payload, identity: "uid:501", controller: node())
    let all = try caps(["mode_save", "mode_clone", "mode_archive"])
    expect(save.permitsSubmit(all) && save.permitsWithdrawal(all), "模式配置能力允许原身份提交与撤销，独立于设备执行关闭")
    let old = try caps(nil), partial = try caps(["mode_clone"]), viewer = try caps(["mode_save"], role: "viewer"), other = try caps(["mode_save"], identity: "other")
    expect(!save.permitsSubmit(old) && !save.permitsWithdrawal(old), "旧服务缺持久配置能力时不回退直接保存")
    expect(!save.permitsSubmit(partial) && !save.permitsSubmit(viewer) && !save.permitsSubmit(other), "动作缺失或身份角色变化不能提交配置")
    try save.validateCatalogRevision(4)
    rejects("待确认模式配置不能跟随新目录") { try save.validateCatalogRevision(5) }
    rejects("待确认模式配置不能丢失原目录") { try save.validateCatalogRevision(nil) }
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("mode-config-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    let journal = SubmissionJournal(directory: directory)
    try journal.saveOperation(save)
    let reopened = SubmissionJournal(directory: directory)
    let pending = try reopened.loadPending()
    expect(pending == .operation(save), "配置任务重开保留原动作编号与完整payload")
    try reopened.confirmPendingDurable(.operation(save))
    let savedTask = try task(save)
    try save.validateAccepted(savedTask, identity: save.identity)
    let result: RPCValue = .object(["kind": .string("mode"), "operation": .string("mode_save"), "before": modeValue(revision: 2), "after": modeValue(revision: 3)])
    let saved = try ModeConfigurationOutcome(task: savedTask, checkpoints: ["configuration": result])
    expect(saved.modeId == "m" && saved.revision == 3 && saved.mode?.name == "配置" && !saved.archived, "保存结果核对原模式最新CAS及目标配置")
    rejects("无结果不显示配置保存成功") { _ = try ModeConfigurationOutcome(task: savedTask, checkpoints: [:]) }
    rejects("非成功任务不显示配置已完成") { _ = try ModeConfigurationOutcome(task: task(save, status: "running"), checkpoints: ["configuration": result]) }
    for after in [modeValue("other", revision: 3), modeValue(revision: 4), modeValue(revision: 3, name: "其他配置")] {
        let changed: RPCValue = .object(["kind": .string("mode"), "operation": .string("mode_save"), "before": modeValue(revision: 2), "after": after])
        rejects("错模式修订或正文不作为原配置结果") { _ = try ModeConfigurationOutcome(task: savedTask, checkpoints: ["configuration": changed]) }
    }
    let create = try OperationSubmission(action: .modeSave, payload: draft.parameters(editing: nil, catalog: catalog), identity: save.identity, controller: node())
    let created = try ModeConfigurationOutcome(task: task(create), checkpoints: ["configuration": .object(["kind": .string("mode"), "operation": .string("mode_save"), "before": .null, "after": modeValue("new-mode", revision: 1)])])
    expect(created.revision == 1 && created.modeId == "new-mode", "新建模式结果必须为新身份首版")
    let clone = try OperationSubmission(action: .modeClone, payload: ["mode_id": .string("m"), "revision": .int(2), "name": .string("副本")], identity: save.identity, controller: node())
    let cloned = try ModeConfigurationOutcome(task: task(clone), checkpoints: ["configuration": .object(["kind": .string("mode"), "operation": .string("mode_clone"), "before": modeValue(revision: 2), "after": modeValue("copy", revision: 1, name: "副本")])])
    expect(cloned.modeId == "copy" && clone.permitsSubmit(all), "复制结果绑定原修订并生成新身份")
    let archive = try OperationSubmission(action: .modeArchive, payload: ["mode_id": .string("m"), "expected_revision": .int(2)], identity: save.identity, controller: node())
    let archived = try ModeConfigurationOutcome(task: task(archive), checkpoints: ["configuration": .object(["kind": .string("mode"), "operation": .string("mode_archive"), "before": modeValue(revision: 2), "after": .object(["id": .string("m"), "revision": .int(2), "archived": .bool(true)])])])
    expect(archived.archived && archived.modeId == "m" && archive.permitsWithdrawal(all), "归档结果绑定确切修订和归档标记")
    var invalid = payload; invalid["document"] = .object(["name": .string("x"), "description": .string(""), "scope": .array([.string("head")]), "desired": .object(["vector": .string("running")]), "script": .string("not allowed")])
    rejects("配置journal拒绝任意脚本和未来字段") { _ = try OperationSubmission(action: .modeSave, payload: invalid, identity: save.identity, controller: node()) }
    var noCAS = payload; noCAS.removeValue(forKey: "expected_revision")
    rejects("配置journal编辑必须携带原修订") { _ = try OperationSubmission(action: .modeSave, payload: noCAS, identity: save.identity, controller: node()) }
    rejects("归档journal修订不能为0") { _ = try OperationSubmission(action: .modeArchive, payload: ["mode_id": .string("m"), "expected_revision": .int(0)], identity: save.identity, controller: node()) }
    func applyTask(_ id: String, createdAt: Double, status: String, modeID: String?, revision: Int?) throws -> ManagedTask {
        var payload: [String: Any] = [:]
        if let modeID { payload["mode_id"] = modeID }
        if let revision { payload["revision"] = revision }
        return try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "c", "ok": true, "result": [
            "id": id, "actor": "uid:501", "idem_key": id, "action": "apply_mode",
            "created_at": createdAt, "status": status, "payload": payload]]), requestID: "c")
    }
    let first = try applyTask("older", createdAt: 100, status: "succeeded", modeID: "m", revision: 1)
    let second = try applyTask("newest", createdAt: 300, status: "succeeded", modeID: "m", revision: 2)
    let tie = try applyTask("zzz-tie", createdAt: 300, status: "succeeded", modeID: "other", revision: 1)
    let inFlight = try applyTask("in-flight", createdAt: 400, status: "running", modeID: "m", revision: 3)
    let failed = try applyTask("failed", createdAt: 500, status: "failed", modeID: "m", revision: 3)
    let attention = try applyTask("attention", createdAt: 600, status: "needs_attention", modeID: "m", revision: 3)
    let latest = ModeApplicationStatus.latest(from: [first, second, inFlight, failed])
    expect(latest == ModeApplicationStatus(modeID: "m", revision: 2, appliedAt: 300, taskID: "newest"), "当前运行按最近一次成功应用推断，未完成或失败任务不参与")
    expect(ModeApplicationStatus.latest(from: [first, second, tie])?.taskID == "zzz-tie", "同一时间戳按任务编号决出唯一最近记录")
    expect(ModeApplicationStatus.latest(from: [inFlight, failed, attention]) == nil, "没有成功应用记录时不虚构当前模式")
    let malformed = try applyTask("broken", createdAt: 700, status: "succeeded", modeID: nil, revision: 2)
    expect(ModeApplicationStatus.latest(from: [second, malformed]) == nil, "最近成功记录负载缺失时不回退旧任务")
    expect(ModeApplicationStatus.latest(from: []) == nil, "空任务列表没有当前模式")
    let running = try applyTask("live", createdAt: 800, status: "running", modeID: "m", revision: 2)
    let activity = ModeSwitchActivity.latest(from: [first, second, running, inFlight])
    expect(activity?.taskID == "live" && activity?.isTerminal == false && activity?.phaseText == "正在执行", "切换进行中按任意状态最新任务展示进度")
    expect(ModeSwitchActivity.latest(from: [first, second])?.isTerminal == true && ModeSwitchActivity.latest(from: [first, second])?.phaseText == "已完成", "成功应用按终态展示")
    let rolledBack = try applyTask("rolled", createdAt: 900, status: "rolled_back", modeID: "m", revision: 2)
    expect(ModeSwitchActivity.latest(from: [rolledBack])?.status == "rolled_back" && ModeSwitchActivity.latest(from: [rolledBack])?.isTerminal == true, "回滚按终态失败提示处理")
    let malformedLive = try applyTask("broken2", createdAt: 950, status: "verifying", modeID: nil, revision: 2)
    expect(ModeSwitchActivity.latest(from: [second, malformedLive]) == nil, "最近切换记录负载缺失时不展示进度，也不回退旧任务")
}
