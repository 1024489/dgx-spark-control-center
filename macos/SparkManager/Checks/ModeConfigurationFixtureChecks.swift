import Foundation
import CryptoKit
import SparkCore

@MainActor
func modeConfigurationReadOnlyChecks(configurationURL: URL) async throws {
    let original = try Data(contentsOf: configurationURL), config = try ConnectionConfig.decode(original)
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { throw ValidationError("没有原登记协调连接") }
    let client = ManagementClient(node: node)
    let before: RPCValue = try await client.call("tasks.list")
    let capabilities: ControllerCapabilities = try await client.call("system.capabilities")
    guard capabilities.serverVersion == "0.17.0", capabilities.configurationTaskActions == nil,
          [.modeSave, .modeClone, .modeArchive].allSatisfy({ !capabilities.allowsModeConfiguration($0) }) else { throw ValidationError("正式能力已变化，不能记为旧服务拒写门禁验收") }
    let modes: [ModeRevision] = try await client.call("modes.list")
    let after: RPCValue = try await client.call("tasks.list")
    guard before == after, try Data(contentsOf: configurationURL) == original else { throw ValidationError("正式只读验收期间原任务或连接变化") }
    let receipt: [String: Any] = ["version": 1, "server_version": capabilities.serverVersion, "old_service_readable_modes": modes.count,
        "all_mode_configuration_writes_gated": true, "tasks_unchanged": true, "configuration_unchanged": true,
        "configuration_sha256": SHA256.hash(data: original).map { String(format: "%02x", $0) }.joined(), "mutating_rpc_calls": 0]
    let path = configurationURL.deletingLastPathComponent().appendingPathComponent("native-configuration-gate-"+UUID().uuidString+".local.json")
    try JSONSerialization.data(withJSONObject: receipt, options: [.prettyPrinted,.sortedKeys]).write(to: path, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
    print("正式0.17只读门禁通过：\(modes.count)模板可读，三动作缺能力均拒绝，未调用任何写接口。证据："+path.lastPathComponent)
}

func modeConfigurationFixtureChecks(directory: URL, repository: URL, python: URL, preparing: Bool) throws {
    if preparing {
        guard !FileManager.default.fileExists(atPath: directory.path) else { throw ValidationError("隔离验收目录已存在，不能重新创建原请求") }
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    } else { guard FileManager.default.fileExists(atPath: directory.path) else { throw ValidationError("原隔离验收目录不存在，不能代替恢复重建") } }
    let backend = directory.appendingPathComponent("backend")
    if !preparing {
        guard FileManager.default.fileExists(atPath: backend.appendingPathComponent("control.sqlite").path),
              FileManager.default.fileExists(atPath: directory.appendingPathComponent("prepared.local.json").path) else { throw ValidationError("原后端或首进程记录缺失，不能重建替代恢复") }
    }
    let journalDirectory = directory.appendingPathComponent("journal")
    if preparing { try FileManager.default.createDirectory(at: journalDirectory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700]) }
    let journal = SubmissionJournal(directory: journalDirectory)
    // 只在UUID验收目录创建数据库，使用合成采样；本验收传输是本机JSON进程，不发起SSH或设备操作。
    let program = #"""
import sys,json
from pathlib import Path
sys.path.insert(0,sys.argv[1]);sys.path.insert(0,str(Path(sys.argv[1])/'tests'))
from controller.rpc import RPCService,Principal
from core.registry import build_catalog
from test_registry import document,samples
service=RPCService(Path(sys.argv[2]))
if service.registry.get() is None:service.registry.save(document(),0)
service.snapshot=lambda:build_catalog(service.registry.get(),samples())
request=json.load(sys.stdin)
print(json.dumps(service.handle(request,Principal('fixture-admin','admin')),ensure_ascii=False))
"""#
    func call<T: Decodable>(_ method: String, _ params: [String: RPCValue] = [:]) throws -> T {
        let id = UUID().uuidString, process = Process(), input = Pipe(), output = Pipe(), errors = Pipe()
        process.executableURL = python; process.arguments = ["-I", "-B", "-c", program, repository.path, backend.path]
        process.standardInput = input; process.standardOutput = output; process.standardError = errors
        try process.run()
        try input.fileHandleForWriting.write(contentsOf: RPCCodec.request(id: id, method: method, params: params))
        try input.fileHandleForWriting.close()
        let data = output.fileHandleForReading.readDataToEndOfFile(), error = errors.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw ValidationError("隔离RPC进程未完成："+String(decoding: error, as: UTF8.self)) }
        return try RPCCodec.decode(data, requestID: id)
    }
    let capabilities: ControllerCapabilities = try call("system.capabilities")
    guard capabilities.serverVersion == "0.19.0", [.modeSave, .modeClone, .modeArchive].allSatisfy(capabilities.allowsModeConfiguration) else { throw ValidationError("候选服务缺少确切模式配置动作") }
    let catalog: ServiceCatalog = try call("catalog.get")
    let draft = ModeDraft(name: "原生隔离模式", description: "只验证配置提交，不应用设备", scope: ["n1", "n2"], desired: ["chat1":"running", "pair":"stopped"])
    if preparing {
        let controller = NodeConnection(id: "configuration-fixture", label: "隔离协调", host: "192.0.2.1", user: "spark")
        let operation = try OperationSubmission(action: .modeSave, payload: draft.parameters(editing: nil, catalog: catalog), identity: capabilities.identity, controller: controller)
        try journal.saveOperation(operation); try journal.confirmPendingDurable(.operation(operation))
        let _: ManagedTask = try call("tasks.submit", operation.parameters)
        // 有意不清除journal，模拟服务端提交成功但客户端未完成确认；下一次必须启动另一个原生进程。
        guard try journal.loadPending() == .operation(operation) else { throw ValidationError("首进程没有保留原待确认提交") }
        let record: [String: Any] = ["key": operation.key, "identity": operation.identity, "prepared": true, "response_suppressed": true, "device_operations": 0, "process_id": ProcessInfo.processInfo.processIdentifier]
        let path = directory.appendingPathComponent("prepared.local.json")
        try JSONSerialization.data(withJSONObject: record, options: [.prettyPrinted,.sortedKeys]).write(to: path, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
        print("配置首进程完成：请求已持久、隔离后端已受理，journal有意保留，等待独立进程恢复。")
        return
    }
    guard case .operation(let original) = try journal.loadPending(), original.action == .modeSave, original.identity == capabilities.identity else { throw ValidationError("缺少原模式配置请求，不能重新创建代替恢复") }
    let prepared = try JSONSerialization.jsonObject(with: Data(contentsOf: directory.appendingPathComponent("prepared.local.json"))) as? [String: Any]
    guard prepared?["key"] as? String == original.key, let preparePID = prepared?["process_id"] as? Int,
          preparePID != Int(ProcessInfo.processInfo.processIdentifier) else { throw ValidationError("第二进程原键或独立进程证据不符") }
    var taskIDs: [String: String] = [:], keys: [String: String] = [:]
    func outcome(_ operation: OperationSubmission, _ task: ManagedTask) throws -> ModeConfigurationOutcome {
        try operation.validateAccepted(task, identity: capabilities.identity)
        let values: [String: RPCValue] = try call("tasks.result", ["task_id": .string(task.id)])
        return try ModeConfigurationOutcome(task: task, checkpoints: values)
    }
    let lookup: TaskLookup = try call("tasks.find", ["key": .string(original.key)])
    guard let found = lookup.task else { throw ValidationError("没有找到首进程已受理的原任务") }
    let first = try outcome(original, found)
    guard let firstMode = first.mode else { throw ValidationError("首进程缺少原模式结果") }
    try journal.clearPending(.operation(original))
    let replayed: ManagedTask = try call("tasks.submit", original.parameters)
    guard replayed.id == found.id else { throw ValidationError("原请求重放创建了不同任务") }
    taskIDs["create"] = found.id; keys["create"] = original.key
    func submit(_ label: String, _ action: ManagedOperation, _ payload: [String: RPCValue]) throws -> ModeConfigurationOutcome {
        let operation = try OperationSubmission(action: action, payload: payload, identity: capabilities.identity, controller: original.controller)
        guard operation.permitsSubmit(capabilities), try journal.loadPending() == nil else { throw ValidationError("隔离动作不可提交或上次主记录未清") }
        try operation.validateCatalogRevision(catalog.registryRevision)
        try journal.saveOperation(operation); try journal.confirmPendingDurable(.operation(operation))
        let task: ManagedTask = try call("tasks.submit", operation.parameters)
        let value = try outcome(operation, task)
        try journal.clearPending(.operation(operation))
        taskIDs[label] = task.id; keys[label] = operation.key
        return value
    }
    let editedDraft = draft.updating(name: "原生修订二", description: draft.description, scope: draft.scope, desired: draft.desired)
    let edit = try submit("edit", .modeSave, editedDraft.parameters(editing: firstMode, catalog: catalog))
    guard let secondMode = edit.mode, secondMode.revision == 2 else { throw ValidationError("配置编辑没有形成修订2") }
    let restoration = try ModeDraft(restoring: firstMode, current: secondMode, catalog: catalog)
    let restored = try submit("restore", .modeSave, restoration.updating(name: restoration.name, description: restoration.description, scope: restoration.scope, desired: restoration.desired).parameters(editing: secondMode, catalog: catalog))
    guard let thirdMode = restored.mode, thirdMode.revision == 3 else { throw ValidationError("旧配置没有作为新修订3恢复") }
    let clone = try submit("clone", .modeClone, ["mode_id": .string(thirdMode.id), "revision": .int(3), "name": .string("原生副本")])
    let archive = try submit("archive", .modeArchive, ["mode_id": .string(clone.modeId), "expected_revision": .int(1)])
    guard archive.archived, archive.modeId == clone.modeId else { throw ValidationError("原生归档结果不符") }
    let withdrawn = try OperationSubmission(action: .modeSave, payload: draft.parameters(editing: nil, catalog: catalog), identity: capabilities.identity, controller: original.controller)
    try journal.saveOperation(withdrawn); try journal.confirmPendingDurable(.operation(withdrawn))
    let closure: SubmissionWithdrawal = try call("tasks.withdraw", withdrawn.parameters)
    guard closure.withdrawn, closure.task == nil else { throw ValidationError("原生未受理请求没有明确关闭") }
    try journal.clearPending(.operation(withdrawn))
    do { let _: ManagedTask = try call("tasks.submit", withdrawn.parameters); throw ValidationError("撤销后的迟到请求意外执行") }
    catch { guard error.localizedDescription.contains("已撤销") else { throw error } }
    let tasks: [ManagedTask] = try call("tasks.list"), modes: [ModeRevision] = try call("modes.list")
    guard tasks.count == 5, Set(tasks.map(\.id)) == Set(taskIDs.values), modes.count == 1, modes.first?.id == thirdMode.id,
          modes.first?.revision == 3, try journal.loadPending() == nil else { throw ValidationError("配置任务数、可见模式或journal最终状态不符") }
    guard let clonedMode = clone.mode else { throw ValidationError("复制任务缺少原模式内容") }
    for expected in [firstMode, secondMode, clonedMode] {
        let historical: ModeRevision = try call("modes.get", ["mode_id": .string(expected.id), "revision": .int(expected.revision)])
        try ModeHistory.validateResponse(mode: expected, revision: expected.revision, response: historical)
        guard try ModeHistory.changes(current: expected, selected: historical).isEmpty else { throw ValidationError("原配置或归档历史内容被覆盖") }
    }
    let receipt: [String: Any] = ["version": 1, "server_version": capabilities.serverVersion, "task_ids": taskIDs, "request_keys": keys,
        "withdrawn_key": withdrawn.key, "original_mode_id": thirdMode.id, "archived_mode_id": clone.modeId,
        "two_native_processes": true, "prepare_pid": preparePID, "resume_pid": ProcessInfo.processInfo.processIdentifier,
        "same_key_find_and_replay": true, "journal_empty": true, "task_count": tasks.count,
        "restored_revision": 3, "old_and_archived_history_retained": true, "late_submit_rejected": true, "device_operations": 0]
    let path = directory.appendingPathComponent("result.local.json")
    try JSONSerialization.data(withJSONObject: receipt, options: [.prettyPrinted,.sortedKeys]).write(to: path, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
    print("配置第二进程恢复通过：同键查询/重放同任务；编辑/恢复3/复制/归档五任务；撤销阻止迟到提交；journal为空，设备操作0。")
}
