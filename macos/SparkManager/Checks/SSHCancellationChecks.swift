import Foundation
import Darwin
@testable import SparkCore

func sshCancellationChecks() throws {
    expect(ManagementClient.responseTimeout(for: "maintenance.recovery.readiness") == 90 && ManagementClient.responseTimeout(for: "system.capabilities") == 25, "仅恢复准备查询延长SSH等待")
    func sleeper() -> Process {
        let process = Process(); process.executableURL = URL(fileURLWithPath: "/bin/sleep"); process.arguments = ["30"]
        process.standardInput = FileHandle.nullDevice; process.standardOutput = FileHandle.nullDevice; process.standardError = FileHandle.nullDevice
        return process
    }
    let pool = SSHProcessPool()
    let beforeLaunch = SSHProcessOperation(); beforeLaunch.cancel()
    let neverStarted = sleeper()
    rejects("取消先于启动时不能创建SSH子进程") { try pool.launch(neverStarted, operation: beforeLaunch) }
    expect(!neverStarted.isRunning && pool.activeCount == 0, "预取消不登记虚假在途进程")

    let sentinel = sleeper(); try sentinel.run()
    defer { if sentinel.isRunning { sentinel.terminate() }; sentinel.waitUntilExit() }
    let owned = sleeper(), operation = SSHProcessOperation()
    try pool.launch(owned, operation: operation)
    let started = ProcessInfo.processInfo.systemUptime
    operation.cancel(); owned.waitUntilExit(); pool.finished(operation)
    expect(!owned.isRunning && pool.activeCount == 0 && ProcessInfo.processInfo.systemUptime-started < 2, "采样取消实际终止所属子进程并回收登记")
    expect(sentinel.isRunning, "取消只影响所属进程，不影响未登记的其他进程")
    operation.cancel(); operation.cancel()
    expect(sentinel.isRunning, "进程结束后的重复取消保持幂等")

    let pending = sleeper(), pendingOperation = SSHProcessOperation()
    try pool.launch(pending, operation: pendingOperation)
    let completed = DispatchSemaphore(value: 0)
    Task.detached { await pool.shutdown(); completed.signal() }
    expect(completed.wait(timeout: .now()+0.1) == .timedOut, "应用关闭等待进程与管道收尾，不仅发送信号就算完成")
    pending.waitUntilExit(); pool.finished(pendingOperation)
    expect(completed.wait(timeout: .now()+2) == .success && !pending.isRunning && pool.activeCount == 0, "收尾登记完成后才结束关闭等待")
    let rejected = sleeper()
    rejects("应用关闭开始后不能启动新的SSH进程") { try pool.launch(rejected, operation: SSHProcessOperation()) }
    expect(!rejected.isRunning && sentinel.isRunning, "关闭门禁不创建替代进程也不伤及其他进程")
}
