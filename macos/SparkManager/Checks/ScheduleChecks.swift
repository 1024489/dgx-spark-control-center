import Foundation
import SparkCore

func scheduleChecks() throws {
    let document: [String: RPCValue] = ["name": .string("每日巡检"), "description": .string(""), "action": .string("inspect"), "payload": .object([:]), "first_run_at": .number(2_000_000_000), "interval_seconds": .null, "timezone": .string("Asia/Shanghai"), "enabled": .bool(true), "grace_seconds": .int(60)]
    let raw: [String: RPCValue] = ["id": .string("schedule-1"), "revision": .int(2), "owner": .string("uid:501"), "created_at": .number(1_900_000_000), "document": .object(document)]
    let saved = try ScheduledDefinition(raw: raw)
    expect(saved.id == "schedule-1" && saved.revision == 2, "预约保留稳定身份与确切修订")
    let save = try saved.saveParameters()
    expect(save["expected_revision"] == .int(2), "编辑预约携带CAS原修订")
    expect(save["document"] == .object(document), "预约保存不改写原配置")
    for (key, value) in [("interval_seconds", RPCValue.int(59)), ("grace_seconds", .int(301)), ("timezone", .string("local")), ("enabled", .int(1)), ("first_run_at", .number(.infinity)), ("payload", .object(["command": .string("sh")]))] {
        var changed = document; changed[key] = value
        rejects("预约字段范围和类型："+key) { try ScheduledDefinition.validateDocument(changed) }
    }
    var mode = document; mode["action"] = .string("apply_mode")
    mode["payload"] = .object(["mode_id": .string("mode-4"), "revision": .int(3), "control_generation": .string("generation-1")])
    try ScheduledDefinition.validateDocument(mode)
    expect(mode["payload"] == .object(["mode_id": .string("mode-4"), "revision": .int(3), "control_generation": .string("generation-1")]), "第四种模式按身份与修订引用，不按名称分支")
    mode["payload"] = .object(["mode_id": .string("mode-4"), "revision": .int(0), "control_generation": .string("generation-1")])
    rejects("模式修订不能指向未知最新版本") { try ScheduledDefinition.validateDocument(mode) }
    var future = raw; future["future_policy"] = .bool(true)
    let futureDefinition = try ScheduledDefinition(raw: future)
    rejects("未来字段可保留读取但不能覆盖保存") { _ = try futureDefinition.saveParameters() }
    let runtime: [String: RPCValue] = ["revision": .int(2), "next_index": .int(0), "next_at": .number(2_000_000_000), "last_at": .null, "last_status": .string("scheduled")]
    let item: RPCValue = .object(["seq": .int(7), "definition": .object(raw), "archived": .bool(false), "runtime": .object(runtime)])
    let page: [String: RPCValue] = ["schema_version": .int(1), "items": .array([item]), "next_before": .int(7)]
    let decodedPage = try ScheduledPage(raw: page)
    expect(decodedPage.nextBefore == 7, "预约分页保留服务端游标")
    try decodedPage.validate(limit: 20, before: 8, includeArchived: false)
    rejects("分页不能返回原游标及更早请求的页") { try decodedPage.validate(limit: 20, before: 7, includeArchived: false) }
    rejects("请求条数必须有效") { try decodedPage.validate(limit: 0, before: nil, includeArchived: false) }
    let archivedPage = try ScheduledPage(raw: ["schema_version": .int(1), "items": .array([.object(["seq": .int(7), "definition": .object(raw), "archived": .bool(true), "runtime": .object(runtime)])]), "next_before": .null])
    rejects("排除归档时不能混入归档预约") { try archivedPage.validate(limit: 20, before: nil, includeArchived: false) }
    try archivedPage.validate(limit: 20, before: nil, includeArchived: true)
    var bad = page; bad["next_before"] = .int(8)
    rejects("错误分页游标") { _ = try ScheduledPage(raw: bad) }
    bad = page; bad["items"] = .array([item, item])
    rejects("重复或乱序预约") { _ = try ScheduledPage(raw: bad) }
    var mismatched = runtime; mismatched["revision"] = .int(1)
    bad = page; bad["items"] = .array([.object(["seq": .int(7), "definition": .object(raw), "archived": .bool(false), "runtime": .object(mismatched)])])
    rejects("预约和运行游标修订不一致") { _ = try ScheduledPage(raw: bad) }
    let run: [String: RPCValue] = ["seq": .int(1), "schedule_id": .string("schedule-1"), "revision": .int(1), "slot_index": .int(0), "scheduled_at": .number(2_000_000_000), "observed_at": .number(2_000_000_001), "skipped_slots": .int(0), "status": .string("submitted"), "reason": .null, "task_id": .string("task-1"), "task_status": .string("queued")]
    let queued = try ScheduledRun(raw: run)
    expect(queued.status == "submitted" && queued.taskStatus == "queued", "触发入队不能展示为执行成功")
    var missing = run; missing["task_id"] = .null
    rejects("已提交发生记录必须关联原任务") { _ = try ScheduledRun(raw: missing) }
    var missed = run; missed["status"] = .string("missed"); missed["reason"] = .string("expired"); missed["task_id"] = .null; missed["task_status"] = .null
    let missedRun = try ScheduledRun(raw: missed)
    expect(missedRun.taskId == nil, "错过窗口保留未执行状态")
    expect(missedRun.isKnownNotSubmitted, "已知错过状态可显示未执行")
    var futureRun = run; futureRun["status"] = .string("completed_v2"); futureRun["task_status"] = .string("succeeded")
    let unknown = try ScheduledRun(raw: futureRun)
    expect(!unknown.isKnownNotSubmitted && unknown.taskStatus == "succeeded", "未来状态不能推定未执行或隐去任务结果")
    var contradictory = run; contradictory["status"] = .string("missed"); contradictory["reason"] = .string("expired")
    rejects("错过窗口不能携带已执行任务") { _ = try ScheduledRun(raw: contradictory) }
    contradictory = run; contradictory["reason"] = .string("expired")
    rejects("正常入队不能同时声称窗口过期") { _ = try ScheduledRun(raw: contradictory) }
    let runPage = try ScheduledRunPage(raw: ["schema_version": .int(1), "items": .array([.object(run)]), "next_before": .null])
    try runPage.validate(limit: 20, before: nil, scheduleId: "schedule-1")
    rejects("发生历史必须属于所选预约") { try runPage.validate(limit: 20, before: nil, scheduleId: "other") }
    rejects("发生历史不能重复原游标") { try runPage.validate(limit: 20, before: 1, scheduleId: "schedule-1") }
    var missingReason = missed; missingReason["reason"] = .null
    rejects("错过或跳过必须给出原因") { _ = try ScheduledRun(raw: missingReason) }
    for field in ["future_document", "future_payload"] {
        var newer = document
        if field == "future_document" { newer["policy"] = .bool(true) }
        else { newer["action"] = .string("apply_mode"); newer["payload"] = .object(["mode_id": .string("mode-4"), "revision": .int(3), "control_generation": .string("g"), "policy": .bool(true)]) }
        var newerRaw = raw; newerRaw["document"] = .object(newer)
        let definition = try ScheduledDefinition(raw: newerRaw)
        rejects("未来正文或模式参数不可覆盖："+field) { _ = try definition.saveParameters() }
    }
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let oldCaps = try decoder.decode(ControllerCapabilities.self, from: Data("{\"protocol_version\":1,\"server_version\":\"0.17.0\",\"identity\":\"uid:501\",\"role\":\"admin\",\"author_modes\":false,\"execute_modes\":false,\"inspect\":true}".utf8))
    expect(oldCaps.schedules == nil, "旧协调版本不推定支持预约")
    if let path = ProcessInfo.processInfo.environment["SPARK_SCHEDULE_FIXTURE"] {
        let fixture = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: URL(fileURLWithPath: path)))
        guard case let .object(list)? = fixture["list"], case let .array(runs)? = fixture["runs"] else { throw ValidationError("候选预约联调数据缺失") }
        let actualPage = try ScheduledPage(raw: list)
        expect(actualPage.items.count == 2, "真实候选持久预约列表解码")
        try actualPage.validate(limit: 100, before: nil, includeArchived: false)
        let actual = try runs.map { value -> ScheduledRun in
            guard case let .object(raw) = value else { throw ValidationError("发生记录格式无效") }; return try ScheduledRun(raw: raw)
        }
        expect(Set(actual.map(\.status)) == ["submitted", "missed"], "真实候选入队与错过窗口分开解码")
    }
}
