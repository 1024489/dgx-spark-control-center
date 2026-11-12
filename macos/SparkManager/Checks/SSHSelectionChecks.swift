import Foundation
import SparkCore

func sshSelectionChecks() throws {
    var primary = node(); primary.id = "primary"; primary.host = "spark.example"
    var alias = primary; alias.id = "alias"; alias.host = "SPARK.EXAMPLE"; alias.sshAlias = "OtherAlias"
    var other = primary; other.id = "other"; other.host = "other.example"
    var port = primary; port.id = "port"; port.sshPort = 2222
    let candidates = [primary, alias, other, port]
    let all = SSHImportSelection.all(candidates)
    expect(all == [primary.id, other.id, port.id], "选择全部时同目标只采用首个别名，不同端口保留")
    let selected = candidates.filter { all.contains($0.id) }
    try ConnectionConfig(nodes: selected).validate()
    expect(selected.count == 3, "全部选择可形成实际可保存的整批配置")
    let switched = SSHImportSelection.selecting(alias, among: candidates, selected: all)
    expect(switched.contains(alias.id) && !switched.contains(primary.id) && switched.contains(other.id) && switched.contains(port.id), "同目标别名互斥切换，保留其他目标")
    try ConnectionConfig(nodes: candidates.filter { switched.contains($0.id) }).validate()
    let fresh = SSHImportSelection.selecting(primary, among: candidates, selected: ["stale-id"])
    expect(fresh == [primary.id], "新来源候选不保留失效选择")
    rejects("SSH实连验收不能仅覆盖一个登记节点") { try requireLiveSSHCoverage(expected: [primary, other], sampled: [primary.id]) }
    rejects("SSH实连验收不能重复一个节点冒充完整覆盖") { try requireLiveSSHCoverage(expected: [primary, other], sampled: [primary.id, primary.id]) }
    try requireLiveSSHCoverage(expected: [primary, other], sampled: [primary.id, other.id])
}
