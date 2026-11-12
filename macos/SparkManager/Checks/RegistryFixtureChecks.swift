import Foundation
import CryptoKit
import SparkCore

@MainActor
func registryReadOnlyChecks(configurationURL: URL) async throws {
    let original = try Data(contentsOf: configurationURL), config = try ConnectionConfig.decode(original)
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { throw ValidationError("缺少原协调节点") }
    let client = ManagementClient(node: node)
    let before: RPCValue = try await client.call("tasks.list")
    let snapshot: RegistrySnapshot = try await client.call("registry.get")
    let draft = try RegistryDraft(snapshot: snapshot)
    let capabilities: ControllerCapabilities = try await client.call("system.capabilities")
    guard capabilities.serverVersion == "0.17.0", !capabilities.allowsConfiguration(.registrySave) else { throw ValidationError("正式目录能力已变化，请重新核对") }
    let repeated: RegistrySnapshot = try await client.call("registry.get")
    let after: RPCValue = try await client.call("tasks.list")
    guard before == after, snapshot.document == repeated.document, try Data(contentsOf: configurationURL) == original else { throw ValidationError("正式目录只读前后数据变化") }
    let receipt: [String: Any] = ["version": 1, "server_version": capabilities.serverVersion, "revision": draft.revision, "nodes": draft.nodes.count, "services": draft.services.count,
        "registry_unchanged": true, "tasks_unchanged": true, "client_write_gated": true, "mutating_rpc_calls": 0,
        "configuration_sha256": SHA256.hash(data: original).map { String(format: "%02x", $0) }.joined()]
    let path = configurationURL.deletingLastPathComponent().appendingPathComponent("native-registry-readonly-"+UUID().uuidString+".local.json")
    try JSONSerialization.data(withJSONObject: receipt, options: [.prettyPrinted,.sortedKeys]).write(to: path, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
    print("正式目录只读通过：修订\(draft.revision)，\(draft.nodes.count)节点/\(draft.services.count)服务；旧服务写门禁关闭，未调用写接口。证据："+path.lastPathComponent)
}

func registryFixtureChecks(directory: URL, repository: URL, python: URL, preparing: Bool) throws {
    let backend = directory.appendingPathComponent("backend"), journalDirectory = directory.appendingPathComponent("journal")
    if preparing {
        guard !FileManager.default.fileExists(atPath: directory.path) else { throw ValidationError("验收目录已存在，不能覆盖原状态") }
        try FileManager.default.createDirectory(at: journalDirectory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
    } else {
        guard FileManager.default.fileExists(atPath: backend.appendingPathComponent("control.sqlite").path), FileManager.default.fileExists(atPath: directory.appendingPathComponent("prepared.local.json").path) else { throw ValidationError("原后端或首进程记录缺失，不能重建代替恢复") }
    }
    let journal = SubmissionJournal(directory: journalDirectory)
    // 使用本机JSON进程、合成采样和固定隔离身份；无SSH或设备操作。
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
print(json.dumps(service.handle(json.load(sys.stdin),Principal('registry-fixture','admin')),ensure_ascii=False))
"""#
    func call<T: Decodable>(_ method: String, _ params: [String: RPCValue] = [:]) throws -> T {
        let id = UUID().uuidString, process = Process(), input = Pipe(), output = Pipe(), errors = Pipe()
        process.executableURL = python; process.arguments = ["-I", "-B", "-c", program, repository.path, backend.path]
        process.standardInput = input; process.standardOutput = output; process.standardError = errors; try process.run()
        try input.fileHandleForWriting.write(contentsOf: RPCCodec.request(id: id, method: method, params: params)); try input.fileHandleForWriting.close()
        let response = output.fileHandleForReading.readDataToEndOfFile(), error = errors.fileHandleForReading.readDataToEndOfFile(); process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw ValidationError("目录隔离进程失败："+String(decoding: error, as: UTF8.self)) }
        return try RPCCodec.decode(response, requestID: id)
    }
    func record(_ name: String, _ value: [String: Any]) throws {
        let path = directory.appendingPathComponent(name); try JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted,.sortedKeys]).write(to: path, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
    }
    let capabilities: ControllerCapabilities = try call("system.capabilities")
    guard capabilities.serverVersion == "0.19.0", capabilities.allowsConfiguration(.registrySave) else { throw ValidationError("候选缺少目录任务能力") }
    let source: RegistrySnapshot = try call("registry.get")
    var draft = try RegistryDraft(snapshot: source)
    if preparing {
        draft.nodes["n1"]?.label = "原生节点新名称"
        let operation = try OperationSubmission(action: .registrySave, payload: draft.parameters(), identity: capabilities.identity,
            controller: NodeConnection(id: "registry-fixture", label: "隔离目录协调", host: "192.0.2.1", user: "spark"))
        try journal.saveOperation(operation); try journal.confirmPendingDurable(.operation(operation))
        let _: ManagedTask = try call("tasks.submit", operation.parameters)
        guard try journal.loadPending() == .operation(operation) else { throw ValidationError("原目录提交没有保留") }
        try record("prepared.local.json", ["key": operation.key, "pid": ProcessInfo.processInfo.processIdentifier, "response_suppressed": true])
        print("目录首进程完成：修订2已在隔离库保存，原journal保留供独立进程恢复。")
        return
    }
    guard case .operation(let original) = try journal.loadPending(), original.action == .registrySave else { throw ValidationError("缺少原目录请求") }
    let prior = try JSONSerialization.jsonObject(with: Data(contentsOf: directory.appendingPathComponent("prepared.local.json"))) as? [String: Any]
    guard prior?["key"] as? String == original.key, let firstPID = prior?["pid"] as? Int, firstPID != Int(ProcessInfo.processInfo.processIdentifier) else { throw ValidationError("原目录key或独立进程证据不符") }
    func verified(_ operation: OperationSubmission, _ task: ManagedTask) throws -> RegistryConfigurationOutcome {
        try operation.validateAccepted(task, identity: capabilities.identity)
        let values: [String: RPCValue] = try call("tasks.result", ["task_id": .string(task.id)])
        return try RegistryConfigurationOutcome(task: task, checkpoints: values)
    }
    let found: TaskLookup = try call("tasks.find", ["key": .string(original.key)])
    guard let first = found.task else { throw ValidationError("没有原目录已受理任务") }
    let firstResult = try verified(original, first); try journal.clearPending(.operation(original))
    let replay: ManagedTask = try call("tasks.submit", original.parameters)
    guard replay.id == first.id, firstResult.after.revision == 2 else { throw ValidationError("目录原key重放结果不符") }
    draft = firstResult.after
    draft.nodes["api_node"] = RegistryNodeSpec(label: "集成节点", role: "integration", reservedMemoryGib: 0)
    draft.services["observer_service"] = RegistryServiceSpec(label: "仅观察服务", node: "n1", driver: "observe", members: ["n1":"observer_binding"], allocations: ["n1":.gib(2)], dependsOn: ["chat1"], isProtected: true, claims: ["n1.observer":"observe"], actions: [])
    let second = try OperationSubmission(action: .registrySave, payload: draft.parameters(), identity: capabilities.identity, controller: original.controller)
    try journal.saveOperation(second); try journal.confirmPendingDurable(.operation(second))
    let secondTask: ManagedTask = try call("tasks.submit", second.parameters)
    let secondResult = try verified(second, secondTask); try journal.clearPending(.operation(second))
    guard secondResult.after.revision == 3, secondResult.after.nodes["api_node"]?.role == "integration", secondResult.after.services["observer_service"]?.isProtected == true else { throw ValidationError("新增目录字段没有完整保留") }
    let pending: ManagedTask = try call("tasks.submit", ["key": .string(UUID().uuidString), "action": .string("inspect"), "payload": .object([:])])
    var blockedDraft = secondResult.after; blockedDraft.nodes["n1"]?.label = "不应保存的变更"
    let blocked = try OperationSubmission(action: .registrySave, payload: blockedDraft.parameters(), identity: capabilities.identity, controller: original.controller)
    try journal.saveOperation(blocked); try journal.confirmPendingDurable(.operation(blocked))
    do { let _: ManagedTask = try call("tasks.submit", blocked.parameters); throw ValidationError("待执行任务期间意外保存目录") }
    catch { guard error.localizedDescription.contains("待执行或待核查") else { throw error } }
    let closed: SubmissionWithdrawal = try call("tasks.withdraw", blocked.parameters)
    guard closed.withdrawn, closed.task == nil else { throw ValidationError("被拒绝的原目录请求未能关闭") }
    try journal.clearPending(.operation(blocked))
    let cancelled: ManagedTask = try call("tasks.cancel", ["task_id": .string(pending.id)])
    guard cancelled.status == "cancelled" else { throw ValidationError("隔离排队诊断没有结束") }
    let finalSnapshot: RegistrySnapshot = try call("registry.get"), tasks: [ManagedTask] = try call("tasks.list")
    let final = try RegistryDraft(snapshot: finalSnapshot)
    guard final == secondResult.after, tasks.count == 3, try journal.loadPending() == nil else { throw ValidationError("目录最终状态或任务数不符") }
    try record("result.local.json", ["version": 1, "first_pid": firstPID, "second_pid": ProcessInfo.processInfo.processIdentifier,
        "first_key": original.key, "first_task": first.id, "second_key": second.key, "second_task": secondTask.id, "blocked_key": blocked.key,
        "registry_revision": final.revision, "nodes": final.nodes.count, "services": final.services.count, "task_count": tasks.count,
        "same_task_replay": true, "pending_guard": true, "journal_empty": true, "device_operations": 0])
    print("目录第二进程恢复通过：原key同任务重放、完整字段修订3、待执行保护及撤销，journal为空；设备操作0。")
}
