import Foundation
import SparkCore

func sshForegroundChecks() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("spark-ssh-foreground-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: root) }
    let file = root.appendingPathComponent("config")
    try Data(("Host *\n ControlMaster auto\n ControlPath " + root.appendingPathComponent("unowned.sock").path + "\n ControlPersist yes\n ForkAfterAuthentication yes\n StdinNull yes\n").utf8).write(to: file)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
    var target = node(); target.sshConfigFile = file.path
    let options = ["ControlMaster=no","ControlPath=none","ControlPersist=no","ForkAfterAuthentication=no","StdinNull=no"]
    for arguments in [try SSHCommand.readOnly(target), try SSHCommand.control(target)] {
        expect(options.allSatisfy(arguments.contains), "采样与管理命令均禁止继承未受管后台master并保留stdin")
        let process = Process(); process.executableURL = URL(fileURLWithPath: "/usr/bin/ssh"); process.arguments = ["-G"]+arguments
        let output = Pipe(); process.standardOutput = output; process.standardError = FileHandle.nullDevice
        try process.run(); let data = output.fileHandleForReading.readDataToEndOfFile(); process.waitUntilExit()
        let text = String(data: data, encoding: .utf8) ?? ""
        expect(process.terminationStatus == 0 && ["controlmaster false\n","controlpersist no\n","forkafterauthentication no\n","stdinnull no\n"].allSatisfy(text.contains), "系统OpenSSH离线解析实际覆盖profile中的后台运行选项")
        expect(!text.contains("unowned.sock"), "实际ControlPath不复用其他程序的连接")
    }
}
