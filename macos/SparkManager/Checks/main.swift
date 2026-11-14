import Foundation
import SparkCore

connectionJournalContenderIfRequested()

private struct LiveRecipeManifest: Codable {
    let controller: NodeConnection
    let identity: String
    var operations: [String: OperationSubmission] = [:]
    var accepted: [String: String] = [:]
    var finished = false
}

private struct LiveRecipeResult: Decodable { let recipe: ModelRecipe }

@MainActor
private final class LiveRecipeJourney {
    let client: ManagementClient
    let journal: SubmissionJournal
    let receiptURL: URL
    var manifest: LiveRecipeManifest

    init(node: NodeConnection, identity: String, creating: Bool) throws {
        client = ManagementClient(node: node)
        let directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("SparkManager")
        journal = SubmissionJournal(directory: directory)
        receiptURL = directory.appendingPathComponent("unified-recipe-acceptance.local.json")
        if creating {
            guard !FileManager.default.fileExists(atPath: receiptURL.path), try journal.loadPending() == nil else { throw ValidationError("已有验收或待确认记录，请先处理原记录") }
            manifest = LiveRecipeManifest(controller: node, identity: identity)
        } else {
            manifest = try JSONDecoder().decode(LiveRecipeManifest.self, from: Data(contentsOf: receiptURL))
            guard manifest.controller == node, manifest.identity == identity else { throw ValidationError("验收连接或认证身份已变化") }
        }
    }

    func persist() throws {
        try JSONEncoder().encode(manifest).write(to: receiptURL, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: receiptURL.path)
        let file = try FileHandle(forWritingTo: receiptURL); try file.synchronize(); try file.close()
    }

    func perform(_ label: String, action: ManagedOperation, payload: [String: RPCValue], leavePending: Bool = false) async throws -> ManagedTask {
        let operation: OperationSubmission
        if let existing = manifest.operations[label] {
            guard existing.action == action, existing.payload == payload else { throw ValidationError("验收步骤与原请求不一致，保留原记录") }
            operation = existing
        } else {
            operation = try OperationSubmission(action: action, payload: payload, identity: manifest.identity, controller: manifest.controller)
            manifest.operations[label] = operation; try persist()
        }
        let pending = PendingSubmission.operation(operation)
        let caps: ControllerCapabilities = try await client.call("system.capabilities")
        guard caps.identity == manifest.identity, caps.deployModels == false, !caps.executeModes else { throw ValidationError("实机验收要求原身份且设备执行关闭") }
        let task: ManagedTask
        if let acceptedID = manifest.accepted[label] {
            task = try await client.call("tasks.get", ["task_id": .string(acceptedID)])
        } else {
            try journal.saveOperation(operation)
            let found: TaskLookup = try await client.call("tasks.find", ["key": .string(operation.key)])
            if let found = found.task { task = found }
            else {
                guard operation.permitsSubmit(caps) else { throw ValidationError("当前身份或能力不允许配置写入") }
                try operation.validateForRetry(identity: caps.identity)
                try journal.saveOperation(operation)
                task = try await client.call("tasks.submit", operation.parameters)
            }
        }
        try operation.validateAccepted(task, identity: caps.identity)
        guard task.status == "succeeded" else { throw ValidationError("配置任务尚未完成") }
        manifest.accepted[label] = task.id; try persist()
        if !leavePending, let current = try journal.loadPending(), current == pending {
            try journal.clearPending(pending)
        }
        return task
    }

    func recipe(_ task: ManagedTask) async throws -> ModelRecipe {
        let result: LiveRecipeResult = try await client.call("tasks.result", ["task_id": .string(task.id)])
        return result.recipe
    }

    func create() async throws {
        let catalog: ServiceCatalog = try await client.call("catalog.get")
        guard let revision = catalog.registryRevision else { throw ValidationError("没有登记目录") }
        let source: ModelSourceSnapshot = try await client.call("models.source", ["service_id": .string("head.qwen"), "catalog_revision": .int(revision)])
        let payload = try RecipeDraft(name: "原生提交验收临时草稿 · 待归档", description: "仅验收持久提交和进程重启恢复，不部署。", overrides: [:]).payload(source: source)
        _ = try await perform("create", action: .recipeSave, payload: payload, leavePending: true)
        guard try journal.loadPending()?.key == manifest.operations["create"]?.key else { throw ValidationError("原生提交记录未保留") }
        print("临时配方已保存；原请求记录保留，等待另一个原生进程查询同一任务。")
    }

    func recover() async throws {
        guard let original = manifest.operations["create"] else { throw ValidationError("缺少原验收请求") }
        _ = try journal.loadPending(expected: .operation(original))
        let firstTask = try await perform("create", action: .recipeSave, payload: original.payload)
        let first = try await recipe(firstTask)
        let source: ModelSourceSnapshot = try await client.call("models.source", ["service_id": .string(first.serviceId), "catalog_revision": .int(first.source.registryRevision)])
        guard let node = source.members.keys.sorted().first, case let .int(context) = source.members[node]?.parameters["max_model_len"], context > 1 else { throw ValidationError("缺少实际上下文参数") }
        let payload = try RecipeDraft(name: "原生提交验收临时草稿 · 修订二", description: "仅修改草稿参数，不应用到设备。", overrides: [node: ["max_model_len": .int(context / 2)]]).payload(source: source, editing: first)
        let edited = try await perform("edit", action: .recipeSave, payload: payload)
        let second = try await recipe(edited)
        guard second.revision == 2 else { throw ValidationError("原生修订结果不符") }
        let old: ModelRecipe = try await client.call("recipes.get", ["recipe_id": .string(first.id), "revision": .int(1)])
        guard old.parameters[node]?["max_model_len"] == .int(context) else { throw ValidationError("旧修订参数变化") }
        let diff: RPCValue = try await client.call("recipes.diff", ["recipe_id": .string(first.id), "before_revision": .int(1), "after_revision": .int(2)])
        guard case let .object(result) = diff, case let .array(changes) = result["changes"], changes.contains(.object(["field": .string("parameters."+node+".max_model_len"), "before": .int(context), "after": .int(context/2)])) else { throw ValidationError("原生参数差异不符") }
        let clonedTask = try await perform("clone", action: .recipeClone, payload: ["recipe_id": .string(second.id), "revision": .int(2), "name": .string("原生复制验收临时草稿 · 待归档")])
        let cloned = try await recipe(clonedTask)
        guard cloned.parameters == second.parameters, cloned.sourceId == second.sourceId, cloned.sourceRevision == second.sourceRevision else { throw ValidationError("副本未保留指定来源与参数") }
        _ = try await perform("archive-clone", action: .recipeArchive, payload: ["recipe_id": .string(cloned.id), "expected_revision": .int(cloned.revision)])
        _ = try await perform("archive-original", action: .recipeArchive, payload: ["recipe_id": .string(second.id), "expected_revision": .int(second.revision)])
        let active: [ModelRecipe] = try await client.call("recipes.list")
        guard !active.contains(where: { $0.id == first.id || $0.id == cloned.id }), try journal.loadPending() == nil else { throw ValidationError("临时草稿或待确认记录尚未归档清理") }
        manifest.finished = true; try persist()
        print("原生跨进程提交验收通过：同编号恢复、参数修订及差异、复制、归档5项任务；临时草稿已归档，未部署模型。")
    }
}

var checks = 0
func expect(_ condition: @autoclosure () -> Bool, _ message: String) {
    checks += 1
    if !condition() { fatalError("验证失败：" + message) }
}
func rejects(_ message: String, _ body: () throws -> Void) {
    checks += 1
    do { try body() } catch { return }
    fatalError("应拒绝：" + message)
}
func node() -> NodeConnection {
    NodeConnection(id: "head", label: "Spark-1", host: "192.0.2.11", user: "spark", sshAlias: "Spark1",
                   sshPort: 22, identityFile: "", python: "python3", diskPath: "/", probes: [])
}
try connectionEditingChecks()
try connectionGroupingChecks()
try connectionVersionChecks()
try sshConfigurationChecks()
try knownHostsChecks()
try sshBoundaryChecks()
try sshSourceBoundaryChecks()
try sshSelectionChecks()
try connectionDiagnosticsChecks()
try connectionPersistenceChecks()
try networkChecks()
try resourceHistoryChecks()
try resourceEvidenceChecks()
try samplingScheduleChecks()
monitoringHealthChecks()
try sshCancellationChecks()
try sshForegroundChecks()
let args = try SSHCommand.readOnly(node())
expect(args.contains("StrictHostKeyChecking=yes"), "严格主机校验")
expect(args.contains("BatchMode=yes"), "非交互认证")
expect(args.contains("ClearAllForwardings=yes"), "清除外部转发")
expect(args.last == "python3 -B -", "固定采集调用")
var invalid = node(); invalid.host = "-oProxyCommand=bad"
rejects("SSH 参数注入") { try invalid.validate() }
invalid = node(); invalid.python = "python3; touch /tmp/forbidden"
rejects("Python 命令注入") { try invalid.validate() }
invalid = node(); invalid.probes = [Probe(name: "unsafe", port: 80, path: "/admin/delete")]
rejects("非固定 GET 探针") { try invalid.validate() }
var other = node(); other.id = "other"; other.host = "192.0.2.12"
try ConnectionConfig(version: 1, nodes: [node(), other]).validate()
try ConnectionConfig(version: 1, nodes: [node()]).validate()
rejects("重复设备") { try ConnectionConfig(version: 1, nodes: [node(), node()]).validate() }
expect(SampleHealth.classify(online: false, sampledAt: 100, now: 101) == .unreachable, "失联")
expect(SampleHealth.classify(online: true, sampledAt: nil, now: 101) == .unknown, "缺失采样")
expect(SampleHealth.classify(online: true, sampledAt: 100, now: 150) == .stale, "过期采样")
expect(SampleHealth.classify(online: true, sampledAt: 100, now: 105) == .fresh, "新鲜采样")
let a = CPUPoint(bootId: "a", time: 100, total: 1000, idle: 500)
expect(CPURate.percent(previous: nil, current: a) == nil, "首次 CPU 样本未知")
expect(CPURate.percent(previous: a, current: CPUPoint(bootId: "a", time: 110, total: 1200, idle: 600)) == 50, "CPU 差分")
expect(CPURate.percent(previous: a, current: CPUPoint(bootId: "b", time: 110, total: 1200, idle: 600)) == nil, "重启丢弃差分")
expect(CPURate.percent(previous: a, current: CPUPoint(bootId: "a", time: 200, total: 1200, idle: 600)) == nil, "过期丢弃差分")
expect(CPURate.percent(previous: a, current: CPUPoint(bootId: "a", time: 110, total: 900, idle: 600)) == nil, "计数回退")
let closedPipe = Pipe()
try closedPipe.fileHandleForReading.close()
rejects("断管写入应抛错而不终止应用") { try SafePipeWriter.write(Data(repeating: 65, count: 8192), to: closedPipe.fileHandleForWriting) }
try closedPipe.fileHandleForWriting.close()
var changed = node(); changed.host = "192.0.2.99"
expect(ConnectionConfig(nodes: [changed]).unchangedNodeIDs(comparedTo: ConnectionConfig(nodes: [node()])).isEmpty, "同 ID 更换主机必须清空读数")
expect(ConnectionConfig(nodes: [node()]).unchangedNodeIDs(comparedTo: ConnectionConfig(nodes: [node()])) == ["head"], "未变连接保留读数")
let rpcArgs = try SSHCommand.control(node())
expect(rpcArgs.last == "python3 -B .local/share/sparkmanager/current/spark_rpc.py", "管理调用只能到固定入口")
let capsData = Data(#"{"version":1,"id":"r","ok":true,"result":{"protocol_version":1,"server_version":"0.2.0","identity":"uid:501","role":"admin","author_modes":true,"execute_modes":false,"inspect":true}}"#.utf8)
let caps: ControllerCapabilities = try RPCCodec.decode(capsData, requestID: "r")
expect(caps.authorModes && !caps.executeModes, "配置与生产执行能力分开")
rejects("错误请求关联") { let _: ControllerCapabilities = try RPCCodec.decode(capsData, requestID: "other") }
let failure = Data(#"{"version":1,"id":"r","ok":false,"error":{"code":"forbidden","message":"服务端拒绝"}}"#.utf8)
rejects("服务端错误不伪装成功") { let _: ControllerCapabilities = try RPCCodec.decode(failure, requestID: "r") }
var selected = ConnectionConfig(nodes: [node()]); selected.controllerNodeId = "missing"
rejects("协调节点须已登记") { try selected.validate() }
var third = node(); third.id = "third"; third.host = "192.0.2.13"
let chosen = ConnectionConfig(version: 2, nodes: [node(), other, third], controllerNodeId: other.id)
expect(chosen.removingNode("third").controllerNodeId == other.id, "删除无关节点保留协调选择")
expect(chosen.removingNode(other.id).controllerNodeId == nil, "删除协调节点需要重新选择")
let legacy = try ConnectionConfig.decode(ConnectionConfig(version: 1, nodes: [node()]).encoded())
expect(legacy.version == 3 && legacy.controllerNodeId == "head", "旧配置显式迁移默认协调节点")
let noSelection = try ConnectionConfig.decode(ConnectionConfig(version: 2, nodes: [node()]).encoded())
expect(noSelection.controllerNodeId == nil, "新配置不静默选择其他协调节点")
let catalogData = Data(#"{"version":1,"id":"r","ok":true,"result":{"registry_revision":4,"nodes":{"head":{"label":"主节点","role":"spark","online":true,"memory_gib":120,"sampled_at":123},"worker":{"label":"工作节点","role":"spark","online":false,"memory_gib":null,"sampled_at":null}},"services":{"pair":{"label":"双机模型","node":"head","members":{"head":"engine","worker":"engine"},"allocations":{"head":90,"worker":null},"state":"unknown","protected":false,"actions":["start","stop"],"depends_on":[]},"vector":{"label":"常驻向量","node":"head","members":{"head":"embedding"},"allocations":{"head":12},"state":"running","protected":true,"actions":[],"depends_on":[]}}}}"#.utf8)
let registered: ServiceCatalog = try RPCCodec.decode(catalogData, requestID: "r")
expect(registered.registryRevision == 4 && registered.services.count == 2, "目录动态服务数量和修订")
expect(registered.services["pair"]?.allocations["worker"] == .some(nil), "未知节点预算保持未知")
rejects("双机服务不能只选一台") { try registered.validateTargets(scope: ["head"], desired: ["pair": "running"]) }
rejects("模式不能停止受保护服务") { try registered.validateTargets(scope: ["head"], desired: ["vector": "stopped"]) }
rejects("模式不能引用未登记服务") { try registered.validateTargets(scope: ["head"], desired: ["missing": "running"]) }
try registered.validateTargets(scope: ["head", "worker"], desired: ["pair": "running", "vector": "running"])
let boundModeData = Data(#"{"version":1,"id":"r","ok":true,"result":{"id":"m","name":"第四种模式","description":"","scope":["head"],"desired":{"vector":"running"},"revision":2,"catalog_revision":4}}"#.utf8)
let boundMode: ModeRevision = try RPCCodec.decode(boundModeData, requestID: "r")
expect(boundMode.catalogRevision == 4, "模式读取绑定目录修订")
let planJSON = #"{"version":1,"id":"r","ok":true,"result":{"steps":[],"estimated_memory_gib":{"head":16},"scope":["head"],"desired":{"vector":"running"},"mode_id":"m","mode_revision":2,"catalog_revision":4,"control_generation":"owner-one","checked_at":100}}"#
let boundPlan: ModePlan = try RPCCodec.decode(Data(planJSON.utf8), requestID: "r")
let confirmed = try ModeSubmission(mode: boundMode, plan: boundPlan, controller: node(), receivedAt: Date(timeIntervalSince1970: 100), now: Date(timeIntervalSince1970: 101))
expect(confirmed.payload["control_generation"] == .string("owner-one"), "提交固定已审阅控制权版本")
let resumed = try JSONDecoder().decode(ModeSubmission.self, from: JSONEncoder().encode(confirmed))
try resumed.validate()
expect(resumed.key == confirmed.key && resumed.payload == confirmed.payload, "本地重启保留同一请求编号和参数")
var relabeled = node(); relabeled.label = "新名称"
expect(resumed.matchesController(relabeled), "显示名变化不丢失原提交跟踪")
expect(!resumed.matchesController(changed), "相同节点ID更换地址不能查询或重试原提交")
rejects("过期预览不能创建模式提交") { _ = try ModeSubmission(mode: boundMode, plan: boundPlan, controller: node(), receivedAt: Date(timeIntervalSince1970: 100), now: Date(timeIntervalSince1970: 221)) }
let mismatched: ModePlan = try RPCCodec.decode(Data(planJSON.replacingOccurrences(of: #""mode_revision":2"#, with: #""mode_revision":3"#).utf8), requestID: "r")
rejects("预览与模板修订不匹配") { _ = try ModeSubmission(mode: boundMode, plan: mismatched, controller: node(), receivedAt: Date(), now: Date()) }
let unowned: ModePlan = try RPCCodec.decode(Data(planJSON.replacingOccurrences(of: #""control_generation":"owner-one""#, with: #""control_generation":null"#).utf8), requestID: "r")
rejects("未交接控制权的预览不能提交") { _ = try ModeSubmission(mode: boundMode, plan: unowned, controller: node(), receivedAt: Date(), now: Date()) }
rejects("迟到的未知提交只能查询或撤销，不能直接重试") { try resumed.validateForRetry(now: Date(timeIntervalSince1970: 222)) }
let acceptedJSON: [String: Any] = ["version": 1, "id": "r", "ok": true, "result": ["id": "task-one", "actor": "uid:501", "idem_key": confirmed.key, "action": "apply_mode", "status": "queued", "created_at": 101, "payload": ["mode_id": "m", "revision": 2, "control_generation": "owner-one"]]]
let accepted: ManagedTask = try RPCCodec.decode(JSONSerialization.data(withJSONObject: acceptedJSON), requestID: "r")
try confirmed.validateAccepted(accepted)
expect(accepted.idemKey == confirmed.key, "受理结果关联原请求编号")
var wrongTask = acceptedJSON; var wrongResult = wrongTask["result"] as! [String: Any]; wrongResult["idem_key"] = "another-request"; wrongTask["result"] = wrongResult
let unrelated: ManagedTask = try RPCCodec.decode(JSONSerialization.data(withJSONObject: wrongTask), requestID: "r")
rejects("错误关联的任务不能清除待确认记录") { try confirmed.validateAccepted(unrelated) }
let journalDirectory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-submission-" + UUID().uuidString, isDirectory: true)
try FileManager.default.createDirectory(at: journalDirectory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
defer { try? FileManager.default.removeItem(at: journalDirectory) }
let journal = SubmissionJournal(directory: journalDirectory)
let emptyJournal = try journal.load(); expect(emptyJournal == nil, "没有本地提交记录时保持空状态")
var oversizedController = node(); oversizedController.diskPath = "/" + String(repeating: "x", count: 2*1024*1024)
let oversizedSubmission = try ModeSubmission(mode: boundMode, plan: boundPlan, controller: oversizedController, receivedAt: Date(), now: Date())
rejects("超出可恢复大小的记录必须在保存前拒绝") { try journal.save(oversizedSubmission) }
try journal.save(confirmed); try journal.save(confirmed)
let recoveredSubmission = try journal.load(); expect(recoveredSubmission?.key == confirmed.key, "原子落盘后可恢复原请求")
let anotherSubmission = try ModeSubmission(mode: boundMode, plan: boundPlan, controller: node(), receivedAt: Date(timeIntervalSince1970: 100), now: Date(timeIntervalSince1970: 102))
rejects("尚未确认的请求不能被新编号覆盖") { try journal.save(anotherSubmission) }
rejects("不匹配的请求不能清除本地记录") { try journal.clear(key: anotherSubmission.key) }
try journal.clear(key: confirmed.key)
let clearedJournal = try journal.load(); expect(clearedJournal == nil, "原请求明确解决后可清除记录")
var directorySyncAttempts = 0
let failingSyncJournal = SubmissionJournal(directory: journalDirectory, syncDirectoryDescriptor: { _ in directorySyncAttempts += 1; return -1 })
rejects("原子发布后目录同步失败不能报告保存成功") { try failingSyncJournal.save(confirmed) }
rejects("同记录重试也必须再次确认目录同步") { try failingSyncJournal.save(confirmed) }
expect(directorySyncAttempts == 2, "每次保存都重新核对目录持久化")
try journal.clear(key: confirmed.key)
try Data("invalid-record".utf8).write(to: journal.fileURL)
try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: journal.fileURL.path)
rejects("损坏的提交记录不能被当作不存在") { _ = try journal.load() }
expect(caps.modelInventory == nil, "旧服务缺少模型资产能力时不假定已支持")
let inventoryData = Data(#"{"version":1,"id":"inventory","ok":true,"result":{"registry_revision":4,"nodes":{"head":{"node_id":"head","online":true,"observed_at":123,"supported":true,"complete":false,"assets":{"model-one":{"registration":"legacy_manifest","exists":true,"state":"running","identity_matches":true,"container_id":"example-container","image_id":"sha256:example-image","image_ref":"engine:fixed","parameters":{"model":"org/Model","max_model_len":65536},"source_model_path":null,"model_mount":null,"restart_count":0,"error":null},"missing":{"registration":"observer","exists":null,"state":"unknown","identity_matches":null,"error":"inspect_failed"}}},"worker":{"online":false,"error":"unavailable"},"dify":{"node_id":"dify","online":true,"observed_at":123,"supported":false,"complete":true,"assets":{}}}}}"#.utf8)
let inventory: ModelInventorySnapshot = try RPCCodec.decode(inventoryData, requestID: "inventory")
expect(inventory.registryRevision == 4 && inventory.nodes.count == 3, "模型资产按动态登记节点读取")
expect(inventory.nodes["head"]?.assets?["model-one"]?.modelIdentifier == "org/Model", "模型身份从已过滤参数读取")
expect(inventory.nodes["head"]?.assets?["model-one"]?.parameters?["max_model_len"] == .int(65536), "模型参数字典保留协议字段")
expect(inventory.nodes["head"]?.assets?["missing"]?.state == "unknown" && inventory.nodes["head"]?.assets?["missing"]?.identityMatches == nil, "资产检查失败保持未知身份与状态")
expect(inventory.nodes["worker"]?.online == false && inventory.nodes["worker"]?.assets == nil, "离线资产不是空清单")
expect(inventory.nodes["dify"]?.supported == false && inventory.nodes["dify"]?.assets?.isEmpty == true, "业务节点不支持资产扫描与扫描失败分开")
expect(inventory.nodes["head"]?.assets?["model-one"]?.sourceModelPath == nil, "未识别模型路径不从名称猜测")
expect(inventory.inspectedAssetCount == 1 && inventory.unresolvedAssetCount == 1, "真实元数据与未知占位条目分别计数")
let unresolvedInventory: ModelInventorySnapshot = try RPCCodec.decode(Data(String(decoding: inventoryData, as: UTF8.self).replacingOccurrences(of: #""exists":true"#, with: #""exists":null"#).utf8), requestID: "inventory")
expect(unresolvedInventory.inspectedAssetCount == 0 && unresolvedInventory.unresolvedAssetCount == 2, "全部检查失败不能因占位条目而判定有真实资产")
expect(inventory.nodes["head"]?.assets?["model-one"]?.modelFiles == nil, "旧采集组件未提供模型文件信息时保持未提供")
let filePayload: [String: Any] = ["status": "read", "origin": "host_model_config", "weights_verified": false,
    "config_sha256": String(repeating: "a", count: 64), "resolved_model_path": "/srv/models/example",
    "file_identity": ["device": 1, "inode": 2, "size": 100, "mtime_ns": 10000], "model_type": "qwen3_5_moe",
    "architectures": ["Qwen3_5MoeForCausalLM"], "dtype": "bfloat16", "max_position_embeddings": 262144,
    "quantization": ["method": "modelopt", "algorithm": "NVFP4", "bits": 4]]
let fileEnvelope = try JSONSerialization.data(withJSONObject: ["version": 1, "id": "files", "ok": true, "result": filePayload])
let modelFiles: ModelFileMetadata = try RPCCodec.decode(fileEnvelope, requestID: "files")
expect(modelFiles.configurationRead && !modelFiles.weightsVerified, "配置已读取仍不等于权重校验")
expect(modelFiles.modelType == "qwen3_5_moe" && modelFiles.maxPositionEmbeddings == 262144, "配置模型类型与声明上下文按来源读取")
expect(modelFiles.quantization?["algorithm"] == .string("NVFP4") && modelFiles.declaredRevision == nil, "量化信息保留，未声明的模型修订保持未知")
let unavailableFileEnvelope = try JSONSerialization.data(withJSONObject: ["version": 1, "id": "files", "ok": true,
    "result": ["status": "unavailable", "origin": "host_model_config", "weights_verified": false, "reason": "config_not_found"]])
let unavailableFiles: ModelFileMetadata = try RPCCodec.decode(unavailableFileEnvelope, requestID: "files")
expect(!unavailableFiles.configurationRead && unavailableFiles.dtype == nil && unavailableFiles.configSha256 == nil, "配置不可读不提供默认类型或摘要")
var missingIdentityPayload = filePayload; missingIdentityPayload.removeValue(forKey: "file_identity")
let missingIdentityEnvelope = try JSONSerialization.data(withJSONObject: ["version": 1, "id": "files", "ok": true, "result": missingIdentityPayload])
let missingFileIdentity: ModelFileMetadata = try RPCCodec.decode(missingIdentityEnvelope, requestID: "files")
expect(!missingFileIdentity.configurationRead, "缺少实际文件身份的read标签不充当已核验配置")
expect(caps.modelRecipes == nil && caps.authorRecipes == nil && caps.deployModels == nil, "旧协调组件缺少配方能力时保持未知")
let recipeSource: [String: Any] = ["registry_revision": 4, "service_id": "chat", "fingerprint": String(repeating: "a", count: 64),
    "protected": false, "observations": ["head": 100], "weights_verified": false, "deployable": false,
    "members": ["head": ["binding": "qwen", "container": "actual-model", "container_id": String(repeating: "c", count: 64),
                         "image_id": "sha256:" + String(repeating: "d", count: 64), "container_config_sha256": String(repeating: "e", count: 64),
                         "parameters": ["model": "/models/actual", "max_model_len": 65536]]]]
let recipePayload: [String: Any] = ["id": "recipe-one", "revision": 2, "name": "单机配方", "description": "", "service_id": "chat",
    "source_id": "source-one", "source_revision": 1, "source": recipeSource, "source_confirmed_at": 101,
    "protected": false, "status": "draft", "weights_verified": false, "deployable": false,
    "parameters": ["head": ["model": "/models/actual", "max_model_len": 32768, "gpu_memory_utilization": 0.7]]]
let recipeEnvelope = try JSONSerialization.data(withJSONObject: ["version": 1, "id": "recipe", "ok": true, "result": recipePayload])
let recipe: ModelRecipe = try RPCCodec.decode(recipeEnvelope, requestID: "recipe")
expect(recipe.revision == 2 && recipe.sourceRevision == 1 && recipe.source.registryRevision == 4, "配方修订与来源及目录修订分别保留")
expect(recipe.parameters["head"]?["max_model_len"] == .int(32768) && recipe.source.members["head"]?.parameters["max_model_len"] == .int(65536), "配方目标参数与原部署参数分开")
expect(recipe.requiresValidation && !recipe.deployable && !recipe.weightsVerified, "配方草稿不被显示为已验证部署")
var invalidReadyRecipe = recipePayload; invalidReadyRecipe["status"] = "usable"; invalidReadyRecipe["deployable"] = true
let invalidReadyEnvelope = try JSONSerialization.data(withJSONObject: ["version": 1, "id": "recipe", "ok": true, "result": invalidReadyRecipe])
let invalidReady: ModelRecipe = try RPCCodec.decode(invalidReadyEnvelope, requestID: "recipe")
expect(invalidReady.requiresValidation, "仅有可用标签不能替代权重校验条件")
var recipeTaskPayload = acceptedJSON; var recipeTaskResult = recipeTaskPayload["result"] as! [String: Any]
recipeTaskResult["action"] = "recipe_save"; recipeTaskPayload["result"] = recipeTaskResult
let recipeTask: ManagedTask = try RPCCodec.decode(JSONSerialization.data(withJSONObject: recipeTaskPayload), requestID: "r")
expect(recipeTask.displayName == "保存模型配方", "配方配置任务不误标为运行模式切换")
let configurationPayload: [String: RPCValue] = ["service_id": .string("chat"), "catalog_revision": .int(4),
    "source_fingerprint": .string(String(repeating: "a", count: 64)),
    "document": .object(["name": .string("配方提交"), "description": .string(""), "overrides": .object(["head": .object(["gpu_memory_utilization": .number(1)])])])]
let operation = try OperationSubmission(action: .recipeSave, payload: configurationPayload, identity: "uid:501", controller: node(), now: Date(timeIntervalSince1970: 101))
expect(operation.payload["document"] == .object(["name": .string("配方提交"), "description": .string(""), "overrides": .object(["head": .object(["gpu_memory_utilization": .int(1)])])]), "发送和落盘前统一JSON数值表示")
let unifiedDirectory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-unified-" + UUID().uuidString, isDirectory: true)
try FileManager.default.createDirectory(at: unifiedDirectory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
defer { try? FileManager.default.removeItem(at: unifiedDirectory) }
let unifiedJournal = SubmissionJournal(directory: unifiedDirectory)
try unifiedJournal.saveOperation(operation)
let unifiedRecovered = try SubmissionJournal(directory: unifiedDirectory).loadPending()
expect(unifiedRecovered?.key == operation.key && unifiedRecovered?.payload == operation.payload, "重启统一提交记录保留原编号和完整参数")
let requiredRecovered = try unifiedJournal.loadPending(expected: .operation(operation))
expect(requiredRecovered == .operation(operation), "恢复验收必须实际读取完整原始持久记录")
rejects("旧模式写入口不能覆盖待确认配方") { try unifiedJournal.save(confirmed) }
rejects("旧模式读取入口不能把待确认配方当作无记录") { _ = try unifiedJournal.load() }
rejects("身份变化后不能重发同编号") { try operation.validateForRetry(identity: "uid:502", now: Date(timeIntervalSince1970: 102)) }
rejects("过期确认只能查询原任务") { try operation.validateForRetry(identity: "uid:501", now: Date(timeIntervalSince1970: 222)) }
var operationTaskEnvelope = acceptedJSON; var operationTaskResult = operationTaskEnvelope["result"] as! [String: Any]
operationTaskResult["action"] = "recipe_save"; operationTaskResult["idem_key"] = operation.key
operationTaskResult["payload"] = try JSONSerialization.jsonObject(with: JSONEncoder().encode(RPCValue.object(operation.payload)))
operationTaskEnvelope["result"] = operationTaskResult
let operationTask: ManagedTask = try RPCCodec.decode(JSONSerialization.data(withJSONObject: operationTaskEnvelope), requestID: "r")
try operation.validateAccepted(operationTask, identity: "uid:501")
expect(operationTask.actor == operation.identity, "统一回执绑定原认证身份")
rejects("回执身份不匹配不能清除提交") { try operation.validateAccepted(operationTask, identity: "uid:502") }
let wrongOperation = try OperationSubmission(action: .recipeArchive, payload: ["recipe_id": .string("recipe-one"), "expected_revision": .int(2)], identity: "uid:501", controller: node())
rejects("其他操作不能清除同一提交槽位") { try unifiedJournal.clearPending(.operation(wrongOperation)) }
if let unifiedRecovered { try unifiedJournal.clearPending(unifiedRecovered) }
rejects("主提交记录丢失时不能凭旁证声称恢复成功") { _ = try unifiedJournal.loadPending(expected: .operation(operation)) }
try unifiedJournal.save(confirmed)
rejects("另一个提交记录不能作为原请求恢复证据") { _ = try unifiedJournal.loadPending(expected: .operation(operation)) }
let legacyPending = try unifiedJournal.loadPending()
expect(legacyPending?.identity == nil && legacyPending?.key == confirmed.key, "旧格式记录可读取且不编造认证身份")
rejects("旧格式缺少认证身份时不自动重发") { try legacyPending?.validateForRetry(identity: "uid:501", now: Date(timeIntervalSince1970: 102)) }
rejects("待确认模式阻止新配方提交") { try unifiedJournal.saveOperation(operation) }
try unifiedJournal.clear(key: confirmed.key)
var invalidConfiguration = configurationPayload; invalidConfiguration["path"] = .string("/outside")
rejects("统一记录不接受任意路径字段") { _ = try OperationSubmission(action: .recipeSave, payload: invalidConfiguration, identity: "uid:501", controller: node()) }
let authenticatedMode = try OperationSubmission(mode: confirmed, identity: "uid:501")
expect(authenticatedMode.action == .applyMode && authenticatedMode.payload == confirmed.payload, "模式执行复用统一身份及提交记录")
let recipeCapsData = Data(#"{"version":1,"id":"r","ok":true,"result":{"protocol_version":1,"server_version":"0.9.0","identity":"uid:501","role":"admin","author_modes":true,"execute_modes":false,"inspect":true,"author_recipes":true,"model_recipes":true,"deploy_models":false}}"#.utf8)
let recipeCaps: ControllerCapabilities = try RPCCodec.decode(recipeCapsData, requestID: "r")
expect(operation.permitsSubmit(recipeCaps) && operation.permitsWithdrawal(recipeCaps), "管理员可提交和撤销配置，模型控制关闭不妨碍配置管理")
expect(!authenticatedMode.permitsSubmit(recipeCaps) && !operation.permitsSubmit(caps), "执行权限与配方编辑权限分别核对，未知能力不能默认开放")
let differentIdentityCaps: ControllerCapabilities = try RPCCodec.decode(Data(String(decoding: recipeCapsData, as: UTF8.self).replacingOccurrences(of: "uid:501", with: "uid:502").utf8), requestID: "r")
expect(!operation.permitsSubmit(differentIdentityCaps) && !operation.permitsWithdrawal(differentIdentityCaps), "身份变化时原提交的重发及撤销均拒绝")
expect(registered.services["pair"]?.driver == nil && recipe.overrides == nil, "旧目录和配方缺少字段时不猜测引擎或显式覆盖")
let recipeDraft = RecipeDraft(name: "新草稿", description: "", overrides: ["head": ["max_model_len": .int(32768)]])
let draftPayload = try recipeDraft.payload(source: recipe.source, editing: recipe)
expect(draftPayload["recipe_id"] == .string(recipe.id) && draftPayload["expected_revision"] == .int(2) && draftPayload["source_fingerprint"] == .string(recipe.source.fingerprint), "编辑草稿固定原配方修订及新来源指纹")
let unknownNodeDraft = RecipeDraft(name: "草稿", description: "", overrides: ["outside": ["max_model_len": .int(1)]])
rejects("配方表单不能扩大参与设备") { _ = try unknownNodeDraft.payload(source: recipe.source) }
var protectedSourcePayload = recipeSource; protectedSourcePayload["protected"] = true
let protectedSource: ModelSourceSnapshot = try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "r", "ok": true, "result": protectedSourcePayload]), requestID: "r")
rejects("受保护来源在表单阶段即拒绝参数覆盖") { _ = try recipeDraft.payload(source: protectedSource) }
let clearedProtectedPayload = try RecipeDraft(name: "保留部署参数", description: "", overrides: [:]).payload(source: protectedSource)
expect(clearedProtectedPayload["document"] == .object(["name": .string("保留部署参数"), "description": .string(""), "overrides": .object([:])]), "用户明确清除覆盖后可保存受保护来源草稿")
try operation.validateCatalogRevision(4)
rejects("已知目录变化时配方保存不得落盘或重发") { try operation.validateCatalogRevision(5) }
rejects("当前目录未知时不得创建配方保存意图") { try operation.validateCatalogRevision(nil) }
try wrongOperation.validateCatalogRevision(nil)
try checkWeightContracts(recipe: recipe)
try checkAssessmentContracts()
try checkRecipeBackendContracts(recipe: recipe)
try checkRuntimeContracts()
try checkModelValidationContracts()
try checkModelOperationContracts()
try checkRuntimeRecoveryContracts()
try checkUsageContracts()
try globalSearchChecks(catalog: registered, inventory: inventory, recipe: recipe, mode: boundMode)
try modeHistoryChecks(catalog: registered)
try modeTransferChecks()
try modeConfigurationChecks(catalog: registered, mode: boundMode)
try registryChecks()
try alertChecks()
if ProcessInfo.processInfo.environment["SPARK_BACKUP_CASE"] == "schedule" { try backupScheduleChecks() }
if ProcessInfo.processInfo.environment["SPARK_BACKUP_CASE"] == "readback" { try await backupReadbackChecks() }
try backupChecks()
try storageChecks()
try downloadChecks()
try downloadFormChecks()
try await downloadPreviewTimingChecks()
try downloadJournalDeadlineChecks()
try nodeStorageChecks()
try await systemSnapshotChecks()
try await nodeStorageReadChecks()
try nodeStorageCandidateChecksIfRequested()
try await storageTimingChecks()
try await backupDownloadChecks()
try backupScheduleChecks()
try await backupReadbackChecks()
try scheduleChecks()
try scheduleSubmissionChecks()
try maintenanceChecks()
try recoveryModeApprovalChecks()
try ingressChecks()
try acceptanceWorkspaceChecks()
try diagnosticChecks()
try diagnosticAccessChecks()
try await diagnosticLocalAuditChecks()
try alertNotificationChecks()
try await alertNotificationReaderChecks()
try await alertNotificationDispatchChecks()
try await notificationCallbackChecks()
try notificationRetryChecks()
try FileManager.default.removeItem(at: journalDirectory)
try FileManager.default.removeItem(at: unifiedDirectory)
print("原生连接与状态合约通过：\(checks) 项")
if let flag = CommandLine.arguments.first(where: { ["--download-prepare", "--download-resume", "--download-recover"].contains($0) }) {
    let paths = Array(CommandLine.arguments.suffix(4))
    guard paths.count == 4, paths[0] == flag else { throw ValidationError("下载联调需要阶段、隔离目录、候选库和Python路径") }
    do { try downloadFixtureChecks(directory: URL(fileURLWithPath: paths[1]), repository: URL(fileURLWithPath: paths[2]), python: URL(fileURLWithPath: paths[3]), phase: String(flag.dropFirst("--download-".count))); exit(0) }
    catch { print("原生下载联调未通过：" + error.localizedDescription); exit(1) }
}
if CommandLine.arguments.contains("--storage-prepare") || CommandLine.arguments.contains("--storage-resume") {
    let paths = Array(CommandLine.arguments.suffix(4))
    guard paths.count == 4, ["--storage-prepare", "--storage-resume"].contains(paths[0]) else { throw ValidationError("存储验收需要模式、隔离目录、候选库和Python路径") }
    do { try storageFixtureChecks(directory: URL(fileURLWithPath: paths[1]), repository: URL(fileURLWithPath: paths[2]), python: URL(fileURLWithPath: paths[3]), preparing: paths[0] == "--storage-prepare"); exit(0) }
    catch { print("原生存储联调未通过：" + error.localizedDescription); exit(1) }
}
if CommandLine.arguments.contains("--backup-prepare") || CommandLine.arguments.contains("--backup-resume") {
    let paths = Array(CommandLine.arguments.suffix(4))
    guard paths.count == 4, ["--backup-prepare", "--backup-resume"].contains(paths[0]) else { throw ValidationError("备份验收需要模式、隔离目录、候选库和Python路径") }
    try await backupFixtureChecks(directory: URL(fileURLWithPath: paths[1]), repository: URL(fileURLWithPath: paths[2]), python: URL(fileURLWithPath: paths[3]), preparing: paths[0] == "--backup-prepare")
    exit(0)
}
if CommandLine.arguments.contains("--schedule-prepare") || CommandLine.arguments.contains("--schedule-resume") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 4 else { fatalError("请指定隔离目录、候选源码和Python路径") }
    try scheduleFixtureChecks(directory: URL(fileURLWithPath: paths[1]), repository: URL(fileURLWithPath: paths[2]), python: URL(fileURLWithPath: paths[3]), preparing: CommandLine.arguments.contains("--schedule-prepare"))
    exit(0)
}

if CommandLine.arguments.contains("--diagnostic-local-prepare") || CommandLine.arguments.contains("--diagnostic-local-resume") {
    let paths = Array(CommandLine.arguments.dropFirst())
    guard paths.count == 2 else { fatalError("本机诊断验收需要阶段和原目录") }
    do { try diagnosticLocalFixtureChecks(directory: URL(fileURLWithPath: paths[1]), preparing: paths[0] == "--diagnostic-local-prepare"); exit(0) }
    catch { print(error.localizedDescription); exit(1) }
}

if CommandLine.arguments.contains("--notification-prepare") || CommandLine.arguments.contains("--notification-resume") || CommandLine.arguments.contains("--notification-fault") || CommandLine.arguments.contains("--notification-retry-prepare") || CommandLine.arguments.contains("--notification-format-read") || CommandLine.arguments.contains("--notification-retry-resume") {
    let paths = Array(CommandLine.arguments.dropFirst())
    guard paths.count == 2 else { fatalError("通知验收需要阶段和私有目录") }
    try await notificationFixtureChecks(directory: URL(fileURLWithPath: paths[1]),
                                       preparing: ["--notification-prepare", "--notification-retry-prepare"].contains(paths[0]),
                                       probePersistence: paths[0] == "--notification-fault",
                                       preparingRetry: paths[0] == "--notification-retry-prepare", readingV1: paths[0] == "--notification-format-read",
                                       resumingRetry: paths[0] == "--notification-retry-resume")
    exit(0)
}

if CommandLine.arguments.contains("--models-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count >= 2 else { fatalError("请指定连接JSON路径") }
    let config = try ConnectionConfig.decode(Data(contentsOf: URL(fileURLWithPath: paths[1])))
    guard let controller = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { fatalError("未选择协调节点") }
    Task { @MainActor in
        do { try await checkLiveModelValidationHistory(node: controller); exit(0) }
        catch { print("原生GPU历史实连未完成：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--ssh-import-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 3 else { fatalError("请指定原连接JSON和只读探针源码") }
    Task { @MainActor in
        do { try await liveSSHImportChecks(configurationURL: URL(fileURLWithPath: paths[1]), programURL: URL(fileURLWithPath: paths[2])); exit(0) }
        catch { print("SSH导入与指纹实连未完成：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--resources-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 3 else { fatalError("请指定原连接JSON与只读探针") }
    Task { @MainActor in
        do { try await liveResourceChecks(configurationURL: URL(fileURLWithPath: paths[1]), programURL: URL(fileURLWithPath: paths[2])); exit(0) }
        catch { print("资源实连未完成：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--sampling-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 3 else { fatalError("请指定原连接JSON与只读探针") }
    Task { @MainActor in
        do { try await liveSamplingChecks(configurationURL: URL(fileURLWithPath: paths[1]), programURL: URL(fileURLWithPath: paths[2])); exit(0) }
        catch { print("双机调度实连未完成：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--ssh-cancellation-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 3 else { fatalError("请指定原连接JSON与只读探针") }
    Task { @MainActor in
        do { try await liveSSHCancellationChecks(configurationURL: URL(fileURLWithPath: paths[1]), programURL: URL(fileURLWithPath: paths[2])); exit(0) }
        catch { print("SSH真实取消验收未完成："+error.localizedDescription); exit(1) }
    }
    dispatchMain()
}
if CommandLine.arguments.contains("--alerts-readonly") {
    guard let index = CommandLine.arguments.firstIndex(of:"--alerts-readonly"),CommandLine.arguments.count == index+2 else { fatalError("需要正式连接配置路径") }
    let path = URL(fileURLWithPath:CommandLine.arguments[index+1])
    Task { do { try await alertsReadOnlyChecks(configurationURL:path);exit(0) } catch { print(error.localizedDescription);exit(1) } };dispatchMain()
}
if CommandLine.arguments.contains("--alert-prepare") || CommandLine.arguments.contains("--alert-resume") {
    let paths=Array(CommandLine.arguments.dropFirst())
    guard paths.count==4 else { fatalError("需要隔离目录、候选源码及Python路径") }
    do { try alertFixtureChecks(directory:URL(fileURLWithPath:paths[1]),repository:URL(fileURLWithPath:paths[2]),python:URL(fileURLWithPath:paths[3]),preparing:paths[0]=="--alert-prepare");exit(0) }
    catch { print(error.localizedDescription);exit(1) }
}
if CommandLine.arguments.contains("--registry-readonly") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }; guard paths.count == 2 else { fatalError("请指定原连接JSON") }
    Task { @MainActor in do { try await registryReadOnlyChecks(configurationURL: URL(fileURLWithPath: paths[1])); exit(0) } catch { print("目录只读未完成："+error.localizedDescription); exit(1) } }; dispatchMain()
}
if CommandLine.arguments.contains("--registry-prepare") || CommandLine.arguments.contains("--registry-resume") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }; guard paths.count == 4 else { fatalError("请指定独立目录、候选源码和Python") }
    do { try registryFixtureChecks(directory: URL(fileURLWithPath: paths[1]), repository: URL(fileURLWithPath: paths[2]), python: URL(fileURLWithPath: paths[3]), preparing: CommandLine.arguments.contains("--registry-prepare")); exit(0) }
    catch { print("原生目录候选联调未完成："+error.localizedDescription); exit(1) }
}
if CommandLine.arguments.contains("--mode-configuration-readonly") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 2 else { fatalError("请指定原连接JSON") }
    Task { @MainActor in
        do { try await modeConfigurationReadOnlyChecks(configurationURL: URL(fileURLWithPath: paths[1])); exit(0) }
        catch { print("正式配置只读门禁未完成："+error.localizedDescription); exit(1) }
    }
    dispatchMain()
}
if CommandLine.arguments.contains("--mode-configuration-prepare") || CommandLine.arguments.contains("--mode-configuration-resume") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 4 else { fatalError("请指定独立验收目录、候选仓库及Python解释器") }
    do { try modeConfigurationFixtureChecks(directory: URL(fileURLWithPath: paths[1]), repository: URL(fileURLWithPath: paths[2]), python: URL(fileURLWithPath: paths[3]), preparing: CommandLine.arguments.contains("--mode-configuration-prepare")); exit(0) }
    catch { print("原生配置候选联调未完成："+error.localizedDescription); exit(1) }
}
if CommandLine.arguments.contains("--mode-history-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 2 else { fatalError("请指定原连接JSON") }
    Task { @MainActor in
        do { try await liveModeHistoryChecks(configurationURL: URL(fileURLWithPath: paths[1])); exit(0) }
        catch { print("模式历史实连未完成："+error.localizedDescription); exit(1) }
    }
    dispatchMain()
}
if CommandLine.arguments.contains("--mode-history-fixture") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 3 else { fatalError("请指定仓库路径及隔离Python解释器") }
    do { try modeHistoryFixtureChecks(repositoryURL: URL(fileURLWithPath: paths[1]), pythonURL: URL(fileURLWithPath: paths[2])); exit(0) }
    catch { print("模式隔离恢复未完成："+error.localizedDescription); exit(1) }
}
if CommandLine.arguments.contains("--search-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 2 else { fatalError("请指定原连接JSON") }
    Task { @MainActor in
        do { try await liveSearchChecks(configurationURL: URL(fileURLWithPath: paths[1])); exit(0) }
        catch { print("全局搜索实连未完成："+error.localizedDescription); exit(1) }
    }
    dispatchMain()
}
if CommandLine.arguments.contains("--resources-reopen") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 3 else { fatalError("请指定原连接JSON与资源验收证据") }
    do { try reopenResourceChecks(configurationURL: URL(fileURLWithPath: paths[1]), receiptURL: URL(fileURLWithPath: paths[2])); exit(0) }
    catch { print("资源独立回读未完成：" + error.localizedDescription); exit(1) }
}

if CommandLine.arguments.contains("--live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count >= 3 else { fatalError("请指定连接 JSON 路径和探针源码路径") }
    let config = try ConnectionConfig.decode(Data(contentsOf: URL(fileURLWithPath: paths[1])))
    let program = try String(contentsOfFile: paths[2], encoding: .utf8)
    Task {
        var failures = 0
        for node in config.nodes {
            do {
                let s = try await ReadOnlySampler.sample(node: node, program: program)
                expect(s.online && (s.memory.total ?? 0) > 0, "真实设备内存采样")
                print(node.label + "：" + ConnectionDiagnostic(sample: s, probes: node.probes).message)
            } catch { failures += 1; print("\(node.label)：\(error.localizedDescription)") }
        }
        exit(failures == 0 ? 0 : 1)
    }
    dispatchMain()
}


if CommandLine.arguments.contains("--rpc-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count >= 2 else { fatalError("请指定连接 JSON 路径") }
    let config = try ConnectionConfig.decode(Data(contentsOf: URL(fileURLWithPath: paths[1])))
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { fatalError("未选择协调节点") }
    let client = ManagementClient(node: node)
    Task {
        do {
            let caps: ControllerCapabilities = try await client.call("system.capabilities")
            expect(caps.authorModes && !caps.executeModes, "真实服务配置能力和生产执行隔离")
            let catalog: ServiceCatalog = try await client.call("catalog.get")
            let scope = catalog.registryRevision == nil ? [node.id] : catalog.nodes.keys.filter { catalog.nodes[$0]?.role == "spark" }.sorted()
            let serviceID = catalog.services.keys.sorted().first ?? "verification.placeholder"
            let desiredState = catalog.services[serviceID]?.protected == true ? "running" : "stopped"
            var created: [ModeRevision] = []
            for i in 1...4 {
                let document: [String: RPCValue] = ["name": .string("接入验收·临时模板" + String(i)), "description": .string("仅验证配置接口，未应用"), "scope": .array(scope.map(RPCValue.string)), "desired": .object([serviceID: .string(desiredState)])]
                var params: [String: RPCValue] = ["document": .object(document)]
                if let revision = catalog.registryRevision { params["catalog_revision"] = .int(revision) }
                let item: ModeRevision = try await client.call("modes.save", params)
                created.append(item)
            }
            let first = created[0]
            let clone: ModeRevision = try await client.call("modes.clone", ["mode_id": .string(first.id), "revision": .int(1), "name": .string("接入验收·副本")])
            created.append(clone)
            expect(Set(created.map(\.id)).count == 5, "真实服务不限制三种模式且支持复制")
            for item in created { let _: RPCValue = try await client.call("modes.archive", ["mode_id": .string(item.id)]) }
            let task: ManagedTask = try await client.call("tasks.submit", ["key": .string(UUID().uuidString), "action": .string("inspect"), "payload": .object([:])])
            var finished = task
            for _ in 0..<60 {
                finished = try await client.call("tasks.get", ["task_id": .string(task.id)])
                if ["succeeded", "failed", "needs_attention"].contains(finished.status) { break }
                try await Task.sleep(nanoseconds: 200_000_000)
            }
            expect(finished.status == "succeeded", "原生客户端提交的服务器后台任务完成")
            let events: [TaskEvent] = try await client.call("tasks.events", ["task_id": .string(task.id), "after": .int(0)])
            expect(events.count >= 5 && events.last?.status == "succeeded", "服务器持久阶段记录完整")
            let receipt = try JSONSerialization.data(withJSONObject: ["task_id": task.id, "mode_ids": created.map(\.id), "server_version": caps.serverVersion], options: [.prettyPrinted, .sortedKeys])
            let output = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("SparkManager/rpc-verification.local.json")
            try receipt.write(to: output, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: output.path)
            print("真实管理服务验证通过：四种配置、复制归档、独立诊断任务、持久事件；任务 " + task.id)
            exit(0)
        } catch { print("真实管理服务验证未通过：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--inventory-live") || CommandLine.arguments.contains("--model-files-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count >= 2 else { fatalError("请指定连接 JSON 路径") }
    let config = try ConnectionConfig.decode(Data(contentsOf: URL(fileURLWithPath: paths[1])))
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { fatalError("未选择协调节点") }
    let client = ManagementClient(node: node)
    Task {
        do {
            let caps: ControllerCapabilities = try await client.call("system.capabilities")
            expect(caps.modelInventory == true && !caps.executeModes, "模型资产查询已接入且生产执行关闭")
            let catalog: ServiceCatalog = try await client.call("catalog.get")
            let inventory: ModelInventorySnapshot = try await client.call("inventory.get")
            expect(Set(inventory.nodes.keys) == Set(catalog.nodes.keys), "实际资产查询限定登记节点")
            expect(inventory.nodes.values.allSatisfy { $0.online }, "实际节点资产通道可读")
            let count = inventory.inspectedAssetCount
            expect(count > 0, "存在已实际读取身份的容器资产，未知占位不计入")
            let filesCheck = CommandLine.arguments.contains("--model-files-live")
            if filesCheck {
                expect(inventory.configurationReadCount > 0, "存在已读取实际文件身份的模型配置")
                let assets = inventory.nodes.values.flatMap { $0.assets.map { Array($0.values) } ?? [] }.filter { $0.modelIdentifier != nil }
                expect(assets.allSatisfy { $0.modelFiles?.origin == "host_model_config" && $0.modelFiles?.weightsVerified == false }, "模型配置来源明确，未把配置摘要声明为权重校验")
            }
            let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase; encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
            let output = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent(filesCheck ? "SparkManager/model-files-verification.local.json" : "SparkManager/inventory-verification.local.json")
            try encoder.encode(inventory).write(to: output, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: output.path)
            print("真实模型资产查询通过：\(inventory.nodes.count) 个登记节点，成功读取 \(count) 项，未完成 \(inventory.unresolvedAssetCount) 项；仅查询。")
            if filesCheck { print("主机模型配置：已读取 \(inventory.configurationReadCount) 组，未提供或未读取 \(inventory.configurationUnavailableCount) 组；权重尚未校验。") }
            exit(0)
        } catch { print("真实模型资产查询未通过：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--usage-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 5 else { fatalError("请指定连接JSON、独立查询JSON、CSV及私有输出目录") }
    let config = try ConnectionConfig.decode(Data(contentsOf: URL(fileURLWithPath: paths[1])))
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { fatalError("未选择协调节点") }
    Task { @MainActor in
        do {
            try await runLiveUsageChecks(node: node, jsonURL: URL(fileURLWithPath: paths[2]), csvURL: URL(fileURLWithPath: paths[3]), destination: URL(fileURLWithPath: paths[4]))
            exit(0)
        } catch { print("正式用量RPC验收未完成：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--usage-fixture") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count >= 4 else { fatalError("请指定独立查询JSON、CSV及私有输出目录") }
    try verifyNativeUsageFixture(jsonURL: URL(fileURLWithPath: paths[1]), csvURL: URL(fileURLWithPath: paths[2]), destination: URL(fileURLWithPath: paths[3]))
    exit(0)
}

if CommandLine.arguments.contains("--assessment-prepare-live") || CommandLine.arguments.contains("--assessment-recover-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 2 else { fatalError("请指定连接 JSON 路径") }
    let config = try ConnectionConfig.decode(Data(contentsOf: URL(fileURLWithPath: paths[1])))
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { fatalError("未选择协调节点") }
    let prepare = CommandLine.arguments.contains("--assessment-prepare-live")
    Task { @MainActor in
        do { try await runLiveAssessmentRecovery(node: node, prepare: prepare); exit(0) }
        catch { print("平台检查跨进程验收未完成，保留原记录：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--runtimes-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count == 2 else { fatalError("请指定连接JSON路径") }
    let config = try ConnectionConfig.decode(Data(contentsOf: URL(fileURLWithPath: paths[1])))
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { fatalError("未选择协调节点") }
    Task { @MainActor in
        do { try await runLiveRuntimeReadback(node: node); exit(0) }
        catch { print("原生运行时历史实连读取未完成：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--assessments-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count >= 2 else { fatalError("请指定连接 JSON 路径") }
    let config = try ConnectionConfig.decode(Data(contentsOf: URL(fileURLWithPath: paths[1])))
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { fatalError("未选择协调节点") }
    Task { @MainActor in
        do { try await runLiveAssessmentChecks(node: node); exit(0) }
        catch { print("原生平台检查读取未完成：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--weights-live") || CommandLine.arguments.contains("--weight-submit-live") || CommandLine.arguments.contains("--weight-recover-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count >= 2 else { fatalError("请指定连接 JSON 路径") }
    let config = try ConnectionConfig.decode(Data(contentsOf: URL(fileURLWithPath: paths[1])))
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { fatalError("未选择协调节点") }
    let phase = CommandLine.arguments.contains("--weights-live") ? "read" : CommandLine.arguments.contains("--weight-submit-live") ? "submit" : "recover"
    Task { @MainActor in
        do { try await runLiveWeightChecks(node: node, phase: phase); exit(0) }
        catch { print("原生文件实机检查未完成，保留原始提交记录：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--recipes-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count >= 2 else { fatalError("请指定连接 JSON 路径") }
    let config = try ConnectionConfig.decode(Data(contentsOf: URL(fileURLWithPath: paths[1])))
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { fatalError("未选择协调节点") }
    let client = ManagementClient(node: node)
    Task {
        do {
            let caps: ControllerCapabilities = try await client.call("system.capabilities")
            expect(caps.modelRecipes == true && caps.deployModels == false && !caps.executeModes, "配方元数据已接入，设备变更能力保持关闭")
            let recipes: [ModelRecipe] = try await client.call("recipes.list")
            expect(recipes.contains { $0.source.members.count == 1 } && recipes.contains { $0.source.members.count > 1 }, "实际单机与双机配方均已登记")
            for recipe in recipes {
                let exact: ModelRecipe = try await client.call("recipes.get", ["recipe_id": .string(recipe.id), "revision": .int(recipe.revision)])
                expect(exact.sourceId == recipe.sourceId && exact.sourceRevision == recipe.sourceRevision && exact.source.fingerprint == recipe.source.fingerprint, "实际配方读取固定来源修订")
                expect(recipe.requiresValidation && !recipe.deployable && !recipe.weightsVerified, "实际配方保持待验证草稿")
            }
            let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase; encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
            let output = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("SparkManager/recipes-verification.local.json")
            try encoder.encode(recipes).write(to: output, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: output.path)
            print("真实模型配方查询通过：\(recipes.count) 项，含单机与双机；仅查询，均未部署。")
            exit(0)
        } catch { print("真实模型配方查询未通过：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}

if CommandLine.arguments.contains("--recipe-submit-live") || CommandLine.arguments.contains("--recipe-recover-live") {
    let paths = CommandLine.arguments.filter { !$0.hasPrefix("--") }
    guard paths.count >= 2 else { fatalError("请指定连接 JSON 路径") }
    let config = try ConnectionConfig.decode(Data(contentsOf: URL(fileURLWithPath: paths[1])))
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { fatalError("未选择协调节点") }
    Task { @MainActor in
        do {
            let caps: ControllerCapabilities = try await ManagementClient(node: node).call("system.capabilities")
            guard caps.authorRecipes == true, caps.deployModels == false, !caps.executeModes else { throw ValidationError("验收只在配置管理开放、设备执行关闭时运行") }
            let creating = CommandLine.arguments.contains("--recipe-submit-live")
            let journey = try LiveRecipeJourney(node: node, identity: caps.identity, creating: creating)
            if creating { try await journey.create() } else { try await journey.recover() }
            exit(0)
        } catch { print("原生持久提交实机验收未完成，保留意图与回执：" + error.localizedDescription); exit(1) }
    }
    dispatchMain()
}
