import Foundation

public enum SampleHealth: String, Codable {
    case fresh = "在线", unreachable = "不可达", unknown = "未知", stale = "采样过期"
    public static func classify(online: Bool, sampledAt: Double?, now: Double) -> Self {
        guard online else { return .unreachable }
        guard let time = sampledAt, time.isFinite, now.isFinite, time <= now + 5 else { return .unknown }
        return now - time > 30 ? .stale : .fresh
    }
    public static func resources(online: Bool, sampledAt: Double?, receivedAt: Double?, now: Double) -> Self {
        let received = classify(online: online, sampledAt: receivedAt, now: now)
        guard received == .fresh, let receivedAt else { return received }
        let arrival = classify(online: true, sampledAt: sampledAt, now: receivedAt)
        guard arrival == .fresh else { return arrival }
        return classify(online: true, sampledAt: sampledAt, now: now)
    }
}

public struct CPUPoint {
    public var bootId: String
    public var time: Double
    public var total: Double
    public var idle: Double
    public init(bootId: String, time: Double, total: Double, idle: Double) {
        self.bootId = bootId; self.time = time; self.total = total; self.idle = idle
    }
}

public enum CPURate {
    public static func percent(previous: CPUPoint?, current: CPUPoint) -> Double? {
        guard let p = previous, !current.bootId.isEmpty, current.bootId == p.bootId,
              current.time > p.time, current.time - p.time <= 30 else { return nil }
        let total = current.total - p.total, idle = current.idle - p.idle
        guard total.isFinite, idle.isFinite, total > 0, idle >= 0, idle <= total else { return nil }
        return 100 * (1 - idle / total)
    }
}

public struct DeviceSample: Decodable {
    public struct Memory: Decodable { public let total: Double?; public let available: Double?; public let used: Double?; public let swapUsed: Double? }
    public struct Resources: Decodable {
        public struct CPU: Decodable { public let total: Double; public let idle: Double }
        public struct GPU: Decodable { public let utilizationPercent: Double?; public let temperatureC: Double?; public let powerW: Double? }
        public struct Disk: Decodable { public let total: Double?; public let free: Double?; public let used: Double? }
        public let sampledAt: Double
        public let bootId: String?
        public let uptimeSeconds: Double?
        public let cpu: CPU?
        public let gpu: GPU?
        public let disk: Disk?
        public let network: [String: NetworkCounters]?
        public let errors: [String: String]
    }
    public struct Service: Decodable, Identifiable {
        public var id: String { name }
        public let name: String
        public let healthy: Bool
        public let numRequestsRunning: Double?
        public let numRequestsWaiting: Double?
        public let error: String?
    }
    public let online: Bool
    public let resources: Resources
    public let memory: Memory
    public let services: [Service]
    public var cpuPoint: CPUPoint? {
        guard let id = resources.bootId, let cpu = resources.cpu else { return nil }
        return CPUPoint(bootId: id, time: resources.sampledAt, total: cpu.total, idle: cpu.idle)
    }
    public var networkPoint: NetworkPoint? {
        guard let boot = resources.bootId, let uptime = resources.uptimeSeconds, let interfaces = resources.network else { return nil }
        return NetworkPoint(bootId: boot, uptimeSeconds: uptime, interfaces: interfaces)
    }
    public static func decode(_ data: Data) throws -> Self {
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(Self.self, from: data)
    }
}
