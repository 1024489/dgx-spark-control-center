import Foundation
import CryptoKit
import SparkCore

@MainActor
func alertsReadOnlyChecks(configurationURL: URL) async throws {
    let original = try Data(contentsOf: configurationURL), config = try ConnectionConfig.decode(original)
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { throw ValidationError("缺少原协调节点") }
    let client = ManagementClient(node: node)
    let before: RPCValue = try await client.call("tasks.list")
    let capabilities: ControllerCapabilities = try await client.call("system.capabilities")
    guard capabilities.serverVersion == "0.17.0", capabilities.alerts != true,
          ![ManagedOperation.alertRuleSave, .alertAcknowledge, .alertSilence].contains(where: { capabilities.allowsAlertOperation($0) }) else { throw ValidationError("正式告警能力已变化，停止旧版本门禁验收") }
    let after: RPCValue = try await client.call("tasks.list")
    guard before == after, try Data(contentsOf: configurationURL) == original else { throw ValidationError("只读前后原任务或连接变化") }
    let receipt: [String: Any] = ["version":1,"server_version":capabilities.serverVersion,"alerts_not_provided":true,"write_actions_gated":true,"tasks_unchanged":true,"mutating_rpc_calls":0,
        "configuration_sha256":SHA256.hash(data:original).map { String(format:"%02x",$0) }.joined()]
    let path = configurationURL.deletingLastPathComponent().appendingPathComponent("native-alerts-readonly-"+UUID().uuidString+".local.json")
    try JSONSerialization.data(withJSONObject:receipt,options:[.prettyPrinted,.sortedKeys]).write(to:path,options:.atomic)
    try FileManager.default.setAttributes([.posixPermissions:0o600],ofItemAtPath:path.path)
    print("正式旧服务告警能力门禁只读通过，未请求告警数据或发出写操作。证据："+path.lastPathComponent)
}

func alertFixtureChecks(directory: URL, repository: URL, python: URL, preparing: Bool) throws {
    let backend = directory.appendingPathComponent("backend"), journalDirectory = directory.appendingPathComponent("journal")
    if preparing {
        guard !FileManager.default.fileExists(atPath:directory.path) else { throw ValidationError("验收目录已存在，不能覆盖") }
        try FileManager.default.createDirectory(at:journalDirectory,withIntermediateDirectories:true,attributes:[.posixPermissions:0o700])
        try FileManager.default.setAttributes([.posixPermissions:0o700],ofItemAtPath:directory.path)
    } else { guard FileManager.default.fileExists(atPath:directory.appendingPathComponent("prepared.local.json").path), FileManager.default.fileExists(atPath:backend.appendingPathComponent("control.sqlite").path) else { throw ValidationError("没有原验收或原数据库，不重建替代恢复") } }
    let journal = SubmissionJournal(directory:journalDirectory)
    // 本机子进程调用真实候选RPC；fixture.evaluate仅存在于该合成验收程序。
    let program = #"""
import sys,json,time
from pathlib import Path
sys.path.insert(0,sys.argv[1]);sys.path.insert(0,str(Path(sys.argv[1])/'tests'))
from controller.rpc import RPCService,Principal
from core.registry import build_catalog
from test_alerts import registry,samples
service=RPCService(Path(sys.argv[2]))
if service.registry.get() is None:
    document=registry();document.pop('revision');service.registry.save(document,0)
service.snapshot=lambda:build_catalog(service.registry.get(),samples(time.time()))
request=json.load(sys.stdin)
if request['method']=='fixture.evaluate':
    at=request['params']['at'];data=samples(at)
    if request['params'].get('healthy'):data=samples(at,memory={'total':100,'available':50})
    service.alerts.evaluate(service.registry.get(),data,now=at)
    result={'version':1,'id':request['id'],'ok':True,'result':{'evaluated':True}}
else:result=service.handle(request,Principal('alert-fixture','admin'))
print(json.dumps(result,ensure_ascii=False))
"""#
    func call<T:Decodable>(_ method:String,_ params:[String:RPCValue]=[:]) throws -> T {
        let id=UUID().uuidString, process=Process(), input=Pipe(), output=Pipe(), errors=Pipe()
        process.executableURL=python;process.arguments=["-I","-B","-c",program,repository.path,backend.path]
        process.standardInput=input;process.standardOutput=output;process.standardError=errors;try process.run()
        try input.fileHandleForWriting.write(contentsOf:RPCCodec.request(id:id,method:method,params:params));try input.fileHandleForWriting.close()
        let response=output.fileHandleForReading.readDataToEndOfFile(), failure=errors.fileHandleForReading.readDataToEndOfFile();process.waitUntilExit()
        guard process.terminationStatus==0 else { throw ValidationError("告警隔离进程失败："+String(decoding:failure,as:UTF8.self)) }
        return try RPCCodec.decode(response,requestID:id)
    }
    func record(_ name:String,_ value:[String:Any]) throws {
        let path=directory.appendingPathComponent(name)
        try JSONSerialization.data(withJSONObject:value,options:[.prettyPrinted,.sortedKeys]).write(to:path,options:.atomic)
        try FileManager.default.setAttributes([.posixPermissions:0o600],ofItemAtPath:path.path)
    }
    let capabilities:ControllerCapabilities=try call("system.capabilities")
    guard capabilities.serverVersion=="0.20.0",capabilities.allowsAlertOperation(.alertRuleSave) else { throw ValidationError("候选未提供告警管理能力") }
    let catalog:ServiceCatalog=try call("catalog.get")
    if preparing {
        var draft=try AlertRuleDraft(catalog:catalog,ruleId:"native_rule")
        draft.name="原生告警联调";draft.target="n";draft.forSeconds=10;draft.recoverSeconds=10;draft.isEnabled=true
        let operation=try OperationSubmission(action:.alertRuleSave,payload:draft.parameters(catalog:catalog),identity:capabilities.identity,
            controller:NodeConnection(id:"alert-fixture",label:"隔离告警协调",host:"192.0.2.1",user:"spark"))
        try journal.saveOperation(operation);try journal.confirmPendingDurable(.operation(operation))
        let task:ManagedTask=try call("tasks.submit",operation.parameters)
        try record("prepared.local.json",["key":operation.key,"task_id":task.id,"pid":ProcessInfo.processInfo.processIdentifier,"response_suppressed":true])
        print("告警首进程完成，原请求及已受理结果尚未在客户端确认，journal保留。")
        return
    }
    guard case .operation(let original)=try journal.loadPending(),original.action == .alertRuleSave else { throw ValidationError("缺少原告警主记录") }
    let prior=try JSONSerialization.jsonObject(with:Data(contentsOf:directory.appendingPathComponent("prepared.local.json"))) as? [String:Any]
    guard prior?["key"] as? String==original.key,let firstPID=prior?["pid"] as? Int,firstPID != Int(ProcessInfo.processInfo.processIdentifier) else { throw ValidationError("原请求或两个独立进程不一致") }
    func verified(_ operation:OperationSubmission,_ task:ManagedTask) throws -> AlertOperationOutcome {
        try operation.validateAccepted(task,identity:capabilities.identity)
        let values:[String:RPCValue]=try call("tasks.result",["task_id":.string(task.id)])
        return try AlertOperationOutcome(task:task,checkpoints:values)
    }
    let found:TaskLookup=try call("tasks.find",["key":.string(original.key)])
    guard let first=found.task, first.id == prior?["task_id"] as? String else { throw ValidationError("原任务编号缺失或不一致，保留原journal") }
    let initial=try verified(original,first);try journal.clearPending(.operation(original))
    let replay:ManagedTask=try call("tasks.submit",original.parameters)
    guard first.id==replay.id,let savedRule=initial.rule else { throw ValidationError("同键重放产生了不同告警任务") }
    func perform(_ action:ManagedOperation,_ payload:[String:RPCValue]) throws -> AlertOperationOutcome {
        let operation=try OperationSubmission(action:action,payload:payload,identity:capabilities.identity,controller:original.controller)
        if action == .alertRuleSave { let current:[AlertRule]=try call("alerts.rules");try operation.validateAlertRules(current,catalogRevision:catalog.registryRevision) }
        else { let current:AlertIncident=try call("alerts.get",payload.filter { $0.key=="incident_id" });try operation.validateAlertIncident(current) }
        try journal.saveOperation(operation);try journal.confirmPendingDurable(.operation(operation))
        let task:ManagedTask=try call("tasks.submit",operation.parameters)
        let outcome=try verified(operation,task);try journal.clearPending(.operation(operation));return outcome
    }
    for at in [100,110] { let _:RPCValue=try call("fixture.evaluate",["at":.int(at)]) }
    let active:AlertIncidentPage=try call("alerts.list",["active_only":.bool(true),"limit":.int(100)])
    try active.validate(limit:100,before:nil,activeOnly:true)
    guard active.items.count==1 else { throw ValidationError("合成持续压力未生成唯一告警") }
    let incident=active.items[0]
    let ack=try perform(.alertAcknowledge,incident.parameters(action:.alertAcknowledge))
    guard let acknowledged=ack.incident,acknowledged.acknowledgedBy==capabilities.identity else { throw ValidationError("原告警确认未核验") }
    let quiet=try perform(.alertSilence,acknowledged.parameters(action:.alertSilence,seconds:60))
    guard let silenced=quiet.incident,silenced.silencedUntil != nil else { throw ValidationError("原静默结果未核验") }
    let unquiet=try perform(.alertSilence,silenced.parameters(action:.alertSilence,seconds:0))
    guard unquiet.incident?.silencedUntil==nil else { throw ValidationError("静默未解除") }
    for at in [120,130] { let _:RPCValue=try call("fixture.evaluate",["at":.int(at),"healthy":.bool(true)]) }
    let resolved:AlertIncident=try call("alerts.get",["incident_id":.string(incident.id)])
    guard resolved.closeReason=="recovered",resolved.version==5 else { throw ValidationError("恢复没有保留原告警及完整版本") }
    var offset=0, eventCount=0
    while true {
        let page:AlertEventPage=try call("alerts.events",["incident_id":.string(incident.id),"after":.int(offset),"limit":.int(2)])
        try page.validate(after:offset,incidentId:incident.id,limit:2);eventCount += page.items.count;offset=page.nextAfter
        if page.items.count<2 { break }
    }
    var disabled=try AlertRuleDraft(rule:savedRule,catalog:catalog);disabled.name="原生告警已停用";disabled.isEnabled=false
    let edited=try perform(.alertRuleSave,disabled.parameters(catalog:catalog))
    guard edited.rule?.revision==2 else { throw ValidationError("规则新修订未保留") }
    let oldRule:RPCValue = .object(savedRule.raw)
    var stalePayload=original.payload;stalePayload["expected_revision"] = .int(1)
    let stale=try OperationSubmission(action:.alertRuleSave,payload:stalePayload,identity:capabilities.identity,controller:original.controller)
    try journal.saveOperation(stale);try journal.confirmPendingDurable(.operation(stale))
    do { let _:ManagedTask=try call("tasks.submit",stale.parameters);throw ValidationError("旧修订意外保存") }
    catch { guard error.localizedDescription.contains("修订冲突") else { throw error } }
    let withdrawal:SubmissionWithdrawal=try call("tasks.withdraw",stale.parameters)
    guard withdrawal.withdrawn,withdrawal.task==nil else { throw ValidationError("原未受理请求未撤销") }
    try journal.clearPending(.operation(stale))
    do { let _:ManagedTask=try call("tasks.submit",stale.parameters);throw ValidationError("迟到已撤销请求意外保存") }
    catch { guard error.localizedDescription.contains("已撤销") else { throw error } }
    let tasks:[ManagedTask]=try call("tasks.list"),rules:[AlertRule]=try call("alerts.rules")
    guard tasks.count==5,rules.count==1,rules[0].revision==2,eventCount==5,try journal.loadPending()==nil else { throw ValidationError("告警最终任务、事件或主记录不一致") }
    let expectedRule=String(decoding:try JSONEncoder().encode(oldRule),as:UTF8.self)
    try record("result.local.json",["version":1,"first_pid":firstPID,"second_pid":ProcessInfo.processInfo.processIdentifier,"first_key":original.key,"first_task":first.id,
        "incident_id":incident.id,"incident_version":resolved.version,"rule_revision":2,"task_count":tasks.count,"incident_event_count":eventCount,
        "stale_key":stale.key,"old_rule_json":expectedRule,"journal_empty":true,"same_task_replay":true,"device_operations":0])
    print("告警第二进程恢复通过：同键原任务、确认/静默/解除/恢复、规则修订与过期CAS撤销；五任务，journal为空，设备操作0。")
}
