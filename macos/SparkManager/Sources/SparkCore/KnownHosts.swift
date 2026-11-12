import Foundation
import Darwin

public struct KnownHostLookup {
    public let target: String
    public let files: [String]
    public let notices: [String]
    public let revocationTarget: String?
}

public struct KnownHostKey: Identifiable {
    public enum Kind: String { case host, revoked, certificateAuthority }
    public var id: String { sourceFile + ":\(line):" + fingerprint + ":" + kind.rawValue }
    public let sourceFile: String
    public let line: Int
    public let algorithm: String
    public let fingerprint: String
    public let kind: Kind
    public let lookupTarget: String
}

public struct KnownHostReport {
    public let target: String
    public let keys: [KnownHostKey]
    public let notices: [String]
}

public enum KnownHostInspector {
    public static func inspect(_ lookup: KnownHostLookup) throws -> KnownHostReport {
        guard !lookup.target.isEmpty, lookup.target.count <= 512, !lookup.target.unicodeScalars.contains(where: { $0.value < 32 }), lookup.files.count <= 32 else { throw ValidationError("指纹查询目标无效") }
        var keys: [KnownHostKey] = []
        for file in lookup.files {
            let url = URL(fileURLWithPath: file)
            let resolved = url.resolvingSymlinksInPath().path
            guard let before = try fileIdentity(resolved) else { continue }
            let requests = [(lookup.target, false)] + (lookup.revocationTarget.map { [($0, true)] } ?? [])
            for (target, revokedOnly) in requests {
                let result = try query(target: target, file: resolved)
                if result.status == 1 && result.output.isEmpty { continue }
                guard result.status == 0 else { throw ValidationError("本机指纹查询失败，请核对主机库格式和权限") }
                for key in try decode(result.output, file: file, target: target) where !revokedOnly || key.kind == .revoked {
                    if !keys.contains(where: { $0.id == key.id }) { keys.append(key) }
                }
            }
            guard url.resolvingSymlinksInPath().path == resolved, try fileIdentity(resolved) == before else { throw ValidationError("指纹库在读取期间变化，请重新查询") }
            guard keys.count <= 128 else { throw ValidationError("主机指纹记录超过展示上限") }
        }
        return KnownHostReport(target: lookup.target, keys: keys, notices: lookup.notices)
    }

    private static func fileIdentity(_ file: String) throws -> [Int64]? {
        var info = stat()
        if lstat(file, &info) != 0 {
            if errno == ENOENT { return nil }
            throw ValidationError("主机指纹库无法读取")
        }
        guard info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG), info.st_uid == geteuid() || info.st_uid == 0,
              info.st_mode & 0o022 == 0, info.st_size >= 0, info.st_size <= 4 * 1_048_576 else { throw ValidationError("主机指纹库身份、权限或大小无效") }
        return [Int64(info.st_dev), Int64(info.st_ino), info.st_size, Int64(info.st_mtimespec.tv_sec), Int64(info.st_mtimespec.tv_nsec), Int64(info.st_ctimespec.tv_sec), Int64(info.st_ctimespec.tv_nsec)]
    }

    private static func query(target: String, file: String) throws -> (status: Int32, output: String) {
        let process = Process(); process.executableURL = URL(fileURLWithPath: "/usr/bin/ssh-keygen")
        process.arguments = ["-F", target, "-l", "-E", "sha256", "-f", file]
        let output = Pipe(), errors = Pipe(); process.standardOutput = output; process.standardError = errors; process.standardInput = FileHandle.nullDevice
        let stdout = ProcessOutput(), stderr = ProcessOutput(), readers = DispatchGroup()
        try process.run()
        readers.enter(); DispatchQueue.global().async { stdout.read(output.fileHandleForReading); readers.leave() }
        readers.enter(); DispatchQueue.global().async { stderr.read(errors.fileHandleForReading); readers.leave() }
        let timeout = DispatchWorkItem { if process.isRunning { process.terminate() } }
        DispatchQueue.global().asyncAfter(deadline: .now() + 8, execute: timeout)
        process.waitUntilExit(); timeout.cancel(); readers.wait()
        _ = try stderr.result()
        guard let text = String(data: try stdout.result(), encoding: .utf8) else { throw ValidationError("指纹工具未返回有效文本") }
        return (process.terminationStatus, text.trimmingCharacters(in: .whitespacesAndNewlines))
    }

    private static func decode(_ output: String, file: String, target: String) throws -> [KnownHostKey] {
        var keys: [KnownHostKey] = [], line: Int?
        var kind = KnownHostKey.Kind.host
        for text in output.components(separatedBy: .newlines) where !text.isEmpty {
            if text.hasPrefix("#") {
                guard let range = text.range(of: " line "), let number = text[range.upperBound...].split(separator: " ").first, let found = Int(number), found > 0 else { throw ValidationError("主机指纹来源行号未确认") }
                line = found
                kind = text.hasSuffix("REVOKED") ? .revoked : text.hasSuffix("CA") ? .certificateAuthority : .host
                continue
            }
            let fields = text.split(whereSeparator: { $0 == " " || $0 == "\t" }).map(String.init)
            guard let index = fields.firstIndex(where: { $0.hasPrefix("SHA256:") }), let line,
                  fields[index].range(of: "^SHA256:[A-Za-z0-9+/]{43}$", options: .regularExpression) != nil else { throw ValidationError("主机指纹回报未确认") }
            let algorithm = index == 2 ? fields[1] : (fields.last ?? "").trimmingCharacters(in: CharacterSet(charactersIn: "()"))
            guard algorithm.range(of: "^[A-Za-z0-9@._+-]{1,80}$", options: .regularExpression) != nil else { throw ValidationError("主机密钥算法未确认") }
            keys.append(KnownHostKey(sourceFile: file, line: line, algorithm: algorithm, fingerprint: fields[index], kind: kind, lookupTarget: target))
        }
        guard !keys.isEmpty else { throw ValidationError("主机指纹未完整返回") }
        return keys
    }
}
