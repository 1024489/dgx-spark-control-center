import Foundation

private final class NotificationCallbackResult<Value: Sendable>: @unchecked Sendable {
    private let lock = NSLock()
    private var continuation: CheckedContinuation<Value, Error>?
    private var result: Result<Value, Error>?

    func install(_ continuation: CheckedContinuation<Value, Error>) -> Bool {
        lock.lock()
        if let result {
            lock.unlock(); continuation.resume(with: result); return false
        }
        self.continuation = continuation
        lock.unlock(); return true
    }
    func complete(_ result: Result<Value, Error>) {
        lock.lock()
        guard self.result == nil else { lock.unlock(); return }
        self.result = result
        let waiting = continuation; continuation = nil
        lock.unlock()
        waiting?.resume(with: result)
    }
}

@MainActor
public enum NotificationCallback {
    public static func wait<Value: Sendable>(_ start: (@escaping @Sendable (Result<Value, Error>) -> Void) -> Void) async throws -> Value {
        let response = NotificationCallbackResult<Value>()
        return try await withTaskCancellationHandler {
            try Task.checkCancellation()
            return try await withCheckedThrowingContinuation { continuation in
                if response.install(continuation) { start { response.complete($0) } }
            }
        } onCancel: {
            // 只结束本机等待；不替用户选择系统授权，也不重放迟到的结果。
            response.complete(.failure(CancellationError()))
        }
    }
}
