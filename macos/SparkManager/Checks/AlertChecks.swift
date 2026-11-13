import Foundation
import SparkCore

func alertRuleRaw(revision: Int = 1, document: [String: RPCValue]? = nil) -> [String: RPCValue] {
    ["id": .string("pressure_rule"), "revision": .int(revision), "catalog_revision": .int(1), "document": .object(document ?? [
        "name": .string("内存压力"), "metric": .string("memory_percent"), "target": .string("head_node"),
        "threshold": .int(90), "clear_threshold": .int(80), "for_seconds": .int(60), "recover_seconds": .int(30), "enabled": .bool(false)])]
}

func alertIncidentRaw(version: Int = 1, rule: [String: RPCValue] = alertRuleRaw()) -> [String: RPCValue] {
    ["seq": .int(1), "id": .string("incident_one"), "rule_id": .string("pressure_rule"), "rule_revision": .int(1),
     "opened_at": .int(90), "resolved_at": .null, "close_reason": .null, "version": .int(version),
     "acknowledged_by": .null, "acknowledged_at": .null, "silenced_until": .null, "rule": .object(rule)]
}

func alertTask(_ operation: OperationSubmission, status: String = "succeeded") throws -> ManagedTask {
    try RPCCodec.decode(JSONEncoder().encode(RPCValue.object(["version": .int(1), "id": .string("r"), "ok": .bool(true), "result": .object([
        "id": .string("alert_task"), "actor": .string(operation.identity), "idem_key": .string(operation.key), "action": .string(operation.action.rawValue),
        "payload": .object(operation.payload), "status": .string(status), "created_at": .int(100)])])), requestID: "r")
}

func alertChecks() throws {
    let catalog: ServiceCatalog = try RPCCodec.decode(Data(#"{"version":1,"id":"r","ok":true,"result":{"registry_revision":1,"nodes":{"head_node":{"label":"Spark","role":"spark","online":true},"api_node":{"label":"业务","role":"integration","online":true}},"services":{"chat_service":{"label":"问答","node":"head_node","members":{"head_node":"engine_one"},"allocations":{"head_node":4},"state":"running","protected":false,"actions":[],"depends_on":[]}}}}"#.utf8), requestID: "r")
    let rule = try AlertRule(raw: alertRuleRaw())
    var draft = try AlertRuleDraft(rule: rule, catalog: catalog)
    expect(draft.ruleId == "pressure_rule" && draft.expectedRevision == 1 && draft.catalogRevision == 1, "告警编辑固定原身份修订和当前目录")
    let payload = try draft.parameters(catalog: catalog)
    rejects("同正文且同目录不创建无变化的新修订") { _ = try draft.checkedParameters(catalog: catalog, replacing: rule) }
    let reboundCatalog: ServiceCatalog = try RPCCodec.decode(Data(#"{"version":1,"id":"r","ok":true,"result":{"registry_revision":2,"nodes":{"head_node":{"label":"Spark新名称","role":"spark","online":true}},"services":{}}}"#.utf8), requestID:"r")
    let rebound = try AlertRuleDraft(rule: rule, catalog: reboundCatalog)
    let reboundPayload = try rebound.checkedParameters(catalog: reboundCatalog, replacing: rule)
    expect(reboundPayload["catalog_revision"] == .int(2) && reboundPayload["document"] == payload["document"], "旧规则仅目录变化时可显式重绑，不强迫无关改名或改阈值")
    expect(payload["document"] == rule.raw["document"] && payload["expected_revision"] == .int(1), "告警表单保留完整定义且保存不启用未勾选规则")
    draft.target = "api_node"
    rejects("资源指标不能绑定无资源采样的业务节点") { _ = try draft.parameters(catalog: catalog) }
    draft.metric = .collectorError; draft.threshold = 1; draft.clearThreshold = 0
    _ = try draft.parameters(catalog: catalog)
    draft.metric = .queueWaiting; draft.target = "chat_service"; draft.threshold = 10; draft.clearThreshold = 2
    let queueParameters = try draft.parameters(catalog: catalog)
    expect(queueParameters["document"] != nil, "队列规则引用服务而非任意节点绑定")
    draft.metric = .diskFreeGib; draft.target = "head_node"; draft.threshold = 10; draft.clearThreshold = 20
    _ = try draft.parameters(catalog: catalog)
    draft.clearThreshold = 5
    rejects("剩余磁盘的恢复阈值必须高于触发阈值") { _ = try draft.parameters(catalog: catalog) }
    draft = try AlertRuleDraft(rule: rule, catalog: catalog); draft.forSeconds = 86401
    rejects("告警持续时间不能超过一天") { _ = try draft.parameters(catalog: catalog) }
    var future = alertRuleRaw(); future["future"] = .bool(true)
    let futureRule = try AlertRule(raw: future)
    rejects("未来规则字段可读但旧表单不能丢弃后覆盖") { _ = try AlertRuleDraft(rule: futureRule, catalog: catalog) }
    var document = rule.document; document["future"] = .string("new")
    rejects("未来规则正文也不能被旧表单丢弃") { _ = try AlertRuleDraft(rule: AlertRule(raw: alertRuleRaw(document: document)), catalog: catalog) }
    for threshold in [RPCValue.int(9_007_199_254_740_993), .number(9.3e18), .bool(true), .number(.infinity)] {
        var value = rule.document; value["threshold"] = threshold
        rejects("阈值不可静默取整或接受非数值") { _ = try AlertRuleDraft(rule: AlertRule(raw: alertRuleRaw(document: value)), catalog: catalog) }
    }
    let decimal = try AlertRuleDraft.parseThreshold("0.60")
    expect(decimal == 0.6, "阈值表单接受等价小数")
    rejects("文本阈值超过精度时拒绝") { _ = try AlertRuleDraft.parseThreshold("9007199254740993") }
    var invalidEnabled = rule.document; invalidEnabled["enabled"] = .string("false")
    rejects("启用状态未知不能被当作已停用") { _ = try AlertRule(raw: alertRuleRaw(document: invalidEnabled)) }
    rejects("最大修订的规则明确不可再编辑，不能夹取旧修订") { _ = try AlertRuleDraft(rule: AlertRule(raw: alertRuleRaw(revision: Int(Int32.max))), catalog: catalog) }

    func capabilities(_ role: String, identity: String = "uid:501", supports: Bool = true) throws -> ControllerCapabilities {
        var value: [String: RPCValue] = ["protocol_version": .int(1), "server_version": .string(supports ? "0.20.0":"0.17.0"), "identity": .string(identity), "role": .string(role), "author_modes": .bool(false), "execute_modes": .bool(false), "inspect": .bool(false)]
        if supports { value["alerts"] = .bool(true); value["alert_task_actions"] = .array(["alert_rule_save","alert_acknowledge","alert_silence"].map(RPCValue.string)) }
        return try RPCCodec.decode(JSONEncoder().encode(RPCValue.object(["version": .int(1),"id": .string("r"),"ok": .bool(true),"result": .object(value)])), requestID: "r")
    }
    let save = try OperationSubmission(action: .alertRuleSave, payload: payload, identity: "uid:501", controller: node(), now: Date(timeIntervalSince1970: 100))
    let admin = try capabilities("admin"), op = try capabilities("operator"), viewer = try capabilities("viewer"), old = try capabilities("admin", supports: false)
    expect(save.permitsSubmit(admin) && !save.permitsSubmit(op) && !save.permitsSubmit(viewer) && !save.permitsSubmit(old), "告警保存要求明确能力与admin，独立于模式权限")
    let changedIdentity = try capabilities("admin", identity: "uid:other")
    expect(!save.permitsSubmit(changedIdentity), "原身份变化不能提交告警")
    try save.validateCatalogRevision(1)
    try save.validateAlertRules([rule], catalogRevision: 1)
    rejects("告警编辑必须在重试时重新核对当前修订") { try save.validateAlertRules([AlertRule(raw: alertRuleRaw(revision: 2))], catalogRevision: 1) }
    rejects("当前规则列表身份重复不能用于提交") { try save.validateAlertRules([rule,rule], catalogRevision: 1) }
    rejects("原规则请求不自动绑定新目录") { try save.validateCatalogRevision(2) }
    let incident = try AlertIncident(raw: alertIncidentRaw())
    let ackPayload = try incident.parameters(action: .alertAcknowledge)
    let ack = try OperationSubmission(action: .alertAcknowledge, payload: ackPayload, identity: "uid:501", controller: node())
    try ack.validateAlertIncident(incident)
    rejects("告警管理重试不能跟随已变化的事件版本") { try ack.validateAlertIncident(AlertIncident(raw: alertIncidentRaw(version: 2))) }
    expect(ack.permitsSubmit(op) && ack.permitsWithdrawal(op) && !ack.permitsSubmit(viewer), "operator可确认或静默，但viewer不能写")
    let silencePayload = try incident.parameters(action: .alertSilence, seconds: 60)
    rejects("静默上限为24小时") { _ = try incident.parameters(action: .alertSilence, seconds: 86401) }
    var closed = incident.raw; closed["resolved_at"] = .int(120); closed["close_reason"] = .string("recovered")
    rejects("已关闭告警不能创建确认") { _ = try AlertIncident(raw: closed).parameters(action: .alertAcknowledge) }
    var wrongRef = incident.raw; wrongRef["rule_id"] = .string("other")
    rejects("告警事件必须指向其确切原规则修订") { _ = try AlertIncident(raw: wrongRef) }

    func report(_ action: ManagedOperation, _ before: RPCValue, _ after: RPCValue) -> [String: RPCValue] {
        ["alert": .object(["operation": .string(action.rawValue), "before": before, "after": after])]
    }
    let task = try alertTask(save)
    let saved = try AlertOperationOutcome(task: task, checkpoints: report(.alertRuleSave, .object(rule.raw), .object(alertRuleRaw(revision: 2))))
    expect(saved.rule?.revision == 2, "保存结果核对完整正文原CAS及新修订")
    var lastPayload = payload; lastPayload["expected_revision"] = .int(Int(Int32.max)-1)
    let lastSave = try OperationSubmission(action: .alertRuleSave, payload: lastPayload, identity: "uid:501", controller: node())
    let lastOutcome = try AlertOperationOutcome(task: alertTask(lastSave), checkpoints: report(.alertRuleSave, .object(alertRuleRaw(revision: Int(Int32.max)-1)), .object(alertRuleRaw(revision: Int(Int32.max)))))
    expect(lastOutcome.rule?.revision == Int(Int32.max), "最后合法修订结果仍可核验读取，不等于可再编辑")
    rejects("保存错目录结果不能清记录") {
        var after = alertRuleRaw(revision: 2); after["catalog_revision"] = .int(2)
        _ = try AlertOperationOutcome(task: task, checkpoints: report(.alertRuleSave, .object(rule.raw), .object(after)))
    }
    var acknowledged = incident.raw; acknowledged["version"] = .int(2); acknowledged["acknowledged_by"] = .string("uid:501"); acknowledged["acknowledged_at"] = .int(100)
    let ackTask = try alertTask(ack)
    let acknowledgedResult = try AlertOperationOutcome(task: ackTask, checkpoints: report(.alertAcknowledge, .object(incident.raw), .object(acknowledged)))
    expect(acknowledgedResult.incident?.version == 2, "确认结果核对原事件版本与认证身份")
    rejects("确认期间不能顺带改变规则或关闭事件") {
        var after = acknowledged; after["resolved_at"] = .int(100)
        _ = try AlertOperationOutcome(task: ackTask, checkpoints: report(.alertAcknowledge, .object(incident.raw), .object(after)))
    }
    rejects("错误确认身份不能清主记录") {
        var after = acknowledged; after["acknowledged_by"] = .string("other")
        _ = try AlertOperationOutcome(task: ackTask, checkpoints: report(.alertAcknowledge, .object(incident.raw), .object(after)))
    }
    let quiet = try OperationSubmission(action: .alertSilence, payload: silencePayload, identity: "uid:501", controller: node())
    var silenced = incident.raw; silenced["version"] = .int(2); silenced["silenced_until"] = .int(160)
    let quietTask = try alertTask(quiet)
    let quietResult = try AlertOperationOutcome(task: quietTask, checkpoints: report(.alertSilence, .object(incident.raw), .object(silenced)))
    expect(quietResult.incident?.silencedUntil == 160, "静默截止与任务服务端时间加持续秒数一致")
    rejects("错误静默截止不能当成功") {
        var after = silenced; after["silenced_until"] = .int(170)
        _ = try AlertOperationOutcome(task: quietTask, checkpoints: report(.alertSilence, .object(incident.raw), .object(after)))
    }
    let page = AlertIncidentPage(items: [incident], nextBefore: nil)
    try page.validate(limit: 100, before: nil, activeOnly: true)
    rejects("分页重复事件不允许追加") { try AlertIncidentPage(items: [incident, incident], nextBefore: 1).validate(limit: 100, before: nil, activeOnly: false) }
    rejects("分页游标必须严格向更早序号推进") { try AlertIncidentPage(items: [incident], nextBefore: 2).validate(limit: 100, before: 1, activeOnly: false) }
    func events(_ sequence: [Int], next: Int, incidentID: String = "incident_one") throws -> AlertEventPage {
        let items = sequence.map { RPCValue.object(["seq": .int($0), "rule_id": .string("pressure_rule"), "incident_id": .string(incidentID), "kind": .string("firing"), "at": .int(100), "actor": .null, "payload": .object(["value":.int(95)])]) }
        return try RPCCodec.decode(JSONEncoder().encode(RPCValue.object(["version":.int(1),"id":.string("r"),"ok":.bool(true),"result":.object(["items":.array(items),"next_after":.int(next)])])), requestID:"r")
    }
    try events([1,2], next: 2).validate(after: 0, incidentId: "incident_one")
    rejects("事件乱序不允许追加") { try events([2,1], next: 1).validate(after: 0, incidentId: "incident_one") }
    rejects("其他告警事件不能混入详情") { try events([1], next: 1, incidentID:"other").validate(after: 0, incidentId: "incident_one") }
    rejects("事件结束游标不可凭空推进") { try events([], next: 9).validate(after: 0, incidentId: "incident_one") }

    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-alert-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    try SubmissionJournal(directory: directory).saveOperation(quiet)
    let recovered = try SubmissionJournal(directory: directory).loadPending()
    expect(recovered == .operation(quiet), "告警管理写入使用同一私有主记录并可完整重开")
}
