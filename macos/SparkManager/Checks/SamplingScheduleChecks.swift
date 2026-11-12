import Foundation
import SparkCore

func samplingScheduleChecks() throws {
    func connection(_ index: Int) -> NodeConnection {
        var value = node(); value.id = "n\(index)"; value.host = "192.0.2.\(index+10)"; return value
    }
    let nodes = (0..<6).map(connection)
    var schedule = SamplingSchedule()
    try schedule.synchronize(nodes)
    let first = try schedule.start(now: 100)
    expect(first.count == 4 && schedule.activeCount == 4, "最多同时保留四个采样租约")
    let duplicate = try schedule.start(now: 101, force: true)
    expect(duplicate.isEmpty, "手工刷新不能重复在途采样或突破并发限制")
    let accepted = try schedule.finish(first[0], succeeded: true, now: 102)
    expect(accepted && schedule.activeCount == 3, "一个设备完成即释放席位，不等整轮最慢设备")
    let fill = try schedule.start(now: 102)
    expect(fill.count == 1 && !Set(first.map { $0.node.id }).contains(fill[0].node.id), "已完成席位及时分配给尚未采样设备")
    let repeated = try schedule.finish(first[0], succeeded: true, now: 103)
    expect(!repeated, "重复回调不改变新在途任务")
    for lease in first.dropFirst() { _ = try schedule.finish(lease, succeeded: true, now: 103) }
    _ = try schedule.finish(fill[0], succeeded: true, now: 103)
    let last = try schedule.start(now: 103)
    expect(last.count == 1 && last[0].node.id == "n5", "健康设备的间隔不抢占尚未检查设备")
    _ = try schedule.finish(last[0], succeeded: true, now: 104)
    let beforeDue = try schedule.start(now: 111)
    expect(beforeDue.isEmpty, "成功采样完成后至少间隔十秒")
    let due = try schedule.start(now: 112)
    expect(due.count == 1, "每台设备独立到期，不要求整轮同时开始")

    var retry = SamplingSchedule(); try retry.synchronize([nodes[0],nodes[1]])
    let active = try retry.start(now: 0)
    _ = try retry.finish(active[0], succeeded: false, now: 1)
    _ = try retry.finish(active[1], succeeded: true, now: 1)
    expect(retry.states[nodes[0].id]?.failures == 1 && retry.states[nodes[0].id]?.nextAttemptUptime == 11, "首次连接失败保留正常重试间隔")
    let second = try retry.start(now: 11)
    for lease in second { _ = try retry.finish(lease, succeeded: lease.node.id != nodes[0].id, now: 12) }
    expect(retry.states[nodes[0].id]?.failures == 2 && retry.states[nodes[0].id]?.nextAttemptUptime == 32, "连续失败按设备退避二十秒")
    let healthy = try retry.start(now: 22)
    expect(healthy.count == 1 && healthy[0].node.id == nodes[1].id, "失败设备退避不妨碍健康设备更新")
    let forced = try retry.start(now: 23, force: true)
    expect(forced.count == 1 && forced[0].node.id == nodes[0].id, "手工重试可绕过该设备等待但不重复其他在途设备")
    _ = try retry.finish(forced[0], succeeded: true, now: 24)
    expect(retry.states[nodes[0].id]?.failures == 0 && retry.states[nodes[0].id]?.nextAttemptUptime == 34, "恢复成功后清零失败次数")

    var capped = SamplingSchedule(); try capped.synchronize([nodes[0]])
    var clock = 1.0
    var delays: [Double] = []
    for _ in 0..<8 {
        let lease = try capped.start(now: clock)[0]
        _ = try capped.finish(lease, succeeded: false, now: clock+1)
        let next = capped.states[nodes[0].id]!.nextAttemptUptime
        delays.append(next-clock-1); clock = next
    }
    expect(delays == [10,20,40,80,160,300,300,300], "失败退避最多五分钟，不能无限增长")

    var changed = nodes[0]; changed.host = "192.0.2.200"
    var replaced = SamplingSchedule(); try replaced.synchronize(nodes)
    let old = try replaced.start(now: 100)
    try replaced.synchronize([changed])
    let held = try replaced.start(now: 101)
    expect(held.isEmpty, "修改连接不会遗忘旧SSH仍占用的全局席位")
    let stale = try replaced.finish(old[0], succeeded: true, now: 102)
    expect(!stale, "旧连接结果只释放席位，不能更新新目标状态")
    let fresh = try replaced.start(now: 102)
    expect(fresh.count == 1 && fresh[0].node.host == changed.host, "旧席位释放后新目标可以立即检查")
    rejects("非有限调度时钟不能发起采样") { _ = try replaced.start(now: .nan) }
    var renamed = changed; renamed.label = "改名"; renamed.group = "分组"
    try replaced.synchronize([renamed])
    let renamedResult = try replaced.finish(fresh[0], succeeded: true, now: 103)
    expect(renamedResult, "仅改名和分组不使真实连接结果失效")
    var readded = SamplingSchedule(); try readded.synchronize([nodes[0]])
    let running = try readded.start(now: 0)[0]
    try readded.synchronize([]); try readded.synchronize([nodes[0]])
    let duplicateTarget = try readded.start(now: 1, force: true)
    expect(duplicateTarget.isEmpty, "删除重加同目标也不能重复原在途SSH采样")
    var newID = nodes[0]; newID.id = "replacement"
    try readded.synchronize([newID])
    let duplicateEndpoint = try readded.start(now: 2)
    expect(duplicateEndpoint.isEmpty, "重新登记同一主机端口的新ID仍等待原在途连接结束")
    _ = try readded.finish(running, succeeded: true, now: 3)
    let nextTarget = try readded.start(now: 3)
    expect(nextTarget.count == 1 && nextTarget[0].node.id == newID.id, "原连接退出后新登记目标可以采样")
    var cancelled = SamplingSchedule(); try cancelled.synchronize([nodes[0]])
    let failedLease = try cancelled.start(now: 0)[0]
    _ = try cancelled.finish(failedLease, succeeded: false, now: 1)
    let cancelledLease = try cancelled.start(now: 11)[0]
    let released = try cancelled.cancel(cancelledLease, now: 12)
    expect(released && cancelled.activeCount == 0 && cancelled.states[nodes[0].id]?.failures == 1, "用户取消释放租约但不伪造设备失败或清零旧故障")
    let resumed = try cancelled.start(now: 12)
    expect(resumed.count == 1, "恢复监控后已取消目标可以重新检查")
    let oldCancel = try cancelled.cancel(cancelledLease, now: 13)
    expect(!oldCancel && cancelled.activeCount == 1, "重复旧取消不能释放新采样租约")
}
