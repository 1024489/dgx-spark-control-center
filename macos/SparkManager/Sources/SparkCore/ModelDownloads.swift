import Foundation
import CryptoKit

private let downloadID = "^[0-9a-f]{32}$", downloadHash = "^[0-9a-f]{64}$"
private func downloadRequire(_ condition: Bool) throws {
    guard condition else { throw ValidationError("下载身份、完整性或当前计划不一致") }
}
private func downloadObject(_ value: RPCValue?) throws -> [String: RPCValue] {
    guard case let .object(v) = value else { throw ValidationError("下载对象缺失或格式无效") }; return v
}
private func downloadFields(_ raw: [String: RPCValue], _ keys: Set<String>) throws {
    guard Set(raw.keys) == keys else { throw ValidationError("下载字段缺失或当前应用不支持") }
}
private func downloadText(_ value: RPCValue?, maximum: Int = 200, pattern: String? = nil) throws -> String {
    guard case let .string(v) = value, !v.isEmpty, v.utf8.count <= maximum, !v.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 }), pattern == nil || v.range(of: pattern!, options: .regularExpression) != nil else { throw ValidationError("下载文本、编号或指纹无效") }; return v
}
private func downloadInt(_ value: RPCValue?, minimum: Int = 0, maximum: Int = Int.max) throws -> Int {
    guard case let .int(v) = value, (minimum...maximum).contains(v) else { throw ValidationError("下载整数、大小或报告修订无效") }; return v
}
private func downloadTime(_ value: RPCValue?) throws -> Double {
    let n: Double
    switch value { case let .int(v): n = Double(v); case let .number(v): n = v; default: throw ValidationError("下载确认时间无效") }
    guard n.isFinite, (0...253_402_300_799).contains(n) else { throw ValidationError("下载确认时间超限") }; return n
}
private func downloadBool(_ value: RPCValue?) throws -> Bool {
    guard case let .bool(v) = value else { throw ValidationError("下载能力或状态缺失") }; return v
}
private func downloadArray(_ value: RPCValue?, maximum: Int) throws -> [RPCValue] {
    guard case let .array(v) = value, v.count <= maximum else { throw ValidationError("下载列表缺失或超限") }; return v
}
private func downloadHosts(_ value: RPCValue?) throws -> [String] {
    let hosts = try downloadArray(value, maximum: 32).map { try downloadText($0, maximum: 253) }
    try downloadRequire(!hosts.isEmpty && Set(hosts).count == hosts.count)
    for host in hosts {
        let parts = host.split(separator: ".", omittingEmptySubsequences: false)
        try downloadRequire(parts.count >= 2 && parts.last?.allSatisfy(\.isNumber) == false && parts.allSatisfy { $0.range(of: "^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", options: .regularExpression) != nil })
    }
    return hosts
}
private func downloadCanonical(_ value: RPCValue, field: String? = nil) throws -> String {
    // Python确认计划的两个时间字段始终为float，JSON整秒解码后仍按.0核对。
    if field == "checked_at" || field == "expires_at" { return String(try downloadTime(value)) }
    switch value {
    case let .object(v): return "{" + (try v.keys.sorted().map { try downloadCanonical(.string($0)) + ":" + downloadCanonical(v[$0]!, field: $0) }).joined(separator: ",") + "}"
    case let .array(v): return "[" + (try v.map { try downloadCanonical($0) }).joined(separator: ",") + "]"
    case let .int(v): return String(v)
    case .number: throw ValidationError("下载指纹出现不支持的浮点字段")
    default:
        let encoder = JSONEncoder(); encoder.outputFormatting = [.withoutEscapingSlashes]
        return String(decoding: try encoder.encode(value), as: UTF8.self)
    }
}
private func downloadSHA(_ value: RPCValue) throws -> String {
    SHA256.hash(data: Data(try downloadCanonical(value).utf8)).map { String(format: "%02x", $0) }.joined()
}
private func downloadRoot(_ value: RPCValue?) throws -> String {
    let root = try downloadObject(value); try downloadFields(root, ["path", "identity"])
    let path = try downloadText(root["path"], maximum: 16_384), parts = path.split(separator: "/", omittingEmptySubsequences: false)
    try downloadRequire(path.hasPrefix("/") && !path.hasSuffix("/") && !path.contains("\\") && parts.dropFirst().allSatisfy { !$0.isEmpty && $0 != "." && $0 != ".." })
    let identity = try downloadObject(root["identity"]); try downloadFields(identity, ["device", "inode"])
    _ = try downloadInt(identity["device"]); _ = try downloadInt(identity["inode"], minimum: 1); return path
}

public struct ModelDownloadManifest {
    public struct File: Identifiable {
        public var id: String { path }
        public let raw: [String: RPCValue], path: String, url: String, sha256: String, bytes: Int
    }
    public let raw: [String: RPCValue], files: [File], sourceRevision: String, sha256: String, totalBytes: Int
    public init(raw: [String: RPCValue], allowedHosts: [String]) throws {
        try downloadFields(raw, ["schema_version", "source_revision", "files"]); try downloadRequire(raw["schema_version"] == .int(1))
        let hosts = try downloadHosts(.array(allowedHosts.map(RPCValue.string)))
        self.raw = raw; sourceRevision = try downloadText(raw["source_revision"], pattern: "^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
        var paths = Set<String>(), total = 0
        files = try downloadArray(raw["files"], maximum: 512).map { value in
            let file = try downloadObject(value); try downloadFields(file, ["path", "url", "size", "sha256"])
            let path = try downloadText(file["path"], maximum: 1024), pieces = path.split(separator: "/", omittingEmptySubsequences: false)
            try downloadRequire(!path.hasPrefix("/") && !path.contains("\\") && (1...16).contains(pieces.count) && pieces.allSatisfy { !$0.isEmpty && $0 != "." && $0 != ".." && $0.utf8.count <= 255 } && paths.insert(path).inserted)
            let url = try downloadText(file["url"], maximum: 4096)
            guard url.unicodeScalars.allSatisfy({ (33...126).contains($0.value) }), !url.contains("\\"), !url.contains("?"), !url.contains("#"), url.range(of: "%(?![0-9a-fA-F]{2})", options: .regularExpression) == nil, let parsed = URLComponents(string: url), parsed.scheme == "https", let host = parsed.host, hosts.contains(host), parsed.user == nil, parsed.password == nil, parsed.port == nil || parsed.port == 443 else { throw ValidationError("请选择已登记的HTTPS来源，地址不能带认证、查询参数或片段") }
            let bytes = try downloadInt(file["size"]), digest = try downloadText(file["sha256"], pattern: downloadHash)
            let (sum, overflow) = total.addingReportingOverflow(bytes); try downloadRequire(!overflow); total = sum
            if bytes == 0 { try downloadRequire(digest == SHA256.hash(data: Data()).map { String(format: "%02x", $0) }.joined()) }
            return File(raw: file, path: path, url: url, sha256: digest, bytes: bytes)
        }
        try downloadRequire(!files.isEmpty)
        for path in paths {
            let parts = path.split(separator: "/")
            for length in 1..<parts.count { try downloadRequire(!paths.contains(parts.prefix(length).joined(separator: "/"))) }
        }
        try downloadRequire(try downloadCanonical(.object(raw)).utf8.count <= 512*1024)
        sha256 = try downloadSHA(.object(raw)); totalBytes = total
    }
}

public struct ModelDownloadCatalog: Decodable {
    public let nodeID: String, roots: [String: String], allowedHosts: [String], reserveBytes: Int, canDownload: Bool
    public init(raw: [String: RPCValue]) throws {
        try downloadFields(raw, ["catalog", "can_download"]); let value = try downloadObject(raw["catalog"])
        try downloadFields(value, ["node_id", "generation", "expected_boot", "policy_sha256", "component_digest", "transport_pin", "roots", "allowed_hosts", "reserve_bytes", "enabled"])
        nodeID = try downloadText(value["node_id"], maximum: 128); _ = try downloadText(value["generation"], maximum: 128)
        _ = try downloadText(value["expected_boot"], pattern: "^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
        for key in ["policy_sha256", "component_digest", "transport_pin"] { _ = try downloadText(value[key], pattern: downloadHash) }
        let registered = try downloadObject(value["roots"]); try downloadRequire(registered.count <= 16)
        allowedHosts = registered.isEmpty && value["allowed_hosts"] == .array([]) ? [] : try downloadHosts(value["allowed_hosts"]); reserveBytes = try downloadInt(value["reserve_bytes"], minimum: 1024*1024*1024)
        var parsed: [String: String] = [:]
        for (key, root) in registered { _ = try downloadText(.string(key), maximum: 128); parsed[key] = try downloadRoot(root) }
        roots = parsed; let enabled = try downloadBool(value["enabled"]), allowed = try downloadBool(raw["can_download"]); canDownload = enabled && allowed && !roots.isEmpty && !allowedHosts.isEmpty
    }
    public init(from decoder: Decoder) throws { try self.init(raw: downloadObject(RPCValue(from: decoder))) }
}

public struct ModelDownloadPlan: Decodable {
    public let raw: [String: RPCValue], manifest: ModelDownloadManifest, actor: String, nodeID: String, rootID: String, rootPath: String, planSHA256: String, totalBytes: Int, reserveBytes: Int, checkedAt: Double, expiresAt: Double
    public var parameters: [String: RPCValue] { raw.filter { ["node_id", "root_id", "manifest", "checked_at", "plan_sha256"].contains($0.key) } }
    public init(raw: [String: RPCValue]) throws {
        try downloadFields(raw, ["version", "actor", "node_id", "root_id", "manifest", "manifest_sha256", "total_bytes", "file_count", "reserve_bytes", "available_bytes", "deployable", "registry_revision", "registry_sha256", "spec", "checked_at", "expires_at", "plan_sha256"])
        self.raw = raw; actor = try downloadText(raw["actor"]); nodeID = try downloadText(raw["node_id"], maximum: 128); rootID = try downloadText(raw["root_id"], maximum: 128)
        let spec = try downloadObject(raw["spec"]); try downloadFields(spec, ["node_id", "generation", "expected_boot", "policy_sha256", "component_digest", "transport_pin", "root_id", "root", "allowed_hosts", "reserve_bytes"])
        _ = try downloadText(spec["generation"], maximum: 128); _ = try downloadText(spec["expected_boot"], pattern: "^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
        for key in ["policy_sha256", "component_digest", "transport_pin"] { _ = try downloadText(spec[key], pattern: downloadHash) }
        rootPath = try downloadRoot(spec["root"]); manifest = try ModelDownloadManifest(raw: downloadObject(raw["manifest"]), allowedHosts: downloadHosts(spec["allowed_hosts"]))
        totalBytes = try downloadInt(raw["total_bytes"]); reserveBytes = try downloadInt(raw["reserve_bytes"]); _ = try downloadInt(raw["registry_revision"], minimum: 1); _ = try downloadText(raw["registry_sha256"], pattern: downloadHash)
        checkedAt = try downloadTime(raw["checked_at"]); expiresAt = try downloadTime(raw["expires_at"]); planSHA256 = try downloadText(raw["plan_sha256"], pattern: downloadHash)
        try downloadRequire(raw["version"] == .int(1) && spec["node_id"] == raw["node_id"] && spec["root_id"] == raw["root_id"] && spec["reserve_bytes"] == raw["reserve_bytes"] && totalBytes == manifest.totalBytes && raw["manifest_sha256"] == .string(manifest.sha256) && raw["file_count"] == .int(manifest.files.count) && raw["available_bytes"] == .null && raw["deployable"] == .bool(false) && expiresAt == checkedAt+120)
        try downloadRequire(planSHA256 == downloadSHA(.object(raw.filter { $0.key != "plan_sha256" })))
    }
    public init(from decoder: Decoder) throws { try self.init(raw: downloadObject(RPCValue(from: decoder))) }
    public func validate(nodeID: String, rootID: String, manifest: ModelDownloadManifest) throws {
        try downloadRequire(self.nodeID == nodeID && self.rootID == rootID && self.manifest.raw == manifest.raw)
    }
}

public struct ModelDownloadResumePlan: Decodable {
    public let raw: [String: RPCValue], taskID: String, actor: String, nodeID: String, rootID: String, bootID: String, requestSHA256: String, planSHA256: String, totalBytes: Int, committedBytes: Int, reportRevision: Int?, checkedAt: Double, expiresAt: Double
    public var parameters: [String: RPCValue] { raw.filter { ["task_id", "checked_at", "plan_sha256"].contains($0.key) } }
    public init(raw: [String: RPCValue]) throws {
        try downloadFields(raw, ["version", "actor", "task_id", "original_plan_sha256", "request_sha256", "node_id", "root_id", "generation", "expected_boot", "report_revision", "command_id", "method", "dispatched", "total_bytes", "committed_bytes", "node_state", "checked_at", "expires_at", "plan_sha256"])
        self.raw = raw; taskID = try downloadText(raw["task_id"], pattern: downloadID); actor = try downloadText(raw["actor"]); nodeID = try downloadText(raw["node_id"], maximum: 128); rootID = try downloadText(raw["root_id"], maximum: 128)
        bootID = try downloadText(raw["expected_boot"], pattern: "^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$"); _ = try downloadText(raw["generation"], maximum: 128)
        requestSHA256 = try downloadText(raw["request_sha256"], pattern: downloadHash); _ = try downloadText(raw["original_plan_sha256"], pattern: downloadHash); planSHA256 = try downloadText(raw["plan_sha256"], pattern: downloadHash)
        if raw["command_id"] != .null { _ = try downloadText(raw["command_id"], pattern: downloadID) }
        let sent = try downloadBool(raw["dispatched"]); reportRevision = raw["report_revision"] == .null ? nil : try downloadInt(raw["report_revision"], minimum: 1)
        totalBytes = try downloadInt(raw["total_bytes"]); committedBytes = try downloadInt(raw["committed_bytes"], maximum: totalBytes)
        checkedAt = try downloadTime(raw["checked_at"]); expiresAt = try downloadTime(raw["expires_at"])
        let state = try downloadText(raw["node_state"])
        try downloadRequire(raw["version"] == .int(1) && expiresAt == checkedAt+120 && raw["method"] == .string(sent ? "download.resume" : "download.run") && (sent ? reportRevision != nil && ["creating", "running", "paused", "needs_attention", "succeeded"].contains(state) : reportRevision == nil && state == "not_started" && committedBytes == 0))
        try downloadRequire(planSHA256 == downloadSHA(.object(raw.filter { $0.key != "plan_sha256" })))
    }
    public init(from decoder: Decoder) throws { try self.init(raw: downloadObject(RPCValue(from: decoder))) }
    public func validate(task: ManagedTask) throws {
        try checkDownloadPayload(.downloadModel, task.payload)
        try downloadRequire(task.action == "download_model" && ["paused", "needs_attention"].contains(task.status) && task.id == taskID && task.payload["node_id"] == .string(nodeID) && task.payload["root_id"] == .string(rootID) && task.payload["plan_sha256"] == raw["original_plan_sha256"])
        let manifest = try downloadObject(task.payload["manifest"]), files = try downloadArray(manifest["files"], maximum: 512)
        var total = 0
        for file in files { let bytes = try downloadInt(downloadObject(file)["size"]); let (sum, overflow) = total.addingReportingOverflow(bytes); try downloadRequire(!overflow); total = sum }
        try downloadRequire(total == totalBytes)
    }
}

public struct ModelDownloadProgress {
    public let committedBytes: Int, totalBytes: Int, reportRevision: Int, nodeState: String, reason: String?, updatedAt: Double, assetRegistered: Bool
    public init(task: ManagedTask, checkpoints: [String: RPCValue]) throws {
        try checkDownloadPayload(.downloadModel, task.payload); let value = try downloadObject(checkpoints["download-result"]), plan = try downloadObject(checkpoints["download-plan"])
        try downloadFields(value, ["node_id", "task_id", "action_id", "request_sha256", "manifest_sha256", "report_revision", "committed_bytes", "total_bytes", "initialized", "reason", "updated_at", "node_state", "asset_id", "deployable"])
        try downloadFields(plan, ["plan_sha256", "node_id", "root_id", "manifest_sha256", "total_bytes", "request_sha256"])
        _ = try downloadText(value["action_id"], pattern: downloadID); _ = try downloadText(value["request_sha256"], pattern: downloadHash); _ = try downloadText(value["manifest_sha256"], pattern: downloadHash)
        try downloadRequire(task.action == "download_model" && value["task_id"] == .string(task.id) && value["node_id"] == task.payload["node_id"] && plan["node_id"] == task.payload["node_id"] && plan["root_id"] == task.payload["root_id"] && plan["plan_sha256"] == task.payload["plan_sha256"] && value["request_sha256"] == plan["request_sha256"] && value["manifest_sha256"] == plan["manifest_sha256"] && value["total_bytes"] == plan["total_bytes"] && value["deployable"] == .bool(false))
        var foundIntent = false
        for name in ["download-intent", "download-current-intent"] {
            if let raw = checkpoints[name] {
                let intent = try downloadObject(raw)
                try downloadRequire(intent["action_id"] == value["action_id"] && intent["request_sha256"] == value["request_sha256"])
                foundIntent = true
            }
        }
        try downloadRequire(foundIntent)
        let manifestRaw = try downloadObject(task.payload["manifest"]), files = try downloadArray(manifestRaw["files"], maximum: 512)
        let hosts = try files.map { file -> String in let raw = try downloadObject(file); let url = try downloadText(raw["url"], maximum: 4096); guard let host = URLComponents(string: url)?.host else { throw ValidationError("原清单来源缺失") }; return host }
        let manifest = try ModelDownloadManifest(raw: manifestRaw, allowedHosts: Array(Set(hosts)).sorted())
        try downloadRequire(value["manifest_sha256"] == .string(manifest.sha256) && value["total_bytes"] == .int(manifest.totalBytes))
        totalBytes = try downloadInt(value["total_bytes"]); committedBytes = try downloadInt(value["committed_bytes"], maximum: totalBytes); reportRevision = try downloadInt(value["report_revision"], minimum: 1); updatedAt = try downloadTime(value["updated_at"]); nodeState = try downloadText(value["node_state"])
        try downloadRequire(["creating", "running", "paused", "needs_attention", "succeeded", "cancelled"].contains(nodeState))
        let initialized = try downloadBool(value["initialized"]); try downloadRequire(initialized || committedBytes == 0)
        reason = value["reason"] == .null ? nil : try downloadText(value["reason"])
        if let reason { try downloadRequire(["network_or_source_unconfirmed", "authority_or_integrity_unconfirmed", "insufficient_space", "pause_requested", "cancel_requested"].contains(reason)) }
        if nodeState == "succeeded" { try downloadRequire(initialized && committedBytes == totalBytes && reason == nil) }
        if ["creating", "running"].contains(nodeState) { try downloadRequire(reason == nil) }
        assetRegistered = value["asset_id"] == .string(task.id)
        try downloadRequire(value["asset_id"] == .null || assetRegistered)
        if task.status == "succeeded" { try downloadRequire(assetRegistered && nodeState == "succeeded" && initialized && committedBytes == totalBytes && reason == nil) }
        if assetRegistered { try downloadRequire(task.status == "succeeded") }
    }
}

public extension ControllerCapabilities {
    var allowsDownloadRead: Bool { downloadTasks == true && role == "admin" }
    func allowsDownload(_ action: ManagedOperation, withdrawal: Bool = false) -> Bool {
        guard action.isDownloadOperation, allowsDownloadRead, downloadTaskActions?.contains(action.rawValue) == true else { return false }
        return withdrawal || action == .pauseDownload || (downloadModels == true && (action != .resumeDownload || downloadResume == true))
    }
}
public extension OperationSubmission {
    init(download plan: ModelDownloadPlan, identity: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        try downloadRequire(identity == plan.actor && (0...120).contains(now.timeIntervalSince(receivedAt)))
        key = UUID().uuidString; action = .downloadModel; payload = try JSONDecoder().decode([String: RPCValue].self, from: JSONEncoder().encode(plan.parameters)); self.identity = identity; self.controller = controller; createdAt = receivedAt; catalogRevision = nil; runtimePlanVersion = nil; modelPlanVersion = nil; try validate()
    }
    init(resume plan: ModelDownloadResumePlan, task: ManagedTask, identity: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        try plan.validate(task: task); try downloadRequire(identity == plan.actor && (0...120).contains(now.timeIntervalSince(receivedAt)))
        key = UUID().uuidString; action = .resumeDownload; payload = try JSONDecoder().decode([String: RPCValue].self, from: JSONEncoder().encode(plan.parameters)); self.identity = identity; self.controller = controller; createdAt = receivedAt; catalogRevision = nil; runtimePlanVersion = nil; modelPlanVersion = nil; try validate()
    }
    func validateDownloadPreview(_ plan: ModelDownloadPlan) throws {
        try downloadRequire(action == .downloadModel && identity == plan.actor && payload == JSONDecoder().decode([String: RPCValue].self, from: JSONEncoder().encode(plan.parameters)))
    }
}
func checkDownloadPayload(_ action: ManagedOperation, _ payload: [String: RPCValue]) throws {
    if action == .pauseDownload { try downloadFields(payload, ["task_id"]); _ = try downloadText(payload["task_id"], pattern: downloadID); return }
    if action == .resumeDownload { try downloadFields(payload, ["task_id", "checked_at", "plan_sha256"]); _ = try downloadText(payload["task_id"], pattern: downloadID) }
    else {
        try downloadFields(payload, ["node_id", "root_id", "manifest", "checked_at", "plan_sha256"]); _ = try downloadText(payload["node_id"], maximum: 128); _ = try downloadText(payload["root_id"], maximum: 128)
        let manifest = try downloadObject(payload["manifest"]), files = try downloadArray(manifest["files"], maximum: 512)
        // journal不持有目录策略；只提取严格HTTPS清单的域名作结构复核，服务端重试前重新核对原策略。
        let hosts = try files.map { item -> String in let file = try downloadObject(item); let url = try downloadText(file["url"], maximum: 4096); guard let host = URLComponents(string: url)?.host else { throw ValidationError("下载记录来源缺失") }; return host }
        _ = try ModelDownloadManifest(raw: manifest, allowedHosts: Array(Set(hosts)).sorted())
    }
    _ = try downloadTime(payload["checked_at"]); _ = try downloadText(payload["plan_sha256"], pattern: downloadHash)
}

public struct ModelDownloadFileDraft: Identifiable {
    public let id = UUID()
    public var path = "", url = "", size = "", sha256 = ""
    public init() {}
    public init(file: ModelDownloadManifest.File) { path = file.path; url = file.url; size = String(file.bytes); sha256 = file.sha256 }
}
public struct ModelDownloadDraft {
    public var sourceRevision = "", files = [ModelDownloadFileDraft()]
    public init() {}
    public init(manifest: ModelDownloadManifest) { sourceRevision = manifest.sourceRevision; files = manifest.files.map(ModelDownloadFileDraft.init) }
    public func manifest(allowedHosts: [String]) throws -> ModelDownloadManifest {
        let values: [RPCValue] = try files.map { file in
            let size = file.size.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !size.isEmpty, size.allSatisfy({ $0 >= "0" && $0 <= "9" }), let bytes = Int(size) else { throw ValidationError("文件大小须为确切非负整数字节数") }
            return .object(["path": .string(file.path), "url": .string(file.url), "size": .int(bytes), "sha256": .string(file.sha256.trimmingCharacters(in: .whitespacesAndNewlines))])
        }
        return try ModelDownloadManifest(raw: ["schema_version": .int(1), "source_revision": .string(sourceRevision.trimmingCharacters(in: .whitespacesAndNewlines)), "files": .array(values)], allowedHosts: allowedHosts)
    }
    public static func importing(_ data: Data, allowedHosts: [String]) throws -> Self {
        guard data.count <= 512*1024 else { throw ValidationError("完整下载清单不能超过512KiB") }
        return try Self(manifest: ModelDownloadManifest(raw: JSONDecoder().decode([String: RPCValue].self, from: data), allowedHosts: allowedHosts))
    }
}
public struct ModelDownloadControlOutcome {
    public let operation: ManagedOperation, downloadTaskID: String
    public init(task: ManagedTask, checkpoints: [String: RPCValue]) throws {
        guard let action = ManagedOperation(rawValue: task.action), [.pauseDownload, .resumeDownload].contains(action), task.status == "succeeded" else { throw ValidationError("下载控制申请尚未确认受理") }
        try checkDownloadPayload(action, task.payload)
        let report = try downloadObject(checkpoints["download-control"])
        try downloadFields(report, ["operation", "download_task_id", "accepted", "download_complete"])
        downloadTaskID = try downloadText(report["download_task_id"], pattern: downloadID); operation = action
        try downloadRequire(report["operation"] == .string(action.rawValue) && report["download_task_id"] == task.payload["task_id"] && report["accepted"] == .bool(true) && report["download_complete"] == .bool(false))
    }
}
public extension ManagedTask {
    /// 允许状态推进和正式列表投影，但不接受原身份或参数被替换。
    func validateDownloadReference(_ reference: ManagedTask) throws {
        guard ManagedOperation(rawValue: reference.action)?.isDownloadOperation == true,
              id == reference.id, actor == reference.actor, idemKey == reference.idemKey,
              action == reference.action else { throw ValidationError("原下载或控制申请的身份、参数已变化") }
        if action == "download_model", reference.payload["manifest"] == nil {
            try downloadFields(reference.payload, ["node_id", "root_id", "checked_at", "plan_sha256", "manifest_summary"])
            let summary = try downloadObject(reference.payload["manifest_summary"])
            try downloadFields(summary, ["source_revision", "file_count"])
            let manifest = try ModelDownloadManifest(task: self)
            try downloadRequire(["node_id", "root_id", "checked_at", "plan_sha256"].allSatisfy { payload[$0] == reference.payload[$0] } &&
                                summary["source_revision"] == .string(manifest.sourceRevision) && summary["file_count"] == .int(manifest.files.count))
        } else { try downloadRequire(payload == reference.payload) }
    }
}
private func readDownloadPreview<Value>(fetch: () async throws -> Value, validate: (Value) throws -> Void, now: () -> Date) async throws -> (plan: Value, requestStartedAt: Date) {
    let started = now(), plan = try await fetch(); try Task.checkCancellation(); try validate(plan)
    guard started.timeIntervalSince1970.isFinite, (0...120).contains(now().timeIntervalSince(started)) else { throw ValidationError("读取下载预览已超过确认期限，请重新检查") }
    return (plan, started)
}
public extension ModelDownloadPlan {
    static func read(nodeID: String, rootID: String, manifest: ModelDownloadManifest, identity: String, fetch: () async throws -> Self, now: () -> Date = Date.init) async throws -> (plan: Self, requestStartedAt: Date) {
        try await readDownloadPreview(fetch: fetch, validate: { plan in try plan.validate(nodeID: nodeID, rootID: rootID, manifest: manifest); try downloadRequire(plan.actor == identity) }, now: now)
    }
}
public extension ModelDownloadResumePlan {
    static func read(task: ManagedTask, identity: String, fetch: () async throws -> Self, now: () -> Date = Date.init) async throws -> (plan: Self, requestStartedAt: Date) {
        try await readDownloadPreview(fetch: fetch, validate: { plan in try plan.validate(task: task); try downloadRequire(plan.actor == identity) }, now: now)
    }
}
public extension ModelDownloadManifest {
    init(task: ManagedTask) throws {
        guard task.action == "download_model" else { throw ValidationError("原下载任务类型不符") }
        try checkDownloadPayload(.downloadModel, task.payload)
        let raw = try downloadObject(task.payload["manifest"]), files = try downloadArray(raw["files"], maximum: 512)
        let hosts = try files.map { item -> String in let file = try downloadObject(item); guard let host = URLComponents(string: try downloadText(file["url"], maximum: 4096))?.host else { throw ValidationError("原清单来源缺失") }; return host }
        try self.init(raw: raw, allowedHosts: Array(Set(hosts)).sorted())
    }
}
