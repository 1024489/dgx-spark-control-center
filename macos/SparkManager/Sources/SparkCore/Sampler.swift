import Foundation
import Darwin

public enum SafePipeWriter {
    public static func write(_ data: Data, to handle: FileHandle) throws {
        // 仅对当前管道禁用 SIGPIPE，断管由 write 抛错，不改全局信号策略。
        guard fcntl(handle.fileDescriptor, F_SETNOSIGPIPE, 1) != -1 else {
            throw ValidationError("无法设置安全的子进程输入管道")
        }
        try handle.write(contentsOf: data)
    }
}

final class ProcessOutput {
    private let lock = NSLock()
    private var storage = Data()
    private var exceeded = false
    func read(_ handle: FileHandle) {
        while true {
            let data = handle.readData(ofLength: 16384)
            if data.isEmpty { break }
            lock.lock()
            if storage.count + data.count <= 2 * 1024 * 1024 { storage.append(data) } else { exceeded = true }
            lock.unlock()
        }
    }
    func result() throws -> Data {
        lock.lock(); defer { lock.unlock() }
        if exceeded { throw ValidationError("设备响应超过限制") }
        return storage
    }
}

public enum ReadOnlySampler {
    public static func sample(node: NodeConnection, program: String) async throws -> DeviceSample {
        let arguments = try SSHCommand.readOnly(node)
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
        let config = try encoder.encode(ProbeConfig(diskPath: node.diskPath, probes: node.probes))
        let tail = "\nimport base64\nprint(json.dumps(sample(json.loads(base64.b64decode('" + config.base64EncodedString() + "'))),ensure_ascii=False))\n"
        let payload = Data((program + tail).utf8)
        let operation = SSHProcessOperation()
        return try await withTaskCancellationHandler {
            try Task.checkCancellation()
            let data = try await SSHTransport.exchange(arguments: arguments, input: payload, operation: operation)
            try Task.checkCancellation()
            return try DeviceSample.decode(data)
        } onCancel: { operation.cancel() }
    }
    private struct ProbeConfig: Encodable { let diskPath: String; let probes: [Probe] }
}

enum SSHTransport {
    static func exchange(arguments: [String], input payload: Data, operation: SSHProcessOperation = SSHProcessOperation(), timeout: TimeInterval = 25) async throws -> Data {
        return try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .utility).async {
                do {
                    let data = try perform(arguments: arguments, input: payload, operation: operation, timeout: timeout)
                    continuation.resume(returning: data)
                } catch { continuation.resume(throwing: error) }
            }
        }
    }
    private static func perform(arguments: [String], input payload: Data, operation: SSHProcessOperation, timeout: TimeInterval) throws -> Data {
        let process = Process(); process.executableURL = URL(fileURLWithPath: "/usr/bin/ssh"); process.arguments = arguments
        let output = Pipe(), errors = Pipe(), input = Pipe()
        process.standardOutput = output; process.standardError = errors; process.standardInput = input
        let stdout = ProcessOutput(), stderr = ProcessOutput(), readers = DispatchGroup()
        try SSHProcessPool.shared.launch(process, operation: operation)
        defer { SSHProcessPool.shared.finished(operation) }
        readers.enter(); DispatchQueue.global().async { stdout.read(output.fileHandleForReading); readers.leave() }
        readers.enter(); DispatchQueue.global().async { stderr.read(errors.fileHandleForReading); readers.leave() }
        let timeoutWork = DispatchWorkItem { operation.terminate() }
        DispatchQueue.global().asyncAfter(deadline: .now()+timeout, execute: timeoutWork)
        var inputError: Error?
        do { try SafePipeWriter.write(payload, to: input.fileHandleForWriting) }
        catch { inputError = error; operation.terminate() }
        try? input.fileHandleForWriting.close()
        process.waitUntilExit(); timeoutWork.cancel(); readers.wait()
        if operation.isCancelled { throw CancellationError() }
        guard process.terminationStatus == 0 else {
            let message = String(data: try stderr.result(), encoding: .utf8) ?? ""
            if message.contains("Host key verification failed") { throw ValidationError("SSH 主机指纹未信任或有变化，请先核对") }
            if message.contains("Permission denied") { throw ValidationError("SSH 认证未通过，请检查用户和密钥授权") }
            throw ValidationError("SSH 或远端采样失败，不能据此判断设备关机")
        }
        if let inputError { throw inputError }
        return try stdout.result()
    }
}
