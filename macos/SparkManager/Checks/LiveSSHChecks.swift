import Foundation
import CryptoKit
import Darwin
import SparkCore

func requireLiveSSHCoverage(expected: [NodeConnection], sampled: [String]) throws {
    guard !expected.isEmpty, sampled.count == expected.count, Set(sampled) == Set(expected.map(\.id)) else { throw ValidationError("SSH导入引用未完成全部原登记节点的实际采样") }
}

func registeredSSHImport(_ candidate: NodeConnection, in nodes: [NodeConnection]) throws -> NodeConnection? {
    let matches = nodes.filter {
        $0.user == candidate.user && $0.sshPort == candidate.sshPort &&
        ($0.host.lowercased() == candidate.host.lowercased() || !$0.sshAlias.isEmpty && $0.sshAlias == candidate.sshAlias)
    }
    guard matches.count <= 1 else { throw ValidationError("SSH导入别名对应多个原登记目标，不能自动选择") }
    return matches.first
}

func requireSameLiveSSHDevice(expected: String?, actual: String?) throws {
    guard let expected, let actual, UUID(uuidString: expected) != nil, expected == actual else {
        throw ValidationError("SSH导入连接与原登记连接未取得相同的有效启动标识")
    }
}

@MainActor
func liveSSHImportChecks(configurationURL: URL, programURL: URL) async throws {
    let original = try Data(contentsOf: configurationURL)
    let current = try ConnectionConfig.decode(original)
    let home = FileManager.default.homeDirectoryForCurrentUser
    let source = try SSHConfiguration.read(home.appendingPathComponent(".ssh/config"), systemDefaults: URL(fileURLWithPath: "/etc/ssh/ssh_config"))
    let program = try String(contentsOf: programURL, encoding: .utf8)
    func checksum(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
    func reader(_ node: NodeConnection) throws -> SSHConfiguration {
        let file = node.sshConfigFile.map { URL(fileURLWithPath: ($0 as NSString).expandingTildeInPath) } ?? home.appendingPathComponent(".ssh/config")
        return try SSHConfiguration.read(file, systemDefaults: node.sshConfigFile == nil ? URL(fileURLWithPath: "/etc/ssh/ssh_config") : nil)
    }
    var fingerprints: [[String: Any]] = []
    var baselineBoots: [String: String] = [:]
    var originals: [String: Data] = [:]
    var missing = Set<String>()
    func capture(_ lookup: KnownHostLookup) throws {
        for file in lookup.files {
            let url = URL(fileURLWithPath: file).resolvingSymlinksInPath()
            let descriptor = open(url.path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW)
            if descriptor < 0 {
                guard errno == ENOENT, originals[file] == nil else { throw ValidationError("指纹库无法取得一致的验收快照") }
                missing.insert(file); continue
            }
            let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
            defer { try? handle.close() }
            var info = stat()
            guard fstat(descriptor, &info) == 0, info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG), info.st_size <= 4 * 1_048_576 else { throw ValidationError("指纹库快照只允许有界普通文件") }
            let data = try handle.read(upToCount: 4 * 1_048_576 + 1) ?? Data()
            guard data.count <= 4 * 1_048_576, data.count == info.st_size, !missing.contains(file) else { throw ValidationError("指纹库在验收准备期间变化") }
            if let before = originals[file], before != data { throw ValidationError("指纹库在验收准备期间变化") }
            originals[file] = data
        }
    }
    for node in current.nodes {
        let configuration = try reader(node)
        let lookup = try configuration.hostKeyLookup(for: node)
        let report = try KnownHostInspector.inspect(lookup)
        try capture(lookup)
        try configuration.validateUnchanged()
        let baseline = try await ReadOnlySampler.sample(node: node, program: program)
        guard baseline.online, let boot = baseline.resources.bootId, UUID(uuidString: boot) != nil else { throw ValidationError("原登记连接未取得有效的设备启动标识") }
        baselineBoots[node.id] = boot
        fingerprints.append(["node_id": node.id, "lookup": report.target, "notices": report.notices,
            "keys": report.keys.map { ["algorithm": $0.algorithm, "fingerprint": $0.fingerprint, "kind": $0.kind.rawValue, "file": $0.sourceFile, "line": $0.line, "lookup_target": $0.lookupTarget] as [String: Any] }])
        print(node.label + "：已读取本机保存的\(report.keys.count)项指纹文件记录；未核对远端实际公钥。")
    }
    var imported: [[String: Any]] = []
    var sampled: [String] = []
    for alias in source.aliases {
        let node = try source.resolve(alias).connection()
        guard let registered = try registeredSSHImport(node, in: current.nodes), !sampled.contains(registered.id) else { continue }
        let lookup = try source.hostKeyLookup(for: node)
        _ = try KnownHostInspector.inspect(lookup)
        try capture(lookup)
        let sample = try await ReadOnlySampler.sample(node: node, program: program)
        guard sample.online, (sample.memory.total ?? 0) > 0 else { throw ValidationError("SSH导入引用未取得有效的实际采样") }
        try requireSameLiveSSHDevice(expected: baselineBoots[registered.id], actual: sample.resources.bootId)
        sampled.append(registered.id)
        imported.append(["node_id": registered.id, "alias": alias, "host": node.host, "user": node.user, "port": node.sshPort, "ssh_config_file": node.sshConfigFile as Any? ?? NSNull(), "sample_received": true, "boot_id_matches_original": true, "boot_id": sample.resources.bootId as Any? ?? NSNull()])
        print(alias + "：从实际SSH配置解析的连接已只读采样成功，未保存导入登记。")
    }
    try requireLiveSSHCoverage(expected: current.nodes, sampled: sampled)
    guard let head = current.nodes.first(where: { $0.id == current.controllerNodeId }) else { throw ValidationError("没有找到原协调连接") }
    let headReader = try reader(head)
    let lookup = try headReader.hostKeyLookup(for: head)
    let saved = try KnownHostInspector.inspect(lookup)
    guard saved.keys.contains(where: { $0.kind == .host }) else { throw ValidationError("原节点没有可用于隔离异常验收的主机文件记录") }
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-ssh-live-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    func quote(_ value: String) -> String { "\"" + value.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\"") + "\"" }
    func write(_ name: String, _ data: Data) throws -> URL {
        let file = directory.appendingPathComponent(name)
        try data.write(to: file); try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        return file
    }
    var blob = Data([0, 0, 0, 11]); blob.append(Data("ssh-ed25519".utf8)); blob.append(Data([0, 0, 0, 32])); blob.append(contentsOf: UInt8(0)..<UInt8(32))
    let conflict = try write("known_hosts", Data((lookup.target + " ssh-ed25519 " + blob.base64EncodedString() + "\n").utf8))
    let common = "Host *\n HostKeyAlias " + quote(lookup.target) + "\n GlobalKnownHostsFile none\n UpdateHostKeys no\n"
    let mismatch = try write("mismatch.conf", Data((common + " HostKeyAlgorithms ssh-ed25519\n UserKnownHostsFile " + quote(conflict.path) + "\n").utf8))
    var changed = head; changed.sshConfigFile = mismatch.path
    var hostRejected = false
    do { _ = try await ReadOnlySampler.sample(node: changed, program: program) }
    catch {
        guard error.localizedDescription.contains("主机指纹") else { throw error }
        hostRejected = true
    }
    guard hostRejected else { throw ValidationError("隔离冲突指纹未被拒绝，验收未完成") }
    let authConfig = common + " UserKnownHostsFile " + lookup.files.map(quote).joined(separator: " ") + "\n IdentityAgent none\n IdentityFile none\n PubkeyAuthentication no\n PasswordAuthentication no\n KbdInteractiveAuthentication no\n GSSAPIAuthentication no\n HostbasedAuthentication no\n"
    let unauthenticated = try write("no-auth.conf", Data(authConfig.utf8))
    changed = head; changed.identityFile = ""; changed.sshConfigFile = unauthenticated.path
    var authenticationRejected = false
    do { _ = try await ReadOnlySampler.sample(node: changed, program: program) }
    catch {
        guard error.localizedDescription.contains("认证未通过") else { throw error }
        authenticationRejected = true
    }
    guard authenticationRejected else { throw ValidationError("无认证方法的隔离连接未被拒绝，验收未完成") }
    try source.validateUnchanged(); try headReader.validateUnchanged()
    guard try Data(contentsOf: configurationURL) == original else { throw ValidationError("正式连接文件在验收期间变化") }
    for (file, data) in originals {
        guard try Data(contentsOf: URL(fileURLWithPath: file)) == data else { throw ValidationError("主机指纹库在验收期间变化，保留现场重新核对") }
    }
    for file in missing { guard !FileManager.default.fileExists(atPath: file) else { throw ValidationError("原本缺失的主机指纹库在验收期间出现") } }
    let receipt: [String: Any] = ["version": 1, "configuration_sha256": checksum(original), "configuration_unchanged": true, "known_host_files_unchanged": true,
        "imported_previews": imported, "fingerprint_reports": fingerprints, "isolated_host_key_conflict_rejected": hostRejected,
        "isolated_authentication_failure_rejected": authenticationRejected, "connections_saved": false, "model_load_requested": false,
        "known_host_file_digests": originals.mapValues(checksum), "known_host_files_initially_missing": missing.sorted(), "expected_node_ids": current.nodes.map(\.id), "sampled_node_ids": sampled]
    let destination = home.appendingPathComponent("Library/Application Support/SparkManager/native-ssh-import-" + UUID().uuidString + ".local.json")
    try JSONSerialization.data(withJSONObject: receipt, options: [.prettyPrinted, .sortedKeys]).write(to: destination, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: destination.path)
    print("SSH导入与指纹实连通过：隔离指纹冲突及认证失败准确拒绝，正式连接和指纹库字节未变。证据：" + destination.lastPathComponent)
}
