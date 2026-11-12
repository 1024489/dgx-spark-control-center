import Foundation
import Darwin
import SparkCore

func connectionJournalContenderIfRequested() {
    guard CommandLine.arguments.count == 4, CommandLine.arguments[1] == "--connection-lock-contender" else { return }
    do {
        let node = try JSONDecoder().decode(NodeConnection.self, from: Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[3])))
        let operation = try OperationSubmission(action: .recipeArchive, payload: ["recipe_id": .string("recipe"), "expected_revision": .int(1)], identity: "uid:test", controller: node)
        try SubmissionJournal(directory: URL(fileURLWithPath: CommandLine.arguments[2])).saveOperation(operation)
        print("错误：另一进程进入了配置写入窗口"); exit(2)
    } catch {
        if error.localizedDescription.contains("另一应用实例") { print("原共享锁阻止了另一进程创建请求"); exit(0) }
        print("未取得期望的共享锁拒绝：" + error.localizedDescription); exit(3)
    }
}

func connectionPersistenceChecks() throws {
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-connection-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    let journal = SubmissionJournal(directory: directory)
    let file = directory.appendingPathComponent("connections.local.json")
    let original = NodeConnection(id: "head", label: "原连接", host: "192.0.2.11", user: "spark")
    let initial = ConnectionConfig(nodes: [original], controllerNodeId: original.id)
    try journal.updateConnections(initial, replacing: ConnectionConfig())
    let loaded = try journal.loadConnections()
    expect(loaded?.nodes == initial.nodes, "连接配置在同一提交锁内持久保存并回读")
    let permissions = try FileManager.default.attributesOfItem(atPath: file.path)[.posixPermissions] as? NSNumber
    expect(permissions?.intValue == 0o600, "连接文件保持私有权限")
    let operation = try OperationSubmission(action: .recipeArchive, payload: ["recipe_id": .string("recipe"), "expected_revision": .int(1)], identity: "uid:test", controller: original)
    try journal.saveOperation(operation)
    var target = original; target.host = "192.0.2.21"
    let proposed = try initial.upsertingNode(target, replacing: original)
    let before = try Data(contentsOf: file)
    rejects("已有原请求时配置写入拒绝改变其连接") { try journal.updateConnections(proposed, replacing: initial) }
    let afterRejection = try Data(contentsOf: file)
    expect(afterRejection == before, "拒绝修改连接时保留原配置字节")
    try journal.clearPending(.operation(operation))
    var cosmetic = original; cosmetic.label = "其他窗口已更新"
    let concurrent = try initial.upsertingNode(cosmetic, replacing: original)
    try journal.updateConnections(concurrent, replacing: initial)
    rejects("旧应用实例不能覆盖另一个窗口的连接配置") { try journal.updateConnections(proposed, replacing: initial) }
    let contenderNode = directory.appendingPathComponent("contender-node.json")
    try JSONEncoder().encode(original).write(to: contenderNode)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: contenderNode.path)
    var childRejected = false
    let protected = SubmissionJournal(directory: directory, syncDirectoryDescriptor: { descriptor in
        let process = Process(); process.executableURL = URL(fileURLWithPath: CommandLine.arguments[0])
        process.arguments = ["--connection-lock-contender", directory.path, contenderNode.path]
        let pipe = Pipe(); process.standardOutput = pipe; process.standardError = pipe
        do {
            try process.run()
            let timeout = DispatchWorkItem { if process.isRunning { process.terminate() } }
            DispatchQueue.global().asyncAfter(deadline: .now() + 8, execute: timeout)
            process.waitUntilExit(); timeout.cancel()
            let output = String(data: pipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
            childRejected = process.terminationStatus == 0 && output.contains("共享锁阻止")
        } catch { childRejected = false }
        return Darwin.fsync(descriptor)
    })
    try protected.updateConnections(proposed, replacing: concurrent)
    expect(childRejected, "配置写入和目录同步期间，真实第二进程不能插入待确认请求")
    rejects("反向交错时旧实例不能在新配置上创建原目标请求") { try journal.saveOperation(operation) }
    expect(!FileManager.default.fileExists(atPath: journal.fileURL.path), "被拒绝的旧实例没有创建请求主记录")
    var final = proposed; final.nodes[0].label = "目录同步重试"
    let failedSync = SubmissionJournal(directory: directory, syncDirectoryDescriptor: { _ in -1 })
    rejects("连接文件替换后目录同步失败不能报告保存成功") { try failedSync.updateConnections(final, replacing: proposed) }
    try journal.updateConnections(final, replacing: proposed)
    let finalLoaded = try journal.loadConnections()
    expect(finalLoaded?.nodes == final.nodes, "同一连接配置可在同步失败后重试并确认持久性")
    let saved = directory.appendingPathComponent("saved.json")
    try FileManager.default.moveItem(at: file, to: saved)
    try FileManager.default.createSymbolicLink(at: file, withDestinationURL: saved)
    rejects("连接配置不能通过符号链接读取") { _ = try journal.loadConnections() }
}
