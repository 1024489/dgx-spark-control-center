import Foundation
import SparkCore

func connectionDiagnosticsChecks() throws {
    func sample(errors: [String: String] = [:], online: Bool = true, services: [[String: Any]] = []) throws -> DeviceSample {
        try DeviceSample.decode(JSONSerialization.data(withJSONObject: ["online": online, "resources": ["sampled_at": 1, "errors": errors], "memory": [:], "services": services]))
    }
    let empty = ConnectionDiagnostic(sample: try sample(), probes: [])
    expect(empty.sshConfirmed && !empty.hasWarnings, "空业务探针的SSH与响应成功不虚构业务验证")
    expect(!empty.message.contains("资源采样通过") && empty.message.contains("未配置业务探针"), "连接成功不宣称所有资源均采样成功")
    let partial = ConnectionDiagnostic(sample: try sample(errors: ["disk": "配置的磁盘路径不可读"]), probes: [])
    expect(partial.sshConfirmed && partial.hasWarnings && partial.resourceErrors["disk"] != nil, "磁盘错误保留SSH成功并标记采样缺项")
    expect(partial.message.contains("部分采样未完成") && partial.message.contains("磁盘"), "采样缺项有明确说明")
    let offline = ConnectionDiagnostic(sample: try sample(online: false), probes: [])
    expect(!offline.sshConfirmed && offline.hasWarnings, "未确认在线不能提升为连接通过")
    let probe = Probe(name: "问答", port: 8000, path: "/health")
    let unhealthy = ConnectionDiagnostic(sample: try sample(services: [["name": "问答", "healthy": false]]), probes: [probe])
    expect(unhealthy.sshConfirmed && unhealthy.hasWarnings && unhealthy.healthyProbeCount == 0, "业务探针失败与SSH失败区分")
    let wrong = ConnectionDiagnostic(sample: try sample(services: [["name": "其他", "healthy": true]]), probes: [probe])
    expect(!wrong.probeReportMatches && wrong.hasWarnings && wrong.message.contains("不一致"), "其他探针不能计为当前配置通过")
    let missing = ConnectionDiagnostic(sample: try sample(), probes: [probe])
    expect(!missing.probeReportMatches && missing.hasWarnings, "探针缺报不能显示全部通过")
    let healthy = ConnectionDiagnostic(sample: try sample(services: [["name": "问答", "healthy": true]]), probes: [probe])
    expect(healthy.probeReportMatches && !healthy.hasWarnings && healthy.healthyProbeCount == 1, "完整匹配的成功探针保留真实通过数")
}
