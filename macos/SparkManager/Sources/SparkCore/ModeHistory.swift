import Foundation

private let maximumModeRevision = 2_147_483_647

private func modeIdentifier(_ value: String) -> Bool {
    value.range(of: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", options: .regularExpression) != nil
}

public struct ModeChange: Identifiable {
    public let id: String
    public let serviceId: String?
    public let before: String?
    public let after: String?
}

public enum ModeHistory {
    public static func request(mode: ModeRevision, revision: Int) throws -> [String: RPCValue] {
        guard modeIdentifier(mode.id), (1...maximumModeRevision).contains(mode.revision), revision > 0, revision <= mode.revision else { throw ValidationError("请选择打开历史时已有且协议支持的模式修订") }
        return ["mode_id": .string(mode.id), "revision": .int(revision)]
    }
    public static func validateResponse(mode: ModeRevision, revision: Int, response: ModeRevision) throws {
        _ = try request(mode: mode, revision: revision)
        guard response.id == mode.id, response.revision == revision else { throw ValidationError("历史响应与原模式及所选修订不一致") }
    }
    public static func changes(current: ModeRevision, selected: ModeRevision) throws -> [ModeChange] {
        try validateResponse(mode: current, revision: selected.revision, response: selected)
        try current.validateEditable(); try selected.validateEditable()
        var result: [ModeChange] = []
        func add(_ id: String, _ before: String?, _ after: String?, service: String? = nil) {
            if before != after { result.append(ModeChange(id: id, serviceId: service, before: before, after: after)) }
        }
        add("name", current.name, selected.name)
        add("description", current.description, selected.description)
        add("scope", current.scope.sorted().joined(separator: "、"), selected.scope.sorted().joined(separator: "、"))
        add("catalog", current.catalogRevision.map(String.init), selected.catalogRevision.map(String.init))
        for id in Set(current.desired.keys).union(selected.desired.keys).sorted() {
            add("service:"+id, current.desired[id], selected.desired[id], service: id)
        }
        return result
    }
}

public struct ModeDraft {
    private struct RestorationBinding {
        let modeId: String
        let revision: Int
        let catalogRevision: Int
    }
    private var restoration: RestorationBinding?
    public let name: String
    public let description: String
    public let scope: [String]
    public let desired: [String: String]

    public init(name: String, description: String, scope: [String], desired: [String: String]) {
        self.name = name; self.description = description; self.scope = scope; self.desired = desired
        restoration = nil
    }
    public init(restoring selected: ModeRevision, current: ModeRevision, catalog: ServiceCatalog) throws {
        try ModeHistory.validateResponse(mode: current, revision: selected.revision, response: selected)
        guard selected.revision < current.revision, (catalog.registryRevision ?? 0) > 0 else { throw ValidationError("请选择历史修订并刷新当前登记目录，再创建恢复草稿") }
        try selected.validateEditable()
        self.init(name: selected.name, description: selected.description, scope: selected.scope, desired: selected.desired)
        restoration = RestorationBinding(modeId: current.id, revision: current.revision, catalogRevision: catalog.registryRevision!)
        _ = try parameters(editing: current, catalog: catalog)
    }
    public func updating(name: String, description: String, scope: [String], desired: [String: String]) -> ModeDraft {
        var updated = ModeDraft(name: name, description: description, scope: scope, desired: desired)
        updated.restoration = restoration
        return updated
    }
    public func parameters(editing: ModeRevision?, catalog: ServiceCatalog?) throws -> [String: RPCValue] {
        if let restoration {
            guard editing?.id == restoration.modeId, editing?.revision == restoration.revision, catalog?.registryRevision == restoration.catalogRevision else {
                throw ValidationError("恢复草稿的模式、当前修订或登记目录已变化，请重新读取历史后准备")
            }
        }
        for (value, maximum) in [(name,80), (description,2000)] {
            guard value.unicodeScalars.count <= maximum, !value.unicodeScalars.contains(where: { $0.value < 32 }) else { throw ValidationError("模式名称或说明过长，或包含不支持的控制字符") }
        }
        guard !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty, !scope.isEmpty, Set(scope).count == scope.count,
              scope.allSatisfy(modeIdentifier), !desired.isEmpty,
              desired.allSatisfy({ modeIdentifier($0.key) && ["running", "stopped"].contains($0.value) }) else { throw ValidationError("模式名称、设备范围或服务目标无效") }
        var result: [String: RPCValue] = ["document": .object(["name": .string(name), "description": .string(description),
            "scope": .array(scope.map(RPCValue.string)), "desired": .object(desired.mapValues(RPCValue.string))])]
        if let editing {
            try editing.validateEditable()
            guard modeIdentifier(editing.id), editing.revision > 0, editing.revision < maximumModeRevision else { throw ValidationError("原模式身份或修订无效，请重新读取") }
            result["mode_id"] = .string(editing.id); result["expected_revision"] = .int(editing.revision)
        }
        if let catalog, let revision = catalog.registryRevision {
            guard (1...maximumModeRevision).contains(revision) else { throw ValidationError("当前登记目录修订无效") }
            try catalog.validateTargets(scope: scope, desired: desired)
            result["catalog_revision"] = .int(revision)
        }
        return result
    }
}
