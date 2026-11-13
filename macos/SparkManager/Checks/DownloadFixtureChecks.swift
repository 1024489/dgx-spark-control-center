import Foundation
import SparkCore

func downloadFixtureChecks(directory: URL, repository: URL, python: URL, phase: String) throws {
    let marker = directory.appendingPathComponent("download-journey.json"), backend = directory.appendingPathComponent("controller")
    if phase == "prepare" {
        guard !FileManager.default.fileExists(atPath: directory.path) else { throw ValidationError("下载联调必须使用新隔离目录") }
        try FileManager.default.createDirectory(at: backend, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    } else { guard FileManager.default.fileExists(atPath: marker.path), FileManager.default.fileExists(atPath: backend.appendingPathComponent("control.sqlite").path) else { throw ValidationError("原下载联调证据缺失，不创建替代状态") } }
    let program = #"""
import sys,json,time,hashlib,copy
from pathlib import Path
sys.path[:0]=[sys.argv[1],str(Path(sys.argv[1])/'tests')]
from controller.rpc import RPCService,Principal
from core.registry import RegistryStore
from test_download_tasks import DownloadTaskTests
root=Path(sys.argv[2]);service=RPCService(root);service.role_lookup=lambda actor:'admin' if actor=='native-download-fixture' else None
registry=RegistryStore(root/'control.sqlite')
if registry.get() is None:registry.save(dict(version=1,nodes={'worker':dict(label='合成下载节点',role='spark',reserved_memory_gib=4)},services={}),0)
manifest=dict(schema_version=1,source_revision='a'*40,files=[dict(path='model.bin',url='https://models.example.org/file',size=8,sha256=hashlib.sha256(b'abcdefgh').hexdigest())])
fake=DownloadTaskTests();fake.store=service.download_store;fake.manifest=manifest;fake.now=time.time()
state=root/'fixture-node.json'
def phase():return json.loads(state.read_text()) if state.exists() else 'empty'
class Transport:
 topology=dict(generation='owner-one',roles=dict(head='head',worker='worker',business='business'))
 def ready(self):return True
 def catalog(self,node,write=False):return dict(node_id=node,generation='owner-one',expected_boot='11111111-2222-3333-4444-555555555555',policy_sha256='b'*64,component_digest='c'*64,transport_pin='d'*64,roots={'weights':dict(path='/private/native-download-fixture',identity=dict(device=1,inode=2))},allowed_hosts=['models.example.org'],reserve_bytes=1024**3,enabled=True)
 def exchange(self,node,request,spec,**kwargs):
  method=request['method'];tid=request['params']['task_id']
  if method=='download.run':state.write_text(json.dumps('paused'))
  if method=='download.resume':
   assert request['params']['expected_report_revision']==3
   state.write_text(json.dumps('succeeded'))
  if method=='download.verify':return dict(ok=True,result=fake.verification(tid))
  return dict(ok=True,result=fake.report(tid,'succeeded' if phase()=='succeeded' else 'paused'))
service.download_transport=Transport();request=json.load(sys.stdin)
if request['method']=='fixture.run':
 service.downloads.run(request['params']['task_id'],poll_interval=.01);response=dict(version=1,id=request['id'],ok=True,result=service.tasks.get(request['params']['task_id']))
else:response=service.handle(request,Principal('native-download-fixture','admin'))
print(json.dumps(response,ensure_ascii=False))
"""#
    func call<T: Decodable>(_ method: String, _ params: [String: RPCValue] = [:]) throws -> T {
        let id = UUID().uuidString, process = Process(), input = Pipe(), output = Pipe(), errors = Pipe()
        process.executableURL = python; process.arguments = ["-I", "-B", "-c", program, repository.path, backend.path]
        process.standardInput = input; process.standardOutput = output; process.standardError = errors; try process.run()
        try input.fileHandleForWriting.write(contentsOf: RPCCodec.request(id: id, method: method, params: params)); try input.fileHandleForWriting.close()
        let data = output.fileHandleForReading.readDataToEndOfFile(); process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw ValidationError("下载协议替身失败："+String(decoding: errors.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)) }
        return try RPCCodec.decode(data, requestID: id)
    }
    let journal = SubmissionJournal(directory: directory), caps: ControllerCapabilities = try call("system.capabilities")
    guard caps.identity == "native-download-fixture", caps.allowsDownloadRead else { throw ValidationError("下载隔离身份或能力不符") }
    let controller = NodeConnection(id: "fixture", label: "隔离协调", host: "192.0.2.99", user: "spark")
    var record = phase == "prepare" ? [:] : try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: marker))
    if phase == "prepare" {
        let fixture = try JSONDecoder().decode([String: RPCValue].self, from: Data(downloadFixtureJSON.utf8))
        guard case let .object(savedPlan)? = fixture["plan"], let manifest = savedPlan["manifest"] else { throw ValidationError("原清单夹具缺失") }
        let started = Date(), plan: ModelDownloadPlan = try call("downloads.preview", ["node_id": .string("worker"), "root_id": .string("weights"), "manifest": manifest])
        let operation = try OperationSubmission(download: plan, identity: caps.identity, controller: controller, receivedAt: started)
        guard operation.permitsSubmit(caps) else { throw ValidationError("下载未启用") }; try journal.saveOperation(operation)
        let accepted: ManagedTask = try call("tasks.submit", operation.parameters); try operation.validateAccepted(accepted, identity: caps.identity)
        let paused: ManagedTask = try call("fixture.run", ["task_id": .string(accepted.id)])
        guard paused.status == "paused", try journal.loadPending() == .operation(operation) else { throw ValidationError("原下载或丢回执journal未保留") }
        record = ["download_task_id": .string(accepted.id), "download_key": .string(operation.key), "phase": .string("prepared")]
    } else {
        guard record["phase"] == .string(phase == "resume" ? "prepared" : "resume-accepted") else { throw ValidationError("下载联调阶段不符，保留原主记录") }
        guard let pending = try journal.loadPending(), case let .operation(original) = pending else { throw ValidationError("跨进程原主提交记录缺失") }
        let found: TaskLookup = try call("tasks.find", ["key": .string(original.key)]); guard let task = found.task else { throw ValidationError("原键找不到任务") }
        try original.validateAccepted(task, identity: caps.identity)
        guard case let .string(taskID)? = record["download_task_id"] else { throw ValidationError("原下载编号缺失") }
        if phase == "resume" {
            guard original.action == .downloadModel, .string(original.key) == record["download_key"], task.id == taskID else { throw ValidationError("重开替换了原下载") }
            let checkpoints: [String: RPCValue] = try call("tasks.result", ["task_id": .string(taskID)])
            let progress = try ModelDownloadProgress(task: task, checkpoints: checkpoints); guard progress.committedBytes == 4, !progress.assetRegistered else { throw ValidationError("暂停进度不符") }
            let started = Date(), plan: ModelDownloadResumePlan = try call("downloads.resume.preview", ["task_id": .string(taskID)])
            let operation = try OperationSubmission(resume: plan, task: task, identity: caps.identity, controller: controller, receivedAt: started)
            try journal.clearPending(pending); try journal.saveOperation(operation); let control: ManagedTask = try call("tasks.submit", operation.parameters); try operation.validateAccepted(control, identity: caps.identity)
            record["resume_key"] = .string(operation.key); record["resume_control_id"] = .string(control.id); record["phase"] = .string("resume-accepted")
        } else {
            guard phase == "recover", original.action == .resumeDownload, original.payload["task_id"] == .string(taskID), record["resume_key"] == .string(original.key), record["resume_control_id"] == .string(task.id) else { throw ValidationError("原续传控制申请被替换") }
            let replay: ManagedTask = try call("tasks.submit", original.parameters); guard replay.id == task.id else { throw ValidationError("续传重试新建控制任务") }
            let completed: ManagedTask = try call("fixture.run", ["task_id": .string(taskID)]), values: [String: RPCValue] = try call("tasks.result", ["task_id": .string(taskID)])
            let progress = try ModelDownloadProgress(task: completed, checkpoints: values)
            guard progress.assetRegistered, completed.id == taskID, try journal.loadPending() == pending else { throw ValidationError("原下载成功或journal收尾不符") }
            try journal.clearPending(pending)
            record["phase"] = .string("recovered"); record["asset_id"] = .string(taskID)
        }
    }
    try JSONEncoder().encode(record).write(to: marker, options: .atomic); try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: marker.path)
    print("原生下载跨进程协议联调通过："+phase+"；Node传输和核验为隔离替身，无SSH或真实下载。")
}
