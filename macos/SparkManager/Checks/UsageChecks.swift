import Foundation
import SparkCore

func checkUsageContracts() throws {
    let parser = ISO8601DateFormatter()
    let first = Int(parser.date(from: "2026-11-10T00:00:00+08:00")!.timeIntervalSince1970 * 1000)
    let end = first + 2 * 86_400_000
    let now = Date(timeIntervalSince1970: Double(end) / 1000)
    let filter = UsageFilter(dateFrom: "2026-11-10", dateTo: "2026-11-11")
    try filter.validate(now: now)
    expect(filter.parameters["date_from"] == .string("2026-11-10"), "用量日期采用北京时间的显式字符串参数")
    rejects("统计日期不能携带命令") { try UsageFilter(dateFrom: "2026-11-10; reboot", dateTo: "2026-11-11").validate(now: now) }
    rejects("超过31日必须缩小查询范围") { try UsageFilter(dateFrom: "2026-09-01", dateTo: "2026-11-11").validate(now: now) }
    rejects("未来日期不能提交查询") { try UsageFilter(dateFrom: "2026-11-10", dateTo: "2099-01-01").validate(now: now) }
    let unknown: [String: Any] = ["requests": NSNull(), "success": NSNull(), "error": NSNull(), "canceled": NSNull(), "unknown": NSNull(), "duration_known": 0, "avg_ms": NSNull(), "p95_ms": NSNull(), "input_tokens": NSNull(), "input_tokens_known": 0, "output_tokens": NSNull(), "output_tokens_known": 0, "total_tokens": NSNull(), "total_tokens_known": 0, "first_ms": NSNull(), "last_ms": NSNull()]
    var zero = unknown; for field in ["requests", "success", "error", "canceled", "unknown"] { zero[field] = 0 }
    var metrics = zero; metrics.merge(["requests": 1, "success": 1, "duration_known": 1, "avg_ms": 1000, "p95_ms": 1000, "input_tokens": 10, "input_tokens_known": 1, "output_tokens": 20, "output_tokens_known": 1, "total_tokens": 30, "total_tokens_known": 1, "first_ms": first, "last_ms": first]) { _, new in new }
    let source: [String: Any] = ["id": "spark", "label": "已登记API入口", "status": "ok", "scope": "不含视频或直连，共享IP不代表个人", "coverage_start_ms": first - 86_400_000, "as_of_ms": end, "retention_verified": false, "errors": []]
    let record: [String: Any] = ["id": "request-a", "timestamp_ms": first, "kind": "chat", "route": "qwen", "caller_id": "192.0.2.1", "caller": "共享来源", "model": "model-a", "outcome": "success", "status": 200, "duration_ms": 1000, "input_tokens": 10, "output_tokens": 20, "total_tokens": 30, "source": "spark", "fallback": false]
    var caller = metrics; caller["id"] = "192.0.2.1"; caller["name"] = "共享来源"
    var model = metrics; model["id"] = "model-a"; model["name"] = "model-a"
    let hourly = (0..<48).map { index -> [String: Any] in var value = index == 0 ? metrics : zero; value["timestamp_ms"] = first + index * 3_600_000; return value }
    var dayOne = metrics; dayOne["date"] = "2026-11-10"; var dayTwo = zero; dayTwo["date"] = "2026-11-11"
    let selection: [String: Any] = ["date_from": "2026-11-10", "date_to": "2026-11-11", "kind": "all", "caller_id": "", "model": "", "outcome": "all"]
    let document: [String: Any] = ["query_id": String(repeating: "a", count: 32), "captured_at": Double(end)/1000, "expires_in": 600, "selection": selection, "timezone": "Asia/Shanghai", "complete": false, "source": source, "summary": metrics, "hourly": hourly, "daily": [dayOne, dayTwo], "callers": [caller], "models": [model], "group_limit": 200, "callers_omitted": 0, "models_omitted": 0, "total_rows": 1, "recent": [record], "next_offset": NSNull()]
    func decode<T: Decodable>(_ value: [String: Any], as type: T.Type) throws -> T {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "u", "ok": true, "result": value]), requestID: "u")
    }
    let snapshot: UsageSnapshot = try decode(document, as: UsageSnapshot.self)
    try snapshot.validate(expected: filter, now: now)
    expect(snapshot.summary.requests == 1 && snapshot.summary.totalTokens == 30 && !snapshot.complete, "原生统计保留已观察总数与覆盖边界")
    var other = document; other["total_rows"] = 0
    rejects("明细总数与汇总矛盾不能显示成功") { let value: UsageSnapshot = try decode(other, as: UsageSnapshot.self); try value.validate(expected: filter, now: now) }
    rejects("导出构造自身必须核对完整快照，不能只依赖界面") { let value: UsageSnapshot = try decode(other, as: UsageSnapshot.self); _ = try UsageExport(snapshot: value) }
    var badTrend = document; badTrend["hourly"] = (0..<48).map { index -> [String: Any] in var value = zero; value["timestamp_ms"] = first + index * 3_600_000; return value }
    rejects("趋势不能把汇总已有请求显示成全零") { let value: UsageSnapshot = try decode(badTrend, as: UsageSnapshot.self); try value.validate(expected: filter, now: now) }
    var unavailable = document; unavailable["source"] = ["id": "spark", "status": "unavailable", "errors": ["不可达"]]; unavailable["summary"] = unknown; unavailable["total_rows"] = NSNull(); unavailable["recent"] = []; unavailable["callers"] = []; unavailable["models"] = []
    unavailable["hourly"] = (0..<48).map { index -> [String: Any] in var value = unknown; value["timestamp_ms"] = first + index * 3_600_000; return value }
    var absentOne = unknown; absentOne["date"] = "2026-11-10"; var absentTwo = unknown; absentTwo["date"] = "2026-11-11"; unavailable["daily"] = [absentOne, absentTwo]
    let absent: UsageSnapshot = try decode(unavailable, as: UsageSnapshot.self); try absent.validate(expected: filter, now: now)
    expect(absent.summary.requests == nil && !absent.canExport, "统计不可用显示未知并禁止空导出")
    var referenceDays: [String: [String: Any]] = [:]
    for day in ["2026-11-10", "2026-11-11"] {
        for kind in ["all", "chat", "embedding"] {
            var value = unavailable, selected = selection; selected["date_from"] = day; selected["date_to"] = day; selected["kind"] = kind
            value["selection"] = selected
            let start = try UsageFilter(dateFrom: day, dateTo: day).startMs
            value["hourly"] = (0..<24).map { index -> [String: Any] in var row = unknown; row["timestamp_ms"] = start + index*3_600_000; return row }
            var dayRow = unknown; dayRow["date"] = day; value["daily"] = [dayRow]
            referenceDays[day + ":" + kind] = value
        }
    }
    let referenceDocument: [String: Any] = ["days": referenceDays, "period": unavailable]
    let references = try LiveUsageReferences(document: referenceDocument)
    expect(references.days.count == 6, "实连验收参考必须覆盖两日各三种筛选")
    var duplicateSelections = referenceDays; duplicateSelections["2026-11-10:chat"] = referenceDays["2026-11-10:all"]
    rejects("复制同一筛选不能冒充六组独立对账") { _ = try LiveUsageReferences(document: ["days": duplicateSelections, "period": unavailable]) }
    var renamed = referenceDays; renamed["other"] = renamed.removeValue(forKey: "2026-11-10:chat")
    rejects("六个任意标签不能冒充要求的日期与类型") { _ = try LiveUsageReferences(document: ["days": renamed, "period": unavailable]) }
    rejects("单日不能冒充两日区间参考") { _ = try LiveUsageReferences(document: ["days": referenceDays, "period": referenceDays["2026-11-10:all"]!]) }
    for status in ["unavailable", "not_configured"] {
        for bucket in ["hourly", "daily", "callers", "models"] {
            var invalid = unavailable; invalid["source"] = ["id": "spark", "status": status]
            if bucket == "hourly" { invalid[bucket] = hourly.map { row -> [String: Any] in var value = zero; value["timestamp_ms"] = row["timestamp_ms"]; return value } }
            else if bucket == "daily" { var a = zero; a["date"] = "2026-11-10"; var b = zero; b["date"] = "2026-11-11"; invalid[bucket] = [a, b] }
            else { var group = zero; group["id"] = "unobserved"; group["name"] = "未观察"; invalid[bucket] = [group] }
            rejects("\(status)来源的\(bucket)不能将未知显示为零") { let value: UsageSnapshot = try decode(invalid, as: UsageSnapshot.self); try value.validate(expected: filter, now: now) }
        }
    }
    let csv = "timestamp_beijing,id,kind,route,caller_id,caller,model,outcome,status,duration_ms,input_tokens,output_tokens,total_tokens,source,source_status,coverage_complete\r\n2026-11-10T00:00:00+08:00,request-a,chat,qwen,192.0.2.1,共享来源,model-a,success,200,1000,10,20,30,spark,ok,false\r\n"
    let metadata: [String: Any] = ["selection": selection, "timezone": "Asia/Shanghai", "source": source, "complete": false]
    let chunkDocument: [String: Any] = ["query_id": snapshot.queryId, "csv": csv, "rows": 1, "offset": 0, "next_offset": NSNull(), "metadata": metadata]
    let chunk: UsageCSVPage = try decode(chunkDocument, as: UsageCSVPage.self)
    var wrongIdentity = chunkDocument; wrongIdentity["csv"] = csv.replacingOccurrences(of: "request-a", with: "another-request")
    rejects("CSV正文不能换成其他请求而沿用原快照") { var value = try UsageExport(snapshot: snapshot); try value.append(decode(wrongIdentity, as: UsageCSVPage.self)) }
    var wrongColumns = chunkDocument; wrongColumns["csv"] = csv.replacingOccurrences(of: ",spark,ok,false\r\n", with: ",spark,ok\r\n")
    rejects("CSV正文缺列不能宣告完整导出") { var value = try UsageExport(snapshot: snapshot); try value.append(decode(wrongColumns, as: UsageCSVPage.self)) }
    var wrongCaller = chunkDocument; wrongCaller["csv"] = csv.replacingOccurrences(of: "192.0.2.1", with: "192.0.2.2")
    rejects("CSV正文来源必须与冻结明细对应") { var value = try UsageExport(snapshot: snapshot); try value.append(decode(wrongCaller, as: UsageCSVPage.self)) }
    var truncatedCSV = chunkDocument; truncatedCSV["csv"] = csv.components(separatedBy: "\r\n")[0] + "\r\n"
    rejects("CSV正文行缺失时不能按声明行数发布完整文件") { var value = try UsageExport(snapshot: snapshot); try value.append(decode(truncatedCSV, as: UsageCSVPage.self)) }
    var export = try UsageExport(snapshot: snapshot)
    try export.append(chunk)
    expect(export.isComplete && export.rowCount == 1, "CSV只在同一快照的全部页齐备后可发布")
    rejects("重复CSV页不能拼接为新行") { try export.append(chunk) }
    var wrongChunk = chunkDocument; wrongChunk["query_id"] = String(repeating: "b", count: 32)
    rejects("其他快照的CSV页不能混入导出") { var value = try UsageExport(snapshot: snapshot); try value.append(decode(wrongChunk, as: UsageCSVPage.self)) }
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-usage-export-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: directory) }
    let output = try export.write(to: directory)
    expect(FileManager.default.fileExists(atPath: output.appendingPathComponent("requests.csv").path) && FileManager.default.fileExists(atPath: output.appendingPathComponent("coverage.json").path), "导出同时保留标准CSV和覆盖范围说明")
    let permissions = try FileManager.default.attributesOfItem(atPath: output.appendingPathComponent("requests.csv").path)[.posixPermissions] as? Int
    expect(permissions == 0o600, "导出明细默认仅当前账号可读写")
    let referenceURL = directory.appendingPathComponent("reference.csv"); try Data(csv.utf8).write(to: referenceURL)
    let priorFiles = Set(try FileManager.default.contentsOfDirectory(atPath: directory.path))
    rejects("正式验收CSV不匹配时不能先发布成果目录") { _ = try publishLiveUsageEvidence(exported: export, csv: Data("mismatch".utf8), reference: referenceURL, destination: directory, receipt: [:]) }
    let afterFiles = Set(try FileManager.default.contentsOfDirectory(atPath: directory.path))
    expect(afterFiles == priorFiles, "对账失败前后导出目录保持相同")
    let evidence = try publishLiveUsageEvidence(exported: export, csv: Data(csv.utf8), reference: referenceURL, destination: directory, receipt: ["scope": .string("formal_rpc")])
    expect(FileManager.default.fileExists(atPath: evidence.appendingPathComponent("native-usage-live.local.json").path) && !FileManager.default.fileExists(atPath: directory.appendingPathComponent("native-usage-live.local.json").path), "成功回执只属于本轮唯一输出目录")
    var many = document; var manySummary = metrics
    manySummary.merge(["requests": 101, "success": 101, "duration_known": 101, "input_tokens": 1010, "input_tokens_known": 101, "output_tokens": 2020, "output_tokens_known": 101, "total_tokens": 3030, "total_tokens_known": 101]) { _, new in new }
    many["summary"] = manySummary; many["total_rows"] = 101; many["next_offset"] = 100
    many["recent"] = (0..<100).map { index -> [String: Any] in var value = record; value["id"] = "req-\(index)"; return value }
    many["hourly"] = (0..<48).map { index -> [String: Any] in var value = index == 0 ? manySummary : zero; value["timestamp_ms"] = first + index * 3_600_000; return value }
    var manyDay = manySummary; manyDay["date"] = "2026-11-10"; many["daily"] = [manyDay, dayTwo]
    var manyCaller = manySummary; manyCaller["id"] = "192.0.2.1"; manyCaller["name"] = "共享来源"; many["callers"] = [manyCaller]
    var manyModel = manySummary; manyModel["id"] = "model-a"; manyModel["name"] = "model-a"; many["models"] = [manyModel]
    let manySnapshot: UsageSnapshot = try decode(many, as: UsageSnapshot.self)
    var paginated = try UsageExport(snapshot: manySnapshot)
    var firstPage = chunkDocument; firstPage["rows"] = 100; firstPage["next_offset"] = 100
    let lines = csv.components(separatedBy: "\r\n"); firstPage["csv"] = lines[0] + "\r\n" + (0..<100).map { lines[1].replacingOccurrences(of: "request-a", with: "req-\($0)") + "\r\n" }.joined()
    var duplicateFirst = firstPage; duplicateFirst["csv"] = lines[0] + "\r\n" + Array(repeating: lines[1].replacingOccurrences(of: "request-a", with: "req-0") + "\r\n", count: 100).joined()
    rejects("首批CSV不能用重复请求凑满冻结快照行数") { var value = try UsageExport(snapshot: manySnapshot); try value.append(decode(duplicateFirst, as: UsageCSVPage.self)) }
    try paginated.append(decode(firstPage, as: UsageCSVPage.self))
    expect(!paginated.isComplete && paginated.rowCount == 100, "原生导出以100行预算获取，首批不能提前发布")
    var lastPage = chunkDocument; lastPage["offset"] = 100
    lastPage["csv"] = lines[1].replacingOccurrences(of: "request-a", with: "req-100") + "\r\n"
    var finalRecord = record; finalRecord["id"] = "req-100"
    let detailDocument: [String: Any] = ["query_id": snapshot.queryId, "records": [finalRecord], "offset": 100, "total_rows": 101, "next_offset": NSNull()]
    let detail: UsagePage = try decode(detailDocument, as: UsagePage.self)
    rejects("后续CSV页没有冻结明细不能宣告完整") { var value = paginated; try value.append(decode(lastPage, as: UsageCSVPage.self)) }
    var duplicateLast = lastPage; duplicateLast["csv"] = lines[1].replacingOccurrences(of: "request-a", with: "req-0") + "\r\n"
    rejects("后续CSV页不能重复已导出的请求") { var value = paginated; try value.append(decode(duplicateLast, as: UsageCSVPage.self), records: detail) }
    try paginated.append(decode(lastPage, as: UsageCSVPage.self), records: detail)
    expect(paginated.isComplete && paginated.rowCount == 101, "后续导出页严格接续同快照位置")
}
