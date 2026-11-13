import Foundation
import CryptoKit
import Darwin

public enum BackupDownload {
    /// 只保存完整归档；不在Mac解压或启动其中的管理状态。
    public static func download(artifact: BackupArtifact, to destination: URL,
                                fetch: (Int, Int) async throws -> BackupChunk,
                                check: () async throws -> Void = { try Task.checkCancellation() },
                                progress: (Int, Int) async -> Void = { _, _ in }) async throws {
        guard destination.isFileURL else { throw ValidationError("请选择本地备份文件位置") }
        let parent = destination.deletingLastPathComponent().resolvingSymlinksInPath(), name = destination.lastPathComponent
        guard !name.isEmpty, name != ".", name != ".." else { throw ValidationError("备份文件名无效") }
        let parentFD = open(parent.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard parentFD >= 0 else { throw ValidationError("备份目标目录不可用") }; defer { close(parentFD) }
        var parentInfo = stat(); guard fstat(parentFD, &parentInfo) == 0 else { throw ValidationError("备份目标目录身份未知") }
        func checkParent() throws {
            var current = stat()
            guard lstat(parent.path, &current) == 0, current.st_dev == parentInfo.st_dev, current.st_ino == parentInfo.st_ino,
                  current.st_mode & S_IFMT == S_IFDIR else { throw ValidationError("备份目标目录已变化") }
        }
        var existing = stat()
        guard fstatat(parentFD, name, &existing, AT_SYMLINK_NOFOLLOW) != 0, errno == ENOENT else { throw ValidationError("目标文件已存在或不可确认，请选择新的文件名") }
        let stageName = ".spark-backup-" + UUID().uuidString
        guard mkdirat(parentFD, stageName, 0o700) == 0 else { throw ValidationError("不能建立私有下载目录") }
        defer { unlinkat(parentFD, stageName, AT_REMOVEDIR) }
        let stageFD = openat(parentFD, stageName, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard stageFD >= 0 else { throw ValidationError("不能打开私有下载目录") }; defer { close(stageFD) }
        var stageInfo = stat(); guard fstat(stageFD, &stageInfo) == 0 else { throw ValidationError("下载目录身份未知") }
        func checkStage() throws {
            var current = stat(), named = stat()
            guard fstat(stageFD, &current) == 0, current.st_mode & S_IFMT == S_IFDIR, current.st_uid == geteuid(), current.st_mode & 0o077 == 0,
                  current.st_dev == stageInfo.st_dev, current.st_ino == stageInfo.st_ino,
                  fstatat(parentFD, stageName, &named, AT_SYMLINK_NOFOLLOW) == 0, named.st_dev == current.st_dev, named.st_ino == current.st_ino else { throw ValidationError("私有下载目录被替换或权限已变化") }
        }
        try checkStage()
        let descriptor = openat(stageFD, "archive.partial", O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        guard descriptor >= 0 else { throw ValidationError("不能创建私有备份文件") }
        defer { unlinkat(stageFD, "archive.partial", 0) }
        let file = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true); defer { try? file.close() }
        var offset = 0, digest = SHA256()
        while offset < artifact.bytes {
            try Task.checkCancellation(); try await check(); try Task.checkCancellation()
            let response = try await fetch(offset, 65_536)
            try Task.checkCancellation(); try await check(); try Task.checkCancellation()
            let bytes = try response.validatedData(for: artifact, offset: offset, requestedLength: 65_536)
            try file.write(contentsOf: bytes); digest.update(data: bytes); offset += bytes.count
            await progress(offset, artifact.bytes)
        }
        let streamed = digest.finalize().map { String(format: "%02x", $0) }.joined()
        guard offset == artifact.bytes, streamed == artifact.sha256 else { throw ValidationError("下载归档的完整摘要不符") }
        try file.synchronize(); try file.seek(toOffset: 0)
        func sameIdentity(_ left: stat, _ right: stat) -> Bool {
            left.st_dev == right.st_dev && left.st_ino == right.st_ino && left.st_size == right.st_size && left.st_mode == right.st_mode && left.st_uid == right.st_uid && left.st_gid == right.st_gid && left.st_nlink == right.st_nlink &&
            left.st_mtimespec.tv_sec == right.st_mtimespec.tv_sec && left.st_mtimespec.tv_nsec == right.st_mtimespec.tv_nsec &&
            left.st_ctimespec.tv_sec == right.st_ctimespec.tv_sec && left.st_ctimespec.tv_nsec == right.st_ctimespec.tv_nsec
        }
        var beforeReadback = stat()
        guard fstat(descriptor, &beforeReadback) == 0 else { throw ValidationError("下载文件读回前身份未知") }
        var readback = SHA256(), count = 0
        while let data = try file.read(upToCount: 65_536), !data.isEmpty {
            try Task.checkCancellation(); readback.update(data: data); count += data.count
            guard count <= artifact.bytes else { throw ValidationError("下载文件读回超限") }
        }
        var info = stat()
        guard fstat(descriptor, &info) == 0, sameIdentity(beforeReadback, info), info.st_mode & S_IFMT == S_IFREG, info.st_uid == geteuid(), info.st_nlink == 1, info.st_mode & 0o077 == 0,
              info.st_size == artifact.bytes, count == artifact.bytes, readback.finalize().map({ String(format: "%02x", $0) }).joined() == artifact.sha256 else { throw ValidationError("下载文件读回或身份核对未通过") }
        try Task.checkCancellation(); try await check(); try Task.checkCancellation(); try checkParent(); try checkStage()
        var current = stat(), named = stat()
        guard fstat(descriptor, &current) == 0, sameIdentity(current, info),
              fstatat(stageFD, "archive.partial", &named, AT_SYMLINK_NOFOLLOW) == 0, named.st_dev == current.st_dev, named.st_ino == current.st_ino else { throw ValidationError("备份文件在发布检查期间发生变化") }
        guard renameatx_np(stageFD, "archive.partial", parentFD, name, UInt32(RENAME_EXCL)) == 0 else { throw ValidationError("备份文件未发布，目标可能已存在") }
        guard fstatat(parentFD, name, &named, AT_SYMLINK_NOFOLLOW) == 0, named.st_dev == current.st_dev, named.st_ino == current.st_ino,
              named.st_mode == current.st_mode, named.st_size == current.st_size,
              named.st_mtimespec.tv_sec == current.st_mtimespec.tv_sec, named.st_mtimespec.tv_nsec == current.st_mtimespec.tv_nsec else { throw ValidationError("已发布文件身份未确认，请检查目标位置") }
        guard fsync(parentFD) == 0 else { throw ValidationError("文件已发布但目录同步未确认，请检查目标位置") }
        try checkParent()
    }
}
