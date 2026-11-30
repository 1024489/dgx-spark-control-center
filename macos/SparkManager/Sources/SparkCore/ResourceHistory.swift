import Foundation
import CryptoKit

public enum ResourceMetric: String, Codable, CaseIterable, Identifiable {
    case cpuPercent, gpuPercent, memoryGiB, swapGiB, temperatureC, powerW, diskFreeGiB, diskTotalGiB, rxMiBPerSecond, txMiBPerSecond
    public var id: String { rawValue }
}

public struct ResourcePoint: Codable, Equatable {
    public let connectionKey: String
    public let nodeId: String
    public let receivedAt: Double
    public let sampledAt: Double?
    public let bootId: String?
    public let health: SampleHealth
    private let values: [String: Double]
    public func value(_ metric: ResourceMetric) -> Double? { values[metric.rawValue] }

    public static func connectionKey(_ node: NodeConnection) throws -> String {
        try node.validate()
        var target = node; target.label = ""; target.group = nil
        let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys]
        return SHA256.hash(data: try encoder.encode(target)).map { String(format: "%02x", $0) }.joined()
    }

    public static func capture(node: NodeConnection, sample: DeviceSample?, previous: DeviceSample?, receivedAt: Double) throws -> ResourcePoint {
        guard validTime(receivedAt) else { throw ValidationError("资源观察时间无效") }
        let observed = sample?.resources.sampledAt.flatMapTime
        let health = SampleHealth.classify(online: sample?.online == true, sampledAt: observed, now: receivedAt)
        var values: [String: Double] = [:]
        func add(_ metric: ResourceMetric, _ value: Double?, divisor: Double = 1, maximum: Double = .greatestFiniteMagnitude) {
            if let value, value.isFinite, value >= 0, value <= maximum { values[metric.rawValue] = value / divisor }
        }
        if health == .fresh, let sample {
            add(.cpuPercent, sample.cpuPoint.flatMap { CPURate.percent(previous: previous?.cpuPoint, current: $0) }, maximum: 100)
            add(.gpuPercent, sample.resources.gpu?.utilizationPercent, maximum: 100)
            add(.memoryGiB, sample.memory.used, divisor: 1_073_741_824)
            add(.swapGiB, sample.memory.swapUsed, divisor: 1_073_741_824)
            add(.temperatureC, sample.resources.gpu?.temperatureC)
            add(.powerW, sample.resources.gpu?.powerW)
            add(.diskFreeGiB, sample.resources.disk?.free, divisor: 1_073_741_824)
            add(.diskTotalGiB, sample.resources.disk?.total, divisor: 1_073_741_824)
            if let current = sample.networkPoint, let prior = previous?.networkPoint, !current.interfaces.isEmpty,
               Set(current.interfaces.keys) == Set(prior.interfaces.keys),
               current.interfaces.values.allSatisfy({ $0.up != nil }), prior.interfaces.values.allSatisfy({ $0.up != nil }) {
                let rates = NetworkRates.calculate(previous: prior, current: current)
                let active = Set(current.interfaces.filter { $0.value.up == true }.keys)
                let previousActive = Set(prior.interfaces.filter { $0.value.up == true }.keys)
                if !active.isEmpty, active == previousActive, rates.count == active.count {
                    add(.rxMiBPerSecond, rates.values.reduce(0) { $0 + $1.rxBytesPerSecond }, divisor: 1_048_576)
                    add(.txMiBPerSecond, rates.values.reduce(0) { $0 + $1.txBytesPerSecond }, divisor: 1_048_576)
                }
            }
        }
        let boot = sample?.resources.bootId.flatMap { !$0.isEmpty && $0.count <= 128 ? $0 : nil }
        let point = ResourcePoint(connectionKey: try connectionKey(node), nodeId: node.id, receivedAt: receivedAt, sampledAt: observed, bootId: boot, health: health, values: values)
        try point.validate(); return point
    }

    static func validTime(_ value: Double) -> Bool { value.isFinite && value >= 0 && value < 253_402_300_800 }
    func validate() throws {
        guard Self.validTime(receivedAt), sampledAt.map(Self.validTime) ?? true,
              connectionKey.range(of: "^[a-f0-9]{64}$", options: .regularExpression) != nil,
              nodeId.range(of: "^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$", options: .regularExpression) != nil,
              bootId.map({ !$0.isEmpty && $0.count <= 128 }) ?? true,
              (health == .fresh || values.isEmpty), values.count <= ResourceMetric.allCases.count,
              values.allSatisfy({ ResourceMetric(rawValue: $0.key) != nil && $0.value.isFinite && $0.value >= 0 }),
              [.cpuPercent, .gpuPercent].allSatisfy({ value($0).map { $0 <= 100 } ?? true }),
              health != .fresh || SampleHealth.classify(online: true, sampledAt: sampledAt, now: receivedAt) == .fresh else {
            throw ValidationError("资源历史记录无效，保留原缓存待核对")
        }
    }
}

private extension Double {
    var flatMapTime: Double? { ResourcePoint.validTime(self) ? self : nil }
}

public struct ResourcePlotPoint: Identifiable {
    public var id: String { "\(segment):\(time)" }
    public let time: Double
    public let value: Double
    public let segment: Int
}

public enum ResourceSeries {
    public static func plot(_ points: [ResourcePoint], metric: ResourceMetric) -> [ResourcePlotPoint] {
        var result: [ResourcePlotPoint] = [], previous: ResourcePoint?, segment = 0
        for point in points.sorted(by: { $0.receivedAt < $1.receivedAt }) {
            guard point.health == .fresh, let value = point.value(metric), value.isFinite else { previous = nil; continue }
            let continuous = previous.map {
                $0.connectionKey == point.connectionKey && $0.bootId != nil && $0.bootId == point.bootId &&
                point.receivedAt > $0.receivedAt && point.receivedAt - $0.receivedAt <= 15
            } ?? false
            if !result.isEmpty && !continuous { segment += 1 }
            result.append(ResourcePlotPoint(time: point.receivedAt, value: value, segment: segment)); previous = point
        }
        return result
    }
}

public struct ResourceWriteBuffer {
    private var pending: [String: ResourcePoint] = [:]
    public var count: Int { pending.count }
    public init() {}
    public mutating func enqueue(_ points: [ResourcePoint], activeNodes: [NodeConnection]) throws -> Bool {
        try ConnectionConfig(nodes: activeNodes).validate()
        let active = Set(try activeNodes.map(ResourcePoint.connectionKey))
        pending = pending.filter { active.contains($0.key) }
        var coalesced = false
        for point in points {
            try point.validate()
            guard active.contains(point.connectionKey) else { continue }
            if let old = pending[point.connectionKey] {
                guard point.receivedAt > old.receivedAt else { continue }
                coalesced = coalesced || Int64(point.receivedAt / 10) != Int64(old.receivedAt / 10)
            }
            pending[point.connectionKey] = point
        }
        return coalesced
    }
    public mutating func drain() -> [ResourcePoint] {
        let points = pending.values.sorted { $0.receivedAt < $1.receivedAt }
        pending.removeAll(); return points
    }
}
