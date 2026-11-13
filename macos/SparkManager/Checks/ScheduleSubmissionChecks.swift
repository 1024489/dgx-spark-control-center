import Foundation
import SparkCore

func scheduleSubmissionChecks() throws {
    func caps(_ role: String = "admin", actions: [String] = ["schedule_save", "schedule_archive"], modes: Bool = false) throws -> ControllerCapabilities {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "c", "ok": true, "result": ["protocol_version": 1, "server_version": "0.22.0", "identity": "uid:501", "role": role, "author_modes": false, "execute_modes": modes, "inspect": true, "schedules": true, "schedule_task_actions": actions, "scheduled_actions": modes ? ["inspect", "apply_mode"] : ["inspect"], "schedule_timezones": ["Asia/Shanghai", "UTC"], "control_generation": "generation-1"]]), requestID: "c")
    }
    let document: [String: RPCValue] = ["name": .string("巡检预约"), "description": .string(""), "action": .string("inspect"), "payload": .object([:]), "first_run_at": .number(Date().timeIntervalSince1970 + 600), "interval_seconds": .null, "timezone": .string("Asia/Shanghai"), "enabled": .bool(true), "grace_seconds": .int(60)]
    let create = try OperationSubmission(action: .scheduleSave, payload: ["document": .object(document)], identity: "uid:501", controller: node())
    let allowed = try caps(), denied = try caps("viewer"), missing = try caps(actions: [])
    expect(create.permitsSubmit(allowed) && create.permitsWithdrawal(allowed), "预约配置复用原身份统一提交与撤销")
    expect(!create.permitsSubmit(denied) && !create.permitsSubmit(missing), "预约配置必须有明确管理员动作能力")
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("schedule-submit-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    try SubmissionJournal(directory: directory).saveOperation(create)
    expect(tryLoad(directory) == .operation(create), "重开统一journal保留预约原键与正文")
    func task(_ operation: OperationSubmission, status: String = "succeeded") throws -> ManagedTask {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "c", "ok": true, "result": ["id": "schedule-config-task", "actor": operation.identity, "idem_key": operation.key, "action": operation.action.rawValue, "created_at": 100, "status": status, "payload": JSONSerialization.jsonObject(with: JSONEncoder().encode(operation.payload))]]), requestID: "c")
    }
    func definition(_ revision: Int, owner: String = "uid:501", d: [String: RPCValue]? = nil) -> RPCValue {
        .object(["id": .string("schedule-1"), "revision": .int(revision), "owner": .string(owner), "created_at": .number(100), "document": .object(d ?? document)])
    }
    let createdTask = try task(create)
    let checkpoint: [String: RPCValue] = ["schedule": .object(["operation": .string("schedule_save"), "before": .null, "after": definition(1)])]
    let created = try ScheduleConfigurationOutcome(task: createdTask, checkpoints: checkpoint)
    expect(created.definition?.revision == 1 && !created.archived, "新预约成功结果核对原配置及首版")
    for operation in [create, try OperationSubmission(action: .scheduleSave, payload: ["schedule_id": .string("schedule-1"), "expected_revision": .int(1), "document": .object(document)], identity: create.identity, controller: node())] {
        guard case var .object(wrongTime) = definition(operation.payload["schedule_id"] == nil ? 1 : 2) else { throw ValidationError("测试定义格式无效") }
        wrongTime["created_at"] = .number(101)
        rejects("保存结果必须与原任务同一服务端时间") { _ = try ScheduleConfigurationOutcome(task: task(operation), checkpoints: ["schedule": .object(["operation": .string("schedule_save"), "before": operation.payload["schedule_id"] == nil ? .null : definition(1), "after": .object(wrongTime)])]) }
    }
    rejects("配置结果缺失不能清除原记录") { _ = try ScheduleConfigurationOutcome(task: createdTask, checkpoints: [:]) }
    rejects("未完成配置不能声称已保存") { _ = try ScheduleConfigurationOutcome(task: task(create, status: "queued"), checkpoints: checkpoint) }
    rejects("其他操作者的配置结果不能作为原回执") { _ = try ScheduleConfigurationOutcome(task: createdTask, checkpoints: ["schedule": .object(["operation": .string("schedule_save"), "before": .null, "after": definition(1, owner: "other")])]) }
    let edited = try OperationSubmission(action: .scheduleSave, payload: ["schedule_id": .string("schedule-1"), "expected_revision": .int(1), "document": .object(document)], identity: create.identity, controller: node())
    let outcome = try ScheduleConfigurationOutcome(task: task(edited), checkpoints: ["schedule": .object(["operation": .string("schedule_save"), "before": definition(1), "after": definition(2)])])
    expect(outcome.definition?.revision == 2, "编辑预约必须返回原CAS的下一修订")
    rejects("编辑结果不能越过原修订") { _ = try ScheduleConfigurationOutcome(task: task(edited), checkpoints: ["schedule": .object(["operation": .string("schedule_save"), "before": definition(1), "after": definition(3)])]) }
    let archive = try OperationSubmission(action: .scheduleArchive, payload: ["schedule_id": .string("schedule-1"), "expected_revision": .int(2)], identity: create.identity, controller: node())
    let archived = try ScheduleConfigurationOutcome(task: task(archive), checkpoints: ["schedule": .object(["operation": .string("schedule_archive"), "before": definition(2), "after": .object(["id": .string("schedule-1"), "revision": .int(2), "archived": .bool(true)])])])
    expect(archived.archived && archived.scheduleId == "schedule-1", "归档绑定原预约修订")
    guard case var .object(futureBefore) = definition(2) else { throw ValidationError("测试格式无效") }
    var futureDocument = document; futureDocument["future_policy"] = .bool(true)
    futureBefore["future_field"] = .int(1); futureBefore["document"] = .object(futureDocument)
    let currentFuture = try ScheduledDefinition(raw: futureBefore)
    let editRevisionTwo = try OperationSubmission(action: .scheduleSave, payload: ["schedule_id": .string("schedule-1"), "expected_revision": .int(2), "document": .object(document)], identity: create.identity, controller: node())
    rejects("提交或重试前新读到未来字段必须阻止覆盖") { try editRevisionTwo.validateCurrentSchedule(currentFuture) }
    try archive.validateCurrentSchedule(currentFuture)
    rejects("已不存在的原预约不能提交编辑") { try editRevisionTwo.validateCurrentSchedule(nil) }
    let futureArchive = try ScheduleConfigurationOutcome(task: task(archive), checkpoints: ["schedule": .object(["operation": .string("schedule_archive"), "before": .object(futureBefore), "after": .object(["id": .string("schedule-1"), "revision": .int(2), "archived": .bool(true)])])])
    expect(futureArchive.archived, "未知配置可按精确CAS归档，不覆盖正文且能清原提交")
    rejects("编辑预约必须成对携带CAS") { _ = try OperationSubmission(action: .scheduleSave, payload: ["document": .object(document), "schedule_id": .string("s")], identity: create.identity, controller: node()) }
    var modeDocument = document; modeDocument["action"] = .string("apply_mode"); modeDocument["payload"] = .object(["mode_id": .string("mode-4"), "revision": .int(3), "control_generation": .string("generation-1")])
    let mode = try OperationSubmission(action: .scheduleSave, payload: ["document": .object(modeDocument)], identity: create.identity, controller: node())
    let modeCaps = try caps(modes: true)
    expect(!mode.permitsSubmit(allowed) && mode.permitsSubmit(modeCaps), "模式预约须明确提供执行能力且匹配原控制版本")
}

private func tryLoad(_ directory: URL) -> PendingSubmission? { try? SubmissionJournal(directory: directory).loadPending() }
