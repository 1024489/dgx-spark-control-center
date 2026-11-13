import Foundation
import SparkCore

func scheduleFixtureChecks(directory: URL, repository: URL, python: URL, preparing: Bool) throws {
    let backend = directory.appendingPathComponent("backend"), journalURL = directory.appendingPathComponent("journal"), receipt = directory.appendingPathComponent("prepared.local.json")
    if preparing {
        guard !FileManager.default.fileExists(atPath: directory.path) else { throw ValidationError("隔离目录已存在，不能覆盖原请求") }
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        try FileManager.default.createDirectory(at: journalURL, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    } else {
        guard FileManager.default.fileExists(atPath: backend.appendingPathComponent("control.sqlite").path), FileManager.default.fileExists(atPath: receipt.path) else { throw ValidationError("原预约数据库或回执缺失，不能重建代替恢复") }
    }
    let journal = SubmissionJournal(directory: journalURL)
    // 只向本机候选RPC子进程传递JSON，不创建设备适配器；tick只在测试入口暴露。
    let program = #"""
import sys,json
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from controller.rpc import RPCService,Principal
service=RPCService(Path(sys.argv[2]));request=json.load(sys.stdin)
if request['method']=='fixture.tick':
 result={'version':1,'id':request['id'],'ok':True,'result':service.poll_schedules({'schedule-fixture':'admin'},now=request['params']['now'])}
else:result=service.handle(request,Principal('schedule-fixture','admin'))
print(json.dumps(result,ensure_ascii=False))
"""#
    func call<T: Decodable>(_ method: String, _ params: [String: RPCValue] = [:]) throws -> T {
        let id = UUID().uuidString, process = Process(), input = Pipe(), output = Pipe(), errors = Pipe()
        process.executableURL = python; process.arguments = ["-I", "-B", "-c", program, repository.path, backend.path]
        process.standardInput = input; process.standardOutput = output; process.standardError = errors; try process.run()
        try input.fileHandleForWriting.write(contentsOf: RPCCodec.request(id: id, method: method, params: params)); try input.fileHandleForWriting.close()
        let data = output.fileHandleForReading.readDataToEndOfFile(), failure = errors.fileHandleForReading.readDataToEndOfFile(); process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw ValidationError("预约候选进程未完成："+String(decoding: failure, as: UTF8.self)) }
        return try RPCCodec.decode(data, requestID: id)
    }
    func record(_ url: URL, _ value: [String: Any]) throws {
        try JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys]).write(to: url, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }
    let caps: ControllerCapabilities = try call("system.capabilities")
    guard caps.serverVersion == "0.22.0", caps.schedules == true else { throw ValidationError("候选预约能力不匹配") }
    if preparing {
        let d: [String: RPCValue] = ["name": .string("原生预约恢复验证"), "description": .string(""), "action": .string("inspect"), "payload": .object([:]), "first_run_at": .number(Date().timeIntervalSince1970+300), "interval_seconds": .null, "timezone": .string("Asia/Shanghai"), "enabled": .bool(true), "grace_seconds": .int(10)]
        let op = try OperationSubmission(action: .scheduleSave, payload: ["document": .object(d)], identity: caps.identity, controller: NodeConnection(id: "schedule-fixture", label: "预约隔离协调", host: "192.0.2.1", user: "spark"))
        guard op.permitsSubmit(caps) else { throw ValidationError("候选不允许预约保存") }
        try journal.saveOperation(op); try journal.confirmPendingDurable(.operation(op))
        let task: ManagedTask = try call("tasks.submit", op.parameters)
        try record(receipt, ["key": op.key, "task_id": task.id, "pid": ProcessInfo.processInfo.processIdentifier, "response_suppressed": true])
        print("预约首进程完成：服务端已提交，原journal有意保留，等待独立原生进程确认。")
        return
    }
    guard case let .operation(original) = try journal.loadPending(), original.action == .scheduleSave else { throw ValidationError("没有原预约提交") }
    let prepared = try JSONSerialization.jsonObject(with: Data(contentsOf: receipt)) as? [String: Any]
    guard prepared?["key"] as? String == original.key, let pid = prepared?["pid"] as? Int, pid != Int(ProcessInfo.processInfo.processIdentifier) else { throw ValidationError("原键或独立进程不匹配") }
    let found: TaskLookup = try call("tasks.find", ["key": .string(original.key)])
    guard let firstTask = found.task, firstTask.id == prepared?["task_id"] as? String else { throw ValidationError("没有找到同一原任务") }
    func outcome(_ op: OperationSubmission, _ task: ManagedTask) throws -> ScheduleConfigurationOutcome {
        try op.validateAccepted(task, identity: caps.identity)
        return try ScheduleConfigurationOutcome(task: task, checkpoints: call("tasks.result", ["task_id": .string(task.id)]))
    }
    guard let first = try outcome(original, firstTask).definition else { throw ValidationError("缺少预约首版") }
    let replay: ManagedTask = try call("tasks.submit", original.parameters)
    guard replay.id == firstTask.id else { throw ValidationError("原键重放新增任务") }
    try journal.clearPending(.operation(original))
    guard case let .number(firstAt)? = first.document["first_run_at"] else { throw ValidationError("预约首次时间缺失") }
    let _: RPCValue = try call("fixture.tick", ["now": .number(firstAt)])
    var d = first.document; d["enabled"] = .bool(false)
    func submit(_ action: ManagedOperation, _ payload: [String: RPCValue]) throws -> ScheduleConfigurationOutcome {
        let op = try OperationSubmission(action: action, payload: payload, identity: caps.identity, controller: original.controller)
        guard op.permitsSubmit(caps) else { throw ValidationError("候选动作未授权") }
        try journal.saveOperation(op); try journal.confirmPendingDurable(.operation(op))
        let task: ManagedTask = try call("tasks.submit", op.parameters); let result = try outcome(op, task)
        try journal.clearPending(.operation(op)); return result
    }
    let edited = try submit(.scheduleSave, ["schedule_id": .string(first.id), "expected_revision": .int(1), "document": .object(d)])
    guard edited.revision == 2 else { throw ValidationError("预约编辑修订不符") }
    let runs: ScheduledRunPage = try call("schedules.runs", ["schedule_id": .string(first.id), "limit": .int(20)])
    try runs.validate(limit: 20, before: nil, scheduleId: first.id)
    guard runs.items.count == 1, runs.items[0].revision == 1, runs.items[0].taskStatus == "queued", let queuedID = runs.items[0].taskId else { throw ValidationError("编辑未保持原预约已入队任务") }
    let archived = try submit(.scheduleArchive, ["schedule_id": .string(first.id), "expected_revision": .int(2)])
    guard archived.archived else { throw ValidationError("预约未归档") }
    let queued: ManagedTask = try call("tasks.get", ["task_id": .string(queuedID)])
    guard queued.status == "queued", queued.action == "inspect", queued.actor == caps.identity else { throw ValidationError("归档改动已受理任务") }
    let withdrawn = try OperationSubmission(action: .scheduleSave, payload: ["document": .object(d)], identity: caps.identity, controller: original.controller)
    try journal.saveOperation(withdrawn)
    let closure: SubmissionWithdrawal = try call("tasks.withdraw", withdrawn.parameters)
    guard closure.withdrawn, closure.task == nil else { throw ValidationError("预约未受理请求撤销不明确") }
    try journal.clearPending(.operation(withdrawn))
    guard try journal.loadPending() == nil else { throw ValidationError("原journal未清除") }
    try record(directory.appendingPathComponent("verified.local.json"), ["original_key": original.key, "original_task_id": firstTask.id, "queued_task_id": queuedID, "schedule_id": first.id, "prepared_pid": pid, "verified_pid": ProcessInfo.processInfo.processIdentifier, "revision": 2, "archived": true, "journal_empty": true, "device_operations": 0])
    print("预约双原生进程联调通过：同键同任务、修订、原任务保持、归档、撤销及空journal；设备调用0。")
}
