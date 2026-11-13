import Foundation
import CryptoKit
import Darwin

private let diagnosticStatuses: Set<String> = ["queued", "checking", "waiting_drain", "running", "verifying", "succeeded", "failed", "cancelled", "rolling_back", "rolled_back", "needs_attention"]
private func diagnosticTime(_ value: Double?) -> RPCValue {
    guard let value, value.isFinite, value >= 0, value <= 253402300799 else { return .null }
    return .number(value)
}
private func diagnosticNumber(_ value: Double?, maximum: Double = Double.greatestFiniteMagnitude) -> RPCValue {
    guard let value, value.isFinite, value >= 0, value <= maximum else { return .null }
    return .number(value)
}
private func diagnosticRevision(_ value: Int?) -> RPCValue {
    value.flatMap { (1...Int(Int32.max)).contains($0) ? .int($0) : nil } ?? .null
}
private func diagnosticCode(_ value: String, allowed: Set<String>) -> RPCValue {
    .string(allowed.contains(value) ? value : "unknown")
}
private func diagnosticVersion(_ value: RPCValue?) -> RPCValue {
    guard case let .string(value)? = value,
          value.range(of: "^[0-9]{1,4}(\\.[0-9]{1,4}){0,3}$", options: .regularExpression) != nil else { return .null }
    return .string(value)
}
private func diagnosticSample(_ sample: DeviceSample, cpuPercent: Double?) -> RPCValue {
    let r = sample.resources
    let network = (r.network ?? [:]).keys.sorted().prefix(128).enumerated().map { index, name -> RPCValue in
        let counters = r.network![name]!
        return .object(["interface": .string("I\(index + 1)"), "up": counters.up.map(RPCValue.bool) ?? .null,
                        "rx_bytes_decimal": counters.rxBytes.map { .string(String($0)) } ?? .null,
                        "tx_bytes_decimal": counters.txBytes.map { .string(String($0)) } ?? .null])
    }
    let probes = sample.services.prefix(128).enumerated().map { index, service -> RPCValue in
        .object(["probe": .string("P\(index + 1)"), "healthy": .bool(service.healthy),
                 "running": diagnosticNumber(service.numRequestsRunning), "waiting": diagnosticNumber(service.numRequestsWaiting),
                 "error_present": .bool(service.error != nil)])
    }
    return .object([
        "sampled_at": diagnosticTime(r.sampledAt), "uptime_seconds": diagnosticNumber(r.uptimeSeconds),
        "cpu_percent": diagnosticNumber(cpuPercent, maximum: 100),
        "gpu_percent": diagnosticNumber(r.gpu?.utilizationPercent, maximum: 100),
        "temperature_c": diagnosticNumber(r.gpu?.temperatureC, maximum: 200), "power_w": diagnosticNumber(r.gpu?.powerW),
        "memory_bytes": .object(["total": diagnosticNumber(sample.memory.total), "available": diagnosticNumber(sample.memory.available),
                                 "used": diagnosticNumber(sample.memory.used), "swap_used": diagnosticNumber(sample.memory.swapUsed)]),
        "disk_bytes": .object(["total": diagnosticNumber(r.disk?.total), "free": diagnosticNumber(r.disk?.free), "used": diagnosticNumber(r.disk?.used)]),
        "network": r.network == nil ? .null : .array(network), "probes": .array(probes), "collector_error_count": .int(r.errors.count),
        "network_truncated": .bool((r.network?.count ?? 0) > 128), "probes_truncated": .bool(sample.services.count > 128)
    ])
}

public struct InspectionReference {
    public let submission: OperationSubmission
    public let taskId: String
    public init(submission: OperationSubmission, task: ManagedTask) throws {
        try submission.validateAccepted(task, identity: submission.identity)
        guard submission.action == .inspect, task.id.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil else { throw ValidationError("只读诊断原任务身份无效") }
        self.submission = submission; taskId = task.id
    }
}

public struct DiagnosticInspection {
    public let taskId: String
    fileprivate let identity: String
    fileprivate let collectedAt: Double
    fileprivate let projected: RPCValue
    public init(reference: InspectionReference, task: ManagedTask, checkpoints: [String: RPCValue], events: [TaskEvent]) throws {
        try reference.submission.validateAccepted(task, identity: reference.submission.identity)
        guard task.id == reference.taskId, task.status == "succeeded", diagnosticTime(task.createdAt) != .null,
              case let .object(result)? = checkpoints["inspection"], let raw = result["sample"],
              case let .string(system)? = result["system"], case let .string(architecture)? = result["architecture"],
              !events.isEmpty, events.count <= 200, events.last?.status == "succeeded" else { throw ValidationError("原诊断任务尚未完成或缺少完整结果与阶段记录") }
        var sequence = 0
        for event in events {
            guard event.seq == sequence + 1, diagnosticStatuses.contains(event.status), diagnosticTime(event.at) != .null else { throw ValidationError("原诊断阶段记录不完整或顺序无效") }
            sequence = event.seq
        }
        let sample = try DeviceSample.decode(JSONEncoder().encode(raw))
        var environment: [String: RPCValue] = [:], docker: [String: RPCValue] = [:]
        if case let .object(values) = raw, case let .object(values)? = values["environment"] { environment = values }
        if case let .object(values)? = environment["docker"] { docker = values }
        taskId = task.id; identity = task.actor; collectedAt = sample.resources.sampledAt
        projected = .object([
            "task_id": .string(task.id), "created_at": diagnosticTime(task.createdAt),
            "system": diagnosticCode(system, allowed: ["Linux", "Darwin"]),
            "architecture": diagnosticCode(architecture, allowed: ["aarch64", "arm64", "x86_64"]),
            "python_version": diagnosticVersion(environment["python"]), "docker_version": diagnosticVersion(docker["version"]),
            "docker_available": { if case let .bool(value)? = docker["available"] { return RPCValue.bool(value) }; return .null }(),
            "sample": diagnosticSample(sample, cpuPercent: nil),
            // 仅输出结构化阶段，不复制可能带路径、凭据或业务内容的原文消息。
            "events": .array(events.map { .object(["seq": .int($0.seq), "status": .string($0.status), "at": diagnosticTime($0.at)]) })
        ])
    }
}

public struct DiagnosticNodeReading {
    fileprivate let id: String
    fileprivate let sample: DeviceSample?
    fileprivate let receivedAt: Double?
    fileprivate let cpuPercent: Double?
    fileprivate let collectionFailed: Bool
    public init(id: String, sample: DeviceSample?, receivedAt: Double?, cpuPercent: Double?, collectionFailed: Bool) {
        self.id = id; self.sample = sample; self.receivedAt = receivedAt; self.cpuPercent = cpuPercent; self.collectionFailed = collectionFailed
    }
}

public struct DiagnosticPackage {
    private let payload: [String: RPCValue]
    public let payloadSHA256: String
    public let nodeCount: Int
    public let catalogNodeCount: Int
    public let taskCount: Int
    public let createdAt: Date
    public let inspectionTaskId: String
    public let modesIncluded: Bool
    public let catalogIncluded: Bool
    public static let maximumBytes = 4 * 1024 * 1024

    public init(appVersion: String, build: String, capabilities: ControllerCapabilities, catalog: ServiceCatalog?, modes: [ModeRevision]?, tasks: [ManagedTask], readings: [DiagnosticNodeReading], inspection: DiagnosticInspection, now: Date = Date()) throws {
        let time = now.timeIntervalSince1970
        guard diagnosticTime(time) != .null, readings.count <= 32, Set(readings.map(\.id)).count == readings.count,
              readings.allSatisfy({ !$0.id.isEmpty }), tasks.count <= 200 else { throw ValidationError("诊断生成时间、节点范围或任务数量无效") }
        guard capabilities.protocolVersion == 1, capabilities.identity == inspection.identity else { throw ValidationError("诊断协议版本或认证身份不匹配") }
        let ids = readings.map(\.id).sorted()
        let catalogIDs = catalog?.nodes.keys.sorted() ?? []
        guard catalogIDs.count <= 32, (catalog?.services.count ?? 0) <= 128 else { throw ValidationError("诊断登记目录超出支持范围") }
        let localAliases = Dictionary(uniqueKeysWithValues: ids.enumerated().map { ($0.element, "N\($0.offset + 1)") })
        let aliases = Dictionary(uniqueKeysWithValues: catalogIDs.enumerated().map { ($0.element, "C\($0.offset + 1)") })
        let services = (catalog?.services.keys.sorted() ?? []).enumerated().map { index, id -> (String, String) in (id, "S\(index + 1)") }
        let serviceAliases = Dictionary(uniqueKeysWithValues: services)
        let nodes: [RPCValue] = ids.map { id in
            let reading = readings.first { $0.id == id }
            let sample = reading?.sample
            let health: String
            if reading == nil || (sample == nil && reading?.collectionFailed != true) { health = "unknown" }
            else {
                switch SampleHealth.resources(online: sample?.online == true && reading?.collectionFailed != true, sampledAt: sample?.resources.sampledAt, receivedAt: reading?.receivedAt, now: time) {
                case .fresh: health = "fresh"
                case .unreachable: health = "unreachable"
                case .unknown: health = "unknown"
                case .stale: health = "stale"
                }
            }
            return .object(["node": .string(localAliases[id]!), "health": .string(health),
                            "received_at": diagnosticTime(reading?.receivedAt),
                            "sample": sample.map { diagnosticSample($0, cpuPercent: reading?.cpuPercent) } ?? .null])
        }
        let configuration: RPCValue = .object([
            "catalog_revision": diagnosticRevision(catalog?.registryRevision),
            "nodes": catalog.map { catalog in .array(catalogIDs.map { id in
                let node = catalog.nodes[id]!
                return .object(["node": .string(aliases[id]!), "role": diagnosticCode(node.role, allowed: ["spark", "integration", "guard"]),
                                "online": .bool(node.online), "sampled_at": diagnosticTime(node.sampledAt), "memory_gib": diagnosticNumber(node.memoryGib)])
            }) } ?? .null,
            "services": catalog.map { catalog in .array(services.map { id, alias in
                let service = catalog.services[id]!
                return .object(["service": .string(alias), "node": aliases[service.node].map(RPCValue.string) ?? .null,
                                "members": .array(service.members.keys.sorted().map { aliases[$0].map(RPCValue.string) ?? .null }),
                                "state": diagnosticCode(service.state, allowed: ["running", "stopped"]),
                                "protected": .bool(service.protected),
                                "depends_on": .array(service.dependsOn.map { serviceAliases[$0].map(RPCValue.string) ?? .null })])
            }) } ?? .null,
            "modes": modes.map { .array($0.prefix(256).enumerated().map { index, mode in
                .object(["mode": .string("M\(index + 1)"), "revision": diagnosticRevision(mode.revision),
                         "catalog_revision": diagnosticRevision(mode.catalogRevision),
                         "scope": .array(mode.scope.map { aliases[$0].map(RPCValue.string) ?? .null }),
                         "desired": .array(mode.desired.keys.sorted().map { id in .object(["service": serviceAliases[id].map(RPCValue.string) ?? .null, "state": diagnosticCode(mode.desired[id]!, allowed: ["running", "stopped"])]) })])
            }) } ?? .null
        ])
        let taskRows: [RPCValue] = tasks.prefix(100).enumerated().map { index, task in
            .object(["task": .string("T\(index + 1)"), "action": .string(ManagedOperation(rawValue: task.action)?.rawValue ?? "unknown"),
                     "status": diagnosticCode(task.status, allowed: diagnosticStatuses), "created_at": diagnosticTime(task.createdAt)])
        }
        payload = [
            "created_at": .number(time), "app_version": diagnosticVersion(.string(appVersion)), "app_build": diagnosticVersion(.string(build)),
            "controller": .object(["protocol_version": .int(capabilities.protocolVersion), "server_version": diagnosticVersion(.string(capabilities.serverVersion)),
                                   "inspect_available": .bool(capabilities.inspect), "mode_execution_available": .bool(capabilities.executeModes)]),
            "configuration": configuration, "nodes": .array(nodes), "tasks": .array(taskRows), "inspection": inspection.projected,
            "coverage": .object(["catalog_included": .bool(catalog != nil), "modes_included": .bool(modes != nil),
                                  "modes_truncated": .bool((modes?.count ?? 0) > 256), "tasks_received": .int(tasks.count),
                                  "tasks_exported": .int(taskRows.count), "tasks_truncated": .bool(tasks.count > 100),
                                  "all_task_history_included": .bool(false), "resource_history_included": .bool(false),
                                  "raw_logs_included": .bool(false), "inspection_age_seconds": diagnosticNumber(time - inspection.collectedAt),
                                  "node_aliases": .string("N_local_connections_C_controller_catalog"), "node_identity_mapping_verified": .bool(false),
                                  "atomic_snapshot": .bool(false), "source_clocks_normalized": .bool(false), "log_scope": .string("inspection_stage_events_only"),
                                  "excluded": .array(["credentials", "host_addresses", "user_names", "paths", "object_names", "request_keys", "prompts", "answers", "images", "raw_responses", "environment", "docker_inspect"].map(RPCValue.string))])
        ]
        payloadSHA256 = try Self.digest(payload)
        nodeCount = nodes.count; catalogNodeCount = catalogIDs.count; taskCount = taskRows.count; createdAt = now; inspectionTaskId = inspection.taskId
        modesIncluded = modes != nil; catalogIncluded = catalog != nil
        _ = try encoded()
    }

    private static func canonical(_ value: [String: RPCValue]) throws -> Data {
        let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(value)
    }
    private static func digest(_ value: [String: RPCValue]) throws -> String {
        SHA256.hash(data: try canonical(value)).map { String(format: "%02x", $0) }.joined()
    }
    public func encoded() throws -> Data {
        let data = try Self.canonical(["schema_version": .int(1), "payload_sha256": .string(payloadSHA256), "payload": .object(payload)])
        guard data.count <= Self.maximumBytes else { throw ValidationError("诊断包超过支持大小") }
        return data
    }
    public static func verify(data: Data) throws -> String {
        guard data.count <= maximumBytes else { throw ValidationError("诊断包超过支持大小") }
        let value = try JSONDecoder().decode([String: RPCValue].self, from: data)
        guard Set(value.keys) == ["schema_version", "payload_sha256", "payload"], value["schema_version"] == .int(1),
              case let .object(payload)? = value["payload"], case let .string(hash)? = value["payload_sha256"],
              hash == (try digest(payload)) else { throw ValidationError("诊断包内容摘要不一致或格式不支持") }
        return hash
    }
    public func write(to url: URL) throws {
        guard url.isFileURL else { throw ValidationError("请选择本地诊断文件位置") }
        let data = try encoded()
        let descriptor = open(url.path, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        guard descriptor >= 0 else { throw ValidationError("诊断文件无法创建，请使用新的文件名") }
        let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        defer { try? handle.close() }
        try handle.write(contentsOf: data); try handle.synchronize(); try handle.seek(toOffset: 0)
        let readback = try handle.readToEnd() ?? Data()
        guard readback == data, try Self.verify(data: readback) == payloadSHA256 else { throw ValidationError("诊断文件写后校验未通过") }
    }
}
