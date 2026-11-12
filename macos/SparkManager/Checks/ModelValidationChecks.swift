import Foundation
import SparkCore

func checkModelValidationContracts() throws {
    let fixture = try JSONSerialization.jsonObject(with: Data(modelValidationFixtureJSON.utf8)) as! [String: Any]
    func decode<T: Decodable>(_ value: Any, as type: T.Type) throws -> T {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "m", "ok": true, "result": value]), requestID: "m")
    }
    func read(_ value: [String: Any]) throws -> ModelValidationHistory {
        let task: ManagedTask = try decode(value["task"]!, as: ManagedTask.self)
        let recipe: ModelRecipe = try decode(value["recipe"]!, as: ModelRecipe.self)
        let checkpoints: [String: RPCValue] = try decode(value["checkpoints"]!, as: [String: RPCValue].self)
        return try ModelValidationHistory(task: task, checkpoints: checkpoints, recipe: recipe)
    }
    let original = try read(fixture)
    expect(original.report?.modelLoaded == true && original.report?.inferenceConfirmed == true, "GPU历史读取原加载及推理证据")
    expect(original.report?.cleanupConfirmed == true && original.report?.entryRestored == true, "GPU报告必须同时确认清理和入口恢复")
    expect(original.report?.deployable == false && original.report?.deploymentVerified == false, "GPU通过不提升部署资格")
    var changed = fixture
    var task = changed["task"] as! [String: Any]
    task["status"] = "needs_attention"; changed["task"] = task
    var checkpoints = changed["checkpoints"] as! [String: Any]
    for key in ["model-result", "model-node:probe", "model-node:open", "model-intent:open", "model-entry-restored"] { checkpoints.removeValue(forKey: key) }
    changed["checkpoints"] = checkpoints
    let pending = try read(changed)
    expect(pending.report == nil && pending.hasProbeIntent, "真实待核查形态保留原意图，不捏造完成报告")
    task["status"] = "succeeded"; changed["task"] = task
    rejects("GPU成功任务不得缺失报告") { _ = try read(changed) }

    func rejectCheckpoint(_ key: String, _ edit: (inout [String: Any]) -> Void, _ label: String) {
        var changed = fixture, values = fixture["checkpoints"] as! [String: Any], entry = values[key] as! [String: Any]
        edit(&entry); values[key] = entry; changed["checkpoints"] = values
        rejects(label) { _ = try read(changed) }
    }
    rejectCheckpoint("model-plan", { $0["runtime_task_id"] = "other" }, "GPU父导入任务必须保持原编号")
    rejectCheckpoint("model-plan", { $0["node_id"] = "other" }, "GPU计划不得换节点")
    rejectCheckpoint("model-plan", { value in var spec = value["spec"] as! [String: Any]; var profile = spec["profile"] as! [String: Any]; var args = profile["engine_args"] as! [String: Any]; args["max_model_len"] = 8; profile["engine_args"] = args; spec["profile"] = profile; value["spec"] = spec }, "GPU目标参数不得被界面缩小")
    rejectCheckpoint("model-intent:probe", { value in var request = value["request"] as! [String: Any]; var params = request["params"] as! [String: Any]; params["task_id"] = "other"; request["params"] = params; value["request"] = request }, "GPU原意图必须绑定任务")
    rejectCheckpoint("model-result", { $0["deployable"] = true }, "GPU报告不能声明可部署")
    rejectCheckpoint("model-result", { $0["cleanup_confirmed"] = false }, "未知清理不得显示GPU完成")
    rejectCheckpoint("model-result", { $0["entry_restored"] = false }, "原入口恢复缺失不得显示完成")
    rejectCheckpoint("model-result", { $0["checked_at"] = ($0["checked_at"] as! Double) + 1 }, "迟到回执不得刷新GPU证据时间")
    rejectCheckpoint("model-node:probe", { value in var node = value["value"] as! [String: Any]; node["inference_confirmed"] = false; value["value"] = node }, "GPU摘要不得脱离原探针")
    rejectCheckpoint("model-node:probe", { value in var node = value["value"] as! [String: Any]; var probe = node["probe"] as! [String: Any]; probe["answer"] = "3"; node["probe"] = probe; value["value"] = node }, "最小生成答案不符不得保留成功")
    changed = fixture; checkpoints = fixture["checkpoints"] as! [String: Any]
    checkpoints.removeValue(forKey: "model-entry-before"); changed["checkpoints"] = checkpoints
    rejects("GPU完成报告必须有原入口快照") { _ = try read(changed) }
    do {
        var altered = fixture, values = fixture["checkpoints"] as! [String: Any], wrapper = values["model-node:probe"] as! [String: Any], report = values["model-result"] as! [String: Any]
        wrapper["unknown"] = true; values["model-node:probe"] = wrapper; report["node"] = wrapper; values["model-result"] = report; altered["checkpoints"] = values
        rejects("GPU两处相同回执仍须拒绝未知字段") { _ = try read(altered) }
    }
    changed = fixture; checkpoints = fixture["checkpoints"] as! [String: Any]; task = fixture["task"] as! [String: Any]
    task["status"] = "failed"; changed["task"] = task
    var record = checkpoints["model-node:probe"] as! [String: Any], node = record["value"] as! [String: Any], probe = node["probe"] as! [String: Any]
    probe["status"] = "failed"; probe["reason"] = "model_error"; probe["error_type"] = "RuntimeError"
    for key in ["gpu_operation_confirmed", "model_loaded", "inference_confirmed", "answer_matches"] { probe[key] = false }
    probe["generated_tokens"] = 0; probe["answer"] = NSNull()
    var device = probe["device"] as! [String: Any]; device["name"] = ""; probe["device"] = device
    node["probe"] = probe; node["status"] = "failed"; node["reason"] = "model_error"; node["model_loaded"] = false; node["inference_confirmed"] = false
    record["value"] = node; checkpoints["model-node:probe"] = record
    var report = checkpoints["model-result"] as! [String: Any]
    report["node"] = record; report["model_loaded"] = false; report["inference_confirmed"] = false; report["outcome"] = "not_confirmed"; report["reason"] = "model_error"
    checkpoints["model-result"] = report; changed["checkpoints"] = checkpoints
    rejects("运算失败也必须检查已有GPU设备声明") { _ = try read(changed) }
    let originalValues = fixture["checkpoints"] as! [String: Any], originalNode = (originalValues["model-node:probe"] as! [String: Any])["value"] as! [String: Any]
    probe["device"] = (originalNode["probe"] as! [String: Any])["device"]; probe["engine_device"] = 1
    node["probe"] = probe; record["value"] = node; report["node"] = record
    checkpoints["model-node:probe"] = record; checkpoints["model-result"] = report; changed["checkpoints"] = checkpoints
    rejects("失败GPU探针也必须校验引擎设备字段") { _ = try read(changed) }
    changed = fixture; checkpoints = fixture["checkpoints"] as! [String: Any]
    checkpoints.removeValue(forKey: "model-node:block"); changed["checkpoints"] = checkpoints
    rejects("GPU完成报告不得遗漏原暂停回执") { _ = try read(changed) }

    // 后端在任何入口操作前拒绝准入时，合法失败报告没有入口快照。
    changed = fixture; task = fixture["task"] as! [String: Any]; task["status"] = "failed"; changed["task"] = task
    checkpoints = fixture["checkpoints"] as! [String: Any]; report = checkpoints["model-result"] as! [String: Any]
    report["node"] = NSNull(); report["model_loaded"] = false; report["inference_confirmed"] = false; report["outcome"] = "not_confirmed"; report["reason"] = "准入未通过"
    changed["checkpoints"] = ["model-plan": checkpoints["model-plan"]!, "model-result": report]
    let notStarted = try read(changed)
    expect(notStarted.report?.outcome == "not_confirmed" && !notStarted.hasProbeIntent, "原动作前失败可以没有入口快照")

    var recipeDocument = fixture["recipe"] as! [String: Any], parameters = recipeDocument["parameters"] as! [String: [String: Any]]
    let nodeID = parameters.keys.first!; parameters[nodeID]!["gpu_memory_utilization"] = 1; recipeDocument["parameters"] = parameters
    let unitRecipe: ModelRecipe = try decode(recipeDocument, as: ModelRecipe.self)
    var planDocument = checkpoints["model-plan"] as! [String: Any], spec = planDocument["spec"] as! [String: Any], profile = spec["profile"] as! [String: Any]
    profile["target_parameters"] = parameters[nodeID]!; var args = profile["engine_args"] as! [String: Any]; args["gpu_memory_utilization"] = 1; profile["engine_args"] = args
    spec["profile"] = profile; planDocument["spec"] = spec
    let unitPlan: ModelValidationPlan = try decode(planDocument, as: ModelValidationPlan.self)
    try unitPlan.validateHistory(recipe: unitRecipe)
    expect(true, "合法内存比例1历史可读，资源准入仍由后端判断")

    changed = fixture; task = fixture["task"] as! [String: Any]; task["status"] = "failed"; changed["task"] = task
    checkpoints = fixture["checkpoints"] as! [String: Any]
    for key in ["model-intent:probe", "model-intent:open", "model-node:probe", "model-node:open", "model-entry-restored", "model-admitted"] { checkpoints.removeValue(forKey: key) }
    checkpoints["model-node:block"] = ["kind": "rejected"]
    report = checkpoints["model-result"] as! [String: Any]
    report["node"] = NSNull(); report["model_loaded"] = false; report["inference_confirmed"] = false; report["outcome"] = "not_confirmed"; report["reason"] = "entry_pause_rejected"
    checkpoints["model-result"] = report; changed["checkpoints"] = checkpoints
    let rejectedPause = try read(changed)
    expect(rejectedPause.report?.outcome == "not_confirmed" && !rejectedPause.hasProbeIntent, "原入口暂停被拒绝可读取失败报告，无须伪造恢复")
    changed = fixture; checkpoints = fixture["checkpoints"] as! [String: Any]; checkpoints["model-node:block"] = ["kind": "rejected"]; changed["checkpoints"] = checkpoints
    rejects("入口暂停被拒绝后不能带GPU加载意图") { _ = try read(changed) }
}
