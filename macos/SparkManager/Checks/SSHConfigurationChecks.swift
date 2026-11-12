import Foundation
import SparkCore

func sshConfigurationChecks() throws {
    let home = FileManager.default.temporaryDirectory.appendingPathComponent("spark-ssh-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: home.appendingPathComponent(".ssh/Sync config"), withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: home) }
    func write(_ relative: String, _ contents: String) throws -> URL {
        let file = home.appendingPathComponent(relative)
        try Data(contents.utf8).write(to: file)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        return file
    }
    let included = try write(".ssh/Sync config/hosts", "Host DgxSpark1 DgxSparkAlias\n HostName 192.0.2.11\n User spark\n Port 2222\n IdentityFile \"~/.ssh/key space\"\nHost DgxSpark2\n HostName 192.0.2.12\n User worker\n")
    let root = try write(".ssh/config", "Include \"" + included.path + "\"\nHost Dgx* !DgxSpark2\n Port 2200\nHost *\n User fallback\n Port 22\n")
    let config = try SSHConfiguration.read(root, home: home)
    expect(config.aliases == ["DgxSpark1", "DgxSparkAlias", "DgxSpark2"], "带空格Include和多Host别名正确发现，通配符不伪造设备")
    let first = try config.resolve("DgxSpark1")
    expect(first.host == "192.0.2.11" && first.user == "spark" && first.port == 2222, "SSH字段采用首个匹配值")
    expect(first.identityFiles == ["~/.ssh/key space"], "SSH导入只读取密钥文件引用")
    let second = try config.resolve("DgxSpark2")
    expect(second.port == 22 && second.user == "worker", "否定Host模式阻止错误的通配默认值")
    let imported = try first.connection(id: "new-spark", group: "实验设备")
    expect(imported.host == first.host && imported.sshAlias == first.alias && imported.sshConfigFile == root.path && imported.identityFile.isEmpty && imported.group == "实验设备", "导入引用原SSH配置，保留完整身份文件选择")
    try config.validateUnchanged()
    _ = try write(".ssh/Sync config/hosts", "Host changed\n HostName 192.0.2.99\n")
    rejects("导入预览后Include变更必须重新读取") { try config.validateUnchanged() }

    _ = try write(".ssh/Sync config/hosts", "Host unrelated\n User wrong\n")
    let conditional = try write(".ssh/conditional", "Host target\n Include \"" + included.path + "\"\n User outer\n HostName 192.0.2.15\n")
    let conditionalProfile = try SSHConfiguration.read(conditional, home: home).resolve("target")
    expect(conditionalProfile.user == "outer", "Include返回后恢复外层Host匹配状态")
    let process = Process(); process.executableURL = URL(fileURLWithPath: "/usr/bin/ssh"); process.arguments = ["-G", "-F", conditional.path, "target"]
    let output = Pipe(); process.standardOutput = output; process.standardError = FileHandle.nullDevice
    try process.run(); let actual = String(data: output.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""; process.waitUntilExit()
    expect(process.terminationStatus == 0 && actual.contains("user " + conditionalProfile.user + "\n"), "条件Include语义与系统OpenSSH的离线解析一致")
    let globFirst = try write(".ssh/Sync config/01.conf", "User first\n")
    _ = try write(".ssh/Sync config/02.conf", "User second\n")
    let glob = try write(".ssh/glob", "Host globbed\n HostName 192.0.2.16\n Include \"Sync config/*.conf\"\n")
    let globbed = try SSHConfiguration.read(glob, home: home).resolve("globbed")
    expect(globbed.user == "first", "相对Include以用户.ssh目录定位，并按字典顺序读取")
    _ = globFirst
    let syntax = try write(".ssh/syntax", "Host = Equal\n HostName=192.0.2.17 # 注释\n User = \"spaceUser\"\n Port=2201\n")
    let equal = try SSHConfiguration.read(syntax, home: home).resolve("Equal")
    expect(equal.host == "192.0.2.17" && equal.user == "spaceUser" && equal.port == 2201, "SSH等号、引号与行尾注释正确解析")
    let bracket = try write(".ssh/bracket", "Host Gpu1\n HostName 192.0.2.19\nHost Gpu[12]\n User wrong\nHost *\n User correct\n")
    let bracketProfile = try SSHConfiguration.read(bracket, home: home).resolve("Gpu1")
    expect(bracketProfile.user == "correct", "SSH Host仅支持星号和问号通配，方括号不能按文件glob解释")
    let defaults = try write(".ssh/system-defaults", "Host *\n IdentityFile system-reference\n User default-user\n")
    let unmatched = try write(".ssh/unmatched", "Host target\n HostName 192.0.2.20\nHost other\n User ignored\n")
    let withDefaults = try SSHConfiguration.read(unmatched, home: home, systemDefaults: defaults).resolve("target")
    expect(withDefaults.identityFiles == ["system-reference"] && withDefaults.user == "default-user", "系统默认配置独立于用户配置末尾的Host状态")
    let cycle = try write(".ssh/cycle", "Include cycle\n")
    rejects("递归Include环拒绝读取") { _ = try SSHConfiguration.read(cycle, home: home) }
    let match = try write(".ssh/match", "Host a\n HostName 192.0.2.18\nMatch exec \"touch /tmp/never-run\"\n User changed\n")
    rejects("动态Match条件不执行且明确拒绝自动导入") { _ = try SSHConfiguration.read(match, home: home) }
    let invalid = try write(".ssh/invalid", "Host bad\n HostName \"unterminated\n")
    rejects("未闭合引号不能静默导入错误目标") { _ = try SSHConfiguration.read(invalid, home: home) }
    try FileManager.default.setAttributes([.posixPermissions: 0o666], ofItemAtPath: root.path)
    rejects("可被其他用户写入的SSH配置拒绝导入") { _ = try SSHConfiguration.read(root, home: home) }
}
