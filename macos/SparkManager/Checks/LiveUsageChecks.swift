import Foundation
import SparkCore

struct LiveUsageReferences {
    let days: [String: UsageSnapshot]
    let period: UsageSnapshot
    var csv: UsageSnapshot { days["2026-11-11:all"]! }
    init(document: [String: Any]) throws {
        let keys = Set(["2026-11-10", "2026-11-11"].flatMap { day in ["all", "chat", "embedding"].map { day + ":" + $0 } })
        guard let raw = document["days"] as? [String: [String: Any]], Set(raw.keys) == keys, let range = document["period"] as? [String: Any] else { throw ValidationError("独立参考必须包含指定两日各三类查询及两日区间") }
        func decode(_ object: [String: Any]) throws -> UsageSnapshot {
            try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "usage-reference", "ok": true, "result": object]), requestID: "usage-reference")
        }
        var snapshots: [String: UsageSnapshot] = [:]
        for (name, object) in raw {
            let parts = name.split(separator: ":").map(String.init)
            let snapshot = try decode(object)
            try snapshot.validate(expected: UsageFilter(dateFrom: parts[0], dateTo: parts[0], kind: parts[1]))
            snapshots[name] = snapshot
        }
        period = try decode(range)
        try period.validate(expected: UsageFilter(dateFrom: "2026-11-10", dateTo: "2026-11-11"))
        days = snapshots
    }
}

func publishLiveUsageEvidence(exported: UsageExport, csv: Data, reference: URL, destination: URL, receipt: [String: RPCValue]) throws -> URL {
    guard csv == (try Data(contentsOf: reference)) else { throw ValidationError("正式原生CSV与独立同源CSV不一致，不发布成果目录或成功回执") }
    if !FileManager.default.fileExists(atPath: destination.path) { try FileManager.default.createDirectory(at: destination, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700]) }
    let output = try exported.write(to: destination)
    guard try Data(contentsOf: output.appendingPathComponent("requests.csv")) == csv else { throw ValidationError("导出文件回读与已核对CSV不一致，未生成验收成功回执") }
    let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    var receipt = receipt; receipt["folder"] = .string(output.path)
    let receiptURL = output.appendingPathComponent("native-usage-live.local.json")
    try encoder.encode(receipt).write(to: receiptURL, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: receiptURL.path)
    return output
}

@MainActor
func runLiveUsageChecks(node: NodeConnection, jsonURL: URL, csvURL: URL, destination: URL) async throws {
    let client = ManagementClient(node: node)
    let caps: ControllerCapabilities = try await client.call("system.capabilities")
    guard caps.usageQuery == true, !caps.executeModes, caps.deployModels == false else { throw ValidationError("正式服务尚未提供用量能力，或当前不是设备执行关闭的验收环境") }
    guard let document = try JSONSerialization.jsonObject(with: Data(contentsOf: jsonURL)) as? [String: Any] else { throw ValidationError("独立参考不是有效JSON对象") }
    let references = try LiveUsageReferences(document: document)
    func query(_ expected: UsageSnapshot) async throws -> UsageSnapshot {
        try expected.validate(expected: expected.selection)
        let actual: UsageSnapshot = try await client.call("usage.query", expected.selection.parameters)
        try actual.validate(expected: expected.selection)
        guard actual.summary == expected.summary, actual.totalRows == expected.totalRows, actual.source.id == expected.source.id,
              actual.source.scope == expected.source.scope, actual.source.status == expected.source.status, actual.complete == expected.complete else { throw ValidationError("正式查询与独立同源对账结果不一致") }
        return actual
    }
    var reports: [String: [String: RPCValue]] = [:]
    for (name, expected) in references.days.sorted(by: { $0.key < $1.key }) {
        let actual = try await query(expected)
        reports[name] = ["query_id": .string(actual.queryId), "requests": actual.totalRows.map(RPCValue.int) ?? .null, "complete": .bool(actual.complete), "source_status": .string(actual.source.status)]
    }
    let range = try await query(references.period)
    var offset = 0, seen = Set<String>()
    let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    repeat {
        let page: UsagePage = try await client.call("usage.page", ["query_id": .string(range.queryId), "offset": .int(offset), "limit": .int(100)])
        try page.validate(snapshot: range, offset: offset, existingIDs: seen)
        if offset == 0 {
            guard try encoder.encode(page.records) == encoder.encode(range.recent) else { throw ValidationError("区间首批分页与原冻结快照不一致") }
        }
        seen.formUnion(page.records.map(\.id)); offset += page.records.count
        if page.nextOffset == nil { break }
    } while true
    guard seen.count == range.totalRows else { throw ValidationError("正式分页未收齐全部已观察记录") }
    let boundary: UsagePage = try await client.call("usage.page", ["query_id": .string(range.queryId), "offset": .int(offset), "limit": .int(100)])
    try boundary.validate(snapshot: range, offset: offset, existingIDs: seen)
    guard boundary.records.isEmpty, boundary.nextOffset == nil else { throw ValidationError("分页结束位置仍有未核对记录") }
    let actual = try await query(references.csv)
    var exported = try UsageExport(snapshot: actual)
    var csv = Data()
    repeat {
        let detail: UsagePage?
        if exported.rowCount == 0 { detail = nil }
        else { detail = try await client.call("usage.page", ["query_id": .string(actual.queryId), "offset": .int(exported.rowCount), "limit": .int(100)]) }
        let page: UsageCSVPage = try await client.call("usage.csv", ["query_id": .string(actual.queryId), "offset": .int(exported.rowCount), "limit": .int(100)])
        try exported.append(page, records: detail)
        csv.append(contentsOf: page.csv.utf8)
    } while !exported.isComplete
    let fresh: ControllerCapabilities = try await client.call("system.capabilities")
    guard fresh.identity == caps.identity, fresh.serverVersion == caps.serverVersion, fresh.usageQuery == true, !fresh.executeModes, fresh.deployModels == false else { throw ValidationError("验收期间认证身份、服务版本或设备执行状态变化") }
    let receipt: [String: RPCValue] = ["scope": .string("formal_rpc"), "gui": .bool(false), "server_version": .string(caps.serverVersion), "queries": .object(reports.mapValues(RPCValue.object)), "range_query_id": .string(range.queryId), "range_rows": .int(seen.count), "csv_query_id": .string(actual.queryId), "csv_rows": .int(exported.rowCount), "csv_matches_fixture": .bool(true)]
    let output = try publishLiveUsageEvidence(exported: exported, csv: csv, reference: csvURL, destination: destination, receipt: receipt)
    print("正式原生用量RPC核对通过：六组日查询、区间全部\(seen.count)条分页及结束边界；CSV\(exported.rowCount)行与独立同源文件逐字节一致，附覆盖说明。本次使用ManagementClient，不是GUI按钮验收。证据目录：" + output.path)
}

func verifyNativeUsageFixture(jsonURL: URL, csvURL: URL, destination: URL) throws {
    guard let document = try JSONSerialization.jsonObject(with: Data(contentsOf: jsonURL)) as? [String: Any], let days = document["days"] as? [String: [String: Any]], let period = document["period"] as? [String: Any] else { throw ValidationError("缺少独立用量验收数据") }
    func decode<T: Decodable>(_ object: [String: Any], as type: T.Type) throws -> T {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "usage-fixture", "ok": true, "result": object]), requestID: "usage-fixture")
    }
    for object in Array(days.values) + [period] {
        let snapshot: UsageSnapshot = try decode(object, as: UsageSnapshot.self)
        try snapshot.validate(expected: snapshot.selection)
    }
    guard let object = days["2026-11-11:all"] else { throw ValidationError("缺少所选完整CSV的原始快照") }
    let snapshot: UsageSnapshot = try decode(object, as: UsageSnapshot.self)
    let raw = try String(contentsOf: csvURL, encoding: .utf8)
    var exported = try UsageExport(snapshot: snapshot)
    let page: [String: Any] = ["query_id": snapshot.queryId, "csv": raw, "rows": snapshot.totalRows as Any, "offset": 0, "next_offset": NSNull(),
        "metadata": ["selection": object["selection"]!, "timezone": object["timezone"]!, "source": object["source"]!, "complete": object["complete"]!]]
    try exported.append(decode(page, as: UsageCSVPage.self))
    if !FileManager.default.fileExists(atPath: destination.path) { try FileManager.default.createDirectory(at: destination, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700]) }
    let output = try exported.write(to: destination)
    guard try Data(contentsOf: output.appendingPathComponent("requests.csv")) == Data(contentsOf: csvURL), exported.rowCount == 9 else { throw ValidationError("原生导出与同源CSV不一致") }
    let receipt = ["query_id": snapshot.queryId, "folder": output.path, "rows": String(exported.rowCount), "scope": "offline_fixture_validation", "complete": String(snapshot.complete)]
    let receiptURL = destination.appendingPathComponent("native-usage-fixture.local.json")
    try JSONEncoder().encode(receipt).write(to: receiptURL, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: receiptURL.path)
    print("原生实际数据核对通过：六组日查询及两日区间；CSV9行与源文件逐字节一致，并附覆盖说明。本次是离线验收数据核对，不是正式RPC或GUI验收。")
}
