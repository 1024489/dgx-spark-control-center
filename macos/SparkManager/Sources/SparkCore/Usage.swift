import Foundation

public struct UsageFilter: Codable, Equatable {
    public let dateFrom: String
    public let dateTo: String
    public let kind: String
    public let callerId: String
    public let model: String
    public let outcome: String
    public init(dateFrom: String, dateTo: String, kind: String = "all", callerId: String = "", model: String = "", outcome: String = "all") {
        self.dateFrom = dateFrom; self.dateTo = dateTo; self.kind = kind; self.callerId = callerId; self.model = model; self.outcome = outcome
    }
    public static var calendar: Calendar { var value = Calendar(identifier: .gregorian); value.timeZone = TimeZone(secondsFromGMT: 28800)!; return value }
    public static func day(_ date: Date) -> String {
        let formatter = DateFormatter(); formatter.locale = Locale(identifier: "en_US_POSIX"); formatter.calendar = calendar; formatter.timeZone = calendar.timeZone; formatter.dateFormat = "yyyy-MM-dd"
        return formatter.string(from: date)
    }
    public static func date(_ text: String) throws -> Date {
        let formatter = DateFormatter(); formatter.locale = Locale(identifier: "en_US_POSIX"); formatter.calendar = calendar; formatter.timeZone = calendar.timeZone; formatter.dateFormat = "yyyy-MM-dd"; formatter.isLenient = false
        guard text.range(of: "^\\d{4}-\\d{2}-\\d{2}$", options: .regularExpression) != nil, let date = formatter.date(from: text), day(date) == text else { throw ValidationError("日期格式应为有效的YYYY-MM-DD") }
        return date
    }
    public var parameters: [String: RPCValue] { ["date_from": .string(dateFrom), "date_to": .string(dateTo), "kind": .string(kind), "caller_id": .string(callerId), "model": .string(model), "outcome": .string(outcome)] }
    public func validate(now: Date = Date()) throws {
        let first = try Self.date(dateFrom), last = try Self.date(dateTo)
        guard (0...30*86400).contains(last.timeIntervalSince(first)), dateTo <= Self.day(now), ["all", "chat", "embedding"].contains(kind), ["all", "success", "error", "canceled", "unknown"].contains(outcome), callerId.count <= 320, model.count <= 512,
              !(callerId + model).unicodeScalars.contains(where: { $0.value < 32 }) else { throw ValidationError("请选择过去或今天连续1至31日及有效筛选") }
    }
    public var startMs: Int { get throws { Int(try Self.date(dateFrom).timeIntervalSince1970 * 1000) } }
    public var endMs: Int { get throws { Int(try Self.date(dateTo).timeIntervalSince1970 * 1000) + 86_400_000 } }
}

public struct UsageSummary: Codable, Equatable {
    public let requests: Int?
    public let success: Int?
    public let error: Int?
    public let canceled: Int?
    public let unknown: Int?
    public let durationKnown: Int
    public let avgMs: Double?
    public let p95Ms: Double?
    public let inputTokens: Int?
    public let outputTokens: Int?
    public let totalTokens: Int?
    public let inputTokensKnown: Int
    public let outputTokensKnown: Int
    public let totalTokensKnown: Int
    public let firstMs: Int?
    public let lastMs: Int?

    public func validate() throws {
        guard (0...100_000).contains(durationKnown), [inputTokensKnown, outputTokensKnown, totalTokensKnown].allSatisfy({ (0...100_000).contains($0) }) else { throw ValidationError("回报覆盖数量无效") }
        if let requests {
            guard (0...100_000).contains(requests), let success, let error, let canceled, let unknown,
                  [success, error, canceled, unknown].allSatisfy({ (0...requests).contains($0) }), success + error + canceled + unknown == requests,
                  [durationKnown, inputTokensKnown, outputTokensKnown, totalTokensKnown].allSatisfy({ $0 <= requests }),
                  (requests == 0 ? firstMs == nil && lastMs == nil : firstMs != nil && lastMs != nil && firstMs! <= lastMs!) else { throw ValidationError("调用汇总数量或时间不一致") }
        } else {
            guard success == nil, error == nil, canceled == nil, unknown == nil, firstMs == nil, lastMs == nil, durationKnown == 0, inputTokensKnown == 0, outputTokensKnown == 0, totalTokensKnown == 0 else { throw ValidationError("未知统计不能带有伪造的已知计数") }
        }
        for (value, count) in [(inputTokens, inputTokensKnown), (outputTokens, outputTokensKnown), (totalTokens, totalTokensKnown)] {
            guard count == 0 ? value == nil : value.map({ $0 >= 0 }) == true else { throw ValidationError("Token总量与回报覆盖不符") }
        }
        guard durationKnown == 0 ? avgMs == nil && p95Ms == nil : [avgMs, p95Ms].allSatisfy({ $0.map { $0.isFinite && $0 >= 0 } == true }) else { throw ValidationError("耗时与已回报数量不符") }
    }
}

public struct UsageStat: Decodable {
    public let key: String?
    public let name: String?
    public let timestampMs: Int?
    public let date: String?
    public let summary: UsageSummary
    private enum CodingKeys: String, CodingKey { case key = "id", name, timestampMs, date }
    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        key = try values.decodeIfPresent(String.self, forKey: .key); name = try values.decodeIfPresent(String.self, forKey: .name)
        timestampMs = try values.decodeIfPresent(Int.self, forKey: .timestampMs); date = try values.decodeIfPresent(String.self, forKey: .date)
        summary = try UsageSummary(from: decoder)
    }
}

public struct UsageSource: Codable, Equatable {
    public struct Collector: Codable, Equatable { public let alive: Bool?; public let queued: Int?; public let written: Int?; public let dropped: Int?; public let writeErrors: Int?; public let startedAt: Double? }
    public let id: String
    public let label: String?
    public let status: String
    public let scope: String?
    public let coverageStartMs: Int?
    public let asOfMs: Int?
    public let retentionVerified: Bool?
    public let retentionNote: String?
    public let errors: [String]?
    public let collectionWarning: String?
    public let collector: Collector?
}

public struct UsageRecord: Codable, Identifiable {
    public let id: String
    public let timestampMs: Int
    public let kind: String
    public let route: String
    public let callerId: String
    public let caller: String
    public let model: String
    public let outcome: String
    public let status: Int?
    public let durationMs: Double?
    public let inputTokens: Int?
    public let outputTokens: Int?
    public let totalTokens: Int?
    public let source: String
    public let fallback: Bool
    func validate(selection: UsageFilter, source expected: UsageSource) throws {
        let start = try selection.startMs, end = try selection.endMs
        guard !id.isEmpty, id.count <= 128, start <= timestampMs, timestampMs < end, source == expected.id,
              ["chat", "embedding"].contains(kind), ["success", "error", "canceled", "unknown"].contains(outcome),
              selection.kind == "all" || selection.kind == kind, selection.outcome == "all" || selection.outcome == outcome,
              selection.model.isEmpty || selection.model == model, selection.callerId.isEmpty || selection.callerId == callerId,
              [inputTokens, outputTokens, totalTokens].allSatisfy({ $0 == nil || $0! >= 0 }), durationMs == nil || durationMs!.isFinite && durationMs! >= 0 else { throw ValidationError("明细与查询或来源不符") }
    }
}

public struct UsageSnapshot: Decodable {
    public let queryId: String
    public let capturedAt: Double
    public let expiresIn: Int
    public let selection: UsageFilter
    public let timezone: String
    public let complete: Bool
    public let source: UsageSource
    public let summary: UsageSummary
    public let hourly: [UsageStat]
    public let daily: [UsageStat]
    public let callers: [UsageStat]
    public let models: [UsageStat]
    public let groupLimit: Int
    public let callersOmitted: Int
    public let modelsOmitted: Int
    public let totalRows: Int?
    public let recent: [UsageRecord]
    public let nextOffset: Int?
    public var canExport: Bool { totalRows != nil && summary.requests != nil && ["ok", "partial"].contains(source.status) }

    public func validate(expected: UsageFilter, now: Date = Date()) throws {
        try selection.validate(now: now); try summary.validate()
        let start = try selection.startMs, end = try selection.endMs
        guard queryId.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil, selection == expected, timezone == "Asia/Shanghai",
              capturedAt.isFinite, capturedAt >= 0, (1...600).contains(expiresIn), !source.id.isEmpty, ["ok", "partial", "unavailable", "not_configured"].contains(source.status),
              totalRows == summary.requests, recent.count <= 100, recent.count == min(totalRows ?? 0, 100), Set(recent.map(\.id)).count == recent.count,
              nextOffset == ((totalRows ?? 0) > recent.count ? recent.count : nil), groupLimit == 200, callersOmitted >= 0, modelsOmitted >= 0,
              hourly.count == (end-start)/3_600_000, daily.count == (end-start)/86_400_000 else { throw ValidationError("统计快照范围、数量或来源状态不符") }
        if complete {
            guard source.status == "ok", source.retentionVerified == true, let coverage = source.coverageStartMs, coverage <= start,
                  let asOf = source.asOfMs, asOf >= end else { throw ValidationError("来源证据不足以声明完整覆盖") }
        }
        if ["unavailable", "not_configured"].contains(source.status) {
            guard summary.requests == nil, (hourly + daily + callers + models).allSatisfy({ $0.summary.requests == nil }) else { throw ValidationError("不可用来源不能显示已知调用量或零统计") }
        }
        for (index, stat) in hourly.enumerated() {
            try stat.summary.validate()
            guard stat.timestampMs == start + index*3_600_000 else { throw ValidationError("小时趋势存在缺失或重复时段") }
        }
        for (index, stat) in daily.enumerated() {
            try stat.summary.validate()
            guard stat.date == UsageFilter.day(Date(timeIntervalSince1970: Double(start + index*86_400_000)/1000)) else { throw ValidationError("每日趋势日期不符") }
        }
        for group in [callers, models] {
            guard group.count <= groupLimit, Set(group.compactMap(\.key)).count == group.count else { throw ValidationError("来源或模型分组缺失或重复") }
            for stat in group { try stat.summary.validate(); guard stat.key?.isEmpty == false, stat.name?.isEmpty == false else { throw ValidationError("分组标识不完整") } }
        }
        let observed = summary.requests ?? 0
        guard hourly.reduce(0, { $0 + ($1.summary.requests ?? 0) }) == observed,
              daily.reduce(0, { $0 + ($1.summary.requests ?? 0) }) == observed else { throw ValidationError("趋势与已观察汇总数量不一致") }
        for (values, omitted) in [(callers, callersOmitted), (models, modelsOmitted)] {
            let total = values.reduce(0) { $0 + ($1.summary.requests ?? 0) }
            guard omitted == 0 ? total == observed : total <= observed else { throw ValidationError("分组与已观察汇总数量不一致") }
        }
        for record in recent { try record.validate(selection: selection, source: source) }
    }
}

public struct UsagePage: Decodable {
    public let queryId: String
    public let records: [UsageRecord]
    public let offset: Int
    public let totalRows: Int?
    public let nextOffset: Int?
    public func validate(snapshot: UsageSnapshot, offset expected: Int, existingIDs: Set<String>) throws {
        guard queryId == snapshot.queryId, offset == expected, totalRows == snapshot.totalRows, let totalRows, (0...totalRows).contains(offset),
              records.count <= 500, records.count == min(100, totalRows-offset), Set(records.map(\.id)).count == records.count,
              existingIDs.isDisjoint(with: Set(records.map(\.id))), nextOffset == (offset+records.count < totalRows ? offset+records.count : nil) else { throw ValidationError("统计明细页与原快照或位置不符") }
        for record in records { try record.validate(selection: snapshot.selection, source: snapshot.source) }
    }
}

public struct UsageCSVPage: Decodable {
    public struct Metadata: Codable { public let selection: UsageFilter; public let timezone: String; public let source: UsageSource; public let complete: Bool }
    public let queryId: String
    public let csv: String
    public let rows: Int
    public let offset: Int
    public let nextOffset: Int?
    public let metadata: Metadata
}

public struct UsageExport {
    public let snapshot: UsageSnapshot
    public private(set) var rowCount = 0
    private var bytes = Data()
    private var exportedIDs = Set<String>()
    private var finished = false
    public var isComplete: Bool { finished }
    public init(snapshot: UsageSnapshot) throws {
        try snapshot.validate(expected: snapshot.selection)
        guard snapshot.canExport else { throw ValidationError("未知来源不能导出为空调用文件") }
        self.snapshot = snapshot
    }
    public mutating func append(_ page: UsageCSVPage, records: UsagePage? = nil) throws {
        let header = "timestamp_beijing,id,kind,route,caller_id,caller,model,outcome,status,duration_ms,input_tokens,output_tokens,total_tokens,source,source_status,coverage_complete"
        let lines = page.csv.components(separatedBy: "\r\n")
        guard lines.last == "", lines.count == page.rows + (rowCount == 0 ? 2 : 1), rowCount != 0 || lines.first == header,
              !lines.dropLast().contains("") else { throw ValidationError("CSV实际行数或表头不符合当前元数据协议") }
        guard !finished, let total = snapshot.totalRows, page.queryId == snapshot.queryId, page.offset == rowCount,
              page.rows == min(100, total-rowCount), page.metadata.selection == snapshot.selection, page.metadata.timezone == snapshot.timezone,
              page.metadata.source == snapshot.source, page.metadata.complete == snapshot.complete,
              page.nextOffset == (rowCount+page.rows < total ? rowCount+page.rows : nil), !page.csv.isEmpty,
              bytes.count+page.csv.utf8.count <= 64*1024*1024 else { throw ValidationError("CSV分页与原快照、位置或覆盖说明不符") }
        let expected: [UsageRecord]
        if rowCount == 0 { expected = snapshot.recent }
        else {
            guard let records else { throw ValidationError("后续CSV页必须同时核对冻结明细") }
            try records.validate(snapshot: snapshot, offset: rowCount, existingIDs: exportedIDs)
            expected = records.records
        }
        guard expected.count == page.rows else { throw ValidationError("CSV与冻结明细数量不符") }
        let fractional = ISO8601DateFormatter(); fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let seconds = ISO8601DateFormatter()
        for (line, record) in zip(lines.dropFirst(rowCount == 0 ? 1 : 0).dropLast(), expected) {
            let fields = try Self.csvFields(line)
            guard fields.count == 16, fields[0].hasSuffix("+08:00"), let date = fractional.date(from: fields[0]) ?? seconds.date(from: fields[0]),
                  Int((date.timeIntervalSince1970*1000).rounded()) == record.timestampMs else { throw ValidationError("CSV列数或请求时间与冻结明细不符") }
            for (index, value) in [(1, record.id), (2, record.kind), (3, record.route), (4, record.callerId), (5, record.caller), (6, record.model), (7, record.outcome), (13, record.source), (14, snapshot.source.status), (15, String(snapshot.complete))] {
                guard fields[index] == Self.safeCell(value) else { throw ValidationError("CSV请求身份、来源或结果与冻结明细不符") }
            }
            for (index, value) in [(8, record.status), (10, record.inputTokens), (11, record.outputTokens), (12, record.totalTokens)] {
                guard fields[index] == (value.map(String.init) ?? "") else { throw ValidationError("CSV状态或Token与冻结明细不符") }
            }
            if let duration = record.durationMs {
                guard fields[9].range(of: "^[0-9]+(?:\\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$", options: .regularExpression) != nil, Double(fields[9]) == duration else { throw ValidationError("CSV耗时与冻结明细不符") }
            } else if !fields[9].isEmpty { throw ValidationError("CSV不能将缺报耗时写成已知数值") }
        }
        exportedIDs.formUnion(expected.map(\.id))
        bytes.append(contentsOf: page.csv.utf8); rowCount += page.rows; finished = page.nextOffset == nil
    }
    private static func safeCell(_ value: String) -> String {
        if let first = value.trimmingCharacters(in: .whitespacesAndNewlines).first, "=+-@".contains(first) { return "'" + value }
        return value
    }
    private static func csvFields(_ line: String) throws -> [String] {
        guard !line.unicodeScalars.contains(where: { $0.value < 32 }) else { throw ValidationError("CSV元数据含有不支持的控制字符") }
        var values: [String] = [], field = "", quoted = false, closed = false
        for character in line {
            if quoted {
                if character == "\"" { quoted = false; closed = true } else { field.append(character) }
            } else if closed {
                if character == "\"" { field.append(character); quoted = true; closed = false }
                else if character == "," { values.append(field); field = ""; closed = false }
                else { throw ValidationError("CSV引号结束位置无效") }
            } else if character == "," { values.append(field); field = "" }
            else if character == "\"" {
                guard field.isEmpty else { throw ValidationError("CSV字段引号位置无效") }
                quoted = true
            } else { field.append(character) }
        }
        guard !quoted else { throw ValidationError("CSV字段引号未闭合") }
        values.append(field); return values
    }
    public func write(to directory: URL) throws -> URL {
        guard finished, rowCount == snapshot.totalRows else { throw ValidationError("CSV尚未完整获取，不发布部分导出") }
        let target = directory.appendingPathComponent("Spark用量_"+snapshot.selection.dateFrom+"_"+snapshot.selection.dateTo+"_"+String(UUID().uuidString.prefix(8)), isDirectory: true)
        let staging = directory.appendingPathComponent(".spark-usage-"+UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: staging, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        do {
            let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
            let metadata = UsageCSVPage.Metadata(selection: snapshot.selection, timezone: snapshot.timezone, source: snapshot.source, complete: snapshot.complete)
            for (name, data) in [("requests.csv", bytes), ("coverage.json", try encoder.encode(metadata))] {
                let url = staging.appendingPathComponent(name); try data.write(to: url, options: .atomic)
                try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
                let handle = try FileHandle(forWritingTo: url); try handle.synchronize(); try handle.close()
            }
            try FileManager.default.moveItem(at: staging, to: target)
        } catch { try? FileManager.default.removeItem(at: staging); throw error }
        return target
    }
}
