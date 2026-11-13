import Foundation
import SparkCore

func nodeStorageReadChecks() async throws {
    func caps(_ role: String = "admin", enabled: Bool? = true) throws -> ControllerCapabilities {
        var fields: [String: Any] = ["protocol_version": 1, "server_version": "0.25.0", "identity": "uid:501", "role": role, "author_modes": false, "execute_modes": false, "inspect": true]
        if let enabled { fields["node_storage"] = enabled }
        return try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "read", "ok": true, "result": fields]), requestID: "read")
    }
    func catalog(revision: Int? = 4) throws -> ServiceCatalog {
        var fields: [String: Any] = ["nodes": ["head": ["label": "容量节点", "role": "spark", "online": false], "guard": ["label": "业务保护", "role": "guard", "online": true]], "services": [:]]
        if let revision { fields["registry_revision"] = revision }
        return try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "read", "ok": true, "result": fields]), requestID: "read")
    }
    let request = try NodeStorageRequest(nodeID: "head", catalog: catalog(), capabilities: caps())
    expect(request.parameters == ["node_id": .string("head"), "registry_revision": .int(4)] && request.identity == "uid:501", "节点容量请求固定登记编号、修订及认证身份，不携带路径")
    for role in ["viewer", "operator"] { rejects("非管理员不得创建私有容量请求") { _ = try NodeStorageRequest(nodeID: "head", catalog: catalog(), capabilities: caps(role)) } }
    for enabled in [nil, false] as [Bool?] { rejects("缺少明确节点容量能力不得查询") { _ = try NodeStorageRequest(nodeID: "head", catalog: catalog(), capabilities: caps(enabled: enabled)) } }
    for id in ["missing", "guard", "../head"] { rejects("容量只能查询已登记Spark") { _ = try NodeStorageRequest(nodeID: id, catalog: catalog(), capabilities: caps()) } }
    for revision in [nil, 0, -1] as [Int?] { rejects("缺失或无效目录修订不能查询容量") { _ = try NodeStorageRequest(nodeID: "head", catalog: catalog(revision: revision), capabilities: caps()) } }
    let original = try NodeStorageReport(raw: nodeStorageFixture())
    var count = 0
    let response = try await request.read { parameters in
        count += 1; expect(parameters == request.parameters, "读取函数只发送原固定目标参数"); return original
    }
    expect(count == 1 && response.nodeID == "head", "独立采样失败不会阻止已登记设备的容量只读查询")
    for (key, value) in [("node_id", RPCValue.string("worker")), ("registry_revision", .int(5))] {
        var raw = nodeStorageFixture(); raw[key] = value
        do { _ = try await request.read { _ in try NodeStorageReport(raw: raw) }; expect(false, "不能接收另一设备或修订的容量") }
        catch { expect(true, "替换目标响应已拒绝："+key) }
    }
    do { _ = try await request.read { _ in throw ValidationError("注入读取失败") }; expect(false, "失败不能回退成空容量") }
    catch { expect(error.localizedDescription.contains("注入读取失败"), "容量读取错误向调用者传播") }
    let cancelled = Task {
        try await request.read { _ in withUnsafeCurrentTask { $0?.cancel() }; return original }
    }
    do { _ = try await cancelled.value; expect(false, "已取消读取不能接收晚到成功") }
    catch is CancellationError { expect(true, "选择切换取消后拒绝原成功响应") }
    expect(original.isFresh(at: Date(timeIntervalSince1970: 110)), "60秒内的明确节点采样保持新鲜")
    expect(!original.isFresh(at: Date(timeIntervalSince1970: 161)), "超过60秒的容量不能展示为实时")
    expect(!original.isFresh(at: Date(timeIntervalSince1970: 90)), "未来时钟偏差不能展示为实时")
    var unavailable = nodeStorageFixture(); unavailable["status"] = .string("unavailable"); unavailable["storage"] = .null
    let unknown = try NodeStorageReport(raw: unavailable)
    expect(!unknown.isFresh(at: Date(timeIntervalSince1970: 110)), "未取得节点数据没有新鲜成功状态")
}
