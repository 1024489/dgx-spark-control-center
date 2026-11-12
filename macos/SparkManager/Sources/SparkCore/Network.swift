import Foundation

public struct NetworkCounters: Decodable, Equatable {
    public let rxBytes: UInt64?
    public let txBytes: UInt64?
    public let up: Bool?
    public init(rxBytes: UInt64?, txBytes: UInt64?, up: Bool?) { self.rxBytes = rxBytes; self.txBytes = txBytes; self.up = up }
    private enum CodingKeys: String, CodingKey { case rxBytes, txBytes, up }
    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        rxBytes = try? values.decode(UInt64.self, forKey: .rxBytes)
        txBytes = try? values.decode(UInt64.self, forKey: .txBytes)
        up = try? values.decode(Bool.self, forKey: .up)
    }
}

public struct NetworkPoint {
    public let bootId: String
    public let uptimeSeconds: Double
    public let interfaces: [String: NetworkCounters]
    public init(bootId: String, uptimeSeconds: Double, interfaces: [String: NetworkCounters]) {
        self.bootId = bootId; self.uptimeSeconds = uptimeSeconds; self.interfaces = interfaces
    }
}

public struct NetworkRate: Equatable {
    public let rxBytesPerSecond: Double
    public let txBytesPerSecond: Double
}

public enum NetworkRates {
    public static func calculate(previous: NetworkPoint?, current: NetworkPoint) -> [String: NetworkRate] {
        guard let previous, !current.bootId.isEmpty, current.bootId == previous.bootId,
              current.uptimeSeconds.isFinite, previous.uptimeSeconds.isFinite, previous.uptimeSeconds >= 0,
              current.uptimeSeconds > previous.uptimeSeconds, current.uptimeSeconds - previous.uptimeSeconds <= 30,
              current.interfaces.count <= 128 else { return [:] }
        let elapsed = current.uptimeSeconds - previous.uptimeSeconds
        var rates: [String: NetworkRate] = [:]
        for (name, counters) in current.interfaces {
            guard let old = previous.interfaces[name], old.up == true, counters.up == true,
                  let rx = counters.rxBytes, let tx = counters.txBytes, let oldRX = old.rxBytes, let oldTX = old.txBytes,
                  rx >= oldRX, tx >= oldTX else { continue }
            rates[name] = NetworkRate(rxBytesPerSecond: Double(rx - oldRX) / elapsed, txBytesPerSecond: Double(tx - oldTX) / elapsed)
        }
        return rates
    }
}
