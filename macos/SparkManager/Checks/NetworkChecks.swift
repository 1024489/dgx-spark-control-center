import Foundation
import SparkCore

func networkChecks() throws {
    func point(_ uptime: Double, _ rx: UInt64?, _ tx: UInt64?, boot: String = "boot", up: Bool? = true) -> NetworkPoint {
        NetworkPoint(bootId: boot, uptimeSeconds: uptime, interfaces: ["eth0": NetworkCounters(rxBytes: rx, txBytes: tx, up: up)])
    }
    let before = point(100, 1_000, 2_000), current = point(110, 3_000, 5_000)
    expect(NetworkRates.calculate(previous: nil, current: current).isEmpty, "首次网络采样不把累计字节当速率")
    let rates = NetworkRates.calculate(previous: before, current: current)
    expect(rates["eth0"]?.rxBytesPerSecond == 200 && rates["eth0"]?.txBytesPerSecond == 300, "同次开机以单调运行时间计算收发字节每秒")
    expect(NetworkRates.calculate(previous: before, current: point(110, 3_000, 5_000, boot: "reboot")).isEmpty, "设备重启后网络差分未知")
    expect(NetworkRates.calculate(previous: before, current: point(131, 3_000, 5_000)).isEmpty, "网络间隔超过三轮时不跨缺口平均")
    expect(NetworkRates.calculate(previous: before, current: point(100, 3_000, 5_000)).isEmpty, "重复或回退运行时间不计算网络速率")
    expect(NetworkRates.calculate(previous: before, current: point(.nan, 3_000, 5_000)).isEmpty, "非有限运行时间拒绝计算")
    expect(NetworkRates.calculate(previous: before, current: point(110, 999, 5_000)).isEmpty, "网卡字节计数回退不能冒充零流量")
    expect(NetworkRates.calculate(previous: before, current: point(110, 3_000, nil)).isEmpty, "收发任一计数缺失时该接口速率未知")
    expect(NetworkRates.calculate(previous: before, current: point(110, 3_000, 5_000, up: false)).isEmpty, "物理网卡未启用时不提供速率")
    let added = NetworkPoint(bootId: "boot", uptimeSeconds: 110, interfaces: ["eth1": NetworkCounters(rxBytes: 10, txBytes: 20, up: true)])
    expect(NetworkRates.calculate(previous: before, current: added).isEmpty, "新出现的网卡必须积累自己的连续样本")
    let equal = NetworkRates.calculate(previous: before, current: point(110, 1_000, 2_000))
    expect(equal["eth0"]?.rxBytesPerSecond == 0 && equal["eth0"]?.txBytesPerSecond == 0, "连续有效的相同计数才表示零流量")
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let missing = try decoder.decode(NetworkCounters.self, from: Data(#"{"rx_bytes":-1,"tx_bytes":"bad","up":null}"#.utf8))
    expect(missing.rxBytes == nil && missing.txBytes == nil && missing.up == nil, "坏计数保留未知而不损害其余设备资源采样")
    let raw = Data(#"{"online":true,"memory":{},"services":[],"resources":{"sampled_at":100,"boot_id":"boot","uptime_seconds":100,"errors":{},"network":{"eth0":{"rx_bytes":1000,"tx_bytes":2000,"up":true}}}}"#.utf8)
    let sample = try DeviceSample.decode(raw)
    expect(sample.networkPoint?.interfaces["eth0"]?.rxBytes == 1_000, "实际探针network结构可由原生解码")
    let old = try DeviceSample.decode(Data(#"{"online":true,"memory":{},"services":[],"resources":{"sampled_at":100,"errors":{}}}"#.utf8))
    expect(old.networkPoint == nil && old.resources.network == nil, "旧响应没有网卡字段时保持兼容且显示未知")
}
