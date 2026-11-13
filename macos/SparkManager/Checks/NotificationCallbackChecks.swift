import Foundation
import SparkCore

@MainActor
func notificationCallbackChecks() async throws {
    var completion: (@Sendable (Result<Bool, Error>) -> Void)?
    let allowed = try await NotificationCallback.wait { finish in
        completion = finish; finish(.success(true)); finish(.success(false))
    }
    expect(allowed, "系统回调只接受首个结果，不重复恢复continuation")
    completion?(.success(false))
    let background: Int = try await NotificationCallback.wait { finish in
        DispatchQueue.global().async { finish(.success(42)) }
    }
    expect(background == 42, "后台线程的系统回调安全返回原主actor工作")
    var starts = 0, alreadyCancelled = false
    let cancelledBeforeStart = Task { @MainActor in
        do { let _: Bool = try await NotificationCallback.wait { finish in starts += 1; finish(.success(true)) } }
        catch is CancellationError { alreadyCancelled = true }
        catch {}
    }
    cancelledBeforeStart.cancel(); await cancelledBeforeStart.value
    expect(starts == 0 && alreadyCancelled, "工作启动前已取消时不调用系统授权入口")
    let work = AlertNotificationWork(); work.start(); let token = try work.token()
    var pending: (@Sendable (Result<Bool, Error>) -> Void)?
    var finished = false, cancelled = false, enabled = false, callbackArrived = false
    let caller = Task { @MainActor in
        await work.perform {
            do {
                let granted: Bool = try await NotificationCallback.wait { pending = $0 }
                try work.check(token)
                enabled = granted
            } catch is CancellationError { cancelled = true } catch {}
            finished = true
        }
    }
    while pending == nil { await Task.yield() }
    var overlappingWork = false
    let started = await work.perform { overlappingWork = true }
    expect(!started && !overlappingWork, "后台工作占用时返回明确的未开始状态，不吞掉并发确认")
    let rescue = Task { @MainActor in
        try? await Task.sleep(nanoseconds: 150_000_000)
        callbackArrived = true; pending?(.success(true)); pending?(.success(false))
    }
    let originalWork = work.stop()
    await originalWork?.value
    expect(finished && cancelled && !callbackArrived, "退出不依赖用户完成系统授权回调，也能等待原工作结束")
    _ = await caller.value; await rescue.value
    expect(!enabled, "停止后的迟到授权回调不重新启用通知")
    var errorReturned = false
    do {
        let _: Bool = try await NotificationCallback.wait { $0(.failure(ValidationError("模拟系统授权错误"))) }
    } catch { errorReturned = true }
    expect(errorReturned, "系统授权错误传回原工作，不静默当作授权成功")
}
