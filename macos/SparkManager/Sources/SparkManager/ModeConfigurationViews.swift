import SwiftUI
import SparkCore

struct ModeConfigurationResultView: View {
    let outcome: ModeConfigurationOutcome
    var body: some View {
        GroupBox("模式配置结果") {
            VStack(alignment: .leading, spacing: 9) {
                Text(outcome.operation.displayName + "完成").font(.headline)
                Text(outcome.mode?.name ?? outcome.before?.name ?? outcome.modeId)
                Text("模式编号：" + outcome.modeId).font(.caption.monospaced()).textSelection(.enabled)
                Text("修订\(outcome.revision)" + (outcome.archived ? " · 已归档，历史保留" : " · 已保存"))
                if let mode = outcome.mode {
                    Text("作用设备：" + mode.scope.joined(separator: "、")).font(.caption)
                    if let revision = mode.catalogRevision { Text("绑定登记目录修订\(revision)").font(.caption).foregroundStyle(.secondary) }
                    ForEach(mode.desired.keys.sorted(), id: \.self) { id in
                        HStack { Text(id); Spacer(); Text(mode.desired[id] == "running" ? "运行目标" : "停止目标").foregroundStyle(.secondary) }
                    }
                }
                Text(outcome.archived ? "归档配置没有停止服务。" : "保存配置没有改变设备运行；需要另行检查并应用。").font(.callout).foregroundStyle(.secondary)
            }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
        }
    }
}
