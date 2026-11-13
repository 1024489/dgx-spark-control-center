import Foundation
import CryptoKit
import Darwin

private let systemVersionSources = [
    "os_id": "/etc/os-release:ID", "os_version_id": "/etc/os-release:VERSION_ID",
    "dgx_build_version": "/etc/dgx-release:DGX_SWBUILD_VERSION", "dgx_ota_version": "/etc/dgx-release:last_DGX_OTA_VERSION",
    "kernel_release": "/proc/sys/kernel/osrelease", "architecture": "uname.machine", "boot_id": "/proc/sys/kernel/random/boot_id",
    "nvidia_driver": "/proc/driver/nvidia/version:NVRM", "bios_version": "/sys/class/dmi/id/bios_version",
    "system_vendor": "/sys/class/dmi/id/sys_vendor", "product_name": "/sys/class/dmi/id/product_name"
]
private let systemVersionLimitations = ["point_in_time_version_metadata", "firmware_is_reported_bios_version", "not_update_availability", "not_business_health", "not_power_confirmation"]
private func svRequire(_ valid: Bool) throws { guard valid else { throw ValidationError("系统快照的格式、来源或状态不一致") } }
private func svObject(_ value: RPCValue?) throws -> [String: RPCValue] { guard case let .object(raw) = value else { throw ValidationError("系统快照对象缺失") }; return raw }
private func svFields(_ raw: [String: RPCValue], _ keys: Set<String>) throws { try svRequire(Set(raw.keys) == keys) }
private func svText(_ value: RPCValue?, maximum: Int = 200, pattern: String? = nil) throws -> String {
    guard case let .string(text) = value, !text.isEmpty, text.unicodeScalars.count <= maximum,
          !text.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 }),
          pattern == nil || text.range(of: pattern!, options: .regularExpression) != nil else { throw ValidationError("系统快照文本或标识无效") }
    return text
}
private func svRevision(_ value: RPCValue?) throws -> Int {
    guard case let .int(n) = value, (1...Int(Int32.max)).contains(n) else { throw ValidationError("系统快照目录修订无效") }; return n
}
private func svTime(_ value: RPCValue?) throws -> Double {
    let number: Double
    switch value { case let .int(n): number = Double(n); case let .number(n): number = n; default: throw ValidationError("系统快照时间无效") }
    try svRequire(number.isFinite && (0...253402300799).contains(number)); return number
}
private func svData(_ raw: [String: RPCValue]) throws -> Data {
    let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]; return try encoder.encode(raw)
}
private func svHash(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
private let svID = "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", svSHA = "^[0-9a-f]{64}$", svBoot = "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"

public enum SystemVersionField: String, CaseIterable, Identifiable {
    case osID = "os_id", osVersion = "os_version_id", dgxBuild = "dgx_build_version", dgxOTA = "dgx_ota_version", kernel = "kernel_release", architecture, bootID = "boot_id", driver = "nvidia_driver", bios = "bios_version", vendor = "system_vendor", product = "product_name"
    public var id: String { rawValue }
    public var title: String {
        switch self {
        case .osID: return "操作系统"; case .osVersion: return "操作系统版本"; case .dgxBuild: return "DGX初始安装版本"; case .dgxOTA: return "最后记录的OTA版本"
        case .kernel: return "内核"; case .architecture: return "架构"; case .bootID: return "启动身份"; case .driver: return "已加载GPU驱动"
        case .bios: return "BIOS版本"; case .vendor: return "厂商"; case .product: return "产品"
        }
    }
}

public struct SystemVersionInventory {
    public let sampledAt: Double, completedAt: Double, complete: Bool, bootConsistent: Bool?, issues: [String: String]
    private let values: [String: RPCValue]
    public func value(_ key: String) -> String? { if case let .string(value)? = values[key] { return value }; return nil }
    fileprivate init(raw: [String: RPCValue]) throws {
        try svFields(raw, ["schema_version", "scope", "sampled_at", "completed_at", "boot_consistent", "values", "issues", "sources", "limitations", "complete"])
        try svRequire(raw["schema_version"] == .int(1) && raw["scope"] == .string("system_version_metadata"))
        sampledAt = try svTime(raw["sampled_at"]); completedAt = try svTime(raw["completed_at"]); try svRequire((0...15).contains(completedAt - sampledAt))
        values = try svObject(raw["values"]); try svFields(values, Set(systemVersionSources.keys))
        let reasons = try svObject(raw["issues"]); try svRequire(Set(reasons.keys) == Set(values.filter { $0.value == .null }.keys))
        var parsed: [String: String] = [:]
        for (key, value) in values where value != .null { _ = try svText(value, pattern: key == "boot_id" ? svBoot : nil) }
        for (key, reason) in reasons {
            let text = try svText(reason); try svRequire(["unavailable", "invalid", "boot_changed"].contains(text) && (text != "boot_changed" || key == "boot_id")); parsed[key] = text
        }
        issues = parsed
        let expected: RPCValue = values["boot_id"] != .null ? .bool(true) : parsed["boot_id"] == "boot_changed" ? .bool(false) : .null
        try svRequire(raw["boot_consistent"] == expected)
        bootConsistent = expected == .null ? nil : expected == .bool(true)
        guard case let .bool(done)? = raw["complete"] else { throw ValidationError("系统快照完整性格式无效") }; complete = done
        try svRequire(done == (parsed.isEmpty && bootConsistent == true))
        try svRequire(raw["sources"] == .object(systemVersionSources.mapValues(RPCValue.string)) && raw["limitations"] == .array(systemVersionLimitations.map(RPCValue.string)))
    }
}

public struct SystemVersionSnapshot {
    public let nodeID: String, registryRevision: Int, transportPin: String, receivedAt: Double, sha256: String, inventory: SystemVersionInventory
    public let raw: [String: RPCValue]
    public init(raw: [String: RPCValue]) throws {
        try svFields(raw, ["schema_version", "node_id", "registry_revision", "transport_pin", "received_at", "inventory", "sha256"])
        try svRequire(raw["schema_version"] == .int(2))
        nodeID = try svText(raw["node_id"], maximum: 128, pattern: svID); registryRevision = try svRevision(raw["registry_revision"])
        transportPin = try svText(raw["transport_pin"], pattern: svSHA); sha256 = try svText(raw["sha256"], pattern: svSHA); receivedAt = try svTime(raw["received_at"])
        var body = try svObject(raw["inventory"]); inventory = try SystemVersionInventory(raw: body)
        try svRequire((-5...30).contains(receivedAt - inventory.completedAt))
        // 与Python快照v2一致：只有时间转为binary64大端十六进制，其余字段仍为严格JSON。
        func bits(_ value: Double) -> RPCValue { .string(String(format: "%016llx", (value == 0 ? 0.0 : value).bitPattern)) }
        body["sampled_at"] = bits(inventory.sampledAt); body["completed_at"] = bits(inventory.completedAt)
        var payload = raw; payload.removeValue(forKey: "sha256"); payload["inventory"] = .object(body); payload["received_at"] = bits(receivedAt)
        try svRequire(svHash(try svData(payload)) == sha256); self.raw = raw
    }
    public init(data: Data) throws {
        try svRequire(data.count <= SystemSnapshotArchive.maximumBytes)
        try self.init(raw: JSONDecoder().decode([String: RPCValue].self, from: data))
    }
    public func encoded() throws -> Data { try svData(raw) }
    public func isFresh(at now: Date) -> Bool {
        let date = now.timeIntervalSince1970
        return date.isFinite && (-5...60).contains(date - receivedAt) && (-5...60).contains(date - inventory.completedAt)
    }
    public func compared(to newer: Self) throws -> SystemVersionDifference {
        try svRequire(nodeID == newer.nodeID && transportPin == newer.transportPin && receivedAt < newer.receivedAt && inventory.completedAt <= newer.inventory.sampledAt)
        guard inventory.bootConsistent == true, newer.inventory.bootConsistent == true else { throw ValidationError("采集中启动身份未知或变化，不能确认比较范围") }
        return SystemVersionDifference(older: self, newer: newer)
    }
}

public struct SystemVersionDifference {
    public struct Field: Identifiable {
        public let id: String, before: String?, after: String?, status: String
    }
    public let fields: [Field], registryChanged: Bool
    public var complete: Bool { fields.allSatisfy { $0.status != "unknown" } }
    public var bootChanged: Bool { fields.first { $0.id == "boot_id" }?.status == "changed" }
    public let powerConfirmed = false, businessVerified = false
    fileprivate init(older: SystemVersionSnapshot, newer: SystemVersionSnapshot) {
        registryChanged = older.registryRevision != newer.registryRevision
        fields = SystemVersionField.allCases.map { key in
            let old = older.inventory.value(key.rawValue), new = newer.inventory.value(key.rawValue)
            return Field(id: key.rawValue, before: old, after: new, status: old == nil || new == nil ? "unknown" : old == new ? "unchanged" : "changed")
        }
    }
}

public struct SystemSnapshotReport: Decodable {
    public let nodeID: String, registryRevision: Int, status: String, snapshot: SystemVersionSnapshot?
    public init(raw: [String: RPCValue]) throws {
        try svFields(raw, ["schema_version", "registry_revision", "node_id", "status", "snapshot"]); try svRequire(raw["schema_version"] == .int(1))
        nodeID = try svText(raw["node_id"], maximum: 128, pattern: svID); registryRevision = try svRevision(raw["registry_revision"])
        status = try svText(raw["status"], pattern: "^(available|partial|unavailable)$")
        if status == "unavailable" { try svRequire(raw["snapshot"] == .null); snapshot = nil }
        else {
            let value = try SystemVersionSnapshot(raw: svObject(raw["snapshot"])); snapshot = value
            try svRequire(value.nodeID == nodeID && value.registryRevision == registryRevision && status == (value.inventory.complete ? "available" : "partial"))
        }
    }
    public init(from decoder: Decoder) throws { try self.init(raw: svObject(RPCValue(from: decoder))) }
}

public extension ControllerCapabilities {
    var allowsSystemSnapshotRead: Bool { protocolVersion == 1 && ["admin", "operator", "viewer"].contains(role) && systemSnapshots == true && systemSnapshotVersions?.contains(2) == true }
}

public struct SystemSnapshotRequest {
    public let nodeID: String, registryRevision: Int
    public var parameters: [String: RPCValue] { ["node_id": .string(nodeID), "registry_revision": .int(registryRevision)] }
    public init(nodeID: String, catalog: ServiceCatalog, capabilities: ControllerCapabilities) throws {
        guard capabilities.allowsSystemSnapshotRead, !capabilities.identity.isEmpty, catalog.nodes[nodeID]?.role == "spark" else { throw ValidationError("系统快照需要明确v2能力及登记Spark设备") }
        self.nodeID = try svText(.string(nodeID), maximum: 128, pattern: svID); registryRevision = try svRevision(catalog.registryRevision.map(RPCValue.int))
    }
    public func validate(_ report: SystemSnapshotReport, now: Date = Date()) throws {
        try svRequire(report.nodeID == nodeID && report.registryRevision == registryRevision)
        if let snapshot = report.snapshot { try svRequire(snapshot.isFresh(at: now)) }
    }
    public func read(now: () -> Date = { Date() }, fetch: ([String: RPCValue]) async throws -> SystemSnapshotReport) async throws -> SystemSnapshotReport {
        try Task.checkCancellation(); let value = try await fetch(parameters); try Task.checkCancellation(); try validate(value, now: now()); return value
    }
}

public struct SystemSnapshotArchive {
    public static let maximumBytes = 64 * 1024
    public let snapshot: SystemVersionSnapshot, scopeSHA256: String
    public init(snapshot: SystemVersionSnapshot, controller: NodeConnection, identity: String) throws {
        self.snapshot = snapshot; scopeSHA256 = try Self.scope(controller: controller, identity: identity)
    }
    public init(data: Data) throws {
        try svRequire(data.count <= Self.maximumBytes)
        let raw = try JSONDecoder().decode([String: RPCValue].self, from: data)
        try svFields(raw, ["format", "version", "scope_sha256", "snapshot"]); try svRequire(raw["format"] == .string("sparkmanager.system-snapshot") && raw["version"] == .int(1))
        scopeSHA256 = try svText(raw["scope_sha256"], pattern: svSHA); snapshot = try SystemVersionSnapshot(raw: svObject(raw["snapshot"]))
    }
    public func encoded() throws -> Data {
        let data = try svData(["format": .string("sparkmanager.system-snapshot"), "version": .int(1), "scope_sha256": .string(scopeSHA256), "snapshot": .object(snapshot.raw)])
        try svRequire(data.count <= Self.maximumBytes); return data
    }
    public func validateScope(controller: NodeConnection, identity: String) throws {
        guard scopeSHA256 == (try Self.scope(controller: controller, identity: identity)) else { throw ValidationError("基线不属于当前管理连接及认证身份") }
    }
    private static func scope(controller: NodeConnection, identity: String) throws -> String {
        try controller.validate(); _ = try svText(.string(identity))
        let values = ["kind": "system_snapshot_v1", "id": controller.id, "host": controller.host.lowercased(), "user": controller.user,
                      "alias": controller.sshAlias, "port": String(controller.sshPort), "identity_file": controller.identityFile,
                      "python": controller.python, "ssh_config": controller.sshConfigFile ?? "", "identity": identity]
        return svHash(try svData(values.mapValues(RPCValue.string)))
    }
    public static func read(url: URL) throws -> Self {
        guard url.isFileURL else { throw ValidationError("请选择本机JSON基线文件") }
        let fd = open(url.path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW)
        guard fd >= 0 else { throw ValidationError("基线文件无法打开或是符号链接") }; defer { close(fd) }
        var before = stat(), after = stat(), named = stat()
        guard fstat(fd, &before) == 0, (before.st_mode & S_IFMT) == S_IFREG, before.st_size >= 0, before.st_size <= Self.maximumBytes else { throw ValidationError("基线必须是64KiB以内的普通文件") }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: false), data = try handle.read(upToCount: Self.maximumBytes + 1) ?? Data()
        guard fstat(fd, &after) == 0, lstat(url.path, &named) == 0,
              before.st_dev == after.st_dev, before.st_ino == after.st_ino, before.st_size == after.st_size,
              before.st_mtimespec.tv_sec == after.st_mtimespec.tv_sec, before.st_mtimespec.tv_nsec == after.st_mtimespec.tv_nsec,
              before.st_ctimespec.tv_sec == after.st_ctimespec.tv_sec, before.st_ctimespec.tv_nsec == after.st_ctimespec.tv_nsec,
              named.st_dev == after.st_dev, named.st_ino == after.st_ino, data.count == before.st_size else { throw ValidationError("基线文件在读取期间发生变化") }
        return try Self(data: data)
    }
}
