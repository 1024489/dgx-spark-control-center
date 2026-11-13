import Foundation

public struct DiagnosticExportOutcome {
    public enum State { case saved, writeFailed, cancelledBeforeWrite }
    public let state: State
    public let auditConfirmed: Bool
    public let detail: String?
}

@MainActor
public enum DiagnosticExportDispatcher {
    public static func export(reference: DiagnosticLocalReference,
                              begin: (DiagnosticLocalReference) async throws -> DiagnosticExportIntent,
                              finish: (DiagnosticExportIntent, DiagnosticExportDisposition) async throws -> Void,
                              check: () throws -> Void, write: () async throws -> Void) async throws -> DiagnosticExportOutcome {
        let intent = try await begin(reference)
        func complete(_ disposition: DiagnosticExportDisposition, state: DiagnosticExportOutcome.State, detail: String?) async -> DiagnosticExportOutcome {
            do { try await finish(intent, disposition); return DiagnosticExportOutcome(state: state, auditConfirmed: true, detail: detail) }
            catch { return DiagnosticExportOutcome(state: state, auditConfirmed: false, detail: [detail, "本机访问回执未确认：" + error.localizedDescription].compactMap { $0 }.joined(separator: "；")) }
        }
        do { try check() }
        catch { return await complete(.cancelledBeforeWrite, state: .cancelledBeforeWrite, detail: error.localizedDescription) }
        do { try await write() }
        catch { return await complete(.writeFailed, state: .writeFailed, detail: error.localizedDescription) }
        // 文件写入一旦开始，收尾仍记录原范围，不因取消把已保存文件改称失败。
        return await complete(.saved, state: .saved, detail: nil)
    }
}
