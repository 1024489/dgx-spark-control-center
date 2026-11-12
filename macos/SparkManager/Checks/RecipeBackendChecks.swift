import Foundation
import SparkCore

func checkRecipeBackendContracts(recipe: ModelRecipe) throws {
    let nodeID = recipe.source.members.keys.sorted()[0]
    let original: [String: [String: RPCValue]] = [nodeID: ["distributed_executor_backend": .string("uni"), "max_model_len": .int(32768)]]
    let backend = try RecipeDraft.editorBackend(original: original, source: recipe.source)
    expect(backend == "uni", "原生编辑读取并保留原显式执行后端")
    let values = try RecipeDraft.editorOverrides(source: recipe.source, original: original, contexts: [nodeID: " 32768 "], fractions: [nodeID: "0.4"], backend: backend)
    expect(values[nodeID]?["distributed_executor_backend"] == .string("uni") && values[nodeID]?["max_model_len"] == .int(32768) && values[nodeID]?["gpu_memory_utilization"] == .number(0.4), "编辑参数同时保留后端、上下文和内存比例")
    let payload = try RecipeDraft(name: "后端草稿", description: "", overrides: values).payload(source: recipe.source, editing: recipe)
    expect(payload["expected_revision"] == .int(recipe.revision), "原生后端编辑仍绑定原配方修订")
    let operation = try OperationSubmission(action: .recipeSave, payload: payload, identity: "uid:501", controller: node())
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-backend-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    let journal = SubmissionJournal(directory: directory)
    try journal.saveOperation(operation)
    let reloaded = SubmissionJournal(directory: directory)
    if case .operation(let saved) = try reloaded.loadPending() {
        expect(saved.payload == operation.payload && saved.key == operation.key, "新后端经统一主记录落盘并保留原请求键恢复")
    } else { fatalError("原后端配置提交记录缺失") }
    var badBackend = values; badBackend[nodeID]?["distributed_executor_backend"] = .string("shell")
    let badPayload = try RecipeDraft(name: "无效后端", description: "", overrides: badBackend).payload(source: recipe.source, editing: recipe)
    rejects("统一主记录拒绝任意执行后端") { _ = try OperationSubmission(action: .recipeSave, payload: badPayload, identity: "uid:501", controller: node()) }
    let cleared = try RecipeDraft.editorOverrides(source: recipe.source, original: original, contexts: [:], fractions: [:], backend: "")
    expect(cleared.isEmpty, "明确选择沿用来源可清除目标后端覆盖")
    let emptyOldNode = try RecipeDraft.editorOverrides(source: recipe.source, original: [:], contexts: ["removed": "  "], fractions: ["removed": ""], backend: "")
    expect(emptyOldNode.isEmpty, "来源刷新后已移除节点的空输入不阻止保存")
    rejects("未知原参数不能被旧表单静默丢弃") { _ = try RecipeDraft.editorBackend(original: [nodeID: ["future_parameter": .int(1)]], source: recipe.source) }
    rejects("非字符串后端不能在编辑时消失") { _ = try RecipeDraft.editorBackend(original: [nodeID: ["distributed_executor_backend": .int(1)]], source: recipe.source) }
    rejects("未知后端不构造提交参数") { _ = try RecipeDraft.editorOverrides(source: recipe.source, original: [:], contexts: [:], fractions: [:], backend: "shell") }
    rejects("参数不能落在来源之外的设备") { _ = try RecipeDraft.editorOverrides(source: recipe.source, original: [:], contexts: ["outside": "1"], fractions: [:], backend: "") }
    let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
    let sourceDocument = try JSONSerialization.jsonObject(with: encoder.encode(recipe.source)) as! [String: Any]
    func source(_ changes: [String: Any]) throws -> ModelSourceSnapshot {
        var value = sourceDocument; value.merge(changes) { _, new in new }
        return try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "b", "ok": true, "result": value]), requestID: "b")
    }
    let members = sourceDocument["members"] as! [String: Any]
    var twoMembers = members; twoMembers["second"] = members[nodeID]!
    let pair = try source(["members": twoMembers])
    for invalid in ["uni", "mp"] {
        rejects("未实现的多节点后端在原生表单中拒绝") { _ = try RecipeDraft.editorOverrides(source: pair, original: [:], contexts: [:], fractions: [:], backend: invalid) }
    }
    let ray = try RecipeDraft.editorOverrides(source: pair, original: [:], contexts: [:], fractions: [:], backend: "ray")
    expect(ray.count == 2 && ray.values.allSatisfy { $0["distributed_executor_backend"] == .string("ray") }, "多节点显式Ray覆盖所有参与节点")
    let protected = try source(["protected": true])
    rejects("保护来源不能添加目标后端") { _ = try RecipeDraft.editorOverrides(source: protected, original: [:], contexts: [:], fractions: [:], backend: "uni") }
    let capability: [String: Any] = ["protocol_version": 1, "server_version": "0.15.0", "identity": "uid:501", "role": "admin", "author_modes": false, "execute_modes": false, "inspect": true, "author_recipes": true, "recipe_execution_backends": ["uni", "mp", "ray"], "runtime_plan_versions": [1, 2]]
    let caps: ControllerCapabilities = try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "b", "ok": true, "result": capability]), requestID: "b")
    expect(operation.permitsSubmit(caps), "明确支持后端的当前服务允许原请求提交")
    var oldCapability = capability; oldCapability.removeValue(forKey: "recipe_execution_backends")
    let oldCaps: ControllerCapabilities = try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "b", "ok": true, "result": oldCapability]), requestID: "b")
    expect(!operation.permitsSubmit(oldCaps) && operation.permitsWithdrawal(oldCaps), "新后端支持撤销后不可重发，仍可撤销原提交")
    expect(caps.recipeExecutionBackends == ["uni", "mp", "ray"] && caps.runtimePlanVersions == [1, 2], "原生能力读取明确后端与兼容计划版本")
}
