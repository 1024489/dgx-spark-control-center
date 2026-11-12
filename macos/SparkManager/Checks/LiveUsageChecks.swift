import Foundation
import SparkCore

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
