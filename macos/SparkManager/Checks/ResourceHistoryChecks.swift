import Foundation
import SparkCore

func resourceHistoryChecks() throws {
    let base = 1_790_000_000.0
    func sample(_ time: Double, boot: String = "boot", rx: Int = 1_000, gpu: Int = 25, disabled: Bool = false) throws -> DeviceSample {
        let extra = disabled ? #", "eth1":{"rx_bytes":0,"tx_bytes":0,"up":false}"# : ""
        return try DeviceSample.decode(Data("""
        {"online":true,"memory":{"total":8589934592,"used":4294967296,"swap_used":1073741824},"services":[],"resources":{"sampled_at":\(time),"boot_id":"\(boot)","uptime_seconds":\(time-base+100),"cpu":{"total":\(Int(time-base)*10+1000),"idle":\(Int(time-base)*5+500)},"gpu":{"utilization_percent":\(gpu),"temperature_c":42,"power_w":35},"disk":{"free":107374182400},"network":{"eth0":{"rx_bytes":\(rx),"tx_bytes":\(rx),"up":true}\(extra)},"errors":{}}}
        """.utf8))
    }
    let original = node(), firstSample = try sample(base), nextSample = try sample(base+10, rx: 3_000)
    let first = try ResourcePoint.capture(node: original, sample: firstSample, previous: nil, receivedAt: base+1)
    let next = try ResourcePoint.capture(node: original, sample: nextSample, previous: firstSample, receivedAt: base+11)
    expect(first.value(.cpuPercent) == nil && first.value(.rxMiBPerSecond) == nil, "历史首点未知差分不补零")
    expect(next.value(.cpuPercent) == 50 && next.value(.memoryGiB) == 4 && next.value(.swapGiB) == 1, "历史只保留已观察的资源数值并统一单位")
    expect(next.value(.rxMiBPerSecond) == 200.0/1_048_576 && next.sampledAt == base+10, "网络历史按MiB每秒并保留设备采样时间")
    let withDisabled = try ResourcePoint.capture(node: original, sample: sample(base+10, rx: 3_000, disabled: true), previous: sample(base, disabled: true), receivedAt: base+11)
    expect(withDisabled.value(.rxMiBPerSecond) == 200.0/1_048_576, "未使用的停用网口不抹掉连续启用物理网口的合计速率")
    let failed = try ResourcePoint.capture(node: original, sample: nil, previous: nextSample, receivedAt: base+21)
    expect(failed.health == .unreachable && ResourceMetric.allCases.allSatisfy { failed.value($0) == nil }, "失联历史点保留缺口而不伪装健康或零值")
    let stale = try ResourcePoint.capture(node: original, sample: firstSample, previous: nil, receivedAt: base+50)
    expect(stale.health == .stale && stale.value(.gpuPercent) == nil, "设备时钟或响应过期不画成当前正常资源")
    let future = try ResourcePoint.capture(node: original, sample: nextSample, previous: nil, receivedAt: base)
    expect(future.health == .unknown && future.value(.memoryGiB) == nil, "设备时钟明显超前时资源历史标为未知")
    var rename = original; rename.label = "新名称"; rename.group = "新分组"
    let originalKey = try ResourcePoint.connectionKey(original), renamedKey = try ResourcePoint.connectionKey(rename)
    expect(renamedKey == originalKey, "改名和分组不割裂同一连接的历史")
    var changed = original; changed.host = "192.0.2.90"
    let changedKey = try ResourcePoint.connectionKey(changed)
    expect(changedKey != originalKey, "同ID更换实际主机不能继承旧设备历史")
    let afterGap = try ResourcePoint.capture(node: original, sample: sample(base+40), previous: nil, receivedAt: base+41)
    let reboot = try ResourcePoint.capture(node: original, sample: sample(base+50, boot: "new-boot"), previous: nil, receivedAt: base+51)
    let plot = ResourceSeries.plot([first, next, failed, afterGap, reboot], metric: .memoryGiB)
    expect(plot.count == 4 && Set(plot.map(\.segment)).count == 3, "折线在失联与开机身份变化处断开")
    expect(ResourceSeries.plot([first, afterGap], metric: .memoryGiB).map(\.segment) == [0,1], "未记录失败点的长采样缺口也不能连线")
    let missed = try ResourcePoint.capture(node: original, sample: sample(base+20), previous: nil, receivedAt: base+21)
    expect(ResourceSeries.plot([first, missed], metric: .memoryGiB).map(\.segment) == [0,1], "超过采样周期及容差的丢点必须断线，不能等到状态过期才断线")
    var buffer = ResourceWriteBuffer()
    let coalescedWrites = try buffer.enqueue([first,next], activeNodes: [original])
    expect(coalescedWrites && buffer.count == 1, "缓存忙时每个当前连接最多积压一个最新观察并报告中间丢点")
    _ = try buffer.enqueue([first], activeNodes: [original])
    expect(buffer.drain() == [next] && buffer.count == 0, "迟到旧观察不能覆盖队列中新样本，提取后队列清空")
    _ = try buffer.enqueue([first], activeNodes: [original])
    _ = try buffer.enqueue([], activeNodes: [changed])
    expect(buffer.count == 0, "待写队列随当前连接目标裁剪，连接变更不会无限积压旧目标")
    let invalidGPU = try ResourcePoint.capture(node: original, sample: sample(base, gpu: 101), previous: nil, receivedAt: base+1)
    expect(invalidGPU.value(.gpuPercent) == nil && invalidGPU.value(.memoryGiB) == 4, "坏指标单独保留未知，不损害其他历史指标")

    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-resource-"+UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: directory) }
    let store = try ResourceHistoryStore(directory: directory)
    try store.append(first, now: base+60); try store.append(next, now: base+60); try store.append(failed, now: base+60)
    let read = try store.query(node: original, from: base, to: base+60)
    expect(read == [first,next,failed], "SQLite历史按观察时间精确往返并保留失败点")
    let reopened = try ResourceHistoryStore(directory: directory)
    let reread = try reopened.query(node: original, from: base, to: base+60)
    expect(reread == read, "另一个缓存实例可回读相同持久历史")
    let foreignRead = try reopened.query(node: changed, from: base, to: base+60)
    expect(foreignRead.isEmpty, "历史查询绑定完整连接目标，不能混入同ID旧主机")
    let replacement = try ResourcePoint.capture(node: original, sample: sample(base+12), previous: nil, receivedAt: base+13)
    try store.append(replacement, now: base+60)
    let coalesced = try store.query(node: original, from: base, to: base+60)
    expect(coalesced == [first,replacement,failed], "同10秒观察槽只保留最后一次，手工高频刷新不无限扩张缓存")
    let fresh = try ResourcePoint.capture(node: original, sample: sample(base+86_450), previous: nil, receivedAt: base+86_451)
    try store.append(fresh, now: base+86_460)
    let retained = try store.query(node: original, from: base+61, to: base+86_460)
    expect(retained == [fresh], "追加时清理超过24小时的旧观察，不补造历史")
    rejects("未来观察不能污染资源历史") { try store.append(fresh, now: base+100) }
    rejects("非有限历史查询不得进入SQLite") { _ = try store.query(node: original, from: .nan, to: base) }
    rejects("反向时间范围明确拒绝") { _ = try store.query(node: original, from: base+1, to: base) }
    rejects("历史查询范围不能超过24小时") { _ = try store.query(node: original, from: base, to: base+86_401) }
    let mode = try FileManager.default.attributesOfItem(atPath: store.databaseURL.path)[.posixPermissions] as? NSNumber
    expect(mode?.intValue == 0o600, "资源历史SQLite使用私有权限")
    let reader = try ResourceHistoryStore.openReadOnly(directory: directory)
    let readOnlyPoints = try reader.query(node: original, from: base+61, to: base+86_460)
    expect(readOnlyPoints == [fresh], "只读缓存实例可读取原有资源观察")
    rejects("只读缓存实例在数据库层拒绝追加") { try reader.append(fresh, now: base+86_460) }
    let absent = directory.appendingPathComponent("absent")
    rejects("只读缓存不创建缺失目录和替代数据库") { _ = try ResourceHistoryStore.openReadOnly(directory: absent) }
    expect(!FileManager.default.fileExists(atPath: absent.path), "只读打开失败后缺失目录保持缺失")
    let emptyDirectory = directory.appendingPathComponent("empty")
    try FileManager.default.createDirectory(at: emptyDirectory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    rejects("只读缓存不创建缺失数据库") { _ = try ResourceHistoryStore.openReadOnly(directory: emptyDirectory) }
    let emptyFile = emptyDirectory.appendingPathComponent("resource-history.sqlite")
    expect(!FileManager.default.fileExists(atPath: emptyFile.path), "只读打开失败后数据库保持缺失")
    FileManager.default.createFile(atPath: emptyFile.path, contents: Data(), attributes: [.posixPermissions: 0o600])
    rejects("只读缓存不迁移既有空文件") { _ = try ResourceHistoryStore.openReadOnly(directory: emptyDirectory) }
    let emptyBytes = try Data(contentsOf: emptyFile)
    expect(emptyBytes.isEmpty, "只读验收拒绝空文件后原字节未变")
    let linked = FileManager.default.temporaryDirectory.appendingPathComponent("spark-resource-link-"+UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: linked) }
    try FileManager.default.createSymbolicLink(at: linked, withDestinationURL: directory)
    rejects("资源缓存目录不能经符号链接写入其他位置") { _ = try ResourceHistoryStore(directory: linked) }
}
