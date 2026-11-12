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
    public let configurationFile: String
    let options: [String: [String]]

    public func connection(id: String = UUID().uuidString, group: String? = nil) throws -> NodeConnection {
        guard declared else { throw ValidationError("此Host别名的条件Include未生效，请手工核对连接") }
        let value = NodeConnection(id: id, label: alias, host: host, user: user, sshAlias: alias, sshPort: port, group: group, sshConfigFile: configurationFile)
        try value.validate()
        return value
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

    public static func read(_ file: URL, home: URL = FileManager.default.homeDirectoryForCurrentUser, includeSystemDefaults: Bool = false) throws -> SSHConfiguration {
        var sources: [String: (resolved: String, digest: String)] = [:]
        var notices: [String] = []
        var aliases: [String] = []
        var total = 0
        func readFile(_ url: URL, system: Bool, stack: [String]) throws -> [SSHDirective] {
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
                let stripped = line.trimmingCharacters(in: .whitespaces)
                if stripped.isEmpty || stripped.hasPrefix("#") { continue }
                let boundary = stripped.firstIndex { $0 == " " || $0 == "\t" || $0 == "=" } ?? stripped.endIndex
                let key = String(stripped[..<boundary]).lowercased()
                guard key.range(of: "^[a-z][a-z0-9]*$", options: .regularExpression) != nil else { throw ValidationError("SSH配置包含无效指令") }
                var rest = String(stripped[boundary...]).trimmingCharacters(in: .whitespaces)
                if rest.hasPrefix("=") { rest.removeFirst() }
                let values = try tokens(rest)
                guard !values.isEmpty else { throw ValidationError("SSH配置指令缺少参数") }
                if key == "match" { throw ValidationError("SSH配置包含动态Match条件，当前不能自动导入；请手工核对连接") }
                if key == "include" {
                    var children: [[SSHDirective]] = []
                    for value in values {
                        let pattern = try includePath(value, home: home, system: system)
                        var found = glob_t()
                        let status = Darwin.glob(pattern, 0, nil, &found)
                        defer { globfree(&found) }
                        if status == GLOB_NOMATCH { notices.append("部分Include未匹配到配置文件，请核对导入来源。"); continue }
                        guard status == 0 else { throw ValidationError("SSH Include路径无法读取") }
                        let paths = (0..<Int(found.gl_pathc)).map { String(cString: found.gl_pathv[$0]!) }.sorted()
                        for child in paths { children.append(try readFile(URL(fileURLWithPath: child), system: system, stack: stack + [resolved])) }
                    }
                    result.append(.include(children))
                } else {
                    if key == "host" {
                        for value in values where concreteAlias(value) && !aliases.contains(value) { aliases.append(value) }
                        guard aliases.count <= 256 else { throw ValidationError("SSH Host条目超过预览上限") }
                    }
                    result.append(.option(key, values))
                }
            }
            return result
        }
        var rules: [SSHDirective] = []
        if FileManager.default.fileExists(atPath: file.path) { rules += try readFile(file, system: false, stack: []) }
        else if !includeSystemDefaults { throw ValidationError("所选SSH配置不存在") }
        if includeSystemDefaults {
            let system = URL(fileURLWithPath: "/etc/ssh/ssh_config")
            if FileManager.default.fileExists(atPath: system.path) { rules += [.include([try readFile(system, system: true, stack: [])])] }
        }
        return SSHConfiguration(aliases: aliases, notices: Array(Set(notices)).sorted(), file: file, home: home, directives: rules, sources: sources)
    }

    public func validateUnchanged() throws {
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
        return SSHImportProfile(alias: alias, host: host, user: user, port: port, identityFiles: options["identityfile"] ?? [], declared: declared, configurationFile: file.path, options: options)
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

    private static func tokens(_ text: String) throws -> [String] {
        var values: [String] = [], value = ""
        var quote: Character?, escaped = false, started = false
        for character in text {
            if escaped { value.append(character); escaped = false; started = true; continue }
            if character == "\\" { escaped = true; continue }
            if let current = quote {
                if character == current { quote = nil } else { value.append(character) }
                continue
            }
            if character == "\"" || character == "'" { quote = character; started = true }
            else if character == "#" { break }
            else if character == " " || character == "\t" || character == "\r" {
                if started { values.append(value); value = ""; started = false }
            } else { value.append(character); started = true }
        }
        guard quote == nil, !escaped else { throw ValidationError("SSH配置的引号或转义未闭合") }
        if started { values.append(value) }
        return values
    }
}
