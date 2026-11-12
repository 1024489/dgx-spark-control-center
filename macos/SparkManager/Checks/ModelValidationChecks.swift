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
}
