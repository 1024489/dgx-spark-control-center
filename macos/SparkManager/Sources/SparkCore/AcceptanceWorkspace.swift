import Foundation
import Darwin
import CryptoKit

/// 验收目录必须预先建立并显式标记；校验失败时不能回落到正式目录。
public enum AcceptanceWorkspace {
    public static func preferences(directory: URL, defaultDirectory: URL) throws -> UserDefaults {
        if directory.standardizedFileURL.path == defaultDirectory.standardizedFileURL.path { return .standard }
        let digest = SHA256.hash(data: Data(directory.standardizedFileURL.path.utf8)).map { String(format: "%02x", $0) }.joined()
        guard let preferences = UserDefaults(suiteName: "local.sparkmanager.acceptance."+digest) else { throw ValidationError("无法建立独立验收偏好") }
        return preferences
    }
    public static func isRequested(arguments: [String]) -> Bool { arguments.contains { $0 == "--acceptance-directory" || $0.hasPrefix("--acceptance-directory=") } }
    public static func resolve(arguments: [String], defaultDirectory: URL) throws -> URL {
        let indexes = arguments.indices.filter { arguments[$0] == "--acceptance-directory" }
        guard isRequested(arguments: arguments) else { return defaultDirectory }
        guard !arguments.contains(where: { $0.hasPrefix("--acceptance-directory=") }) else { throw ValidationError("验收目录参数不支持等号形式") }
        guard indexes.count == 1, let index = indexes.first, index+1 < arguments.count,
              arguments[index+1].hasPrefix("/") else { throw ValidationError("验收启动需要唯一的绝对数据目录") }
        let chosen = URL(fileURLWithPath: arguments[index+1], isDirectory: true).standardizedFileURL
        guard chosen.path == chosen.resolvingSymlinksInPath().path,
              chosen.path != defaultDirectory.standardizedFileURL.resolvingSymlinksInPath().path else { throw ValidationError("验收目录不能是正式目录或符号链接") }
        let attributes = try FileManager.default.attributesOfItem(atPath: chosen.path)
        guard attributes[.type] as? FileAttributeType == .typeDirectory,
              (attributes[.ownerAccountID] as? NSNumber)?.uint32Value == geteuid(),
              let mode = attributes[.posixPermissions] as? NSNumber, mode.intValue & 0o077 == 0 else { throw ValidationError("验收目录必须私有且归当前用户所有") }
        let marker = chosen.appendingPathComponent(".sparkmanager-acceptance")
        let markerAttributes = try FileManager.default.attributesOfItem(atPath: marker.path)
        guard markerAttributes[.type] as? FileAttributeType == .typeRegular,
              (markerAttributes[.size] as? NSNumber)?.intValue == 27,
              try Data(contentsOf: marker) == Data("sparkmanager.acceptance.v1\n".utf8) else { throw ValidationError("验收目录缺少有效标记") }
        return chosen
    }
}
