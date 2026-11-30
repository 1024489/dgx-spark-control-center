import Foundation
import CryptoKit

private let maintenanceID = "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", maintenanceSHA = "^[0-9a-f]{64}$"
private func mpRequire(_ condition: Bool) throws { guard condition else { throw ValidationError("维护原计划的字段、范围或来源不一致") } }
private func mpObject(_ value: RPCValue?) throws -> [String: RPCValue] { guard case let .object(raw)? = value else { throw ValidationError("维护计划缺少完整对象") }; return raw }
private func mpFields(_ raw: [String: RPCValue], _ keys: Set<String>) throws { try mpRequire(Set(raw.keys) == keys) }
private func mpText(_ value: RPCValue?, pattern: String? = nil) throws -> String {
    guard case let .string(text)? = value, !text.isEmpty, text.count <= 200, !text.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 }), pattern == nil || text.range(of: pattern!, options: .regularExpression) != nil else { throw ValidationError("维护计划文本或身份无效") }; return text
}
private func mpStrings(_ value: RPCValue?) throws -> [String] {
    guard case let .array(values)? = value, values.count <= 256 else { throw ValidationError("维护范围列表无效") }
    let strings = try values.map { try mpText($0, pattern: maintenanceID) }; try mpRequire(Set(strings).count == strings.count); return strings
}
private func mpTime(_ value: RPCValue?) throws -> Double {
    let number: Double
    switch value { case let .int(n)?: number = Double(n); case let .number(n)?: number = n; default: throw ValidationError("维护计划时间无效") }
    try mpRequire(number.isFinite && (0...253402300799).contains(number)); return number
}

public struct MaintenanceSelection: Equatable {
    public let action: String, nodes: [String], registryRevision: Int
    public var parameters: [String: RPCValue] { ["action": .string(action), "nodes": .array(nodes.map(RPCValue.string)), "registry_revision": .int(registryRevision)] }
    public init(action: String, nodes: [String], catalog: ServiceCatalog) throws {
        guard ["reboot", "poweroff"].contains(action), !nodes.isEmpty, nodes.count <= 32, Set(nodes).count == nodes.count,
              nodes.allSatisfy({ catalog.nodes[$0]?.role == "spark" }), let revision = catalog.registryRevision, (1...Int(Int32.max)).contains(revision) else { throw ValidationError("请选择已登记Spark设备及维护动作，并刷新登记目录") }
        self.action = action; self.nodes = nodes.sorted(); self.registryRevision = revision
    }
}

public struct MaintenancePlan: Decodable {
    public struct Service: Identifiable {
        public let id: String, label: String, state: String, members: [String], isProtected: Bool, managedStop: Bool
    }
    public let raw: [String: RPCValue], schemaVersion: Int, previewID: String, actor: String, action: String, controlGeneration: String, sha256: String
    public let registryRevision: Int, powerNodes: [String], powerOrder: [String], affectedNodes: [String], guardNodes: [String], requiredLocks: [String], stopOrder: [String], coordinatorTargeted: Bool
    public let createdAt: Double, expiresAt: Double, services: [Service]
    public var recoveryPolicy: String { "manual" }
    public var powerConfirmed: Bool { false }
    public var businessVerified: Bool { false }
    public var payload: [String: RPCValue] { ["preview_id": .string(previewID), "plan_sha256": .string(sha256), "control_generation": .string(controlGeneration)] }
    public init(from decoder: Decoder) throws { try self.init(raw: decoder.singleValueContainer().decode([String: RPCValue].self)) }
    public init(raw: [String: RPCValue]) throws {
        guard case let .int(version)? = raw["schema_version"], [1, 2].contains(version) else { throw ValidationError("维护计划版本未支持") }; schemaVersion = version
        var fields: Set<String> = ["schema_version", "preview_id", "actor", "request", "registry", "impact", "nodes", "coordinator_node", "control_generation", "created_at", "expires_at", "plan_sha256"]
        if version == 2 { fields.insert("preparation") }; try mpFields(raw, fields)
        previewID = try mpText(raw["preview_id"], pattern: "^[0-9a-f]{32}$"); sha256 = try mpText(raw["plan_sha256"], pattern: maintenanceSHA)
        actor = try mpText(raw["actor"]); controlGeneration = try mpText(raw["control_generation"], pattern: maintenanceID)
        createdAt = try mpTime(raw["created_at"]); expiresAt = try mpTime(raw["expires_at"]); try mpRequire(expiresAt > createdAt && expiresAt <= createdAt + 120)
        let registryRaw = try mpObject(raw["registry"]), registry = try RegistryDraft(snapshot: RegistrySnapshot(document: registryRaw))
        registryRevision = registry.revision
        let request = try mpObject(raw["request"]); try mpFields(request, ["action", "nodes", "registry_revision"])
        action = try mpText(request["action"]); powerNodes = try mpStrings(request["nodes"]).sorted()
        try mpRequire(["reboot", "poweroff"].contains(action) && !powerNodes.isEmpty && powerNodes.count <= 32 && request["registry_revision"] == .int(registryRevision) && powerNodes.allSatisfy { registry.nodes[$0]?.role == "spark" })
        let coordinator = try mpText(raw["coordinator_node"], pattern: maintenanceID); try mpRequire(registry.nodes[coordinator]?.role == "spark")
        powerOrder = powerNodes.filter { $0 != coordinator } + (powerNodes.contains(coordinator) ? [coordinator] : [])
        coordinatorTargeted = powerNodes.contains(coordinator)
        let selectedPower = powerNodes
        var affected = Set(registry.services.filter { !Set($0.value.members.keys).isDisjoint(with: selectedPower) }.keys)
        while true {
            let expanded = affected.union(registry.services.filter { !Set($0.value.dependsOn).isDisjoint(with: affected) }.keys)
            if expanded == affected { break }; affected = expanded
        }
        affectedNodes = Set(powerNodes).union(affected.flatMap { registry.services[$0]!.members.keys }).sorted()
        guardNodes = registry.nodes.filter { $0.value.role == "guard" }.keys.sorted()
        var visited = Set<String>(), order: [String] = []
        func visit(_ key: String) { if visited.contains(key) { return }; visited.insert(key); for dependency in registry.services[key]!.dependsOn.sorted() where affected.contains(dependency) { visit(dependency) }; order.append(key) }
        for key in affected.sorted() { visit(key) }; stopOrder = order.reversed()
        requiredLocks = Set(affectedNodes.map { "node:" + $0 }).union(guardNodes.map { "guard:" + $0 }).union(affected.map { "service:" + $0 }).union(["entry:managed"]).union(affected.flatMap { registry.services[$0]!.claims.keys.map { "profile:" + $0 } }).sorted()
        let impact = try mpObject(raw["impact"])
        // 来源摘要由服务端保存和复核；客户端不把Python浮点JSON重编码当作授权摘要。
        try mpRequire(impact["schema_version"] == .int(1) && impact["scope"] == .string("registered_maintenance_impact") && impact["action"] == .string(action) && impact["registry_revision"] == .int(registryRevision))
        for (key, expected) in [("power_nodes", powerNodes), ("power_order", powerOrder), ("affected_nodes", affectedNodes), ("guard_nodes", guardNodes), ("required_locks", requiredLocks), ("dependency_stop_order", stopOrder), ("protected_services", affected.filter { registry.services[$0]!.isProtected }.sorted())] { try mpRequire(impact[key] == .array(expected.map(RPCValue.string))) }
        try mpRequire(impact["coordinator_targeted"] == .bool(coordinatorTargeted) && impact["recovery_policy"] == .string("manual") && ["execution_available", "drain_verified", "power_confirmed", "business_verified"].allSatisfy { impact[$0] == .bool(false) })
        _ = try mpText(impact["registry_sha256"], pattern: maintenanceSHA); try mpRequire((-5...30).contains(createdAt - (try mpTime(impact["checked_at"]))))
        guard case let .array(rows)? = impact["services"], rows.count == affected.count else { throw ValidationError("维护服务影响清单不完整") }
        var parsed: [Service] = []
        for (key, value) in zip(affected.sorted(), rows) {
            let row = try mpObject(value), spec = registry.services[key]!; try mpFields(row, ["id", "label", "members", "depends_on", "protected", "state", "managed_stop"])
            let managed = spec.driver != "observe" && spec.actions.contains("stop"), state = try mpText(row["state"])
            try mpRequire(row["id"] == .string(key) && row["label"] == .string(spec.label) && row["members"] == .array(spec.members.keys.sorted().map(RPCValue.string)) && row["depends_on"] == .array(spec.dependsOn.sorted().map(RPCValue.string)) && row["protected"] == .bool(spec.isProtected) && row["managed_stop"] == .bool(managed) && ["running", "stopped", "loading", "unknown"].contains(state))
            parsed.append(Service(id: key, label: spec.label, state: state, members: spec.members.keys.sorted(), isProtected: spec.isProtected, managedStop: managed))
        }; services = parsed
        let nodes = try mpObject(raw["nodes"]); try mpRequire(Set(nodes.keys) == Set(powerNodes))
        for (node, value) in nodes {
            let spec = try mpObject(value); try mpFields(spec, ["node_id", "generation", "component_version", "component_digest", "transport_pin", "control_sha256", "helper_sha256", "allowed_uid", "expected_boot", "expires_at", "sampled_at", "enabled", "actions", "reason", "status"])
            try mpRequire(spec["node_id"] == .string(node) && spec["generation"] == .string(controlGeneration) && spec["enabled"] == .bool(true) && spec["status"] == .string("available") && spec["reason"] == .string("ready"))
            try mpRequire(["0.10.3", "0.11.0", "0.12.0", "0.13.0", "0.14.0", "0.15.0", "0.16.0"].contains(try mpText(spec["component_version"])) && (try mpStrings(spec["actions"])).contains(action))
            for key in ["component_digest", "transport_pin", "control_sha256", "helper_sha256"] { _ = try mpText(spec[key], pattern: maintenanceSHA) }
            _ = try mpText(spec["expected_boot"], pattern: "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
            guard case let .int(uid)? = spec["allowed_uid"], (1...Int(Int32.max)).contains(uid) else { throw ValidationError("维护节点原权限身份无效") }
            try mpRequire((-5...30).contains(createdAt - (try mpTime(spec["sampled_at"]))) && expiresAt <= (try mpTime(spec["expires_at"])) - 90)
        }
        if version == 2 {
            let prep = try mpObject(raw["preparation"]); try mpFields(prep, ["schema_version", "generation", "roles", "control_sha256", "boot_ids", "power_nodes", "operations", "nodes", "checked_at"])
            let roles = try mpObject(prep["roles"]); try mpFields(roles, ["head", "worker", "business"])
            let allNodes = try Set(roles.values.map { try mpText($0, pattern: maintenanceID) }), boots = try mpObject(prep["boot_ids"]), specs = try mpObject(prep["nodes"])
            try mpRequire(allNodes.count == 3 && allNodes == Set(affectedNodes + guardNodes) && Set(boots.keys) == allNodes && Set(specs.keys) == allNodes && roles["head"] == .string(coordinator) && prep["generation"] == .string(controlGeneration) && prep["schema_version"] == .int(1) && prep["power_nodes"] == .array(powerNodes.map(RPCValue.string)) && impact["node_boot_ids"] == prep["boot_ids"])
            let operations: [RPCValue] = [.object(["node_id": .string(coordinator), "operation": .string("vector_block")])] + powerOrder.map { .object(["node_id": .string($0), "operation": .string("auxiliary_stop")]) }
            try mpRequire(prep["operations"] == .array(operations) && (-5...30).contains(createdAt - (try mpTime(prep["checked_at"]))))
            for (role, nodeValue) in roles {
                let node = try mpText(nodeValue), spec = try mpObject(specs[node])
                try mpFields(spec, ["node_id", "role", "generation", "component_version", "component_digest", "transport_pin", "enabled", "writer", "description"])
                try mpRequire(registry.nodes[node]?.role == (role == "business" ? "guard" : "spark") && spec["node_id"] == nodeValue && spec["role"] == .string(role) && spec["generation"] == .string(controlGeneration) && spec["enabled"] == .bool(true) && spec["writer"] == .object(["prepared": .bool(true), "owner": .string("manager"), "generation": .string(controlGeneration)]))
                try mpRequire(["0.11.0", "0.12.0", "0.13.0", "0.14.0", "0.15.0", "0.16.0"].contains(try mpText(spec["component_version"])))
                for key in ["component_digest", "transport_pin"] { _ = try mpText(spec[key], pattern: maintenanceSHA) }
                _ = try mpText(boots[node], pattern: "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
                if role == "business" { try mpRequire(spec["description"] == .null) }
                else {
                    let description = try mpObject(spec["description"])
                    try mpFields(description, ["protocol_version", "node_id", "generation", "manifest_sha256", "supported", "enabled", "operations", "auxiliary", "reason"])
                    let expectedOperations = role == "head" ? ["vector_block", "auxiliary_stop"] : ["auxiliary_stop"]
                    try mpRequire(description["protocol_version"] == .int(1) && description["node_id"] == nodeValue && description["generation"] == .string(controlGeneration) && description["supported"] == .bool(true) && description["enabled"] == .bool(true) && description["operations"] == .array(expectedOperations.map(RPCValue.string)) && description["reason"] == .string("ready"))
                    _ = try mpText(description["manifest_sha256"], pattern: maintenanceSHA)
                    let auxiliary = try mpObject(description["auxiliary"])
                    try mpFields(auxiliary, role == "head" ? ["spark-production-router", "spark-vllm-dify-proxy", "spark-deepseek-dify-proxy"] : ["spark-production-relay"])
                    var containerIDs = Set<String>()
                    for container in auxiliary.values {
                        let identity = try mpObject(container); try mpFields(identity, ["id", "image", "config_sha256"])
                        let id = try mpText(identity["id"], pattern: maintenanceSHA); try mpRequire(containerIDs.insert(id).inserted)
                        _ = try mpText(identity["image"], pattern: "^sha256:[0-9a-f]{64}$"); _ = try mpText(identity["config_sha256"], pattern: maintenanceSHA)
                    }
                }
                if let power = nodes[node] { let power = try mpObject(power); for key in ["component_version", "component_digest", "transport_pin"] { try mpRequire(spec[key] == power[key]) }; try mpRequire(boots[node] == power["expected_boot"] && prep["control_sha256"] == power["control_sha256"]) }
            }
        }
        self.raw = raw
    }
    public func validate(selection: MaintenanceSelection, identity: String, now: Date = Date()) throws {
        try mpRequire(actor == identity && raw["request"] == .object(selection.parameters) && isFresh(at: now))
    }
    public func isFresh(at now: Date) -> Bool { now.timeIntervalSince1970.isFinite && now.timeIntervalSince1970 >= createdAt - 5 && now.timeIntervalSince1970 <= expiresAt }
}

public struct MaintenancePreviewStatus: Decodable {
    public let plan: MaintenancePlan, expired: Bool, executionAvailable: Bool, taskID: String?
    public init(from decoder: Decoder) throws { try self.init(raw: decoder.singleValueContainer().decode([String: RPCValue].self)) }
    public init(raw: [String: RPCValue]) throws {
        try mpFields(raw, ["plan", "expired", "execution_available", "task_id"]); plan = try MaintenancePlan(raw: mpObject(raw["plan"]))
        guard case let .bool(expired)? = raw["expired"], case let .bool(available)? = raw["execution_available"] else { throw ValidationError("维护当前准入状态无效") }; self.expired = expired; executionAvailable = available
        taskID = raw["task_id"] == .null ? nil : try mpText(raw["task_id"], pattern: maintenanceID)
    }
}

public struct MaintenanceCompletionPreview {
    public let previewID: String, taskID: String, nodeID: String, identity: String, sha256: String, originalPlanSHA: String
    public let originalActionID: String, recoveryBoot: String, controlSHA: String, transportPin: String
    public let createdAt: Double, expiresAt: Double
    public init(raw: [String: RPCValue], original: MaintenancePlan, taskID: String, identity: String, nodeID: String, originalIntents: [String: [String: RPCValue]]) throws {
        try mpFields(raw, ["schema_version", "preview_id", "actor", "parent_task_id", "node_id", "original_action_id", "original_plan_sha256", "recovery_boot", "control_sha256", "transport_pin", "observation", "created_at", "expires_at", "execution_available", "plan_sha256"])
        guard case let .string(actor)? = raw["actor"], actor.utf8.elementsEqual(identity.utf8) else { throw ValidationError("收尾候选的管理员身份已变化") }
        try mpRequire(raw["schema_version"] == .int(1) && raw["execution_available"] == .bool(false) && raw["parent_task_id"] == .string(taskID) && raw["node_id"] == .string(nodeID) && raw["original_plan_sha256"] == .string(original.sha256) && original.powerNodes.contains(nodeID))
        self.taskID = try mpText(.string(taskID), pattern: "^[0-9a-f]{32}$"); self.nodeID = try mpText(.string(nodeID), pattern: maintenanceID); self.identity = try mpText(.string(identity))
        previewID = try mpText(raw["preview_id"], pattern: "^[0-9a-f]{32}$"); sha256 = try mpText(raw["plan_sha256"], pattern: maintenanceSHA); originalPlanSHA = original.sha256
        originalActionID = try mpText(raw["original_action_id"], pattern: "^[0-9a-f]{32}$"); controlSHA = try mpText(raw["control_sha256"], pattern: maintenanceSHA); transportPin = try mpText(raw["transport_pin"], pattern: maintenanceSHA)
        recoveryBoot = try mpText(raw["recovery_boot"], pattern: "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
        createdAt = try mpTime(raw["created_at"]); expiresAt = try mpTime(raw["expires_at"]); try mpRequire(expiresAt > createdAt && expiresAt <= createdAt + 120)
        let specs = try mpObject(original.raw["nodes"]), spec = try mpObject(specs[nodeID]), expectedBoot = try mpText(spec["expected_boot"])
        try mpRequire(spec["transport_pin"] == .string(transportPin) && recoveryBoot != expectedBoot)
        try mpRequire(Set(originalIntents.keys).isSubset(of: Set(original.powerNodes)) && originalIntents[nodeID] != nil)
        var actions: [String: String] = [:]
        for (id, intent) in originalIntents {
            try mpFields(intent, ["recorded_at", "request"]); _ = try mpTime(intent["recorded_at"])
            let originalRequest = try mpObject(intent["request"]); try mpFields(originalRequest, ["version", "id", "method", "params"])
            let parameters = try mpObject(originalRequest["params"]); try mpFields(parameters, ["node_id", "generation", "task_id", "action_id", "action", "expected_boot"])
            _ = try mpText(originalRequest["id"], pattern: "^[0-9a-f]{32}$")
            let nodeSpec = try mpObject(specs[id]), action = try mpText(parameters["action_id"], pattern: "^[0-9a-f]{32}$")
            try mpRequire(originalRequest["version"] == .int(1) && originalRequest["method"] == .string("power.schedule") && parameters["node_id"] == .string(id) && parameters["task_id"] == .string(taskID) && parameters["generation"] == .string(original.controlGeneration) && parameters["action"] == .string(original.action) && parameters["expected_boot"] == nodeSpec["expected_boot"])
            actions[id] = action
        }
        try mpRequire(actions[nodeID] == originalActionID)
        let unit = "spark-maint-" + SHA256.hash(data: Data((nodeID + ":" + originalActionID).utf8)).map { String(format: "%02x", $0) }.joined()
        let observation = try mpObject(raw["observation"])
        try mpFields(observation, ["schema_version", "scope", "plan_sha256", "nodes", "samples", "boots", "power_confirmed", "causality_confirmed", "service_recovery_required", "services_restored", "business_verified"])
        try mpRequire(observation["schema_version"] == .int(2) && observation["scope"] == .string("maintenance_power_observation") && observation["plan_sha256"] == .string(original.sha256) && observation["causality_confirmed"] == .bool(false) && observation["service_recovery_required"] == .bool(true) && observation["services_restored"] == .bool(false) && observation["business_verified"] == .bool(false))
        let sampleNodes = try mpObject(observation["samples"]), reportedNodes = try mpObject(observation["nodes"]), boots = try mpObject(observation["boots"])
        try mpRequire(Set(sampleNodes.keys) == Set(originalIntents.keys) && Set(reportedNodes.keys) == Set(sampleNodes.keys) && Set(boots.keys) == Set(original.powerNodes))
        guard case let .array(samples)? = sampleNodes[nodeID], samples.count == 2 else { throw ValidationError("原收尾缺少两次节点观察") }
        let boot = try mpObject(boots[nodeID]); try mpFields(boot, ["expected_boot", "current_boot", "status", "reboot_observed"])
        try mpRequire(boot["expected_boot"] == .string(expectedBoot) && boot["current_boot"] == .string(recoveryBoot) && boot["status"] == .string(original.action == "reboot" ? "reboot_observed" : "online_after_poweroff") && boot["reboot_observed"] == .bool(original.action == "reboot"))
        var times: [Double] = []
        for sample in samples {
            let item = try mpObject(sample); try mpFields(item, ["received_at", "receipt", "issue"]); try mpRequire(item["issue"] == .null)
            let at = try mpTime(item["received_at"]), receipt = try mpObject(item["receipt"]); times.append(at)
            try mpFields(receipt, ["action", "action_id", "expected_boot", "generation", "node_id", "task_id", "protocol_version", "phase", "unit", "created_at", "not_before", "cancel_before", "current_boot", "execution_revoked", "timer_stop_confirmed", "power_confirmed", "business_verified"])
            try mpRequire((-5...30).contains(createdAt - at) && receipt["protocol_version"] == .int(1) && receipt["node_id"] == .string(nodeID) && receipt["task_id"] == .string(taskID) && receipt["action_id"] == .string(originalActionID) && receipt["generation"] == .string(original.controlGeneration) && receipt["action"] == .string(original.action) && receipt["expected_boot"] == .string(expectedBoot) && receipt["current_boot"] == .string(recoveryBoot) && [RPCValue.string("firing"), .string("sent")].contains(receipt["phase"] ?? .null) && receipt["execution_revoked"] == .bool(false) && receipt["power_confirmed"] == .bool(false) && receipt["business_verified"] == .bool(false))
            let arrangedAt = try mpTime(receipt["created_at"]), notBefore = try mpTime(receipt["not_before"]), cancelBefore = try mpTime(receipt["cancel_before"])
            try mpRequire(receipt["unit"] == .string(unit))
            guard case .bool? = receipt["timer_stop_confirmed"] else { throw ValidationError("原电源停止证据无效") }
            try mpRequire(notBefore == arrangedAt + 60 && cancelBefore == arrangedAt + 55 && at >= notBefore - 5 && expiresAt <= at + 30)
        }
        if case let .object(last)? = samples.last { try mpRequire(reportedNodes[nodeID] == last["receipt"]) }
        try mpRequire((0...5).contains(times[1] - times[0]))
        var allRebootObserved = true
        for id in original.powerNodes {
            let nodeSpec = try mpObject(specs[id]), expected = try mpText(nodeSpec["expected_boot"]), entry = try mpObject(boots[id])
            try mpFields(entry, ["expected_boot", "current_boot", "status", "reboot_observed"])
            var status = "not_arranged", current: RPCValue = .null
            if let sampleValue = sampleNodes[id] {
                guard case let .array(pair) = sampleValue, pair.count == 2 else { throw ValidationError("原节点观察次数无效") }
                var stamps: [Double] = [], receipts: [[String: RPCValue]?] = [], issues: [String?] = [], actionID: String?
                for sample in pair {
                    let item = try mpObject(sample); try mpFields(item, ["received_at", "receipt", "issue"])
                    let stamp = try mpTime(item["received_at"]); stamps.append(stamp); try mpRequire((-5...30).contains(createdAt - stamp) && expiresAt <= stamp + 30)
                    let issue = item["issue"] == .null ? nil : try mpText(item["issue"]); try mpRequire(issue == nil || ["unavailable", "unverified"].contains(issue!)); issues.append(issue)
                    if item["receipt"] == .null { try mpRequire(issue != nil); receipts.append(nil); continue }
                    try mpRequire(issue == nil); let receipt = try mpObject(item["receipt"])
                    try mpFields(receipt, ["action", "action_id", "expected_boot", "generation", "node_id", "task_id", "protocol_version", "phase", "unit", "created_at", "not_before", "cancel_before", "current_boot", "execution_revoked", "timer_stop_confirmed", "power_confirmed", "business_verified"])
                    let action = try mpText(receipt["action_id"], pattern: "^[0-9a-f]{32}$"), phase = try mpText(receipt["phase"])
                    try mpRequire(actions[id] == action)
                    if let actionID { try mpRequire(actionID == action) }; actionID = action
                    let expectedUnit = "spark-maint-" + SHA256.hash(data: Data((id + ":" + action).utf8)).map { String(format: "%02x", $0) }.joined()
                    let arrangedAt = try mpTime(receipt["created_at"]), notBefore = try mpTime(receipt["not_before"]), cancelBefore = try mpTime(receipt["cancel_before"])
                    _ = try mpText(receipt["current_boot"], pattern: "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
                    guard case .bool? = receipt["timer_stop_confirmed"] else { throw ValidationError("原电源停止证据无效") }
                    try mpRequire(receipt["protocol_version"] == .int(1) && receipt["node_id"] == .string(id) && receipt["task_id"] == .string(taskID) && receipt["generation"] == .string(original.controlGeneration) && receipt["action"] == .string(original.action) && receipt["expected_boot"] == .string(expected) && receipt["unit"] == .string(expectedUnit) && ["prepared", "arranged", "unconfirmed", "cancelled", "rejected", "firing", "sent"].contains(phase) && receipt["execution_revoked"] == .bool(phase == "cancelled") && receipt["power_confirmed"] == .bool(false) && receipt["business_verified"] == .bool(false) && notBefore == arrangedAt + 60 && cancelBefore == arrangedAt + 55)
                    receipts.append(receipt)
                }
                try mpRequire((0...5).contains(stamps[1] - stamps[0]) && reportedNodes[id] == (receipts[1].map(RPCValue.object) ?? .null))
                if issues.contains(where: { $0 == "unverified" }) { status = "unverified" }
                else if receipts.contains(where: { $0 == nil }) { status = "unavailable" }
                else if let first = receipts[0], let last = receipts[1] {
                    current = last["current_boot"] ?? .null
                    if first["current_boot"] != current { status = "boot_unstable" }
                    else if current == .string(expected) { status = "original_boot" }
                    else if original.action == "poweroff" { status = "online_after_poweroff" }
                    else if [first, last].enumerated().allSatisfy({ index, value in
                        guard case let .string(phase)? = value["phase"], ["firing", "sent"].contains(phase), let notBefore = try? mpTime(value["not_before"]) else { return false }
                        return stamps[index] >= notBefore - 5
                    }) { status = "reboot_observed" }
                    else { status = "new_boot_unattributed" }
                }
            }
            let observed = status == "reboot_observed"; allRebootObserved = allRebootObserved && observed
            try mpRequire(entry["expected_boot"] == .string(expected) && entry["current_boot"] == current && entry["status"] == .string(status) && entry["reboot_observed"] == .bool(observed))
        }
        try mpRequire(observation["power_confirmed"] == .bool(original.action == "reboot" && allRebootObserved))
    }
    public func isFresh(at date: Date) -> Bool { date.timeIntervalSince1970.isFinite && (createdAt - 5...expiresAt).contains(date.timeIntervalSince1970) }
}

public struct MaintenanceRecoveryPreflight {
    public struct Node: Identifiable {
        public let id: String, status: String, boot: String?, sampledAt: Double?
        public func status(at now: Date) -> String { status == "fresh" && sampledAt.map { now.timeIntervalSince1970.isFinite && (-5...30).contains(now.timeIntervalSince1970 - $0) } != true ? "stale" : status }
    }
    public struct Interlock: Identifiable { public let id: String, state: String, boot: String? }
    public let lockMode: String, checkedAt: Double, nodes: [Node], conflicts: [String]
    public let interlocks: [Interlock]?, interlocksCheckedAt: Double?
    public var executionAvailable: Bool { false }
    public init(raw: [String: RPCValue], original: MaintenancePlan, taskID: String) throws {
        guard case let .int(version)? = raw["schema_version"], [1, 2].contains(version) else { throw ValidationError("维护恢复预检查版本未支持") }
        var fields: Set<String> = ["schema_version", "scope", "parent_task_id", "original_plan_sha256", "lock_mode", "lock_conflicts", "current_impact", "execution_available", "reason", "services_restored", "business_verified"]
        if version == 2 { fields.insert("power_interlocks") }; try mpFields(raw, fields)
        _ = try mpText(.string(taskID), pattern: "^[0-9a-f]{32}$")
        try mpRequire(raw["scope"] == .string("maintenance_recovery_preflight") && raw["parent_task_id"] == .string(taskID) && raw["original_plan_sha256"] == .string(original.sha256) && raw["execution_available"] == .bool(false) && raw["reason"] == .string("recovery_protocol_unavailable") && raw["services_restored"] == .bool(false) && raw["business_verified"] == .bool(false))
        lockMode = try mpText(raw["lock_mode"]); try mpRequire(["parent", "reacquire"].contains(lockMode))
        let conflictValues = try mpObject(raw["lock_conflicts"]); try mpRequire(Set(conflictValues.keys).isSubset(of: Set(original.requiredLocks)))
        for value in conflictValues.values { _ = try mpText(value, pattern: "^[0-9a-f]{32}$") }; conflicts = conflictValues.keys.sorted()
        let impact = try mpObject(raw["current_impact"]), before = try mpObject(original.raw["impact"])
        for key in ["schema_version", "scope", "action", "registry_revision", "registry_sha256", "connection_sha256", "power_nodes", "power_order", "coordinator_targeted", "affected_nodes", "guard_nodes", "required_locks", "dependency_stop_order", "protected_services"] { try mpRequire(impact[key] == before[key]) }
        try mpRequire(["execution_available", "drain_verified", "power_confirmed", "business_verified"].allSatisfy { impact[$0] == .bool(false) })
        checkedAt = try mpTime(impact["checked_at"])
        let observations = try mpObject(impact["node_observations"]), boots = try mpObject(impact["node_boot_ids"]), nodeIDs = Set(original.affectedNodes + original.guardNodes)
        try mpRequire(Set(observations.keys) == nodeIDs && Set(boots.keys) == nodeIDs)
        var parsed: [Node] = []
        for id in nodeIDs.sorted() {
            let value = try mpObject(observations[id]); try mpFields(value, ["status", "sampled_at"])
            let status = try mpText(value["status"]); try mpRequire(["fresh", "stale", "unknown"].contains(status))
            let sampled = value["sampled_at"] == .null ? nil : try mpTime(value["sampled_at"])
            if let sampled { if status == "fresh" { try mpRequire((-5...30).contains(checkedAt - sampled)) } }
            else { try mpRequire(status != "fresh") }
            let boot = boots[id] == .null ? nil : try mpText(boots[id], pattern: "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
            parsed.append(Node(id: id, status: status, boot: boot, sampledAt: sampled))
        }
        nodes = parsed
        if version == 2 && raw["power_interlocks"] != .null {
            let value = try mpObject(raw["power_interlocks"]); try mpFields(value, ["schema_version", "parent_task_id", "plan_sha256", "checked_at", "nodes", "services_restored", "business_verified"])
            try mpRequire(value["schema_version"] == .int(1) && value["parent_task_id"] == .string(taskID) && value["plan_sha256"] == .string(original.sha256) && value["services_restored"] == .bool(false) && value["business_verified"] == .bool(false))
            let at = try mpTime(value["checked_at"]), entries = try mpObject(value["nodes"]); try mpRequire((-5...30).contains(checkedAt - at) && Set(entries.keys) == Set(original.powerNodes))
            interlocksCheckedAt = at; var parsedInterlocks: [Interlock] = []
            for id in entries.keys.sorted() {
                let item = try mpObject(entries[id]); try mpFields(item, ["state", "current_boot"])
                let state = try mpText(item["state"]); try mpRequire(["no_intent", "pending_power", "closed", "completion_required", "released", "unknown"].contains(state))
                let boot = item["current_boot"] == .null ? nil : try mpText(item["current_boot"], pattern: "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
                try mpRequire(["unknown", "no_intent"].contains(state) ? boot == nil : boot != nil)
                if ["completion_required", "released"].contains(state) { let originalNodes = try mpObject(original.raw["nodes"]), originalNode = try mpObject(originalNodes[id]); try mpRequire(item["current_boot"] != originalNode["expected_boot"]) }
                parsedInterlocks.append(Interlock(id: id, state: state, boot: boot))
            }; interlocks = parsedInterlocks
        } else { interlocks = nil; interlocksCheckedAt = nil }
    }
    public func isFresh(at now: Date) -> Bool { now.timeIntervalSince1970.isFinite && (-5...30).contains(now.timeIntervalSince1970 - checkedAt) && (interlocksCheckedAt.map { (-5...30).contains(now.timeIntervalSince1970 - $0) } ?? true) && nodes.allSatisfy { $0.status != "fresh" || $0.sampledAt.map { (-5...30).contains(now.timeIntervalSince1970 - $0) } == true } }
}

public struct MaintenanceRecoveryModes {
    public struct Candidate: Identifiable {
        public var id: String { mode.id }
        public let mode: ModeRevision, approvedBy: String, modeSHA: String, approvalID: String
        public let unspecifiedServices: [String], additionalServices: [String], additionalNodes: [String]
    }
    public let lockMode: String, modes: [Candidate]
    public init(raw: [String: RPCValue], original: MaintenancePlan, taskID: String) throws {
        try mpFields(raw, ["schema_version", "parent_task_id", "original_plan_sha256", "lock_mode", "modes", "execution_available", "services_restored", "business_verified"])
        try mpRequire(raw["schema_version"] == .int(1) && raw["parent_task_id"] == .string(taskID) && raw["original_plan_sha256"] == .string(original.sha256) && raw["execution_available"] == .bool(false) && raw["services_restored"] == .bool(false) && raw["business_verified"] == .bool(false))
        _ = try mpText(.string(taskID), pattern: "^[0-9a-f]{32}$")
        lockMode = try mpText(raw["lock_mode"]); try mpRequire(["parent", "reacquire"].contains(lockMode))
        guard case let .array(rows)? = raw["modes"], rows.count <= 256 else { throw ValidationError("恢复模式候选无效") }
        var candidates: [Candidate] = [], seen = Set<String>()
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        for value in rows {
            let row = try mpObject(value); try mpFields(row, ["mode", "approval", "affected_services_not_specified", "additional_services", "additional_nodes"])
            let modeRaw = try mpObject(row["mode"]); try mpFields(modeRaw, ["id", "revision", "catalog_revision", "name", "description", "scope", "desired"])
            let modeID = try mpText(modeRaw["id"], pattern: maintenanceID); try mpRequire(seen.insert(modeID).inserted)
            guard case let .int(revision)? = modeRaw["revision"], revision > 0, modeRaw["catalog_revision"] == .int(original.registryRevision) else { throw ValidationError("恢复模式修订或目录不符") }
            let scope = try mpStrings(modeRaw["scope"]), desired = try mpObject(modeRaw["desired"])
            try mpRequire(!scope.isEmpty && !desired.isEmpty && desired.count <= 256)
            for (id, state) in desired { _ = try mpText(.string(id), pattern: maintenanceID); try mpRequire(state == .string("running") || state == .string("stopped")) }
            let mode = try decoder.decode(ModeRevision.self, from: JSONEncoder().encode(RPCValue.object(modeRaw))); try mode.validateEditable()
            let name = try mpText(modeRaw["name"]); try mpRequire(name.count <= 80 && !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && mode.description.count <= 2000)
            let approval = try mpObject(row["approval"]); try mpFields(approval, ["approval_id", "purpose", "mode_id", "revision", "mode_sha256", "catalog_revision", "approved_by", "status"])
            let approvalID = try mpText(approval["approval_id"], pattern: "^[0-9a-f]{32}$")
            let sha = try mpText(approval["mode_sha256"], pattern: maintenanceSHA), actor = try mpText(approval["approved_by"])
            try mpRequire(recoveryModeDigest(raw: modeRaw) == sha)
            try mpRequire(approval["purpose"] == .string("maintenance_recovery") && approval["mode_id"] == .string(modeID) && approval["revision"] == .int(revision) && approval["catalog_revision"] == .int(original.registryRevision) && approval["status"] == .string("approved"))
            let unspecified = try mpStrings(row["affected_services_not_specified"]), additional = try mpStrings(row["additional_services"]), extraNodes = try mpStrings(row["additional_nodes"])
            let affected = Set(original.services.map(\.id)), target = Set(desired.keys)
            try mpRequire(unspecified == affected.subtracting(target).sorted() && additional == target.subtracting(affected).sorted() && extraNodes == Set(scope).subtracting(original.affectedNodes).sorted())
            candidates.append(Candidate(mode: mode, approvedBy: actor, modeSHA: sha, approvalID: approvalID, unspecifiedServices: unspecified, additionalServices: additional, additionalNodes: extraNodes))
        }
        modes = candidates
    }
}

public struct MaintenanceRecoveryDraftReceipt {
    public let draftID: String, sha256: String, createdAt: Double, expiresAt: Double
    public let preflight: MaintenanceRecoveryPreflight
    public var executionAvailable: Bool { false }
    public var complete: Bool { false }

    public init(raw: [String: RPCValue], original: MaintenancePlan, request: RecoveryDraftRequest) throws {
        try request.validate()
        try mpFields(raw, ["schema_version", "draft_id", "parent_task_id", "original_plan_sha256", "actor", "request_key", "choice", "mode", "approval", "preflight", "created_at", "expires_at", "complete", "execution_available", "services_restored", "business_verified", "draft_sha256"])
        guard case let .string(returnedKey)? = raw["request_key"], returnedKey.utf8.elementsEqual(request.key.utf8) else { throw ValidationError("恢复草案原请求编号不符") }
        try mpRequire(raw["schema_version"] == .int(1) && original.sha256 == request.originalPlanSHA && raw["parent_task_id"] == .string(request.taskID) && raw["original_plan_sha256"] == .string(request.originalPlanSHA) && raw["actor"] == .string(request.identity) && raw["choice"] == .object(request.choice))
        try mpRequire(["complete", "execution_available", "services_restored", "business_verified"].allSatisfy { raw[$0] == .bool(false) })
        draftID = try mpText(raw["draft_id"], pattern: "^[0-9a-f]{32}$")
        let expectedID = try recoveryModeDigest(raw: ["actor": .string(request.identity), "key": .string(request.key)])
        try mpRequire(draftID == String(expectedID.prefix(32)))
        // 服务端保存并复核完整摘要；浮点数的跨语言 JSON 编码不能用作本地摘要复算。
        sha256 = try mpText(raw["draft_sha256"], pattern: maintenanceSHA)
        createdAt = try mpTime(raw["created_at"]); expiresAt = try mpTime(raw["expires_at"])
        let preflightRaw = try mpObject(raw["preflight"])
        try mpRequire(preflightRaw["schema_version"] == .int(2))
        preflight = try MaintenanceRecoveryPreflight(raw: preflightRaw, original: original, taskID: request.taskID)
        try mpRequire(expiresAt >= createdAt && expiresAt <= createdAt + 30 && preflight.isFresh(at: Date(timeIntervalSince1970: createdAt)) && preflight.isFresh(at: Date(timeIntervalSince1970: expiresAt)))
        if request.choice["policy"] == .string("manual") {
            try mpRequire(raw["mode"] == .null && raw["approval"] == .null)
        } else {
            let mode = try mpObject(raw["mode"]), approval = try mpObject(raw["approval"])
            let desired = try mpObject(mode["desired"]), scope = try mpStrings(mode["scope"])
            let affected = Set(original.services.map(\.id)), target = Set(desired.keys)
            let row: [String: RPCValue] = ["mode": .object(mode), "approval": .object(approval), "affected_services_not_specified": .array(affected.subtracting(target).sorted().map(RPCValue.string)), "additional_services": .array(target.subtracting(affected).sorted().map(RPCValue.string)), "additional_nodes": .array(Set(scope).subtracting(original.affectedNodes).sorted().map(RPCValue.string))]
            let envelope: [String: RPCValue] = ["schema_version": .int(1), "parent_task_id": .string(request.taskID), "original_plan_sha256": .string(original.sha256), "lock_mode": .string(preflight.lockMode), "modes": .array([.object(row)]), "execution_available": .bool(false), "services_restored": .bool(false), "business_verified": .bool(false)]
            let parsed = try MaintenanceRecoveryModes(raw: envelope, original: original, taskID: request.taskID)
            try mpRequire(parsed.modes.count == 1 && mode["id"] == request.choice["mode_id"] && mode["revision"] == request.choice["revision"] && approval["approval_id"] == request.choice["approval_id"] && approval["mode_sha256"] == request.choice["mode_sha256"])
        }
    }
}

public struct MaintenanceRecoveryDraftWithdrawal {
    public let withdrawn: Bool
    public let receipt: MaintenanceRecoveryDraftReceipt?
    public init(raw: [String: RPCValue], original: MaintenancePlan, request: RecoveryDraftRequest) throws {
        try request.validate()
        try mpFields(raw, ["task_id", "key", "actor", "withdrawn", "draft"])
        guard case let .string(returnedKey)? = raw["key"], returnedKey.utf8.elementsEqual(request.key.utf8) else { throw ValidationError("封存原请求编号不符") }
        try mpRequire(raw["task_id"] == .string(request.taskID) && raw["actor"] == .string(request.identity) && original.sha256 == request.originalPlanSHA)
        guard case let .bool(value)? = raw["withdrawn"] else { throw ValidationError("封存回执状态无效") }
        withdrawn = value
        if value { try mpRequire(raw["draft"] == .null); receipt = nil }
        else { receipt = try MaintenanceRecoveryDraftReceipt(raw: mpObject(raw["draft"]), original: original, request: request) }
    }
}

public struct MaintenanceRecoveryDraftHistory {
    public struct Draft: Identifiable {
        public let id: String, requestKey: String?, policy: String, modeName: String?, createdAt: Double, expiresAt: Double
    }
    public let drafts: [Draft]
    public init(raw: [String: RPCValue], original: MaintenancePlan, taskID: String) throws {
        try mpFields(raw, ["parent_task_id", "original_plan_sha256", "drafts"])
        _ = try mpText(.string(taskID), pattern: "^[0-9a-f]{32}$")
        try mpRequire(raw["parent_task_id"] == .string(taskID) && raw["original_plan_sha256"] == .string(original.sha256))
        guard case let .array(rows)? = raw["drafts"], rows.count <= 32 else { throw ValidationError("恢复草案历史超出支持范围") }
        var parsed: [Draft] = [], ids = Set<String>(), keys = Set<Data>()
        for item in rows {
            let row = try mpObject(item); try mpFields(row, ["draft_id", "request_key", "policy", "created_at", "expires_at", "mode_name"])
            let id = try mpText(row["draft_id"], pattern: "^[0-9a-f]{32}$"), policy = try mpText(row["policy"])
            try mpRequire(ids.insert(id).inserted && ["manual", "approved_mode"].contains(policy))
            let key: String?
            if row["request_key"] == .null { key = nil }
            else if case let .string(value)? = row["request_key"], !value.isEmpty, value.unicodeScalars.count <= 200, !value.unicodeScalars.contains(where: { $0.value < 32 }) { key = value }
            else { throw ValidationError("恢复草案原请求编号无效") }
            if let key { try mpRequire(keys.insert(Data(key.utf8)).inserted) }
            let name = row["mode_name"] == .null ? nil : try mpText(row["mode_name"])
            try mpRequire(policy == "manual" ? name == nil : name != nil && name!.count <= 80)
            let created = try mpTime(row["created_at"]), expires = try mpTime(row["expires_at"])
            try mpRequire(expires >= created && expires <= created + 30)
            parsed.append(Draft(id: id, requestKey: key, policy: policy, modeName: name, createdAt: created, expiresAt: expires))
        }
        drafts = parsed
    }
}

public struct MaintenanceRecoveryCandidate {
    public struct Step: Identifiable {
        public var id: String { service }
        public let service: String, node: String, action: String
    }
    public let steps: [Step], requiredLocks: [String], additionalLocks: [String], unspecifiedServices: [String], additionalServices: [String], additionalNodes: [String], outsideImpactServices: [String], blockers: [String]
    public let checkedAt: Double, expiresAt: Double
    public let preflight: MaintenanceRecoveryPreflight
    public var executionAvailable: Bool { false }
    public func isFresh(at date: Date) -> Bool { date.timeIntervalSince1970.isFinite && date.timeIntervalSince1970 >= checkedAt - 5 && date.timeIntervalSince1970 <= expiresAt }
    public init(raw: [String: RPCValue], original: MaintenancePlan, request: RecoveryDraftRequest, draft: [String: RPCValue]) throws {
        let receipt = try MaintenanceRecoveryDraftReceipt(raw: draft, original: original, request: request)
        try mpFields(raw, ["schema_version", "parent_task_id", "original_plan_sha256", "draft_id", "mode_id", "mode_revision", "steps", "required_locks", "additional_locks", "unspecified_affected_services", "additional_services", "additional_nodes", "outside_impact_services", "blockers", "execution_available", "services_restored", "business_verified", "preflight", "checked_at", "expires_at"])
        try mpRequire(raw["schema_version"] == .int(1) && raw["parent_task_id"] == .string(request.taskID) && raw["original_plan_sha256"] == .string(original.sha256) && raw["draft_id"] == .string(receipt.draftID) && raw["mode_id"] == request.choice["mode_id"] && raw["mode_revision"] == request.choice["revision"] && request.choice["policy"] == .string("approved_mode"))
        try mpRequire(["execution_available", "services_restored", "business_verified"].allSatisfy { raw[$0] == .bool(false) })
        let modeRaw = try mpObject(draft["mode"]), desired = try mpObject(modeRaw["desired"]), scope = try mpStrings(modeRaw["scope"])
        let registry = try RegistryDraft(snapshot: RegistrySnapshot(document: mpObject(original.raw["registry"])))
        requiredLocks = try mpStrings(raw["required_locks"]); additionalLocks = try mpStrings(raw["additional_locks"])
        try mpRequire(requiredLocks == requiredLocks.sorted() && additionalLocks == Set(requiredLocks).subtracting(original.requiredLocks).sorted() && Set(original.requiredLocks).isSubset(of: Set(requiredLocks)))
        var dependencies = Set<String>()
        func include(_ id: String) throws {
            if dependencies.contains(id) { return }
            guard let spec = registry.services[id] else { throw ValidationError("恢复模式依赖未登记") }
            dependencies.insert(id)
            for dependency in spec.dependsOn { try include(dependency) }
        }
        for id in desired.keys { try include(id) }
        var necessary = Set(dependencies.map { "service:" + $0 })
        for id in dependencies { necessary.formUnion(registry.services[id]!.members.keys.map { "node:" + $0 }) }
        for (id,spec) in registry.services where dependencies.contains(id) || !Set(spec.members.keys).isDisjoint(with: scope) { necessary.formUnion(spec.claims.keys.map { "profile:" + $0 }) }
        try mpRequire(necessary.isSubset(of: Set(requiredLocks)))
        let affected = Set(original.services.map(\.id)), targets = Set(desired.keys)
        unspecifiedServices = try mpStrings(raw["unspecified_affected_services"]); additionalServices = try mpStrings(raw["additional_services"]); additionalNodes = try mpStrings(raw["additional_nodes"]); outsideImpactServices = try mpStrings(raw["outside_impact_services"])
        try mpRequire(unspecifiedServices == affected.subtracting(targets).sorted() && additionalServices == targets.subtracting(affected).sorted() && additionalNodes == Set(scope).subtracting(original.affectedNodes).sorted())
        let outside = Set(requiredLocks.filter { $0.hasPrefix("service:") }.map { String($0.dropFirst(8)) }).subtracting(affected).sorted()
        try mpRequire(outsideImpactServices == outside)
        guard case let .array(rows)? = raw["steps"], rows.count <= 256 else { throw ValidationError("恢复候选步骤无效") }
        var parsed: [Step] = [], seen = Set<String>()
        for value in rows {
            let row = try mpObject(value); try mpFields(row, ["service", "node", "action"])
            let id = try mpText(row["service"], pattern: maintenanceID), node = try mpText(row["node"], pattern: maintenanceID), action = try mpText(row["action"])
            guard let spec = registry.services[id] else { throw ValidationError("恢复候选包含未登记服务") }
            try mpRequire(seen.insert(id).inserted && node == spec.node && ["start", "stop"].contains(action) && !(action == "stop" && spec.isProtected) && desired[id] == .string(action == "start" ? "running" : "stopped") && spec.actions.contains(action) && Set(spec.members.keys).isSubset(of: Set(scope)) && Set(spec.members.keys.map { "node:" + $0 }).isSubset(of: Set(requiredLocks)) && requiredLocks.contains("service:" + id))
            parsed.append(Step(service: id, node: node, action: action))
        }
        for (index,step) in parsed.enumerated() {
            if step.action == "stop" { try mpRequire(!parsed.prefix(index).contains { $0.action == "start" }) }
            for dependency in registry.services[step.service]!.dependsOn {
                if let other = parsed.firstIndex(where: { $0.service == dependency && $0.action == step.action }) { try mpRequire(step.action == "start" ? other < index : other > index) }
            }
        }
        steps = parsed; blockers = try mpStrings(raw["blockers"])
        checkedAt = try mpTime(raw["checked_at"]); expiresAt = try mpTime(raw["expires_at"])
        let preflightRaw = try mpObject(raw["preflight"])
        try mpRequire(preflightRaw["schema_version"] == .int(2))
        preflight = try MaintenanceRecoveryPreflight(raw: preflightRaw, original: original, taskID: request.taskID)
        let currentImpact = try mpObject(preflightRaw["current_impact"])
        guard case let .array(serviceRows)? = currentImpact["services"] else { throw ValidationError("恢复候选缺少本次服务观察") }
        var observed = Set<String>()
        for value in serviceRows {
            let row = try mpObject(value), id = try mpText(row["id"], pattern: maintenanceID), state = try mpText(row["state"])
            try mpRequire(affected.contains(id) && observed.insert(id).inserted)
            if let target = desired[id] {
                try mpRequire(["running", "stopped"].contains(state) && (target == .string("running") || target == .string("stopped")))
                let step = parsed.first { $0.service == id }
                try mpRequire(state == (target == .string("running") ? "running" : "stopped") ? step == nil : step != nil)
            }
        }
        try mpRequire(observed == affected)
        guard let interlocks = preflight.interlocks else { throw ValidationError("恢复候选缺少本次电源联锁") }
        try mpRequire(expiresAt >= checkedAt && expiresAt <= checkedAt + 30 && preflight.nodes.allSatisfy { $0.status == "fresh" && $0.boot != nil } && preflight.isFresh(at: Date(timeIntervalSince1970: checkedAt)) && preflight.isFresh(at: Date(timeIntervalSince1970: expiresAt)))
        for item in interlocks where !["no_intent", "unknown"].contains(item.state) { try mpRequire(item.boot == preflight.nodes.first(where: { $0.id == item.id })?.boot) }
        var expected = Set<String>()
        if !preflight.conflicts.isEmpty { expected.insert("resource_conflict") }
        if preflight.lockMode == "reacquire" { expected.insert("parent_locks_reacquire_required") }
        if !additionalLocks.isEmpty { expected.insert("additional_locks_required") }
        if !unspecifiedServices.isEmpty { expected.insert("affected_services_unspecified") }
        if !outsideImpactServices.isEmpty { expected.insert("outside_impact_recheck_required") }
        for item in interlocks where ["pending_power", "completion_required", "unknown"].contains(item.state) { expected.insert(item.state + ":" + item.id) }
        try mpRequire(Set(blockers) == expected)
    }
}

public struct MaintenanceRecoveryReadiness {
    public let candidate: MaintenanceRecoveryCandidate, blockers: [String], runtimeBlockers: [String], checkedAt: Double, expiresAt: Double
    public var executionAvailable: Bool { false }
    public func isFresh(at date: Date) -> Bool { date.timeIntervalSince1970.isFinite && date.timeIntervalSince1970 >= checkedAt - 5 && date.timeIntervalSince1970 <= expiresAt }
    public init(raw: [String: RPCValue], original: MaintenancePlan, request: RecoveryDraftRequest, draft: [String: RPCValue]) throws {
        try mpFields(raw, ["candidate", "runtime", "blockers", "evidence_sha256", "checked_at", "expires_at", "execution_available", "services_restored", "business_verified"])
        try mpRequire(["execution_available", "services_restored", "business_verified"].allSatisfy { raw[$0] == .bool(false) })
        _ = try mpText(raw["evidence_sha256"], pattern: maintenanceSHA)
        candidate = try MaintenanceRecoveryCandidate(raw: mpObject(raw["candidate"]), original: original, request: request, draft: draft)
        let runtime = try mpObject(raw["runtime"])
        try mpFields(runtime, ["scope", "original_plan_sha256", "current_boot_ids", "sampled_at", "services", "blockers", "execution_available", "services_restored", "business_verified"])
        try mpRequire(runtime["scope"] == .string("maintenance_recovery_runtime_observation") && runtime["original_plan_sha256"] == .string(original.sha256) && ["execution_available", "services_restored", "business_verified"].allSatisfy { runtime[$0] == .bool(false) })
        let boots = try mpObject(runtime["current_boot_ids"]), samples = try mpObject(runtime["sampled_at"]), nodes = Set(candidate.preflight.nodes.map(\.id))
        try mpRequire(Set(boots.keys) == nodes && Set(samples.keys) == nodes)
        checkedAt = try mpTime(raw["checked_at"]); expiresAt = try mpTime(raw["expires_at"])
        try mpRequire(expiresAt >= checkedAt && expiresAt <= candidate.expiresAt && candidate.isFresh(at: Date(timeIntervalSince1970: checkedAt)))
        for node in candidate.preflight.nodes {
            try mpRequire(node.boot != nil && boots[node.id] == node.boot.map(RPCValue.string))
            let sampled = try mpTime(samples[node.id]); try mpRequire((-5...30).contains(checkedAt - sampled) && expiresAt <= sampled + 30)
        }
        let registry = try RegistryDraft(snapshot: RegistrySnapshot(document: mpObject(original.raw["registry"]))), services = try mpObject(runtime["services"])
        try mpRequire(Set(services.keys) == Set(registry.services.keys))
        for value in services.values { try mpRequire(["running", "stopped", "loading", "unknown"].contains(try mpText(value))) }
        let candidateRaw = try mpObject(raw["candidate"]), preflight = try mpObject(candidateRaw["preflight"]), impact = try mpObject(preflight["current_impact"])
        guard case let .array(rows)? = impact["services"] else { throw ValidationError("恢复准备缺少服务观察") }
        for value in rows { let row = try mpObject(value), id = try mpText(row["id"], pattern: maintenanceID); try mpRequire(services[id] == row["state"]) }
        func blockerList(_ value: RPCValue?) throws -> [String] {
            guard case let .array(items)? = value, items.count <= 512 else { throw ValidationError("恢复阻碍列表无效") }
            let values = try items.map { item -> String in
                guard case let .string(text) = item, !text.isEmpty, text.count <= 256, !text.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 }) else { throw ValidationError("恢复阻碍内容无效") }
                return text
            }
            try mpRequire(Set(values).count == values.count && values == values.sorted()); return values
        }
        runtimeBlockers = try blockerList(runtime["blockers"]); blockers = try blockerList(raw["blockers"])
        let prefixes = ["entry_open:", "entry_unknown:", "route_unknown:", "route_production:", "business_unknown:", "business_active:", "service_unknown:", "queue_unknown:", "queue_active:", "queue_unverified:", "registered_service_unknown:"]
        try mpRequire(runtimeBlockers.allSatisfy { value in prefixes.contains { value.hasPrefix($0) && value.count > $0.count } } && Set(blockers) == Set(candidate.blockers).union(runtimeBlockers))
    }
}

extension ControllerCapabilities {
    public var allowsMaintenancePreview: Bool { role == "admin" && maintenancePreviews == true && maintenancePlanVersions?.contains(2) == true }
    public var allowsMaintenanceSubmit: Bool { allowsMaintenancePreview && maintenanceTasks == true && maintenanceActions?.contains("maintain_power") == true }
}

extension OperationSubmission {
    public init(maintenance plan: MaintenancePlan, selection: MaintenanceSelection, identity: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        try plan.validate(selection: selection, identity: identity, now: now)
        try mpRequire(plan.schemaVersion == 2 && (0...120).contains(now.timeIntervalSince(receivedAt)))
        self.key = UUID().uuidString; action = .maintainPower; payload = plan.payload; self.identity = identity; self.controller = controller; createdAt = now
        catalogRevision = plan.registryRevision; runtimePlanVersion = nil; modelPlanVersion = nil; try validate()
    }
    public func validateMaintenancePreview(_ status: MaintenancePreviewStatus, now: Date = Date()) throws {
        try validate(); let plan = status.plan
        try mpRequire(action == .maintainPower && payload == plan.payload && identity == plan.actor && catalogRevision == plan.registryRevision && plan.schemaVersion == 2 && plan.isFresh(at: now) && !status.expired && status.executionAvailable && status.taskID == nil)
    }
}
