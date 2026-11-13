import Foundation
import SparkCore
import Darwin

func systemSnapshotChecks() async throws {
    let path = URL(fileURLWithPath: #filePath).deletingLastPathComponent().appendingPathComponent("Fixtures/system-snapshot-v2.json")
    let fixture = try JSONDecoder().decode([String: RPCValue].self, from: Data(contentsOf: path))
    guard case let .object(a)? = fixture["before"], case let .object(b)? = fixture["after"], case let .object(c)? = fixture["unstable"] else { fatalError("缺少Python快照夹具") }
    let before = try SystemVersionSnapshot(raw: a), after = try SystemVersionSnapshot(raw: b), unstable = try SystemVersionSnapshot(raw: c)
    expect(before.nodeID == "head" && before.registryRevision == 1 && before.inventory.complete, "Python实际快照v2可在Swift严格校验摘要")
    expect(before.inventory.value("product_name")?.contains("测试机") == true, "跨语言Unicode及斜线原样保留")
    let roundtrip = try SystemVersionSnapshot(data: before.encoded())
    expect(roundtrip.sha256 == before.sha256, "JSON整数浮点往返保持原摘要")
    expect(after.inventory.value("bios_version") == nil && after.inventory.issues["bios_version"] == "unavailable", "未知BIOS不回填零或空字符串")
    let diff = try before.compared(to: after)
    expect(diff.fields.first(where: { $0.id == "kernel_release" })?.status == "changed", "内核变化来自两份记录")
    expect(diff.fields.first(where: { $0.id == "bios_version" })?.status == "unknown" && !diff.complete, "任何一侧未知不能判作相等")
    expect(diff.bootChanged && diff.registryChanged && !diff.powerConfirmed && !diff.businessVerified, "boot与目录变化不作为供电或业务成功")
    rejects("采集期间boot漂移不能进行比较") { _ = try before.compared(to: unstable) }
    rejects("不能颠倒快照先后") { _ = try after.compared(to: before) }
    rejects("不能把同一快照当作后快照") { _ = try before.compared(to: before) }
    expect(before.isFresh(at: Date(timeIntervalSince1970: 102)), "新鲜来源可展示当前读数")
    expect(!before.isFresh(at: Date(timeIntervalSince1970: 163)) && !before.isFresh(at: Date(timeIntervalSince1970: 90)), "过期或未来来源不当当前状态")
    for (key,value) in [("schema_version",RPCValue.int(1)),("node_id",.string("head\n")),("registry_revision",.bool(true)),("sha256",.string(String(repeating:"0",count:64))),("private",.string("never"))] {
        var bad=a;bad[key]=value
        rejects("快照拒绝损坏或不支持字段："+key) { _ = try SystemVersionSnapshot(raw:bad) }
    }
    if case let .object(original)? = a["inventory"] {
        for (key,value) in [("scope",RPCValue.string("whole_system")),("complete",.bool(false)),("boot_consistent",.null),("sources",.object([:])),("issues",.object(["os_id":.string("unavailable")])),("limitations",.array([])),("completed_at",.int(99))] {
            var inventory=original;inventory[key]=value;var bad=a;bad["inventory"] = .object(inventory)
            rejects("拒绝不一致的系统报告："+key) { _ = try SystemVersionSnapshot(raw:bad) }
        }
    }
    rejects("快照读取字节有界") { _ = try SystemVersionSnapshot(data:Data(repeating:32,count:SystemSnapshotArchive.maximumBytes+1)) }
    rejects("损坏JSON不能作为基线") { _ = try SystemVersionSnapshot(data:Data("{".utf8)) }
    let node = NodeConnection(id:"manager",label:"本地标签",host:"192.0.2.1",user:"spark")
    let archive = try SystemSnapshotArchive(snapshot:before,controller:node,identity:"uid:501")
    let archiveData = try archive.encoded(), loaded = try SystemSnapshotArchive(data:archiveData)
    try loaded.validateScope(controller:node,identity:"uid:501")
    expect(loaded.snapshot.sha256 == before.sha256, "本机基线归档保留源快照摘要")
    let text = String(decoding:archiveData,as:UTF8.self)
    for secret in ["192.0.2.1","uid:501","本地标签"] { expect(!text.contains(secret),"归档仅存连接摘要不含原来源参数："+secret) }
    rejects("身份变化不能套用本地基线") { try loaded.validateScope(controller:node,identity:"uid:502") }
    var other=node;other.host="192.0.2.2"
    rejects("连接变化不能套用本地基线") { try loaded.validateScope(controller:other,identity:"uid:501") }
    let directoryDecoder=JSONDecoder();directoryDecoder.keyDecodingStrategy = .convertFromSnakeCase
    let directory:ServiceCatalog = try directoryDecoder.decode(ServiceCatalog.self,from:Data(#"{"nodes":{"head":{"label":"Spark测试","role":"spark","online":true},"guard":{"label":"保护节点","role":"guard","online":true}},"services":{},"registry_revision":1}"#.utf8))
    func caps(_ extra:[String:RPCValue]) throws -> ControllerCapabilities {
        var raw:[String:RPCValue]=["protocol_version":.int(1),"server_version":.string("0.29.0"),"identity":.string("uid:501"),"role":.string("viewer"),"author_modes":.bool(false),"execute_modes":.bool(false),"inspect":.bool(false)]
        raw.merge(extra){_,new in new};let decoder=JSONDecoder();decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(ControllerCapabilities.self,from:JSONEncoder().encode(raw))
    }
    let capabilities=try caps(["system_snapshots":.bool(true),"system_snapshot_versions":.array([.int(2)])])
    expect(capabilities.allowsSystemSnapshotRead,"已授权viewer可读取版本")
    let legacy=try caps(["system_snapshots":.bool(true)])
    expect(!legacy.allowsSystemSnapshotRead,"旧摘要协议没有明确v2时不读取")
    rejects("缺能力不发送新方法") { _ = try SystemSnapshotRequest(nodeID:"head",catalog:directory,capabilities:legacy) }
    rejects("guard不能作为系统采集设备") { _ = try SystemSnapshotRequest(nodeID:"guard",catalog:directory,capabilities:capabilities) }
    let request=try SystemSnapshotRequest(nodeID:"head",catalog:directory,capabilities:capabilities)
    expect(request.parameters == ["node_id":.string("head"),"registry_revision":.int(1)],"只发送登记ID和修订，不发送路径或命令")
    let raw:[String:RPCValue]=["schema_version":.int(1),"node_id":.string("head"),"registry_revision":.int(1),"status":.string("available"),"snapshot":.object(a)]
    let report=try SystemSnapshotReport(raw:raw)
    try request.validate(report,now:Date(timeIntervalSince1970:102))
    var unknown=raw;unknown["status"] = .string("unavailable");unknown["snapshot"] = .null
    let unavailable=try SystemSnapshotReport(raw:unknown);expect(unavailable.snapshot == nil,"未取得不等同关机或零版本")
    let value=try await request.read(now:{ Date(timeIntervalSince1970:102) }) { params in expect(params==request.parameters,"实际读取使用固定参数");return report }
    expect(value.snapshot?.sha256 == before.sha256,"请求回执范围通过后才显示")
    var readClock=Date(timeIntervalSince1970:90)
    let delayed=try await request.read(now:{ readClock }) { _ in readClock=Date(timeIntervalSince1970:102);return report }
    expect(delayed.snapshot?.sha256 == before.sha256,"新鲜度按实际回执之后的时刻检查")
    for (key,value) in [("node_id",RPCValue.string("worker")),("registry_revision",.int(2)),("status",.string("partial")),("unknown",.bool(true))] {
        var bad=raw;bad[key]=value
        rejects("外层报告不冒用当前请求："+key) { let candidate=try SystemSnapshotReport(raw:bad);try request.validate(candidate,now:Date(timeIntervalSince1970:102)) }
    }
    rejects("过期来源不能作为刚读取的当前快照") { try request.validate(report,now:Date(timeIntervalSince1970:200)) }
    let directoryURL=FileManager.default.temporaryDirectory.appendingPathComponent("system-snapshot-"+UUID().uuidString)
    try FileManager.default.createDirectory(at:directoryURL,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
    defer { try? FileManager.default.removeItem(at:directoryURL) }
    let fileURL=directoryURL.appendingPathComponent("baseline.json");try archiveData.write(to:fileURL)
    let fileArchive=try SystemSnapshotArchive.read(url:fileURL)
    expect(fileArchive.snapshot.sha256==before.sha256,"实际普通文件可有界载入原快照")
    let link=directoryURL.appendingPathComponent("link.json");try FileManager.default.createSymbolicLink(at:link,withDestinationURL:fileURL)
    rejects("基线文件不跟随符号链接") { _ = try SystemSnapshotArchive.read(url:link) }
    let pipe=directoryURL.appendingPathComponent("pipe.json");guard mkfifo(pipe.path,0o600)==0 else { throw ValidationError("FIFO夹具创建失败") }
    rejects("FIFO不能阻塞基线读取") { _ = try SystemSnapshotArchive.read(url:pipe) }
    rejects("目录不是基线普通文件") { _ = try SystemSnapshotArchive.read(url:directoryURL) }
    rejects("网络URL不能作为本机基线") { _ = try SystemSnapshotArchive.read(url:URL(string:"https://example.com/baseline.json")!) }
    try Data(repeating:32,count:SystemSnapshotArchive.maximumBytes+1).write(to:fileURL)
    rejects("超大普通文件在读取前拒绝") { _ = try SystemSnapshotArchive.read(url:fileURL) }
    for key in ["format","version","scope_sha256","extra"] {
        var data=try JSONDecoder().decode([String:RPCValue].self,from:archiveData)
        data[key] = key == "version" ? .int(2) : .string("unsupported")
        let malformed=try JSONEncoder().encode(data)
        rejects("归档拒绝未来或损坏字段："+key) { _ = try SystemSnapshotArchive(data:malformed) }
    }
    let cancelled=Task {
        try await request.read(now:{Date(timeIntervalSince1970:102)}) { _ in
            withUnsafeCurrentTask { $0?.cancel() }; return report
        }
    }
    var cancelledRejected=false
    do { _ = try await cancelled.value } catch is CancellationError { cancelledRejected=true }
    expect(cancelledRejected,"取消发生在等待期间时不发布已返回的快照")

}
