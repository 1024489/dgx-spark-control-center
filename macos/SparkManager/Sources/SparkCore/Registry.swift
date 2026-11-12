import Foundation

public struct RegistrySnapshot: Decodable {
    public let document: [String: RPCValue]?
    public init(document: [String: RPCValue]?) { self.document = document }
    private enum CodingKeys: String, CodingKey { case document }
    public init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        guard fields.contains(.document) else { throw ValidationError("目录响应缺少document，不能视为未配置") }
        document = try fields.decodeIfPresent([String: RPCValue].self, forKey: .document)
    }
}

public struct RegistryNodeSpec: Equatable {
    public var label: String
    public var role: String
    public var reservedMemoryGib: Double
    public init(label: String, role: String, reservedMemoryGib: Double) { self.label = label; self.role = role; self.reservedMemoryGib = reservedMemoryGib }
    var raw: RPCValue { .object(["label": .string(label), "role": .string(role), "reserved_memory_gib": .number(reservedMemoryGib)]) }
}

public enum RegistryReservation: Equatable {
    case fraction(Double), gib(Double), exclusive
    public var kind: String { switch self { case .fraction: return "fraction"; case .gib: return "gib"; case .exclusive: return "exclusive" } }
    public var amount: Double? { switch self { case .fraction(let v), .gib(let v): return v; case .exclusive: return nil } }
    var raw: RPCValue { switch self { case .fraction(let v): return .object(["fraction": .number(v)]); case .gib(let v): return .object(["gib": .number(v)]); case .exclusive: return .object(["exclusive": .bool(true)]) } }
}

public struct RegistryServiceSpec: Equatable {
    public var label: String
    public var node: String
    public var driver: String
    public var members: [String: String]
    public var allocations: [String: RegistryReservation]
    public var dependsOn: [String]
    public var isProtected: Bool
    public var claims: [String: String]
    public var actions: [String]
    public init(label: String, node: String, driver: String, members: [String: String], allocations: [String: RegistryReservation], dependsOn: [String] = [], isProtected: Bool = false, claims: [String: String] = [:], actions: [String] = []) {
        self.label = label; self.node = node; self.driver = driver; self.members = members; self.allocations = allocations
        self.dependsOn = dependsOn; self.isProtected = isProtected; self.claims = claims; self.actions = actions
    }
    var raw: RPCValue { .object(["label": .string(label), "node": .string(node), "driver": .string(driver), "members": .object(members.mapValues(RPCValue.string)),
        "allocations": .object(allocations.mapValues(\.raw)), "depends_on": .array(dependsOn.map(RPCValue.string)), "protected": .bool(isProtected),
        "claims": .object(claims.mapValues(RPCValue.string)), "actions": .array(actions.map(RPCValue.string))]) }
}

private func registryIdentifier(_ value: String) -> Bool { value.range(of: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", options: .regularExpression) != nil }
private let maximumRegistryBudget = 9_007_199_254_740_992.0
private func registryFields(_ value: [String: RPCValue], _ keys: Set<String>) throws {
    guard Set(value.keys) == keys else { throw ValidationError("登记目录包含缺失或当前应用不支持的字段，请核对或升级应用") }
}
private func registryNumber(_ value: RPCValue?) throws -> Double {
    let number: Double
    switch value {
    case .int(let v):
        guard let exact = Double(exactly: v) else { throw ValidationError("预算整数超出当前表单的精确表示范围，不能编辑以免丢失原值") }
        number = exact
    case .number(let v): number = v
    default: throw ValidationError("目录资源预算须为数字")
    }
    guard number.isFinite, number >= 0, number <= maximumRegistryBudget else { throw ValidationError("资源预算超出当前表单可精确表示范围，不能编辑以免改变原值") }
    return number
}
private func registryStrings(_ value: RPCValue?) throws -> [String] {
    guard case let .array(values)? = value else { throw ValidationError("目录依赖或能力列表无效") }
    return try values.map { guard case let .string(value) = $0 else { throw ValidationError("目录列表值须为文本") }; return value }
}
private func registryMap(_ value: RPCValue?) throws -> [String: String] {
    guard case let .object(values)? = value else { throw ValidationError("目录参与者或资源声明无效") }
    return try values.mapValues { guard case let .string(value) = $0 else { throw ValidationError("目录映射值须为文本") }; return value }
}

public struct RegistryChange: Identifiable {
    public let id: String
    public let before: RPCValue?
    public let after: RPCValue?
}

public struct RegistryDraft: Equatable {
    public let revision: Int
    public var nodes: [String: RegistryNodeSpec]
    public var services: [String: RegistryServiceSpec]
    public init(revision: Int = 0, nodes: [String: RegistryNodeSpec] = [:], services: [String: RegistryServiceSpec] = [:]) { self.revision = revision; self.nodes = nodes; self.services = services }
    public static func parseBudget(_ text: String) throws -> Double {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let locale = Locale(identifier: "en_US_POSIX")
        guard let number = Double(text), number.isFinite, number >= 0, number <= maximumRegistryBudget,
              let input = Decimal(string: text, locale: locale), let displayed = Decimal(string: String(number), locale: locale), input == displayed else { throw ValidationError("请输入当前表单可精确表达的非负预算数字") }
        return number
    }
    public init(snapshot: RegistrySnapshot) throws {
        guard var value = snapshot.document else { self.init(); return }
        guard case let .int(revision)? = value.removeValue(forKey: "revision"), (1...Int(Int32.max)).contains(revision) else { throw ValidationError("目录响应缺少确切修订") }
        try self.init(document: value, revision: revision)
    }
    public init(payload: [String: RPCValue]) throws {
        try registryFields(payload, ["document", "expected_revision"])
        guard case let .object(document)? = payload["document"], case let .int(revision)? = payload["expected_revision"], (0..<Int(Int32.max)).contains(revision) else { throw ValidationError("目录提交正文或修订无效") }
        try self.init(document: document, revision: revision)
    }
    private init(document: [String: RPCValue], revision: Int) throws {
        try registryFields(document, ["version", "nodes", "services"])
        guard document["version"] == .int(1), case let .object(rawNodes)? = document["nodes"], case let .object(rawServices)? = document["services"] else { throw ValidationError("目录版本或对象集合不受支持") }
        var nodes: [String: RegistryNodeSpec] = [:], services: [String: RegistryServiceSpec] = [:]
        for (id, raw) in rawNodes {
            guard case let .object(value) = raw else { throw ValidationError("目录节点无效") }
            try registryFields(value, ["label", "role", "reserved_memory_gib"])
            guard case let .string(label)? = value["label"], case let .string(role)? = value["role"] else { throw ValidationError("目录节点名称或角色无效") }
            nodes[id] = RegistryNodeSpec(label: label, role: role, reservedMemoryGib: try registryNumber(value["reserved_memory_gib"]))
        }
        for (id, raw) in rawServices {
            guard case let .object(value) = raw else { throw ValidationError("目录服务无效") }
            try registryFields(value, ["label", "node", "driver", "members", "allocations", "depends_on", "protected", "claims", "actions"])
            guard case let .string(label)? = value["label"], case let .string(node)? = value["node"], case let .string(driver)? = value["driver"],
                  case let .bool(protected)? = value["protected"], case let .object(rawAllocations)? = value["allocations"] else { throw ValidationError("目录服务名称、驱动或保护字段无效") }
            var allocations: [String: RegistryReservation] = [:]
            for (node, raw) in rawAllocations {
                guard case let .object(fields) = raw, fields.count == 1 else { throw ValidationError("逐节点预算必须且只能选择一种方式") }
                if fields["exclusive"] == .bool(true) { allocations[node] = .exclusive }
                else if let value = fields["fraction"] { allocations[node] = .fraction(try registryNumber(value)) }
                else if let value = fields["gib"] { allocations[node] = .gib(try registryNumber(value)) }
                else { throw ValidationError("未知预算方式或独占标志无效") }
            }
            services[id] = RegistryServiceSpec(label: label, node: node, driver: driver, members: try registryMap(value["members"]), allocations: allocations,
                dependsOn: try registryStrings(value["depends_on"]), isProtected: protected, claims: try registryMap(value["claims"]), actions: try registryStrings(value["actions"]))
        }
        self.init(revision: revision, nodes: nodes, services: services)
        try validate()
    }
    public func validate() throws {
        guard (0...Int(Int32.max)).contains(revision), (1...32).contains(nodes.count), services.count <= 128 else { throw ValidationError("目录修订或节点/服务数量无效") }
        for (id, node) in nodes {
            guard registryIdentifier(id), (1...80).contains(node.label.unicodeScalars.count), ["spark", "integration", "guard"].contains(node.role), node.reservedMemoryGib.isFinite, node.reservedMemoryGib >= 0, node.reservedMemoryGib <= maximumRegistryBudget else { throw ValidationError("目录节点身份、名称、角色或预留超出可编辑范围："+id) }
        }
        var bindings = Set<String>()
        for (id, service) in services {
            guard registryIdentifier(id), (1...80).contains(service.label.unicodeScalars.count), nodes[service.node] != nil,
                  ["legacy_engine", "legacy_video", "legacy_route", "observe"].contains(service.driver), !service.members.isEmpty,
                  service.members[service.node] != nil, Set(service.allocations.keys) == Set(service.members.keys) else { throw ValidationError("目录服务身份、驱动或参与者无效："+id) }
            for (node, binding) in service.members {
                guard nodes[node]?.role == "spark", registryIdentifier(binding), bindings.insert(node+"\0"+binding).inserted else { throw ValidationError("节点绑定不存在、重复或非Spark资源节点："+id) }
                guard let allocation = service.allocations[node] else { throw ValidationError("缺少逐节点资源预算") }
                if let value = allocation.amount { guard value.isFinite, value >= 0, value <= maximumRegistryBudget, allocation.kind != "fraction" || value <= 1 else { throw ValidationError("资源预算超出范围："+id) } }
            }
            guard Set(service.dependsOn).count == service.dependsOn.count, service.dependsOn.allSatisfy({ services[$0] != nil }),
                  Set(service.actions).count == service.actions.count, Set(service.actions).isSubset(of: ["start", "stop"]),
                  service.claims.allSatisfy({ registryIdentifier($0.key) && registryIdentifier($0.value) }) else { throw ValidationError("服务依赖、能力或共享资源声明无效："+id) }
        }
        var visiting = Set<String>(), visited = Set<String>()
        func visit(_ id: String) throws {
            guard !visiting.contains(id) else { throw ValidationError("服务依赖形成循环") }
            if visited.contains(id) { return }
            visiting.insert(id)
            for dependency in services[id]?.dependsOn ?? [] { try visit(dependency) }
            visiting.remove(id); visited.insert(id)
        }
        for id in services.keys { try visit(id) }
    }
    private var raw: [String: RPCValue] { ["version": .int(1), "nodes": .object(nodes.mapValues(\.raw)), "services": .object(services.mapValues(\.raw))] }
    public func document() throws -> [String: RPCValue] { try validate(); return try JSONDecoder().decode([String: RPCValue].self, from: JSONEncoder().encode(raw)) }
    public func parameters() throws -> [String: RPCValue] {
        guard revision < Int(Int32.max) else { throw ValidationError("目录修订已达协议上限") }
        return ["document": .object(try document()), "expected_revision": .int(revision)]
    }
    public func changes(from original: RegistryDraft) -> [RegistryChange] {
        var result: [RegistryChange] = []
        func compare(_ path: String, _ before: RPCValue?, _ after: RPCValue?) {
            if case let .object(left)? = before, case let .object(right)? = after {
                for key in Set(left.keys).union(right.keys).sorted() { compare(path+"/"+key, left[key], right[key]) }
            } else if before != after { result.append(RegistryChange(id: path, before: before, after: after)) }
        }
        compare("", .object(original.raw), .object(raw)); return result
    }
}

public struct RegistryConfigurationOutcome {
    public let before: RegistryDraft?
    public let after: RegistryDraft
    public init(task: ManagedTask, checkpoints: [String: RPCValue]) throws {
        let expected = try RegistryDraft(payload: task.payload)
        guard task.action == "registry_save", task.status == "succeeded", case let .object(report)? = checkpoints["configuration"],
              Set(report.keys) == ["kind", "operation", "before", "after"], report["kind"] == .string("registry"), report["operation"] == .string("registry_save"),
              case let .object(rawAfter)? = report["after"] else { throw ValidationError("目录任务缺少一致成功结果") }
        let after = try RegistryDraft(snapshot: RegistrySnapshot(document: rawAfter))
        guard after.revision == expected.revision+1, try after.document() == expected.document() else { throw ValidationError("目录结果修订或正文与原提交不一致") }
        if expected.revision == 0 {
            guard report["before"] == .null else { throw ValidationError("首次目录创建的原状态不一致") }; before = nil
        } else {
            guard case let .object(rawBefore)? = report["before"] else { throw ValidationError("目录结果缺少原修订") }
            let before = try RegistryDraft(snapshot: RegistrySnapshot(document: rawBefore))
            guard before.revision == expected.revision else { throw ValidationError("目录原状态与请求CAS不一致") }; self.before = before
        }
        self.after = after
    }
}
