import Foundation
import SparkCore

func acceptanceWorkspaceChecks() throws {
    let base = FileManager.default.temporaryDirectory.resolvingSymlinksInPath().appendingPathComponent("spark-acceptance-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: base, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: base) }
    let normal = base.appendingPathComponent("normal")
    let unchanged = try AcceptanceWorkspace.resolve(arguments: ["SparkManager"], defaultDirectory: normal)
    expect(unchanged == normal, "正常启动保持正式数据目录")
    rejects("验收参数缺路径") { _ = try AcceptanceWorkspace.resolve(arguments: ["app", "--acceptance-directory"], defaultDirectory: normal) }
    rejects("等号形式不能被当作正常启动") { _ = try AcceptanceWorkspace.resolve(arguments: ["app", "--acceptance-directory="+base.path], defaultDirectory: normal) }
    rejects("相对路径不能启动验收") { _ = try AcceptanceWorkspace.resolve(arguments: ["app", "--acceptance-directory", "relative"], defaultDirectory: normal) }
    rejects("未标记目录不能接管为验收") { _ = try AcceptanceWorkspace.resolve(arguments: ["app", "--acceptance-directory", base.path], defaultDirectory: normal) }
    try Data("sparkmanager.acceptance.v1\n".utf8).write(to: base.appendingPathComponent(".sparkmanager-acceptance"))
    let chosen = try AcceptanceWorkspace.resolve(arguments: ["app", "--acceptance-directory", base.path], defaultDirectory: normal)
    expect(chosen.path == base.path, "仅显式指定且标记的私有目录进入验收")
    rejects("独立参数与等号形式混用也须拒绝") { _ = try AcceptanceWorkspace.resolve(arguments: ["app", "--acceptance-directory", base.path, "--acceptance-directory=/other"], defaultDirectory: normal) }
    rejects("不能用正式目录作为验收目录") { _ = try AcceptanceWorkspace.resolve(arguments: ["app", "--acceptance-directory", base.path], defaultDirectory: base) }
    rejects("重复验收参数不猜测选择") { _ = try AcceptanceWorkspace.resolve(arguments: ["app", "--acceptance-directory", base.path, "--acceptance-directory", base.path], defaultDirectory: normal) }
    let link = base.appendingPathComponent("link")
    try FileManager.default.createSymbolicLink(at: link, withDestinationURL: base)
    rejects("验收目录不跟随符号链接") { _ = try AcceptanceWorkspace.resolve(arguments: ["app", "--acceptance-directory", link.path], defaultDirectory: normal) }
    try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: base.path)
    rejects("非私有验收目录拒绝启动") { _ = try AcceptanceWorkspace.resolve(arguments: ["app", "--acceptance-directory", base.path], defaultDirectory: normal) }
    try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: base.path)
    expect(!FileManager.default.fileExists(atPath: normal.path), "验收检查不创建或修改默认目录")
    let key = "acceptance-check-"+UUID().uuidString
    let standardBefore = UserDefaults.standard.object(forKey: key) as? String
    let preferences = try AcceptanceWorkspace.preferences(directory: base, defaultDirectory: normal)
    preferences.set("isolated", forKey: key)
    defer { preferences.removeObject(forKey: key) }
    let reopened = try AcceptanceWorkspace.preferences(directory: base, defaultDirectory: normal)
    expect(reopened.string(forKey: key) == "isolated", "同一验收目录重开保留隔离偏好")
    expect(UserDefaults.standard.string(forKey: key) == standardBefore, "验收偏好不写入正式偏好")
    let other = try AcceptanceWorkspace.preferences(directory: base.appendingPathComponent("other"), defaultDirectory: normal)
    expect(other.string(forKey: key) == nil, "不同验收目录不共用偏好")
}
