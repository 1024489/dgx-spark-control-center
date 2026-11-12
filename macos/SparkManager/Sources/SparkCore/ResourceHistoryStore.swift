import Foundation
import SQLite3
import Darwin

public final class ResourceHistoryStore: @unchecked Sendable {
    public let databaseURL: URL
    private var database: OpaquePointer?
    private let lock = NSLock()
    private let readOnly: Bool
    private let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)

    public convenience init(directory: URL) throws { try self.init(directory: directory, readOnly: false) }
    public static func openReadOnly(directory: URL) throws -> ResourceHistoryStore { try ResourceHistoryStore(directory: directory, readOnly: true) }
    private init(directory: URL, readOnly: Bool) throws {
        self.readOnly = readOnly
        if !readOnly, !FileManager.default.fileExists(atPath: directory.path) {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        }
        var info = stat()
        guard lstat(directory.path, &info) == 0, info.st_mode & mode_t(S_IFMT) == mode_t(S_IFDIR), info.st_uid == geteuid(), info.st_mode & 0o077 == 0 else {
            throw ValidationError("资源历史目录须是当前用户的私有目录")
        }
        guard let canonical = realpath(directory.path, nil) else { throw ValidationError("资源历史目录无法定位") }
        defer { free(canonical) }
        databaseURL = URL(fileURLWithPath: String(cString: canonical)).appendingPathComponent("resource-history.sqlite")
        let descriptor = open(databaseURL.path, (readOnly ? O_RDONLY : O_CREAT | O_RDWR) | O_NOFOLLOW, 0o600)
        guard descriptor >= 0 else { throw ValidationError("资源历史缓存文件无法安全打开") }
        let valid = fstat(descriptor, &info) == 0 && info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG) && info.st_uid == geteuid() && info.st_mode & 0o777 == 0o600 && info.st_nlink == 1
        close(descriptor)
        guard valid else { throw ValidationError("资源历史缓存身份或权限无效") }
        let access = readOnly ? SQLITE_OPEN_READONLY : SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE
        let opened = sqlite3_open_v2(databaseURL.path, &database, access | SQLITE_OPEN_FULLMUTEX | SQLITE_OPEN_NOFOLLOW, nil)
        guard opened == SQLITE_OK else { sqlite3_close(database); database = nil; throw failure(opened) }
        do {
            try checked(sqlite3_busy_timeout(database, 2_000))
            if readOnly {
                guard try integer("PRAGMA user_version") == 1 else { throw ValidationError("原资源历史缓存版本不支持，不改写原文件") }
            } else {
                try execute("PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL;")
                try transaction {
                    let version = try integer("PRAGMA user_version")
                    if version == 0 {
                        guard try integer("SELECT COUNT(*) FROM sqlite_master WHERE type='table'") == 0 else { throw ValidationError("资源历史缓存版本未知，保留原文件") }
                        try execute("CREATE TABLE points(connection TEXT NOT NULL,slot INTEGER NOT NULL,received REAL NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(connection,slot)); CREATE INDEX points_received ON points(received); PRAGMA user_version=1;")
                    } else if version != 1 { throw ValidationError("资源历史缓存版本不支持，保留原文件") }
                }
            }
        } catch { sqlite3_close(database); database = nil; throw error }
    }
    deinit { sqlite3_close(database) }

    public func append(_ point: ResourcePoint, now: Double) throws {
        guard !readOnly else { throw ValidationError("原资源历史缓存以只读方式打开，不能追加") }
        try point.validate()
        guard ResourcePoint.validTime(now), point.receivedAt <= now+5, point.receivedAt >= now-86_400 else { throw ValidationError("资源历史观察已过期或时间超前") }
        let data = try JSONEncoder().encode(point)
        guard data.count <= 4_096, let payload = String(data: data, encoding: .utf8) else { throw ValidationError("资源历史记录超过上限") }
        lock.lock(); defer { lock.unlock() }
        try transaction {
            let prune = try prepare("DELETE FROM points WHERE received<?"); defer { sqlite3_finalize(prune) }
            try checked(sqlite3_bind_double(prune, 1, now-86_400)); try checked(sqlite3_step(prune), expected: SQLITE_DONE)
            let insert = try prepare("INSERT INTO points VALUES(?,?,?,?) ON CONFLICT(connection,slot) DO UPDATE SET received=excluded.received,payload=excluded.payload WHERE excluded.received>=points.received")
            defer { sqlite3_finalize(insert) }
            try checked(sqlite3_bind_text(insert, 1, point.connectionKey, -1, transient))
            try checked(sqlite3_bind_int64(insert, 2, Int64(point.receivedAt / 10)))
            try checked(sqlite3_bind_double(insert, 3, point.receivedAt))
            try checked(sqlite3_bind_text(insert, 4, payload, -1, transient))
            try checked(sqlite3_step(insert), expected: SQLITE_DONE)
            let count = try integer("SELECT COUNT(*) FROM points")
            if count > 276_480 {
                let trim = try prepare("DELETE FROM points WHERE rowid IN (SELECT rowid FROM points ORDER BY received LIMIT ?)"); defer { sqlite3_finalize(trim) }
                try checked(sqlite3_bind_int64(trim, 1, count-276_480)); try checked(sqlite3_step(trim), expected: SQLITE_DONE)
            }
        }
    }

    public func query(node: NodeConnection, from: Double, to: Double) throws -> [ResourcePoint] {
        guard ResourcePoint.validTime(from), ResourcePoint.validTime(to), to >= from, to-from <= 86_400 else { throw ValidationError("资源历史查询须为有效的24小时内区间") }
        let key = try ResourcePoint.connectionKey(node)
        lock.lock(); defer { lock.unlock() }
        let query = try prepare("SELECT received,payload,slot FROM points WHERE connection=? AND received>=? AND received<=? ORDER BY received LIMIT 8642")
        defer { sqlite3_finalize(query) }
        try checked(sqlite3_bind_text(query, 1, key, -1, transient))
        try checked(sqlite3_bind_double(query, 2, from)); try checked(sqlite3_bind_double(query, 3, to))
        var result: [ResourcePoint] = []
        while true {
            let status = sqlite3_step(query)
            if status == SQLITE_DONE { break }
            try checked(status, expected: SQLITE_ROW)
            let size = sqlite3_column_bytes(query, 1)
            guard size > 0, size <= 4_096, let bytes = sqlite3_column_blob(query, 1), result.count < 8_641 else { throw ValidationError("资源历史缓存记录超出读取边界") }
            let point = try JSONDecoder().decode(ResourcePoint.self, from: Data(bytes: bytes, count: Int(size)))
            try point.validate()
            guard point.connectionKey == key, point.nodeId == node.id, point.receivedAt == sqlite3_column_double(query, 0),
                  Int64(point.receivedAt / 10) == sqlite3_column_int64(query, 2) else { throw ValidationError("资源历史缓存记录与查询目标不一致") }
            result.append(point)
        }
        return result
    }

    private func failure(_ status: Int32) -> ValidationError { ValidationError("资源历史缓存操作未完成（SQLite \(status)），保留原数据") }
    private func checked(_ status: Int32, expected: Int32 = SQLITE_OK) throws { if status != expected { throw failure(status) } }
    private func execute(_ sql: String) throws { try checked(sqlite3_exec(database, sql, nil, nil, nil)) }
    private func prepare(_ sql: String) throws -> OpaquePointer {
        var statement: OpaquePointer?
        try checked(sqlite3_prepare_v2(database, sql, -1, &statement, nil))
        guard let statement else { throw failure(SQLITE_ERROR) }; return statement
    }
    private func integer(_ sql: String) throws -> Int64 {
        let statement = try prepare(sql); defer { sqlite3_finalize(statement) }
        try checked(sqlite3_step(statement), expected: SQLITE_ROW); return sqlite3_column_int64(statement, 0)
    }
    private func transaction<T>(_ body: () throws -> T) throws -> T {
        try execute("BEGIN IMMEDIATE")
        do { let result = try body(); try execute("COMMIT"); return result }
        catch { try? execute("ROLLBACK"); throw error }
    }
}
