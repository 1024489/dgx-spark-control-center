import Foundation
import CryptoKit
import SparkCore

private func historyDigest(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }

@MainActor
func liveModeHistoryChecks(configurationURL: URL) async throws {
    let original = try Data(contentsOf: configurationURL), config = try ConnectionConfig.decode(original)
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { throw ValidationError("请使用原登记协调连接") }
    let client = ManagementClient(node: node)
    let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys]
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let beforeTasks: RPCValue = try await client.call("tasks.list")
    let beforeModes: RPCValue = try await client.call("modes.list")
    let modes = try decoder.decode([ModeRevision].self, from: encoder.encode(beforeModes))
    guard !modes.isEmpty else { throw ValidationError("没有真实模式，不能计为历史读取验收") }
    var observed: [[String: Any]] = []
    for mode in modes {
        let latest: ModeRevision = try await client.call("modes.get", ModeHistory.request(mode: mode, revision: mode.revision))
        try ModeHistory.validateResponse(mode: mode, revision: mode.revision, response: latest)
        guard try ModeHistory.changes(current: mode, selected: latest).isEmpty else { throw ValidationError("模式列表与最新修订读取不一致") }
        for revision in Set([1, mode.revision]).sorted() {
            let selected: ModeRevision = try await client.call("modes.get", ModeHistory.request(mode: mode, revision: revision))
            try ModeHistory.validateResponse(mode: mode, revision: revision, response: selected)
            let changes = try ModeHistory.changes(current: latest, selected: selected)
            observed.append(["mode_id": mode.id, "latest_revision": latest.revision, "selected_revision": selected.revision,
                "name": selected.name, "scope": selected.scope, "desired": selected.desired,
                "catalog_revision": selected.catalogRevision.map { $0 as Any } ?? NSNull(), "change_ids": changes.map(\.id)])
        }
    }
    let afterModes: RPCValue = try await client.call("modes.list")
    let afterTasks: RPCValue = try await client.call("tasks.list")
    guard beforeModes == afterModes, beforeTasks == afterTasks, try Data(contentsOf: configurationURL) == original else { throw ValidationError("历史验收前后模式、任务或原连接变化") }
    let receipt: [String: Any] = ["version": 1, "mode_count": modes.count, "reads": observed,
        "configuration_sha256": historyDigest(original), "modes_sha256": historyDigest(try encoder.encode(beforeModes)),
        "tasks_sha256": historyDigest(try encoder.encode(beforeTasks)), "modes_unchanged": true, "tasks_unchanged": true,
        "configuration_unchanged": true, "mutating_rpc_calls": 0, "model_requests": false]
    let destination = configurationURL.deletingLastPathComponent().appendingPathComponent("native-mode-history-"+UUID().uuidString+".local.json")
    try JSONSerialization.data(withJSONObject: receipt, options: [.prettyPrinted,.sortedKeys]).write(to: destination, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: destination.path)
    print("模式历史只读实连通过：\(modes.count)模式、\(observed.count)个首版/最新版读取；模式、任务、原配置未变。证据："+destination.lastPathComponent)
}

func modeHistoryFixtureChecks(repositoryURL: URL, pythonURL: URL) throws {
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-mode-history-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    // 固定隔离数据库和合成采样；不读正式连接、不创建Fleet采集或设备操作。
    let program = #"""
import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1]); sys.path.insert(0,str(Path(sys.argv[1])/'tests'))
from controller.rpc import RPCService,Principal
from core.registry import build_catalog
from test_registry import document,samples
root=Path(sys.argv[2]); phase=sys.argv[3]
service=RPCService(root,snapshot=lambda:build_catalog(service.registry.get(),samples()))
admin=Principal('fixture-admin','admin'); viewer=Principal('fixture-viewer','viewer')
def call(method,params=None,principal=admin):
    return service.handle({'version':1,'id':'fixture','method':method,'params':params or {}},principal)
if phase=='setup':
    service.registry.save(document(),0)
    first_doc={'name':'历史配置一','description':'隔离修订','scope':['n1','n2'],'desired':{'chat1':'running','pair':'stopped'}}
    first=call('modes.save',{'document':first_doc,'catalog_revision':1}); assert first['ok'],first
    item=first['result']
    second_doc=dict(first_doc,name='当前配置二',desired={'chat1':'stopped','pair':'running'})
    second=call('modes.save',{'document':second_doc,'mode_id':item['id'],'expected_revision':1,'catalog_revision':1}); assert second['ok'],second
    print(json.dumps({'source':item,'current':second['result'],'catalog':service.snapshot()},ensure_ascii=False))
elif phase=='restore':
    params=json.load(sys.stdin); mode_id=params['mode_id']
    first=call('modes.get',{'mode_id':mode_id,'revision':1})['result']
    second=call('modes.get',{'mode_id':mode_id,'revision':2})['result']
    assert params['expected_revision']==2 and params['catalog_revision']==1
    denied=call('modes.save',params,viewer)
    assert not denied['ok'] and denied['error']['code']=='forbidden',denied
    saved=call('modes.save',params); assert saved['ok'],saved
    restored=saved['result']; assert restored['id']==mode_id and restored['revision']==3
    assert all(restored[key]==first[key] for key in ('name','description','scope','desired'))
    assert call('modes.get',{'mode_id':mode_id,'revision':1})['result']==first
    assert call('modes.get',{'mode_id':mode_id,'revision':2})['result']==second
    stale=call('modes.save',params)
    assert not stale['ok'] and '修订冲突' in stale['error']['message'],stale
    assert call('modes.get',{'mode_id':mode_id,'revision':3},viewer)['result']==restored
    observer=RPCService(root,read_only=True,snapshot=service.snapshot)
    current_params=dict(params,expected_revision=3)
    denied=observer.handle({'version':1,'id':'fixture','method':'modes.save','params':current_params},admin)
    assert not denied['ok'] and denied['error']['code']=='forbidden',denied
    service.modes.reference(mode_id,1,'schedule','fixture-reference')
    referenced=call('modes.delete',{'mode_id':mode_id})
    assert not referenced['ok'] and '引用' in referenced['error']['message'],referenced
    assert call('modes.archive',{'mode_id':mode_id})['ok']
    assert call('modes.list')['result']==[]
    assert call('modes.get',{'mode_id':mode_id,'revision':1})['result']==first
    assert call('modes.get',{'mode_id':mode_id,'revision':3})['result']==restored
    assert call('tasks.list')['result']==[]
    print(json.dumps({'restored_revision':3,'old_revisions_unchanged':True,'stale_replay_rejected':True,'viewer_and_observer_write_rejected':True,'reference_delete_rejected':True,'archive_preserves_history':True,'device_operations':0}))
else: raise ValueError('未知隔离阶段')
"""#
    func exchange(_ phase: String, input: Data = Data()) throws -> Data {
        let process = Process(), output = Pipe(), errors = Pipe(), incoming = Pipe()
        process.executableURL = pythonURL; process.arguments = ["-I","-c",program,repositoryURL.path,directory.path,phase]
        process.standardOutput = output; process.standardError = errors; process.standardInput = incoming
        try process.run()
        try incoming.fileHandleForWriting.write(contentsOf: input); try incoming.fileHandleForWriting.close()
        let data = output.fileHandleForReading.readDataToEndOfFile()
        let error = errors.fileHandleForReading.readDataToEndOfFile(); process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw ValidationError("隔离后端验收未完成："+String(decoding: error, as: UTF8.self)) }
        return data
    }
    struct Setup: Decodable { let source: ModeRevision; let current: ModeRevision; let catalog: ServiceCatalog }
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let fixture = try decoder.decode(Setup.self, from: exchange("setup"))
    let differences = try ModeHistory.changes(current: fixture.current, selected: fixture.source)
    guard Set(differences.map(\.id)) == Set(["name","service:chat1","service:pair"]) else { throw ValidationError("实际后端修订差异与原生比较不一致") }
    let prepared = try ModeDraft(restoring: fixture.source, current: fixture.current, catalog: fixture.catalog)
    let edited = prepared.updating(name: prepared.name, description: prepared.description, scope: prepared.scope, desired: prepared.desired)
    let payload = try edited.parameters(editing: fixture.current, catalog: fixture.catalog)
    let result = try exchange("restore", input: JSONEncoder().encode(payload))
    guard let summary = try JSONSerialization.jsonObject(with: result) as? [String: Any], summary["restored_revision"] as? Int == 3 else { throw ValidationError("隔离后端缺少恢复完成结果") }
    print("原生→隔离后端恢复通过：修订3、旧1/2保留、并发重放拒绝、只读权限和引用删除保护、归档后历史可读；设备操作0。")
}
