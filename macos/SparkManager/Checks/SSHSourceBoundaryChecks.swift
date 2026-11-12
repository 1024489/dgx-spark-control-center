import Foundation
import SparkCore

func sshSourceBoundaryChecks() throws {
    let home = FileManager.default.temporaryDirectory.appendingPathComponent("spark-ssh-source-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: home.appendingPathComponent(".ssh"), withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: home) }
    var failures: [String] = []
    func check(_ value: Bool, _ label: String) { checks += 1; if !value { failures.append(label) } }
    func reject(_ label: String, _ body: () throws -> Void) {
        checks += 1
        do { try body(); failures.append(label) } catch { }
    }
    func write(_ name: String, _ value: String) throws -> URL {
        let file = home.appendingPathComponent(".ssh/" + name)
        try Data(value.utf8).write(to: file)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        return file
    }
    let user = try write("config", "Host target\n HostName fixture.example\n User spark\n")
    let defaults = try write("defaults", "Host *\n IdentityFile system-key\n")
    let virtual = try SSHConfiguration.read(user, home: home, systemDefaults: defaults)
    reject("任意双根组合不能导入为忽略系统defaults的-F单文件连接") { _ = try virtual.resolve("target").connection() }
    let missingUser = home.appendingPathComponent(".ssh/missing-user")
    let absentUser = try SSHConfiguration.read(missingUser, home: home, systemDefaults: defaults)
    _ = try write("missing-user", "Host target\n HostName changed.example\n")
    reject("预览时缺失的用户根配置出现须使来源失效") { try absentUser.validateUnchanged() }
    let missingSystem = home.appendingPathComponent(".ssh/missing-system")
    let absentSystem = try SSHConfiguration.read(user, home: home, systemDefaults: missingSystem)
    _ = try write("missing-system", "Host *\n User changed\n")
    reject("预览时缺失的系统根配置出现须使来源失效") { try absentSystem.validateUnchanged() }
    let standard = try SSHConfiguration.read(user, home: home, systemDefaults: URL(fileURLWithPath: "/etc/ssh/ssh_config"))
    let standardNode = try standard.resolve("target").connection(id: "canonical")
    check(standardNode.sshConfigFile == nil, "标准用户加系统来源生成默认SSH连接，不误加-F")
    let other = try write("other", "Host target\n HostKeyAlias another\n")
    let explicit = try SSHConfiguration.read(user, home: home).resolve("target").connection(id: "explicit")
    reject("指纹定位不能使用与实际连接不同的SSH配置") { _ = try SSHConfiguration.read(other, home: home).hostKeyLookup(for: explicit) }

    var blob = Data([0, 0, 0, 11]); blob.append(Data("ssh-ed25519".utf8)); blob.append(Data([0, 0, 0, 32])); blob.append(contentsOf: UInt8(0)..<UInt8(32))
    let key = "ssh-ed25519 " + blob.base64EncodedString()
    let keys = try write("known_hosts", "[fixture.example]:2222 " + key + "\n@revoked fixture.example " + key + "\n")
    let keyConfig = try write("port", "Host fixture\n HostName fixture.example\n User spark\n Port 2222\n UserKnownHostsFile \"" + keys.path + "\"\n GlobalKnownHostsFile none\n RevokedHostKeys /not/read/by/this/page\n")
    let keyReader = try SSHConfiguration.read(keyConfig, home: home)
    let portNode = try keyReader.resolve("fixture").connection()
    let lookup = try keyReader.hostKeyLookup(for: portNode)
    let report = try KnownHostInspector.inspect(lookup)
    check(report.keys.contains(where: { $0.kind == .host }) && report.keys.contains(where: { $0.kind == .revoked }), "非22端口须同时展示裸主机名的全端口吊销记录")
    check(report.notices.contains(where: { $0.contains("吊销") }), "额外吊销库未读取时必须说明来源限制")
    if !failures.isEmpty { fatalError("SSH来源边界失败：" + failures.joined(separator: "；")) }
}
