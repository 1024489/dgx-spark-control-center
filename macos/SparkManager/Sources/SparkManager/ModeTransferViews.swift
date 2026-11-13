import SwiftUI
import UniformTypeIdentifiers
import SparkCore

private typealias TransferState<Value> = SwiftUI.State<Value>

struct ModeTransferImportContext {
    let controller: NodeConnection
    let identity: String
    let generation: UUID
    let catalog: ServiceCatalog
    let catalogRevision: Int

    @MainActor init(store: AppStore) throws {
        guard let capabilities = store.capabilities, capabilities.allowsModeConfiguration(.modeSave),
              let catalog = store.serviceCatalog, let revision = catalog.registryRevision else {
            throw ValidationError("导入需要当前登记目录和持久模式配置编辑权限")
        }
        controller = try store.management().node; identity = capabilities.identity
        generation = store.controlGeneration; self.catalog = catalog; catalogRevision = revision
    }

    @MainActor func matches(_ store: AppStore) -> Bool {
        generation == store.controlGeneration && (try? store.management().node) == controller &&
        store.capabilities?.identity == identity && store.capabilities?.allowsModeConfiguration(.modeSave) == true &&
        store.serviceCatalog?.registryRevision == catalogRevision
    }
}

struct ModeTransferImportReview: Identifiable {
    let id = UUID()
    let template: ModeTransferTemplate
    let context: ModeTransferImportContext

    init(url: URL, context: ModeTransferImportContext) throws {
        let access = url.startAccessingSecurityScopedResource()
        defer { if access { url.stopAccessingSecurityScopedResource() } }
        guard url.isFileURL else { throw ValidationError("请选择本机JSON模板文件") }
        let info = try url.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
        guard info.isRegularFile == true, let size = info.fileSize, size <= ModeTransferTemplate.maximumBytes else {
            throw ValidationError("模板必须是128KiB以内的普通文件")
        }
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        let data = try handle.read(upToCount: ModeTransferTemplate.maximumBytes + 1) ?? Data()
        guard data.count <= ModeTransferTemplate.maximumBytes else { throw ValidationError("模式模板超过128KiB") }
        template = try ModeTransferTemplate(data: data); self.context = context
    }
}

struct ModeTransferExportReview: Identifiable {
    struct Source: Identifiable {
        let id: Int
        let label: String
        let registrationID: String
    }
    let id = UUID()
    let name: String
    let revision: Int
    let template: ModeTransferTemplate
    let data: Data
    let generation: UUID
    let catalogRevision: Int?
    let devices: [Source]
    let services: [Source]

    @MainActor init(mode: ModeRevision, store: AppStore) throws {
        guard let catalog = store.serviceCatalog else { throw ValidationError("导出前请读取当前登记目录") }
        let value = try ModeTransferTemplate(exporting: mode, catalog: catalog)
        name = mode.name; revision = mode.revision; template = value; data = try value.encoded()
        generation = store.controlGeneration; catalogRevision = catalog.registryRevision
        devices = mode.scope.sorted().enumerated().map { Source(id: $0.offset + 1, label: catalog.nodes[$0.element]?.label ?? $0.element, registrationID: $0.element) }
        services = mode.desired.keys.sorted().enumerated().map { Source(id: $0.offset + 1, label: catalog.services[$0.element]?.label ?? $0.element, registrationID: $0.element) }
    }
}

private struct ModeTemplateDocument: FileDocument {
    static var readableContentTypes: [UTType] { [.json] }
    let data: Data
    init(data: Data) { self.data = data }
    init(configuration: ReadConfiguration) throws {
        guard let data = configuration.file.regularFileContents, data.count <= ModeTransferTemplate.maximumBytes else {
            throw ValidationError("模式模板超过128KiB或不是普通文件")
        }
        _ = try ModeTransferTemplate(data: data); self.data = data
    }
    func fileWrapper(configuration: WriteConfiguration) throws -> FileWrapper { FileWrapper(regularFileWithContents: data) }
}

private struct ModeTransferTargetsView: View {
    let template: ModeTransferTemplate
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("\(template.deviceCount)个匿名设备槽位 · \(template.targets.count)个服务目标").font(.headline)
            ForEach(template.targets) { target in
                VStack(alignment: .leading, spacing: 3) {
                    Text("服务槽位\(target.id) · \(target.driver) · \(target.state == "running" ? "运行" : "停止")")
                    Text("\(target.isProtected ? "受保护" : "普通服务") · 参与设备槽位：\(target.devices.map(String.init).joined(separator: "、")) · 主设备槽位\(target.primaryDevice)")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
        }
    }
}

struct ModeTransferExportView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let review: ModeTransferExportReview
    @TransferState private var exporting = false
    @TransferState private var error: String?
    private var isCurrent: Bool { review.generation == store.controlGeneration && review.catalogRevision == store.serviceCatalog?.registryRevision }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("导出匿名模式模板").font(.title2.bold())
            Text("来源：\(review.name)，修订\(review.revision)")
            Text("JSON仅包含匿名设备与服务槽位、适配器类型、目标状态、保护要求，以及参与设备和主设备关系；不包含源名称、说明、登记ID、地址或凭据。")
                .foregroundStyle(.secondary)
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    GroupBox("来源对应表（仅本地确认）") {
                        VStack(alignment: .leading, spacing: 6) {
                            Text("来源名称和登记ID仅供本地确认，不写入JSON。").font(.caption).foregroundStyle(.secondary)
                            ForEach(review.devices) { source in Text("\(source.label)（\(source.registrationID)） → 设备槽位\(source.id)") }
                            ForEach(review.services) { source in Text("\(source.label)（\(source.registrationID)） → 服务槽位\(source.id)") }
                        }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
                    }
                    ModeTransferTargetsView(template: review.template)
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            Text("模板不携带部署文件或签名，不代表其他环境已具备对应技术或服务。导入时必须重新映射并核对本地登记目录。").font(.caption).foregroundStyle(.secondary)
            if !isCurrent { Text("连接或登记目录已变化，请关闭后重新导出。").foregroundStyle(.orange) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            HStack { Spacer(); Button("取消") { dismiss() }; Button("导出JSON…") { exporting = true }.disabled(!isCurrent).keyboardShortcut(.defaultAction) }
        }.padding(24).frame(width: 660, height: 500)
        .fileExporter(isPresented: $exporting, document: ModeTemplateDocument(data: review.data), contentType: .json, defaultFilename: "Spark-匿名模式模板") { result in
            switch result { case .success: dismiss(); case .failure(let failure): error = failure.localizedDescription }
        }
    }
}

struct ModeTransferImportView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let review: ModeTransferImportReview
    @TransferState private var name = ""
    @TransferState private var description = ""
    @TransferState private var devices: [Int: String] = [:]
    @TransferState private var services: [Int: String] = [:]
    @TransferState private var error: String?
    @TransferState private var saving = false
    @TransferState private var invalidated = false
    private var context: ModeTransferImportContext { review.context }
    private var deviceIDs: [String] { context.catalog.nodes.keys.filter { context.catalog.nodes[$0]?.role == "spark" }.sorted() }
    private var isCurrent: Bool { !invalidated && context.matches(store) }
    private var mappingIssue: String? {
        do { _ = try review.template.mappedDraft(name: name, description: description, devices: devices, services: services, catalog: context.catalog); return nil }
        catch { return error.localizedDescription }
    }
    private var isBlocked: Bool { saving || !isCurrent || mappingIssue != nil || store.submissionInFlight || store.pendingSubmission != nil || store.submissionStorageError != nil }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("导入为新模式").font(.title2.bold())
            Text("为每个匿名槽位显式选择本地对象。保存只创建新配置，不运行服务或部署模型。").foregroundStyle(.secondary)
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    TextField("本地新模式名称", text: $name)
                    TextField("本地用途说明", text: $description)
                    GroupBox("设备映射") {
                        VStack(spacing: 10) {
                            ForEach(1...review.template.deviceCount, id: \.self) { slot in
                                Picker("设备槽位\(slot)", selection: deviceBinding(slot)) {
                                    Text("请选择本地Spark").tag("")
                                    ForEach(deviceIDs.filter { id in devices[slot] == id || !devices.values.contains(id) }, id: \.self) { id in
                                        Text((context.catalog.nodes[id]?.label ?? id) + "（" + id + "）").tag(id)
                                    }
                                }.accessibilityIdentifier("mode.import.device.\(slot)")
                            }
                        }.padding(8)
                    }
                    GroupBox("服务映射") {
                        VStack(alignment: .leading, spacing: 16) {
                            ForEach(review.template.targets) { target in
                                VStack(alignment: .leading, spacing: 6) {
                                    Text("服务槽位\(target.id) · \(target.driver) · \(target.state == "running" ? "运行" : "停止")").font(.headline)
                                    Text("\(target.isProtected ? "要求受保护服务" : "普通或更强保护") · 参与设备槽位：\(target.devices.map(String.init).joined(separator: "、")) · 主设备槽位\(target.primaryDevice)")
                                        .font(.caption).foregroundStyle(.secondary)
                                    Picker("本地服务槽位\(target.id)", selection: serviceBinding(target.id)) {
                                        Text("请选择匹配的本地服务").tag("")
                                        if let selected = services[target.id], !selected.isEmpty, !serviceMatches(selected, target: target) {
                                            Text("当前映射不匹配：" + (context.catalog.services[selected]?.label ?? selected)).tag(selected)
                                        }
                                        ForEach(serviceIDs(target), id: \.self) { id in Text((context.catalog.services[id]?.label ?? id) + "（" + id + "）").tag(id) }
                                    }.accessibilityIdentifier("mode.import.service.\(target.id)")
                                }
                            }
                        }.padding(8)
                    }
                }.padding(2)
            }.disabled(saving)
            Text("登记目录修订\(context.catalogRevision)；仅适配已支持的服务类型，依赖与保护约束仍须通过本地检查。").font(.caption).foregroundStyle(.secondary)
            if !isCurrent { Text("原连接、身份、权限或目录已变化，当前映射已禁用；请保留所需输入后重新打开导入。").foregroundStyle(.orange) }
            if let mappingIssue { Text(mappingIssue).font(.caption).foregroundStyle(.secondary) }
            if !saving && (store.pendingSubmission != nil || store.submissionInFlight || store.submissionStorageError != nil) { Text("请先在主窗口处理原待确认请求或本机存储错误。").foregroundStyle(.orange) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            HStack {
                Button("取消") { dismiss() }.disabled(saving).keyboardShortcut(.cancelAction)
                Spacer(); Button(saving ? "核对并保存中…" : "保存为新模式") { saving = true }.disabled(isBlocked).keyboardShortcut(.defaultAction)
            }
        }.padding(24).frame(width: 740, height: 680)
        .interactiveDismissDisabled(saving)
        .task(id: saving) { if saving { await save() } }
    }

    private func deviceBinding(_ slot: Int) -> Binding<String> {
        Binding(get: { devices[slot] ?? "" }, set: { devices[slot] = $0.isEmpty ? nil : $0; error = nil })
    }
    private func serviceBinding(_ slot: Int) -> Binding<String> {
        Binding(get: { services[slot] ?? "" }, set: { services[slot] = $0.isEmpty ? nil : $0; error = nil })
    }
    private func serviceMatches(_ id: String, target: ModeTransferTemplate.Target) -> Bool {
        guard let service = context.catalog.services[id], service.driver == target.driver,
              !target.isProtected || service.protected, !(target.state == "stopped" && service.protected),
              target.devices.allSatisfy({ devices[$0] != nil }), service.node == devices[target.primaryDevice] else { return false }
        return Set(service.members.keys) == Set(target.devices.compactMap { devices[$0] })
    }
    private func serviceIDs(_ target: ModeTransferTemplate.Target) -> [String] {
        context.catalog.services.keys.filter { id in
            serviceMatches(id, target: target) && (services[target.id] == id || !services.values.contains(id))
        }.sorted()
    }
    @MainActor private func save() async {
        defer { saving = false }
        error = nil
        do {
            guard isCurrent, !Task.isCancelled else { throw ValidationError("原导入范围已失效，请重新打开") }
            let client = ManagementClient(node: context.controller)
            let capabilities: ControllerCapabilities = try await client.call("system.capabilities")
            guard isCurrent, capabilities.identity == context.identity, capabilities.allowsModeConfiguration(.modeSave), !Task.isCancelled else {
                invalidated = true; throw ValidationError("原连接、身份或编辑权限已变化，本次未发送")
            }
            let catalog: ServiceCatalog = try await client.call("catalog.get")
            guard isCurrent, catalog.registryRevision == context.catalogRevision, !Task.isCancelled else {
                invalidated = true; throw ValidationError("登记目录已变化，本次未发送；原输入与映射已保留")
            }
            let draft = try review.template.mappedDraft(name: name, description: description, devices: devices, services: services, catalog: catalog)
            guard isCurrent, !store.submissionInFlight, store.pendingSubmission == nil, store.submissionStorageError == nil, !Task.isCancelled else {
                throw ValidationError("另一个请求或原导入范围已变化，本次未发送")
            }
            do { try await store.saveMode(draft, editing: nil, catalog: catalog) }
            catch { self.error = "本次导入结果尚未确认；输入与映射已保留，请在主窗口核对原待确认请求。"; return }
            if context.matches(store), !Task.isCancelled { dismiss() }
            else { error = "原管理节点已受理新模式，请切回原连接核对；当前连接未回填该结果。" }
        } catch { self.error = error.localizedDescription }
    }
}
