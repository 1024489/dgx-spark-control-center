import Foundation
import SparkCore

func modeHistoryChecks(catalog: ServiceCatalog) throws {
    func mode(_ changes: [String: Any] = [:]) throws -> ModeRevision {
        var value: [String: Any] = ["id": "mode-history", "name": "当前配置", "description": "当前用途", "scope": ["head", "worker"],
            "desired": ["pair": "running", "vector": "running"], "revision": 3, "catalog_revision": 4]
        value.merge(changes) { _, new in new }
        return try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "h", "ok": true, "result": value]), requestID: "h")
    }
    let current = try mode()
    func registered(_ revision: Int?) throws -> ServiceCatalog {
        var value: [String: Any] = ["nodes": ["head": ["label": "主节点", "role": "spark", "online": true]],
            "services": ["vector": ["label": "向量", "node": "head", "members": ["head": "vector"], "allocations": ["head": 1], "state": "running", "protected": true, "actions": [], "depends_on": []]]]
        if let revision { value["registry_revision"] = revision }
        return try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "h", "ok": true, "result": value]), requestID: "h")
    }
    let selected = try mode(["name": "旧配置", "description": "旧用途", "scope": ["head"], "desired": ["vector": "running"], "revision": 1, "catalog_revision": 2])
    let changes = try ModeHistory.changes(current: current, selected: selected)
    expect(Set(changes.map(\.id)) == Set(["name", "description", "scope", "catalog", "service:pair"]), "历史差异包含名称说明设备范围目录绑定和服务目标")
    expect(changes.first(where: { $0.id == "service:pair" })?.before == "running" && changes.first(where: { $0.id == "service:pair" })?.after == nil, "移除服务目标保留nil，不解释为停止")
    let same = try ModeHistory.changes(current: current, selected: mode(["revision": 1, "scope": ["worker", "head"]]))
    expect(same.isEmpty, "作用设备顺序和修订编号不制造配置差异")
    let again = try ModeHistory.changes(current: current, selected: selected)
    expect(changes.map(\.id) == again.map(\.id), "历史差异顺序稳定")
    let request = try ModeHistory.request(mode: current, revision: 1)
    expect(request == ["mode_id": .string(current.id), "revision": .int(1)], "历史查询绑定原模式和确切修订")
    rejects("修订0不产生查询") { _ = try ModeHistory.request(mode: current, revision: 0) }
    rejects("高于打开时最新修订不产生查询") { _ = try ModeHistory.request(mode: current, revision: 4) }
    let maximum = try mode(["revision": 2_147_483_647])
    let maximumRequest = try ModeHistory.request(mode: maximum, revision: 2_147_483_647)
    expect(maximumRequest["revision"] == .int(2_147_483_647), "协议上限修订查询不枚举历史或计算溢出")
    rejects("超过RPC修订上限不生成请求") { _ = try ModeHistory.request(mode: mode(["revision": Int.max]), revision: Int.max) }
    rejects("达到RPC修订上限不保存无法继续查询的新修订") { _ = try ModeDraft(name: "名称", description: "", scope: ["head"], desired: ["vector": "running"]).parameters(editing: maximum, catalog: catalog) }
    try ModeHistory.validateResponse(mode: current, revision: 1, response: selected)
    expect(true, "原模式确切旧修订响应可读取")
    rejects("不同模式的响应不能混入当前历史") { try ModeHistory.validateResponse(mode: current, revision: 1, response: mode(["id": "other", "revision": 1])) }
    rejects("不同修订响应不能混入所选历史") { try ModeHistory.validateResponse(mode: current, revision: 1, response: current) }
    rejects("不同模式不比较差异") { _ = try ModeHistory.changes(current: current, selected: mode(["id": "other"])) }

    let draft = try ModeDraft(restoring: selected, current: current, catalog: catalog)
    let parameters = try draft.parameters(editing: current, catalog: catalog)
    expect(draft.name == selected.name && draft.scope == ["head"] && draft.desired == selected.desired, "旧内容生成新草稿，保留旧配置分工")
    expect(parameters["mode_id"] == .string(current.id) && parameters["expected_revision"] == .int(3) && parameters["catalog_revision"] == .int(4), "恢复配置绑定最新修订CAS与当前目录，不覆盖旧修订")
    expect(parameters["document"] == .object(["name": .string(selected.name), "description": .string(selected.description), "scope": .array([.string("head")]), "desired": .object(["vector": .string("running")])]), "恢复仅发送模板字段，不携带历史目录或设备执行动作")
    rejects("恢复草稿不能改写其他模式") { _ = try draft.parameters(editing: mode(["id": "other"]), catalog: catalog) }
    rejects("恢复草稿不能丢弃原模式身份变为新建") { _ = try draft.parameters(editing: nil, catalog: catalog) }
    rejects("恢复草稿不能跟随新修订重新覆盖") { _ = try draft.parameters(editing: mode(["revision": 4]), catalog: catalog) }
    rejects("恢复草稿不能去掉当前目录绑定") { _ = try draft.parameters(editing: current, catalog: nil) }
    rejects("恢复草稿不能跟随目录更新重新绑定") { _ = try draft.parameters(editing: current, catalog: registered(5)) }
    rejects("恢复草稿不能绑定未知目录") { _ = try draft.parameters(editing: current, catalog: registered(nil)) }
    rejects("恢复准备必须有当前登记目录") { _ = try ModeDraft(restoring: selected, current: current, catalog: registered(nil)) }
    rejects("目录修订不能超过RPC协议上限") { _ = try ModeDraft(name: "名称", description: "", scope: ["head"], desired: ["vector": "running"]).parameters(editing: nil, catalog: registered(Int.max)) }
    let renamed = draft.updating(name: "恢复后的新名称", description: draft.description, scope: draft.scope, desired: draft.desired)
    let renamedParameters = try renamed.parameters(editing: current, catalog: catalog)
    expect(renamedParameters["expected_revision"] == .int(3) && renamed.name == "恢复后的新名称", "编辑恢复草稿保留原修订绑定")
    rejects("编辑恢复草稿后仍不能丢弃目标身份") { _ = try renamed.parameters(editing: nil, catalog: catalog) }
    rejects("当前修订不作为历史恢复来源") { _ = try ModeDraft(restoring: current, current: current, catalog: catalog) }
    rejects("未来修订不能作为恢复来源") { _ = try ModeDraft(restoring: mode(["revision": 4]), current: current, catalog: catalog) }
    rejects("其他模式不能恢复到当前模式") { _ = try ModeDraft(restoring: mode(["id": "other", "revision": 1]), current: current, catalog: catalog) }
    rejects("恢复前校验当前保护服务") { _ = try ModeDraft(restoring: mode(["revision": 1, "desired": ["vector": "stopped"]]), current: current, catalog: catalog) }
    rejects("历史已移除服务不能盲目恢复") { _ = try ModeDraft(restoring: mode(["revision": 1, "desired": ["removed": "running"]]), current: current, catalog: catalog) }
    rejects("历史双机服务不能缩为单节点") { _ = try ModeDraft(restoring: mode(["revision": 1, "scope": ["head"]]), current: current, catalog: catalog) }

    let future = try mode(["future_parameter": ["enabled": true]])
    expect(future.unsupportedFields == ["futureParameter"], "读取未来模式字段会留下不支持标记")
    rejects("旧表单编辑未来字段不静默覆盖") { _ = try draft.parameters(editing: future, catalog: catalog) }
    rejects("未来字段不生成不完整的历史差异") { _ = try ModeHistory.changes(current: future, selected: selected) }
    rejects("恢复来源中的未来字段不静默丢失") { _ = try ModeDraft(restoring: mode(["revision": 1, "future_parameter": true]), current: current, catalog: catalog) }
    for invalid in [ModeDraft(name: " ", description: "", scope: ["head"], desired: ["vector": "running"]),
                    ModeDraft(name: "名称", description: "换\n行", scope: ["head"], desired: ["vector": "running"]),
                    ModeDraft(name: "名称", description: "", scope: ["head", "head"], desired: ["vector": "running"]),
                    ModeDraft(name: "名称", description: "", scope: ["head"], desired: ["vector": "paused"])] {
        rejects("模板基本字段按后端约束校验") { _ = try invalid.parameters(editing: nil, catalog: catalog) }
    }
    let created = try ModeDraft(name: "第五种组合", description: "", scope: ["head"], desired: ["vector": "running"]).parameters(editing: nil, catalog: catalog)
    expect(created["mode_id"] == nil && created["expected_revision"] == nil, "新模式不带旧模板身份或修订")
}
