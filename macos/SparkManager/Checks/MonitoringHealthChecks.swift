import Foundation
import SparkCore

func monitoringHealthChecks() {
    expect(SampleHealth.resources(online: true, sampledAt: 100, receivedAt: 101, now: 105) == .fresh, "资源摘要同时要求设备与本机接收时间新鲜")
    expect(SampleHealth.resources(online: false, sampledAt: 100, receivedAt: 101, now: 105) == .unreachable, "失败响应不能因保留旧接收时间而显示在线")
    expect(SampleHealth.resources(online: true, sampledAt: nil, receivedAt: 101, now: 105) == .unknown, "缺设备时间的响应不计入新鲜资源")
    expect(SampleHealth.resources(online: true, sampledAt: 110, receivedAt: 101, now: 105) == .unknown, "设备时钟明显超前时菜单摘要不能显示正常")
    expect(SampleHealth.resources(online: true, sampledAt: 60, receivedAt: 101, now: 105) == .stale, "本机刚收到过期设备采样也应标过期")
    expect(SampleHealth.resources(online: true, sampledAt: 100, receivedAt: 101, now: 140) == .stale, "无后续响应的旧采样会过期")
    expect(SampleHealth.resources(online: true, sampledAt: 100, receivedAt: 129, now: 150) == .stale, "迟到但抵达时尚新鲜的设备采样也必须相对当前时间继续老化")
    expect(SampleHealth.resources(online: true, sampledAt: 100, receivedAt: nil, now: 105) == .unknown, "缺接收时间保持未知")
}
