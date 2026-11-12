import Foundation
import SparkCore

func sshBoundaryChecks() throws {
    let home = FileManager.default.temporaryDirectory.appendingPathComponent("spark-ssh-boundary-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: home.appendingPathComponent(".ssh/conf.d"), withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: home) }
    var failures: [String] = []
    // 汇总后报告，确保各项独立边界在RED阶段均真正执行。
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
    _ = try write("conf.d/10.conf", "Host target\n HostName 192.0.2.10\n User spark\n")
    let root = try write("config", "Include conf.d/*.conf\n")
    let beforeAddition = try SSHConfiguration.read(root, home: home)
    _ = try write("conf.d/00.conf", "Host target\n HostName 192.0.2.20\n")
    reject("新增更早匹配的Include文件须使预览失效") { try beforeAddition.validateUnchanged() }
    let empty = try write("empty", "Include conf.d/new*.conf\nHost target\n HostName 192.0.2.10\n")
    let beforeEmpty = try SSHConfiguration.read(empty, home: home)
    _ = try write("conf.d/new.conf", "User changed\n")
    reject("原空Include匹配集合出现文件须使预览失效") { try beforeEmpty.validateUnchanged() }
    for index in (0...5).reversed() {
        _ = try write("budget\(index)", index == 5 ? "Host budget\n HostName 192.0.2.30\n" : String(repeating: "Include budget\(index+1)\n", count: 5))
    }
    reject("重复Include的累计展开须有预算，不能只计去重文件") { _ = try SSHConfiguration.read(home.appendingPathComponent(".ssh/budget0"), home: home) }
    for directive in ["HostName 192.0.2.40 extra", "User spark extra", "Port 2222 extra", "IdentityFile key extra"] {
        let invalid = try write("single", "Host target\n " + directive + "\n")
        reject("单值SSH指令多余参数拒绝：" + directive.split(separator: " ")[0]) { _ = try SSHConfiguration.read(invalid, home: home) }
    }
    _ = try write("cluster", "Host hashname\n HostName 192.0.2.50\n")
    _ = try write("cluster#old.conf", "Host hashname\n HostName 192.0.2.51\n")
    let hashRoot = try write("hash-root", "Include cluster#old.conf\n")
    let hashProfile = try SSHConfiguration.read(hashRoot, home: home).resolve("hashname")
    check(hashProfile.host == "192.0.2.51", "词内井号须保留，不能改读另一Include文件")
    let escape = try write("escape", "Host target\n HostName 192.0.2.60\n IdentityFile \"/tmp/key\\z\"\n")
    let escaped = try SSHConfiguration.read(escape, home: home).resolve("target")
    check(escaped.identityFiles == ["/tmp/key\\z"], "OpenSSH未识别的反斜杠转义须保留")
    if !failures.isEmpty { fatalError("SSH边界检查失败：" + failures.joined(separator: "；")) }
}
