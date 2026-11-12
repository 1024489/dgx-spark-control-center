import Foundation
import Darwin
import CryptoKit
@testable import SparkCore

@MainActor
func liveSSHCancellationChecks(configurationURL: URL, programURL: URL) async throws {
    let original = try Data(contentsOf: configurationURL), config = try ConnectionConfig.decode(original)
    guard config.nodes.count == 2, SSHProcessPool.shared.activeCount == 0 else { throw ValidationError("取消验收需要原双机配置且本验收进程没有其他在途SSH") }
    let program = try String(contentsOf: programURL, encoding: .utf8)
    let slow = program + "\nimport time\ntime.sleep(12)\n"
    var receipt: [String: Any] = ["version": 1, "original_node_ids": config.nodes.map(\.id), "model_requests": false, "configurations_saved": false, "resource_history_written": false]
    func alive(_ id: Int32) -> Bool { kill(id, 0) == 0 || errno != ESRCH }
    func task(_ node: NodeConnection) -> Task<DeviceSample, Error> {
        Task { try await ReadOnlySampler.sample(node: node, program: slow) }
    }
    do {
        let sample = task(config.nodes[1])
        try await Task.sleep(nanoseconds: 2_000_000_000)
        let ids = SSHProcessPool.shared.processIDs
        guard ids.count == 1, ids.allSatisfy(alive) else { sample.cancel(); throw ValidationError("未取得唯一真实在途SSH，不能把未启动当作取消通过") }
        let started = ProcessInfo.processInfo.systemUptime
        sample.cancel()
        do { _ = try await sample.value; throw ValidationError("被取消的采样意外返回成功") }
        catch is CancellationError {}
        let elapsed = ProcessInfo.processInfo.systemUptime-started
        guard elapsed < 3, SSHProcessPool.shared.activeCount == 0, ids.allSatisfy({ !alive($0) }) else { throw ValidationError("采样取消没有及时清理所属SSH进程与登记") }
        receipt["sample_cancel_pids"] = ids; receipt["sample_cancel_elapsed"] = elapsed
        receipt["sample_cancel_confirmed"] = true
        print("真实采样取消通过：原SSH退出、登记清空，未返回伪造设备失败。")

        // 使用管理调用相同的默认Transport路径，临时stdin只等待并返回标记，不调用任何管理RPC。
        let ordinarySource = Data("import time\ntime.sleep(6)\nprint('native-ordinary-transport-completed')\n".utf8)
        let ordinary = Task { try await SSHTransport.exchange(arguments: SSHCommand.readOnly(config.nodes[0]), input: ordinarySource) }
        try await Task.sleep(nanoseconds: 2_000_000_000)
        let ordinaryIDs = SSHProcessPool.shared.processIDs
        guard ordinaryIDs.count == 1 else { throw ValidationError("普通Transport未处于预期在途阶段") }
        ordinary.cancel()
        try await Task.sleep(nanoseconds: 200_000_000)
        guard ordinaryIDs.allSatisfy(alive) else { throw ValidationError("普通Transport被Task取消提前中断，管理通道语义改变") }
        let response = try await ordinary.value
        guard String(data: response, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) == "native-ordinary-transport-completed",
              SSHProcessPool.shared.activeCount == 0, ordinaryIDs.allSatisfy({ !alive($0) }) else { throw ValidationError("普通Transport回执或正常收尾未确认") }
        receipt["ordinary_task_cancel_did_not_interrupt"] = true; receipt["ordinary_reply_confirmed"] = true
        print("普通Transport语义通过：Task取消未截断回执，完成后原进程退出。")

        let first = task(config.nodes[0]), second = task(config.nodes[1])
        try await Task.sleep(nanoseconds: 2_000_000_000)
        let closingIDs = SSHProcessPool.shared.processIDs
        guard closingIDs.count == 2, closingIDs.allSatisfy(alive) else { first.cancel(); second.cancel(); throw ValidationError("全局收尾未取得两条真实在途SSH") }
        let closing = ProcessInfo.processInfo.systemUptime
        await SSHConnectionLifecycle.shutdown()
        for pending in [first,second] {
            do { _ = try await pending.value; throw ValidationError("关闭后的采样意外返回成功") }
            catch is CancellationError {}
        }
        let closeElapsed = ProcessInfo.processInfo.systemUptime-closing
        guard closeElapsed < 3, SSHProcessPool.shared.activeCount == 0, closingIDs.allSatisfy({ !alive($0) }) else { throw ValidationError("全局关闭后仍有原SSH或未回收登记") }
        do { _ = try await ReadOnlySampler.sample(node: config.nodes[0], program: program); throw ValidationError("关闭后错误启动了新SSH") }
        catch is CancellationError {}
        guard SSHProcessPool.shared.activeCount == 0 else { throw ValidationError("关闭门禁留下新登记") }
        receipt["shutdown_pids"] = closingIDs; receipt["shutdown_elapsed"] = closeElapsed
        receipt["shutdown_waited_and_drained"] = true; receipt["new_launch_after_shutdown_rejected"] = true
        guard try Data(contentsOf: configurationURL) == original else { throw ValidationError("取消验收期间原连接配置变化") }
        receipt["configuration_unchanged"] = true
        receipt["configuration_sha256"] = SHA256.hash(data: original).map { String(format: "%02x", $0) }.joined()
        let destination = configurationURL.deletingLastPathComponent().appendingPathComponent("native-ssh-cancellation-"+UUID().uuidString+".local.json")
        try JSONSerialization.data(withJSONObject: receipt, options: [.prettyPrinted,.sortedKeys]).write(to: destination, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: destination.path)
        print("SSH真实取消与关闭验收通过：双机所属进程和管道收尾、关闭后拒新连接；未写真实历史或模型请求。证据："+destination.lastPathComponent)
    } catch {
        await SSHConnectionLifecycle.shutdown()
        throw error
    }
}
