import Foundation

public struct ValidationError: LocalizedError {
    public let message: String
    public var errorDescription: String? { message }
    public init(_ message: String) { self.message = message }
}

public struct Probe: Codable, Hashable {
    public var name: String
    public var port: Int
    public var path: String
    public init(name: String, port: Int, path: String) { self.name = name; self.port = port; self.path = path }
}

public struct NodeConnection: Codable, Hashable, Identifiable {
    public var id: String
    public var label: String
    public var host: String
    public var user: String
    public var sshAlias: String
    public var sshPort: Int
    public var identityFile: String
    public var python: String
    public var diskPath: String
    public var probes: [Probe]
    public var group: String?
    public var sshConfigFile: String?

    public init(id: String, label: String, host: String, user: String, sshAlias: String = "", sshPort: Int = 22,
                identityFile: String = "", python: String = "python3", diskPath: String = "/", probes: [Probe] = [], group: String? = nil, sshConfigFile: String? = nil) {
        self.id = id; self.label = label; self.host = host; self.user = user; self.sshAlias = sshAlias
        self.sshPort = sshPort; self.identityFile = identityFile; self.python = python; self.diskPath = diskPath; self.probes = probes
        self.group = group; self.sshConfigFile = sshConfigFile
    }

    public func validate() throws {
        func matches(_ value: String, _ pattern: String) -> Bool { value.range(of: pattern, options: .regularExpression) != nil }
        if let group {
            guard !group.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty, group.count <= 80,
                  !group.unicodeScalars.contains(where: { $0.value < 32 }) else { throw ValidationError("设备分组须为1至80字的有效名称") }
        }
        if let sshConfigFile {
            guard (sshConfigFile.hasPrefix("/") || sshConfigFile.hasPrefix("~/")), sshConfigFile.count <= 4096,
                  !sshConfigFile.unicodeScalars.contains(where: { $0.value < 32 }) else { throw ValidationError("SSH配置文件须为明确的绝对路径或用户目录路径") }
        }
        guard matches(id, "^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"), !label.trimmingCharacters(in: .whitespaces).isEmpty, label.count <= 80,
              matches(host, "^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$"), matches(user, "^[A-Za-z_][A-Za-z0-9_-]{0,63}$"),
              sshAlias.isEmpty || matches(sshAlias, "^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"), (1...65535).contains(sshPort),
              matches(python, "^(python3(\\.[0-9]+)?|(/[A-Za-z0-9_.-]+)+)$"), diskPath.hasPrefix("/"),
              ![label, identityFile, diskPath].contains(where: { $0.unicodeScalars.contains(where: { $0.value < 32 }) }) else {
            throw ValidationError("设备连接字段无效，请检查地址、用户、端口及路径")
        }
        guard probes.count <= 8, Set(probes.map(\.name)).count == probes.count,
              probes.allSatisfy({ !$0.name.isEmpty && $0.name.count <= 80 && (1...65535).contains($0.port) && ["/health", "/metrics"].contains($0.path) }) else {
            throw ValidationError("同一设备的探针名称须唯一，最多8项，仅支持本机 /health 或 /metrics GET")
        }
    }
}

public struct ConnectionConfig: Codable, Equatable {
    public var version: Int
    public var nodes: [NodeConnection]
    public var controllerNodeId: String?
    public var groups: [String] { Set(nodes.compactMap(\.group)).sorted() }
    public init(version: Int = 3, nodes: [NodeConnection] = [], controllerNodeId: String? = nil) {
        self.version = version; self.nodes = nodes; self.controllerNodeId = controllerNodeId
    }
    public func validate(preserving pendingController: NodeConnection? = nil) throws {
        guard [1, 2, 3].contains(version), nodes.count <= 32 else { throw ValidationError("不支持的配置版本或设备数量") }
        guard version == 3 || nodes.allSatisfy({ $0.group == nil && $0.sshConfigFile == nil }) else { throw ValidationError("分组或SSH配置引用需要连接配置版本3") }
        for node in nodes { try node.validate() }
        if let controllerNodeId, !nodes.contains(where: { $0.id == controllerNodeId }) {
            throw ValidationError("协调节点必须是已登记的设备")
        }
        guard Set(nodes.map(\.id)).count == nodes.count,
              Set(nodes.map { "\($0.host.lowercased()):\($0.sshPort)" }).count == nodes.count else {
            throw ValidationError("设备 ID 或连接目标重复")
        }
        if let pendingController {
            guard let retained = nodes.first(where: { $0.id == pendingController.id }), sameController(retained, pendingController) else {
                throw ValidationError("原操作提交待确认，请先查询或处理原请求，再修改或移除其协调连接")
            }
        }
    }
    public static func decode(_ data: Data) throws -> ConnectionConfig {
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        var config = try decoder.decode(Self.self, from: data)
        try config.validate()
        if config.version == 1 {
            config.controllerNodeId = config.controllerNodeId ?? config.nodes.first?.id
        }
        config.version = 3
        return config
    }
    public func encoded() throws -> Data {
        try validate()
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase; encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        return try encoder.encode(self)
    }
    public func unchangedNodeIDs(comparedTo previous: ConnectionConfig) -> Set<String> {
        Set(nodes.filter { node in previous.nodes.first(where: { $0.id == node.id }) == node }.map(\.id))
    }
    public func upsertingNode(_ node: NodeConnection, replacing original: NodeConnection? = nil) throws -> ConnectionConfig {
        var updated = self
        if let original {
            guard node.id == original.id, let index = nodes.firstIndex(where: { $0.id == original.id }), nodes[index] == original else {
                throw ValidationError("设备登记已变化，请重新打开编辑；设备ID保持原值")
            }
            updated.nodes[index] = node
        } else {
            guard !nodes.contains(where: { $0.id == node.id }) else { throw ValidationError("设备ID已登记，不能通过新增覆盖") }
            updated.nodes.append(node)
        }
        updated.version = 3
        try updated.validate()
        return updated
    }
    public func removingNode(_ original: NodeConnection) throws -> ConnectionConfig {
        guard nodes.first(where: { $0.id == original.id }) == original else { throw ValidationError("设备登记已变化，请重新确认移除") }
        return removingNode(original.id)
    }
    public func removingNode(_ id: String) -> ConnectionConfig {
        var updated = self
        updated.nodes.removeAll { $0.id == id }
        if updated.controllerNodeId == id { updated.controllerNodeId = nil }
        updated.version = 3
        return updated
    }
}

public struct ConnectionDiagnostic {
    public let sshConfirmed: Bool
    public let resourceErrors: [String: String]
    public let healthyProbeCount: Int
    public let requestedProbeCount: Int
    public let probeReportMatches: Bool
    public var hasWarnings: Bool { !sshConfirmed || !resourceErrors.isEmpty || !probeReportMatches || healthyProbeCount != requestedProbeCount }

    public init(sample: DeviceSample, probes: [Probe]) {
        sshConfirmed = sample.online
        resourceErrors = sample.resources.errors
        requestedProbeCount = probes.count
        probeReportMatches = sample.services.map(\.name) == probes.map(\.name)
        healthyProbeCount = probeReportMatches ? sample.services.filter(\.healthy).count : 0
    }

    public var message: String {
        var parts = [sshConfirmed ? "SSH主机校验与只读探针响应通过。" : "只读响应未确认设备在线。"]
        if !resourceErrors.isEmpty {
            let names = ["system": "CPU/内存", "disk": "磁盘", "gpu": "GPU", "network": "网络"]
            parts.append("部分采样未完成：" + resourceErrors.keys.sorted().map { (names[$0] ?? $0) + "：" + resourceErrors[$0]! }.joined(separator: "；") + "。")
        }
        if !probeReportMatches { parts.append("业务探针回报与当前配置不一致，请重新核对。") }
        else if requestedProbeCount == 0 { parts.append("未配置业务探针。") }
        else { parts.append("业务探针通过 \(healthyProbeCount)/\(requestedProbeCount)。") }
        return parts.joined()
    }
}

public enum SSHCommand {
    public static func control(_ node: NodeConnection) throws -> [String] {
        var args = try readOnly(node)
        args[args.count - 1] = node.python + " -B .local/share/sparkmanager/current/spark_rpc.py"
        return args
    }
    public static func readOnly(_ node: NodeConnection) throws -> [String] {
        try node.validate()
        var args = ["-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ClearAllForwardings=yes",
                    "-o", "UpdateHostKeys=no", "-o", "CheckHostIP=no",
                    "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no",
                    "-o", "ForkAfterAuthentication=no", "-o", "StdinNull=no",
                    "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=1",
                    "-o", "Hostname=" + node.host, "-p", String(node.sshPort), "-l", node.user]
        if let config = node.sshConfigFile { args += ["-F", (config as NSString).expandingTildeInPath] }
        if !node.identityFile.isEmpty {
            args += ["-i", (node.identityFile as NSString).expandingTildeInPath, "-o", "IdentitiesOnly=yes"]
        }
        args += [node.sshAlias.isEmpty ? node.host : node.sshAlias, node.python + " -B -"]
        return args
    }
}
