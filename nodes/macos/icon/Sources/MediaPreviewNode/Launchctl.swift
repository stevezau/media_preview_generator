import Foundation
import NodeIconCore

/// launchctl for this user's login items. Every call blocks, so none belongs on the main thread.
enum Launchctl {
    private static let uid = getuid()

    static func run(_ arguments: [String], program: String = "/bin/launchctl") -> (status: Int32, output: String) {
        let process = Process()
        let pipe = Pipe()
        process.executableURL = URL(fileURLWithPath: program)
        process.arguments = arguments
        process.standardOutput = pipe
        process.standardError = pipe
        do { try process.run() } catch { return (-1, error.localizedDescription) }
        // One that hangs would leave the menu as it is, and Quit without effect, for good.
        let giveUp = DispatchWorkItem { process.terminate() }
        DispatchQueue.global().asyncAfter(deadline: .now() + 60, execute: giveUp)
        defer { giveUp.cancel() }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        return (process.terminationStatus, String(decoding: data, as: UTF8.self))
    }

    static func state(_ label: String) -> JobState {
        let (status, output) = run(["print", "gui/\(uid)/\(label)"])
        return JobState(printStatus: status, output: output)
    }

    static func pid(_ label: String) -> Int32? {
        let (status, output) = run(["print", "gui/\(uid)/\(label)"])
        return status == 0 ? jobPid(printOutput: output) : nil
    }

    /// nil on success, else what launchctl said.
    private static func failure(_ arguments: [String]) -> String? {
        let (status, output) = run(arguments)
        guard status != 0 else { return nil }
        let said = output.trimmingCharacters(in: .whitespacesAndNewlines)
        return said.isEmpty ? "launchctl failed (\(status))." : said
    }

    static func start(label: String, agent: String) -> String? {
        startCommand(state: state(label), label: label, agent: agent, uid: uid).flatMap(failure)
    }

    static func restart(label: String, agent: String) -> String? {
        if state(label) == .notLoaded { return start(label: label, agent: agent) }
        return failure(["kickstart", "-k", "gui/\(uid)/\(label)"])
    }

    /// Unloads the job and waits until launchd has dropped it: the node takes a while to finish.
    static func stop(label: String) -> String? {
        let said = failure(["bootout", "gui/\(uid)/\(label)"])
        for _ in 0..<60 {
            if state(label) == .notLoaded { return nil }
            Thread.sleep(forTimeInterval: 0.5)
        }
        return said ?? "launchd didn't stop it."
    }

    /// For this app's own job, which can't wait for itself to be gone: launchd ends this app.
    static func unloadSelf() {
        _ = run(["bootout", "gui/\(uid)/\(iconLabel)"])
    }
}
