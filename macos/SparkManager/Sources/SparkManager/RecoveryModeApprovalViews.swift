import SwiftUI
import SparkCore

private typealias ApprovalState<Value> = SwiftUI.State<Value>

struct RecoveryModeApprovalReview: Identifiable {
    let id = UUID()
    let mode: ModeRevision
    let controller: NodeConnection
    let identity: String
    let generation: UUID
}

struct RecoveryModeApprovalView: View {
    @EnvironmentObject private var store: AppStore
    @Environment(\.dismiss) private var dismiss
    @ApprovalState private var preview: RecoveryModeApprovalPreview?
    @ApprovalState private var busy = false
    @ApprovalState private var uncertain = false
    @ApprovalState private var error: String?
    let review: RecoveryModeApprovalReview

    private var sameConnection: Bool {
        store.controlGeneration == review.generation && store.capabilities?.identity == review.identity && (try? store.management().node) == review.controller
    }
    private var canWrite: Bool {
        sameConnection && store.capabilities?.recoveryModeApprovalWrite == true && store.capabilities?.recoveryModeApprovalProtocol == 2 && !busy && !uncertain && preview != nil &&
        store.modes.first(where: { $0.id == review.mode.id })?.revision == review.mode.revision &&
        store.serviceCatalog?.registryRevision == preview?.catalogRevision
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("维护恢复模式批准").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            Text("管理节点：" + review.controller.label).foregroundStyle(.secondary)
            if let preview {
                Text(preview.mode.name + " · 修订 " + String(preview.mode.revision)).font(.headline)
                Text("登记目录修订 \(preview.catalogRevision) · 设备：" + preview.mode.scope.joined(separator: "、"))
                if !preview.mode.description.isEmpty { Text(preview.mode.description) }
                GroupBox("模式目标") {
                    ScrollView {
                        VStack(alignment: .leading, spacing: 8) {
                            ForEach(preview.mode.desired.keys.sorted(), id: \.self) { id in
                                HStack { Text((store.serviceCatalog?.services[id]?.label ?? id) + "（" + id + "）"); Spacer(); Text(preview.mode.desired[id] == "running" ? "运行" : "停止") }
                            }
                        }.padding(8)
                    }.frame(maxHeight: 180)
                }
                if let approval = preview.approval { Text("当前已批准 · 批准人：" + approval.approvedBy) }
                else { Text("当前修订尚未获维护恢复批准") }
                Text("批准仅允许未来恢复流程引用此修订；不会启动服务、切换模式或开放入口。状态为本次查询结果，提交前会阻止此前未确认请求迟到。模式或目录变化后需重新批准。")
                    .font(.callout).foregroundStyle(.secondary)
            }
            if uncertain { Text("上次操作结果未确认，请先刷新当前批准状态；不要根据历史回执判断当前状态。").foregroundStyle(.orange) }
            if !sameConnection { Text("管理连接或身份已变化，请关闭后重新查看。").foregroundStyle(.orange) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            Spacer()
            HStack {
                Button("关闭") { dismiss() }.disabled(busy)
                Button("刷新状态") { Task { await refresh() } }.disabled(busy || !sameConnection)
                Spacer()
                if busy { ProgressView().controlSize(.small) }
                if let preview {
                    if preview.approval == nil {
                        Button("批准此修订") { Task { await submit(preview, revoke: false) } }.buttonStyle(.borderedProminent).disabled(!canWrite)
                    } else {
                        Button("撤销批准", role: .destructive) { Task { await submit(preview, revoke: true) } }.disabled(!canWrite)
                    }
                }
            }
        }.padding(24).frame(width: 650, height: 560).interactiveDismissDisabled(busy)
            .task { await refresh() }
    }

    private func refresh() async {
        guard sameConnection, !busy else { return }
        busy = true; defer { busy = false }
        do {
            let client = try store.management()
            let params: [String: RPCValue] = ["mode_id": .string(review.mode.id), "revision": .int(review.mode.revision)]
            var value: RecoveryModeApprovalPreview = try await client.call("modes.recovery.approval.preview", params)
            guard sameConnection, let catalog = review.mode.catalogRevision else { throw ValidationError("原连接或登记目录已变化") }
            try value.validate(modeID: review.mode.id, revision: review.mode.revision, catalogRevision: catalog, expectedMode: review.mode)
            if store.capabilities?.recoveryModeApprovalWrite == true {
                let live: ControllerCapabilities = try await client.call("system.capabilities")
                guard sameConnection, live.identity == review.identity, live.role == "admin", live.recoveryModeApprovalWrite == true, live.recoveryModeApprovalProtocol == 2 else { throw ValidationError("当前管理身份或审批权限已变化") }
                let fence: RecoveryModeApprovalFence = try await client.call("modes.recovery.approval.fence", ["key": .string(UUID().uuidString.lowercased()), "mode_id": .string(value.mode.id), "revision": .int(value.mode.revision), "approval_version": .int(value.approvalVersion), "expected_actor": .string(review.identity)])
                try fence.validate(preview: value)
                let current: RecoveryModeApprovalPreview = try await client.call("modes.recovery.approval.preview", params)
                guard sameConnection else { throw ValidationError("同步时连接或身份已变化") }
                try current.validate(modeID: review.mode.id, revision: review.mode.revision, catalogRevision: catalog, expectedMode: review.mode)
                guard current.approvalVersion == fence.approvalVersion else { throw ValidationError("同步期间审批状态已变化，请重试") }
                value = current; uncertain = false
            } else if uncertain {
                throw ValidationError("当前没有审批写权限，无法关闭此前未知请求")
            }
            preview = value; error = nil
        } catch { preview = nil; self.error = error.localizedDescription }
    }

    private func submit(_ value: RecoveryModeApprovalPreview, revoke: Bool) async {
        guard canWrite else { return }
        let key = UUID().uuidString.lowercased(); busy = true; uncertain = true
        do {
            let client = try store.management()
            let live: ControllerCapabilities = try await client.call("system.capabilities")
            guard sameConnection, live.identity == review.identity, live.role == "admin", live.recoveryModeApprovalWrite == true, live.recoveryModeApprovalProtocol == 2 else { throw ValidationError("当前管理身份或审批权限已变化") }
            let fence: RecoveryModeApprovalFence = try await client.call("modes.recovery.approval.fence", ["key": .string(UUID().uuidString.lowercased()), "mode_id": .string(value.mode.id), "revision": .int(value.mode.revision), "approval_version": .int(value.approvalVersion), "expected_actor": .string(review.identity)])
            try fence.validate(preview: value)
            let current: RecoveryModeApprovalPreview = try await client.call("modes.recovery.approval.preview", ["mode_id": .string(value.mode.id), "revision": .int(value.mode.revision)])
            guard sameConnection else { throw ValidationError("同步时连接或身份已变化") }
            try current.validate(modeID: review.mode.id, revision: review.mode.revision, catalogRevision: value.catalogRevision, expectedMode: review.mode)
            guard current.approvalVersion == fence.approvalVersion, current.modeSha256 == value.modeSha256,
                  current.approval?.approvalId == value.approval?.approvalId else { throw ValidationError("同步时审批状态已变化，请重新查看") }
            let params: [String: RPCValue]
            if revoke, let approval = current.approval { params = ["key": .string(key), "approval_id": .string(approval.approvalId), "approval_version": .int(current.approvalVersion), "expected_actor": .string(review.identity)] }
            else { params = ["key": .string(key), "mode_id": .string(current.mode.id), "revision": .int(current.mode.revision), "mode_sha256": .string(current.modeSha256), "catalog_revision": .int(current.catalogRevision), "approval_version": .int(current.approvalVersion), "expected_actor": .string(review.identity)] }
            let result: RecoveryModeApprovalReceipt = try await client.call(revoke ? "modes.recovery.approval.revoke" : "modes.recovery.approval.approve", params)
            guard sameConnection else { throw ValidationError("操作回执返回时连接或身份已变化") }
            try result.validate(preview: current, status: revoke ? "revoked" : "approved", identity: review.identity)
            busy = false; await refresh()
        } catch { busy = false; self.error = "操作结果未确认：" + error.localizedDescription }
    }
}
