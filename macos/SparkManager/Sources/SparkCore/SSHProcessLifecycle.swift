import Foundation

final class SSHProcessOperation: @unchecked Sendable {
    let id = UUID()
    private let lock = NSLock()
    private var process: Process?
    private var started = false
    private var cancelled = false
    var isCancelled: Bool { lock.lock(); defer { lock.unlock() }; return cancelled }
    var processID: Int32? { lock.lock(); defer { lock.unlock() }; return process?.isRunning == true ? process?.processIdentifier : nil }

    func launch(_ process: Process) throws {
        lock.lock(); defer { lock.unlock() }
        guard !cancelled else { throw CancellationError() }
        guard !started else { throw ValidationError("同一SSH操作不能重复启动") }
        started = true
        try process.run(); self.process = process
    }
    func cancel() {
        lock.lock(); defer { lock.unlock() }
        guard !cancelled else { return }
        cancelled = true
        if process?.isRunning == true { process?.terminate() }
    }
    func terminate() {
        lock.lock(); defer { lock.unlock() }
        if process?.isRunning == true { process?.terminate() }
    }
    func finished() { lock.lock(); process = nil; lock.unlock() }
}

final class SSHProcessPool: @unchecked Sendable {
    static let shared = SSHProcessPool()
    private let lock = NSLock()
    private var operations: [UUID: SSHProcessOperation] = [:]
    private var closing = false
    private var waiters: [CheckedContinuation<Void, Never>] = []
    var activeCount: Int { lock.lock(); defer { lock.unlock() }; return operations.count }
    var processIDs: [Int32] { lock.lock(); defer { lock.unlock() }; return operations.values.compactMap(\.processID) }

    func launch(_ process: Process, operation: SSHProcessOperation) throws {
        lock.lock(); defer { lock.unlock() }
        guard !closing else { throw CancellationError() }
        try operation.launch(process); operations[operation.id] = operation
    }
    func finished(_ operation: SSHProcessOperation) {
        operation.finished()
        lock.lock()
        operations.removeValue(forKey: operation.id)
        let ready = closing && operations.isEmpty ? waiters : []
        if closing && operations.isEmpty { waiters.removeAll() }
        lock.unlock()
        for waiter in ready { waiter.resume() }
    }
    func shutdown() async {
        beginClosing()
        await withCheckedContinuation { continuation in
            lock.lock()
            if operations.isEmpty { lock.unlock(); continuation.resume() }
            else { waiters.append(continuation); lock.unlock() }
        }
    }
    private func beginClosing() {
        lock.lock(); closing = true; let current = Array(operations.values); lock.unlock()
        for operation in current { operation.cancel() }
    }
}

public enum SSHConnectionLifecycle {
    public static func shutdown() async { await SSHProcessPool.shared.shutdown() }
}
