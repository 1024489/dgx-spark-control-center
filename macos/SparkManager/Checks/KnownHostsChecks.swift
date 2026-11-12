import Foundation
import CryptoKit
import SparkCore

func knownHostsChecks() throws {
    let home = FileManager.default.temporaryDirectory.appendingPathComponent("spark-hostkeys-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: home.appendingPathComponent(".ssh"), withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: home) }
    var blob = Data([0, 0, 0, 11]); blob.append(Data("ssh-ed25519".utf8)); blob.append(Data([0, 0, 0, 32])); blob.append(contentsOf: UInt8(0)..<UInt8(32))
    let key = "ssh-ed25519 " + blob.base64EncodedString()
    let salt = Data(repeating: 3, count: 20)
    let hash = Data(HMAC<Insecure.SHA1>.authenticationCode(for: Data("hashed.example".utf8), using: SymmetricKey(data: salt))).base64EncodedString()
    let hostfile = home.appendingPathComponent(".ssh/known_hosts")
    let data = Data(("fixture.example " + key + "\n[fixture.example]:2222 " + key + "\n@revoked revoked.example " + key + "\n@cert-authority ca.example " + key + "\n|1|" + salt.base64EncodedString() + "|" + hash + " " + key + "\n").utf8)
    try data.write(to: hostfile)
    let configFile = home.appendingPathComponent(".ssh/config")
    try Data(("Host fixture\n HostName fixture.example\n User spark\n UserKnownHostsFile \"" + hostfile.path + "\"\n GlobalKnownHostsFile none\n").utf8).write(to: configFile)
    let config = try SSHConfiguration.read(configFile, home: home)
    var node = try config.resolve("fixture").connection(id: "fixture")
    let lookup = try config.hostKeyLookup(for: node)
    expect(lookup.target == "fixture.example" && lookup.files == [hostfile.path], "指纹定位使用实际主机和配置的指纹库")
    let report = try KnownHostInspector.inspect(lookup)
    expect(report.keys.count == 1 && report.keys[0].fingerprint == "SHA256:ZkAslGjFiUHdGf/WUL8rQvkib4PTvQatUV0OUQSncCA", "固定只读ssh-keygen查询返回独立SHA256指纹")
    expect(report.keys[0].kind == .host && report.keys[0].algorithm == "ED25519", "普通主机记录与算法明确")
    node.sshPort = 2222
    let portLookup = try config.hostKeyLookup(for: node)
    expect(portLookup.target == "[fixture.example]:2222", "非默认端口按OpenSSH主机库格式定位")
    let portReport = try KnownHostInspector.inspect(portLookup)
    expect(portReport.keys.count == 1, "非默认端口记录能够读取")
    node.host = "hashed.example"; node.sshPort = 22
    let hashed = try KnownHostInspector.inspect(config.hostKeyLookup(for: node))
    expect(hashed.keys.count == 1 && hashed.keys[0].fingerprint == report.keys[0].fingerprint, "已哈希主机名由OpenSSH原生查询匹配")
    node.host = "revoked.example"
    let revoked = try KnownHostInspector.inspect(config.hostKeyLookup(for: node))
    expect(revoked.keys.count == 1 && revoked.keys[0].kind == .revoked, "已吊销主机记录不会显示为普通主机信任")
    node.host = "ca.example"
    let ca = try KnownHostInspector.inspect(config.hostKeyLookup(for: node))
    expect(ca.keys.count == 1 && ca.keys[0].kind == .certificateAuthority, "CA指纹不冒充服务器实际主机指纹")
    node.host = "absent.example"
    let absent = try KnownHostInspector.inspect(config.hostKeyLookup(for: node))
    expect(absent.keys.isEmpty, "未找到记录保留未配置状态")
    let after = try Data(contentsOf: hostfile)
    expect(after == data, "指纹查询未写入或删除主机信任记录")
    try FileManager.default.setAttributes([.posixPermissions: 0o000], ofItemAtPath: hostfile.path)
    rejects("指纹库不可读取不能伪装成未保存记录") { _ = try KnownHostInspector.inspect(config.hostKeyLookup(for: node)) }
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: hostfile.path)
    let aliasConfig = home.appendingPathComponent(".ssh/alias")
    try Data(("Host fixture\n HostKeyAlias fixture.example\n UserKnownHostsFile \"" + hostfile.path + "\"\n GlobalKnownHostsFile none\n KnownHostsCommand /never/executed\n").utf8).write(to: aliasConfig)
    let aliasReader = try SSHConfiguration.read(aliasConfig, home: home)
    node.host = "different.example"; node.sshPort = 2222
    node.sshConfigFile = aliasConfig.path
    let aliasLookup = try aliasReader.hostKeyLookup(for: node)
    expect(aliasLookup.target == "fixture.example" && !aliasLookup.notices.isEmpty, "HostKeyAlias覆盖端口定位，额外主机查询来源明确说明且不执行")
}
