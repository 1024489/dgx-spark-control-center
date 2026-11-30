import Foundation

public enum RPCValue: Codable, Sendable, Equatable {
    case string(String), int(Int), number(Double), bool(Bool), object([String: RPCValue]), array([RPCValue]), null
    public init(from decoder: Decoder) throws {
        let value = try decoder.singleValueContainer()
        if value.decodeNil() { self = .null }
        else if let v = try? value.decode(Bool.self) { self = .bool(v) }
        else if let v = try? value.decode(Int.self) { self = .int(v) }
        else if let v = try? value.decode(Double.self) { self = .number(v) }
        else if let v = try? value.decode(String.self) { self = .string(v) }
        else if let v = try? value.decode([String: RPCValue].self) { self = .object(v) }
        else { self = .array(try value.decode([RPCValue].self)) }
    }
    public func encode(to encoder: Encoder) throws {
        var value = encoder.singleValueContainer()
        switch self {
        case .string(let v): try value.encode(v)
        case .int(let v): try value.encode(v)
        case .number(let v): try value.encode(v)
        case .bool(let v): try value.encode(v)
        case .object(let v): try value.encode(v)
        case .array(let v): try value.encode(v)
        case .null: try value.encodeNil()
        }
    }
}

public struct ControllerCapabilities: Decodable {
    public let protocolVersion: Int
    public let serverVersion: String
    public let identity: String
    public let role: String
    public let authorModes: Bool
    public let recoveryModeApprovalProtocol: Int?
    public let recoveryModeApprovalRead: Bool?
    public let recoveryModeApprovalWrite: Bool?
    public let executeModes: Bool
    public let inspect: Bool
    public let controlGeneration: String?
    public let controlMessage: String?
    public let modelInventory: Bool?
    public let modelRecipes: Bool?
    public let authorRecipes: Bool?
    public let deployModels: Bool?
    public let verifyModelFiles: Bool?
    public let usageQuery: Bool?
    public let modelAssessments: Bool?
    public let assessRecipes: Bool?
    public let recipeExecutionBackends: [String]?
    public let runtimePlanVersions: [Int]?
    public let runtimeVerifications: Bool?
    public let verifyRecipeRuntime: Bool?
    public let runtimeRecoveryRequests: Bool?
    public let recoverRecipeRuntime: Bool?
    public let modelVerifications: Bool?
    public let verifyRecipeModel: Bool?
    public let modelRecoveryRequests: Bool?
    public let recoverRecipeModel: Bool?
    public let configurationTaskActions: [String]?
    public let alerts: Bool?
    public let alertTaskActions: [String]?
    public let alertMonitor: AlertMonitorStatus?
    public let diagnosticAccessAudit: Bool?
    public let diagnosticAccessOperations: [String]?
    public let backups: Bool?
    public let backupTaskActions: [String]?
    public let backupDownload: Bool?
    public let backupChunkBytes: Int?
    public let storage: Bool?
    public let storageTaskActions: [String]?
    public let downloadTasks: Bool?
    public let downloadModels: Bool?
    public let downloadResume: Bool?
    public let downloadTaskActions: [String]?
    public let nodeStorage: Bool?
    public let systemSnapshots: Bool?
    public let systemSnapshotVersions: [Int]?
    public let schedules: Bool?
    public let scheduleTaskActions: [String]?
    public let scheduledActions: [String]?
    public let scheduleTimezones: [String]?
    public let scheduleMonitor: [String: RPCValue]?
    public let ingressTasks: Bool?
    public let ingressHistoryPlans: Bool?
    public let ingressMigrationProtocol: Int?
    public let ingressPlanVersions: [Int]?
    public let ingressRecoveryPlanVersions: [Int]?
    public let ingressMigration: Bool?
    public let ingressActions: [String]?
    public let maintenanceTasks: Bool?
    public let maintenanceCompletionPreviews: Bool?
    public let maintenanceCompletionFind: Bool?
    public let maintenanceCompletionAccept: Bool?
    public let maintenanceCompletionReplace: Bool?
    public let maintenanceCompletionReconcile: Bool?
    public let maintenanceCompletionWithdraw: Bool?
    public let maintenancePreviews: Bool?
    public let maintenanceRecoveryModes: Bool?
    public let maintenanceRecoveryDraftHistory: Bool?
    public let maintenanceRecoveryPlans: Bool?
    public let maintenanceRecoveryReadiness: Bool?
    public let maintenanceRecoveryDrafts: Bool?
    public let maintenanceRecoveryDraftProtocol: Int?
    public let maintenanceRecoveryDraftWithdraw: Bool?
    public let maintenanceRecoveryPreflight: Bool?
    public let maintenanceRecoveryPreflightVersions: [Int]?
    public let maintenancePlanVersions: [Int]?
    public let maintenanceActions: [String]?
}

public struct ModeRevision: Decodable, Identifiable {
    public let id: String
    public let name: String
    public let description: String
    public let scope: [String]
    public let desired: [String: String]
    public let revision: Int
    public let catalogRevision: Int?
    public let unsupportedFields: [String]

    private enum CodingKeys: String, CodingKey, CaseIterable {
        case id, name, description, scope, desired, revision, catalogRevision
    }
    private struct FieldKey: CodingKey {
        let stringValue: String
        let intValue: Int? = nil
        init?(stringValue: String) { self.stringValue = stringValue }
        init?(intValue: Int) { return nil }
    }
    public init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        id = try fields.decode(String.self, forKey: .id)
        name = try fields.decode(String.self, forKey: .name)
        description = try fields.decode(String.self, forKey: .description)
        scope = try fields.decode([String].self, forKey: .scope)
        desired = try fields.decode([String: String].self, forKey: .desired)
        revision = try fields.decode(Int.self, forKey: .revision)
        catalogRevision = try fields.decodeIfPresent(Int.self, forKey: .catalogRevision)
        let keys = try decoder.container(keyedBy: FieldKey.self).allKeys.map(\.stringValue)
        unsupportedFields = keys.filter { !CodingKeys.allCases.map(\.rawValue).contains($0) }.sorted()
    }
    public func validateEditable() throws {
        guard unsupportedFields.isEmpty else { throw ValidationError("此模式包含当前应用不支持的字段，请升级应用后编辑：" + unsupportedFields.joined(separator: "、")) }
    }
}

public struct ServiceCatalog: Decodable {
    public struct Node: Decodable {
        public let label: String
        public let role: String
        public let online: Bool
        public let memoryGib: Double?
        public let sampledAt: Double?
    }
    public struct Service: Decodable {
        public let label: String
        public let node: String
        public let members: [String: String]
        public let allocations: [String: Double?]
        public let state: String
        public let protected: Bool
        public let actions: [String]
        public let dependsOn: [String]
        public let driver: String?
    }
    public let registryRevision: Int?
    public let nodes: [String: Node]
    public let services: [String: Service]

    public func validateTargets(scope: [String], desired: [String: String]) throws {
        guard !scope.isEmpty, Set(scope).count == scope.count, scope.allSatisfy({ nodes[$0]?.role == "spark" }) else {
            throw ValidationError("请选择已登记的 Spark 设备")
        }
        guard !desired.isEmpty else { throw ValidationError("请至少选择一个服务目标") }
        for (id, state) in desired {
            guard let service = services[id], Set(service.members.keys).isSubset(of: Set(scope)) else {
                throw ValidationError("服务未登记或参与设备不在作用范围：" + id)
            }
            guard ["running", "stopped"].contains(state) else { throw ValidationError("服务目标无效") }
            if state == "stopped" && service.protected { throw ValidationError("不能停止受保护服务：" + service.label) }
            let action = state == "running" ? "start" : "stop"
            if state != service.state && !service.actions.contains(action) { throw ValidationError("服务尚不支持此操作：" + service.label) }
        }
    }
}

public struct ManagedTask: Decodable, Identifiable {
    public let id: String
    public let actor: String
    public let action: String
    public let status: String
    public let createdAt: Double
    public let payload: [String: RPCValue]
    public let idemKey: String?

    public var displayName: String {
        switch action {
        case "migrate_ingress": return "迁移入口保护配置"
        case "migrate_ingress_successor": return "继任迁移入口保护配置"
        case "recover_ingress": return "明确恢复原入口迁移"
        case "maintain_power": return "计划维护"
        case "download_model": return "下载模型文件"
        case "pause_download": return "申请暂停原下载"
        case "resume_download": return "申请续传原下载"
        case "inspect": return "管理节点只读诊断"
        case "create_backup": return "创建管理备份"
        case "verify_backup": return "核验备份离线恢复"
        case "schedule_save": return "保存预约配置"
        case "schedule_archive": return "归档预约配置"
        case "apply_mode": return "应用运行模式"
        case "mode_save": return "保存模式配置"
        case "mode_clone": return "复制模式配置"
        case "mode_archive": return "归档模式配置"
        case "mode_delete": return "删除未引用模式"
        case "registry_save": return "保存登记目录"
        case "alert_rule_save": return "保存告警规则"
        case "alert_acknowledge": return "确认告警"
        case "alert_silence": return "设置告警静默"
        case "recipe_save": return "保存模型配方"
        case "recipe_clone": return "复制模型配方"
        case "recipe_archive": return "归档模型配方"
        case "verify_model_files": return "校验模型文件"
        case "assess_recipe": return "检查配方平台"
        case "verify_recipe_runtime": return "验证运行时依赖"
        case "verify_recipe_model": return "验证GPU模型与最小推理"
        default: return "管理操作"
        }
    }
    public var canRequestCancel: Bool {
        if ["migrate_ingress", "migrate_ingress_successor"].contains(action) { return ["queued", "checking", "running", "needs_attention"].contains(status) }
        if action == "recover_ingress" { return ["queued", "running", "needs_attention"].contains(status) }
        return (action == "maintain_power" && ["queued", "checking", "waiting_drain", "running", "verifying", "needs_attention"].contains(status)) || (action == "download_model" && ["queued", "checking", "running", "verifying", "paused", "needs_attention"].contains(status)) || ["queued", "checking", "waiting_drain"].contains(status) || (["verify_model_files", "assess_recipe", "verify_recipe_runtime", "verify_recipe_model"].contains(action) && ["running", "verifying", "needs_attention"].contains(status))
    }
}

public struct TaskLookup: Decodable { public let task: ManagedTask? }
public struct SubmissionWithdrawal: Decodable { public let withdrawn: Bool; public let task: ManagedTask? }

public struct TaskEvent: Decodable, Identifiable {
    public var id: Int { seq }
    public let seq: Int
    public let status: String
    public let message: String
    public let at: Double
}

public struct ModePlan: Decodable {
    public struct Step: Decodable, Identifiable {
        public var id: String { service + ":" + action }
        public let service: String
        public let node: String
        public let action: String
    }
    public let steps: [Step]
    public let estimatedMemoryGib: [String: Double]
    public let scope: [String]
    public let desired: [String: String]
    public let modeId: String?
    public let modeRevision: Int?
    public let catalogRevision: Int?
    public let controlGeneration: String?
    public let checkedAt: Double?
}

public enum RPCCodec {
    private struct Envelope<T: Decodable>: Decodable {
        struct Failure: Decodable { let code: String; let message: String }
        let version: Int
        let id: String?
        let ok: Bool
        let result: T?
        let error: Failure?
    }
    private struct Request: Encodable {
        let version = 1
        let id: String
        let method: String
        let params: [String: RPCValue]
    }
    public static func request(id: String, method: String, params: [String: RPCValue]) throws -> Data {
        let data = try JSONEncoder().encode(Request(id: id, method: method, params: params))
        guard data.count+1 <= 1024 * 1024 else { throw ValidationError("管理请求超过限制") }
        return data
    }
    public static func decode<T: Decodable>(_ data: Data, requestID: String) throws -> T {
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let response = try decoder.decode(Envelope<T>.self, from: data)
        guard response.version == 1 else { throw ValidationError("管理协议版本不兼容") }
        if !response.ok { throw ValidationError(response.error?.message ?? "管理服务拒绝请求") }
        guard response.id == requestID, let result = response.result else { throw ValidationError("管理响应与请求不匹配或结果缺失") }
        return result
    }
}

public struct ManagementClient {
    public let node: NodeConnection
    public init(node: NodeConnection) { self.node = node }
    static func responseTimeout(for method: String) -> TimeInterval { method == "maintenance.recovery.readiness" ? 90 : 25 }
    public func call<T: Decodable>(_ method: String, _ params: [String: RPCValue] = [:], as type: T.Type = T.self) async throws -> T {
        let id = UUID().uuidString
        let request = try RPCCodec.request(id: id, method: method, params: params)
        let response = try await SSHTransport.exchange(arguments: SSHCommand.control(node), input: request, timeout: Self.responseTimeout(for: method))
        return try RPCCodec.decode(response, requestID: id)
    }
}
