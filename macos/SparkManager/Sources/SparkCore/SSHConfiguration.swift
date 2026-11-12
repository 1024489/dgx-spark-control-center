import Foundation
import CryptoKit
import Darwin

public struct SSHImportProfile: Identifiable {
    public var id: String { alias }
    public let alias: String
    public let host: String
    public let user: String
    public let port: Int
    public let identityFiles: [String]
    public let declared: Bool
    public let configurationFile: String?
    let representable: Bool
    let options: [String: [String]]

    public func connection(id: String = UUID().uuidString, group: String? = nil) throws -> NodeConnection {
        guard declared, representable else { throw ValidationError("此SSH预览来源不能表示为实际连接，请手工核对") }
        let value = NodeConnection(id: id, label: alias, host: host, user: user, sshAlias: alias, sshPort: port, group: group, sshConfigFile: configurationFile)
        try value.validate()
        return value
    }
}

public enum SSHImportSelection {
    private static func target(_ node: NodeConnection) -> String { node.host.lowercased() + ":\(node.sshPort)" }
    public static func all(_ candidates: [NodeConnection]) -> Set<String> {
        var targets = Set<String>(), selected = Set<String>()
        for node in candidates where targets.insert(target(node)).inserted { selected.insert(node.id) }
        return selected
    }
    public static func selecting(_ node: NodeConnection, among candidates: [NodeConnection], selected: Set<String>) -> Set<String> {
        Set(candidates.filter { selected.contains($0.id) && target($0) != target(node) }.map(\.id)).union([node.id])
    }
}

private indirect enum SSHDirective {
    case option(String, [String])
    case include([[SSHDirective]])
}

public struct SSHConfiguration {
    public let aliases: [String]
    public let notices: [String]
    public let file: URL
    let home: URL
    private let directives: [SSHDirective]
    private let sources: [String: (resolved: String, digest: String)]
    private let includeSets: [String: [String]]
    private let rootPresence: [String: Bool]
    private let connectionReference: String?
    private let representable: Bool

    public static func read(_ file: URL, home: URL = FileManager.default.homeDirectoryForCurrentUser, systemDefaults: URL? = nil) throws -> SSHConfiguration {
        var sources: [String: (resolved: String, digest: String)] = [:]
        var notices: [String] = []
        var aliases: [String] = []
        var total = 0, expansions = 0, parsedLines = 0
        var includeSets: [String: [String]] = [:]
        func readFile(_ url: URL, system: Bool, stack: [String]) throws -> [SSHDirective] {
            expansions += 1
            guard expansions <= 512 else { throw ValidationError("SSH Include累计展开超过读取上限") }
            let path = url.standardizedFileURL.path
            let resolved = url.resolvingSymlinksInPath().path
            guard stack.count < 16, !stack.contains(resolved), sources.count < 64 || sources[path] != nil else { throw ValidationError("SSH Include存在循环或超过读取上限") }
            let data = try sourceData(url)
            if sources[path] == nil { total += data.count }
            guard total <= 4 * 1_048_576 else { throw ValidationError("SSH配置总大小超过上限") }
            sources[path] = (resolved, digest(data))
            guard let text = String(data: data, encoding: .utf8), !text.utf8.contains(0) else { throw ValidationError("SSH配置须为有效文本") }
            var result: [SSHDirective] = []
            for line in text.components(separatedBy: .newlines) {
                parsedLines += 1
                guard parsedLines <= 16_384 else { throw ValidationError("SSH配置累计指令超过读取上限") }
                let stripped = line.trimmingCharacters(in: .whitespaces)
                if stripped.isEmpty || stripped.hasPrefix("#") { continue }
                let boundary = stripped.firstIndex { $0 == " " || $0 == "\t" || $0 == "=" } ?? stripped.endIndex
                let key = String(stripped[..<boundary]).lowercased()
                guard key.range(of: "^[a-z][a-z0-9]*$", options: .regularExpression) != nil else { throw ValidationError("SSH配置包含无效指令") }
                var rest = String(stripped[boundary...]).trimmingCharacters(in: .whitespaces)
                if rest.hasPrefix("=") { rest.removeFirst() }
                let values = try tokens(rest)
                guard !values.isEmpty else { throw ValidationError("SSH配置指令缺少参数") }
                if ["hostname", "user", "port", "identityfile", "hostkeyalias", "canonicalizehostname"].contains(key), values.count != 1 { throw ValidationError("SSH单值指令包含多余参数") }
                if key == "match" { throw ValidationError("SSH配置包含动态Match条件，当前不能自动导入；请手工核对连接") }
                if key == "include" {
                    var children: [[SSHDirective]] = []
                    for value in values {
                        let pattern = try includePath(value, home: home, system: system)
                        let paths = try includeMatches(pattern)
                        if let previous = includeSets[pattern], previous != paths { throw ValidationError("SSH Include在读取期间变化，请重新预览") }
                        includeSets[pattern] = paths
                        guard includeSets.count <= 512 else { throw ValidationError("SSH Include模式超过读取上限") }
                        if paths.isEmpty { notices.append("部分Include未匹配到配置文件，请核对导入来源。") }
                        for child in paths { children.append(try readFile(URL(fileURLWithPath: child), system: system, stack: stack + [resolved])) }
                    }
                    result.append(.include(children))
                } else {
                    if key == "host" {
                        guard values.count <= 256, values.allSatisfy({ $0.count <= 512 }) else { throw ValidationError("SSH Host模式超过读取上限") }
                        for value in values where concreteAlias(value) && !aliases.contains(value) { aliases.append(value) }
                        guard aliases.count <= 256 else { throw ValidationError("SSH Host条目超过预览上限") }
                    }
                    result.append(.option(key, values))
                }
            }
            return result
        }
        var roots: [[SSHDirective]] = []
        var rootPresence = [file.path: FileManager.default.fileExists(atPath: file.path)]
        if rootPresence[file.path] == true { roots.append(try readFile(file, system: false, stack: [])) }
        else if systemDefaults == nil { throw ValidationError("所选SSH配置不存在") }
        if let systemDefaults {
            rootPresence[systemDefaults.path] = FileManager.default.fileExists(atPath: systemDefaults.path)
            if rootPresence[systemDefaults.path] == true { roots.append(try readFile(systemDefaults, system: true, stack: [])) }
        }
        let standardRoots = file.standardizedFileURL == home.appendingPathComponent(".ssh/config").standardizedFileURL && systemDefaults?.standardizedFileURL.path == "/etc/ssh/ssh_config"
        return SSHConfiguration(aliases: aliases, notices: Array(Set(notices)).sorted(), file: file, home: home, directives: [.include(roots)], sources: sources, includeSets: includeSets,
            rootPresence: rootPresence, connectionReference: systemDefaults == nil ? file.standardizedFileURL.path : nil, representable: systemDefaults == nil || standardRoots)
    }

    public func validateUnchanged() throws {
        for (path, present) in rootPresence {
            guard FileManager.default.fileExists(atPath: path) == present else { throw ValidationError("SSH根配置的存在状态变化，请重新读取") }
        }
        for (pattern, previous) in includeSets {
            guard try Self.includeMatches(pattern) == previous else { throw ValidationError("SSH Include匹配集合已变化，请重新读取") }
        }
        for (path, source) in sources {
            let url = URL(fileURLWithPath: path)
            guard url.resolvingSymlinksInPath().path == source.resolved, Self.digest(try Self.sourceData(url)) == source.digest else {
                throw ValidationError("SSH配置在预览后已变化，请重新读取")
            }
        }
    }

    public func resolve(_ alias: String) throws -> SSHImportProfile {
        guard Self.concreteAlias(alias) else { throw ValidationError("请选择具体SSH Host别名") }
        let (options, declared) = evaluated(alias)
        let template = options["hostname"]?.first ?? alias
        let host = template.replacingOccurrences(of: "%h", with: alias).replacingOccurrences(of: "%n", with: alias)
        let user = options["user"]?.first ?? NSUserName()
        guard let port = Int(options["port"]?.first ?? "22") else { throw ValidationError("SSH端口配置无效") }
        let canonical = options["canonicalizehostname"]?.first?.lowercased() ?? "no"
        guard ["no", "false"].contains(canonical) else { throw ValidationError("动态主机名规范化需要手工核对，未自动导入") }
        try NodeConnection(id: "preview", label: alias, host: host, user: user, sshPort: port).validate()
        return SSHImportProfile(alias: alias, host: host, user: user, port: port, identityFiles: options["identityfile"] ?? [], declared: declared, configurationFile: connectionReference, representable: representable, options: options)
    }

    public func hostKeyLookup(for node: NodeConnection) throws -> KnownHostLookup {
        try node.validate()
        let nodeReference = node.sshConfigFile.map { URL(fileURLWithPath: ($0 as NSString).expandingTildeInPath).standardizedFileURL.path }
        guard representable, nodeReference == connectionReference else { throw ValidationError("指纹查询来源与这台设备实际SSH配置不一致") }
        let alias = node.sshAlias.isEmpty ? node.host : node.sshAlias
        let (options, _) = evaluated(alias)
        guard ["no", "false"].contains(options["canonicalizehostname"]?.first?.lowercased() ?? "no") else { throw ValidationError("动态主机名规范化的指纹来源需要手工核对") }
        let target: String
        var revocationTarget: String?
        if let keyAlias = options["hostkeyalias"]?.first {
            guard Self.concreteAlias(keyAlias) else { throw ValidationError("此主机密钥别名需要手工核对") }
            target = keyAlias
        } else {
            target = node.sshPort == 22 ? node.host.lowercased() : "[" + node.host.lowercased() + "]:\(node.sshPort)"
            if node.sshPort != 22 { revocationTarget = node.host.lowercased() }
        }
        var files: [String] = []
        for (key, defaults) in [("userknownhostsfile", ["~/.ssh/known_hosts", "~/.ssh/known_hosts2"]), ("globalknownhostsfile", ["/etc/ssh/ssh_known_hosts", "/etc/ssh/ssh_known_hosts2"])] {
            let values = options[key] ?? defaults
            if values == ["none"] { continue }
            for value in values {
                let expanded = try hostFilePath(value, node: node, alias: alias)
                if !files.contains(expanded) { files.append(expanded) }
            }
        }
        guard files.count <= 32 else { throw ValidationError("主机指纹库超过读取上限") }
        var warnings = notices
        if let command = options["knownhostscommand"], command != ["none"] { warnings.append("SSH另有主机密钥查询来源；此处只展示文件记录，未运行额外查询命令。") }
        if let dns = options["verifyhostkeydns"]?.first, dns != "no" { warnings.append("SSH另启用了DNS主机密钥验证；此处未查询DNS记录。") }
        if let revoked = options["revokedhostkeys"]?.first, revoked.lowercased() != "none" { warnings.append("SSH另有吊销库或KRL；此处未核对该吊销来源，文件记录不代表有效信任。") }
        return KnownHostLookup(target: target, files: files, notices: warnings, revocationTarget: revocationTarget)
    }

    private func hostFilePath(_ text: String, node: NodeConnection, alias: String) throws -> String {
        let text = text.replacingOccurrences(of: "${HOME}", with: home.path)
        let values = Array(text)
        let replacements = [Character("d"): home.path, "h": node.host, "n": alias, "p": String(node.sshPort), "r": node.user, "u": NSUserName(), "%": "%"]
        var expanded = "", index = 0
        while index < values.count {
            if values[index] == "%" {
                index += 1
                guard index < values.count, let value = replacements[values[index]] else { throw ValidationError("指纹库路径包含未支持的变量，请手工核对") }
                expanded += value
            } else { expanded.append(values[index]) }
            index += 1
        }
        guard !expanded.contains("$"), !expanded.unicodeScalars.contains(where: { $0.value < 32 }), expanded.count <= 4096 else { throw ValidationError("指纹库路径无效或使用了动态变量") }
        if expanded.hasPrefix("~/") { expanded = home.appendingPathComponent(String(expanded.dropFirst(2))).path }
        guard !expanded.hasPrefix("~") else { throw ValidationError("指纹库使用了其他用户目录，请手工核对") }
        if !expanded.hasPrefix("/") { expanded = FileManager.default.currentDirectoryPath + "/" + expanded }
        return expanded
    }

    func evaluated(_ alias: String) -> ([String: [String]], Bool) {
        var options: [String: [String]] = [:]
        var declared = false
        func visit(_ rules: [SSHDirective]) {
            var active = true
            for rule in rules {
                switch rule {
                case .option("host", let patterns):
                    let positives = patterns.filter { !$0.hasPrefix("!") }
                    active = positives.contains { Self.hostMatches($0, alias) } && !patterns.filter { $0.hasPrefix("!") }.contains { Self.hostMatches(String($0.dropFirst()), alias) }
                    if active && patterns.contains(alias) { declared = true }
                case .include(let children): if active { for child in children { visit(child) } }
                case .option(let key, let values):
                    if active {
                        if key == "identityfile" { options[key, default: []] += values }
                        else if options[key] == nil { options[key] = values }
                    }
                }
            }
        }
        visit(directives)
        return (options, declared)
    }

    private static func concreteAlias(_ value: String) -> Bool {
        value.range(of: "^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$", options: .regularExpression) != nil
    }

    private static func hostMatches(_ pattern: String, _ host: String) -> Bool {
        let characters = Array(host)
        var previous = Array(repeating: false, count: characters.count + 1); previous[0] = true
        for token in pattern {
            var current = Array(repeating: false, count: characters.count + 1)
            if token == "*" { current[0] = previous[0] }
            for index in characters.indices {
                current[index + 1] = token == "*" ? previous[index + 1] || current[index] : previous[index] && (token == "?" || token == characters[index])
            }
            previous = current
        }
        return previous[characters.count]
    }

    private static func sourceData(_ file: URL) throws -> Data {
        var info = stat()
        let path = file.resolvingSymlinksInPath().path
        guard lstat(path, &info) == 0, info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG),
              info.st_uid == geteuid() || info.st_uid == 0, info.st_mode & 0o022 == 0,
              info.st_size >= 0, info.st_size <= 1_048_576 else { throw ValidationError("SSH配置身份、权限或大小不符合读取要求") }
        let data = try Data(contentsOf: URL(fileURLWithPath: path))
        guard data.count <= 1_048_576 else { throw ValidationError("SSH配置超过读取上限") }
        return data
    }

    private static func digest(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }

    private static func includePath(_ value: String, home: URL, system: Bool) throws -> String {
        var value = value.replacingOccurrences(of: "${HOME}", with: home.path).replacingOccurrences(of: "%d", with: home.path)
        guard !value.contains("%"), !value.contains("$"), !value.hasPrefix("~") || value.hasPrefix("~/") else { throw ValidationError("此Include使用动态路径，需要手工核对") }
        if value.hasPrefix("~/") { value = home.appendingPathComponent(String(value.dropFirst(2))).path }
        if !value.hasPrefix("/") { value = (system ? URL(fileURLWithPath: "/etc/ssh") : home.appendingPathComponent(".ssh")).appendingPathComponent(value).path }
        return value
    }

    private static func includeMatches(_ pattern: String) throws -> [String] {
        var found = glob_t()
        let status = Darwin.glob(pattern, 0, nil, &found)
        defer { globfree(&found) }
        if status == GLOB_NOMATCH { return [] }
        guard status == 0, found.gl_pathc <= 512 else { throw ValidationError("SSH Include路径无法读取或超过匹配上限") }
        return (0..<Int(found.gl_pathc)).map { String(cString: found.gl_pathv[$0]!) }.sorted()
    }

    private static func tokens(_ text: String) throws -> [String] {
        let input = Array(text)
        var values: [String] = [], index = 0
        while index < input.count {
            if input[index] == " " || input[index] == "\t" || input[index] == "\r" { index += 1; continue }
            if input[index] == "#" { break }
            var value = ""
            var quote: Character?
            while index < input.count {
                let character = input[index]
                if character == "\\", index + 1 < input.count,
                   [Character("\\"), "\"", "'"].contains(input[index + 1]) || (quote == nil && input[index + 1] == " ") {
                    value.append(input[index + 1]); index += 2; continue
                }
                if quote == nil && (character == " " || character == "\t" || character == "\r") { break }
                if let current = quote, character == current { quote = nil }
                else if quote == nil && (character == "\"" || character == "'") { quote = character }
                else { value.append(character) }
                index += 1
            }
            guard quote == nil else { throw ValidationError("SSH配置的引号未闭合") }
            values.append(value)
        }
        return values
    }
}
