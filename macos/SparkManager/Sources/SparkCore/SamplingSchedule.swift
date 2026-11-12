import Foundation

public struct SamplingLease: Hashable {
    public let id: UUID
    public let node: NodeConnection
    public let connectionKey: String
    public let startedAt: Double
}

public struct SamplingState: Equatable {
    public let failures: Int
    public let inFlight: Bool
    public let nextAttemptUptime: Double
}

public struct SamplingSchedule {
    public static let parallelLimit = 4
    private struct Entry {
        var node: NodeConnection
        let key: String
        var failures = 0
        var next = 0.0
        var lastStarted = -Double.infinity
        var lease: UUID?
    }
    private var entries: [String: Entry] = [:]
    private var active: [UUID: SamplingLease] = [:]
    public var activeCount: Int { active.count }
    public var states: [String: SamplingState] {
        entries.mapValues { SamplingState(failures: $0.failures, inFlight: $0.lease != nil, nextAttemptUptime: $0.next) }
    }
    public init() {}

    public mutating func synchronize(_ nodes: [NodeConnection]) throws {
        try ConnectionConfig(nodes: nodes).validate()
        var updated: [String: Entry] = [:]
        for node in nodes {
            let key = try ResourcePoint.connectionKey(node)
            if var existing = entries[node.id], existing.key == key {
                existing.node = node; updated[node.id] = existing
            } else { updated[node.id] = Entry(node: node, key: key) }
        }
        // 已启动的旧目标仍占用席位，直到其真实回调释放。
        entries = updated
    }

    public mutating func start(now: Double, force: Bool = false) throws -> [SamplingLease] {
        try clock(now)
        if force {
            for id in entries.keys where entries[id]?.lease == nil { entries[id]?.next = now }
        }
        let busyTargets = Set(active.values.map { target($0.node) })
        let due = entries.values.filter { $0.lease == nil && $0.next <= now && !busyTargets.contains(target($0.node)) }.sorted {
            if $0.next != $1.next { return $0.next < $1.next }
            if $0.lastStarted != $1.lastStarted { return $0.lastStarted < $1.lastStarted }
            return $0.node.id < $1.node.id
        }
        var issued: [SamplingLease] = []
        for entry in due.prefix(max(0, Self.parallelLimit-active.count)) {
            let lease = SamplingLease(id: UUID(), node: entry.node, connectionKey: entry.key, startedAt: now)
            entries[entry.node.id]?.lease = lease.id; entries[entry.node.id]?.lastStarted = now
            active[lease.id] = lease; issued.append(lease)
        }
        return issued
    }

    public mutating func finish(_ lease: SamplingLease, succeeded: Bool, now: Double) throws -> Bool {
        guard var entry = try release(lease, now: now) else { return false }
        if succeeded { entry.failures = 0; entry.next = now+10 }
        else {
            entry.failures = min(6, entry.failures+1)
            entry.next = now + [10.0,20,40,80,160,300][entry.failures-1]
        }
        entries[lease.node.id] = entry; return true
    }

    public mutating func cancel(_ lease: SamplingLease, now: Double) throws -> Bool {
        guard var entry = try release(lease, now: now) else { return false }
        entry.next = now; entries[lease.node.id] = entry; return true
    }

    private mutating func release(_ lease: SamplingLease, now: Double) throws -> Entry? {
        try clock(now)
        guard now >= lease.startedAt else { throw ValidationError("采样回调的单调时钟回退") }
        guard active[lease.id] == lease else { return nil }
        active.removeValue(forKey: lease.id)
        guard var entry = entries[lease.node.id], entry.key == lease.connectionKey, entry.lease == lease.id else { return nil }
        entry.lease = nil; return entry
    }

    private func clock(_ now: Double) throws {
        guard now.isFinite, now >= 0 else { throw ValidationError("采样调度需要有效单调时钟") }
    }
    private func target(_ node: NodeConnection) -> String { node.host.lowercased() + ":\(node.sshPort)" }
}
