import Foundation

public let iconLabel = "dev.mediapreviewgenerator.nodeicon"

/// What `launchctl print` says of a job.
public enum JobState: Equatable {
    case notLoaded
    case loaded
    case running

    public init(printStatus: Int32, output: String) {
        guard printStatus == 0 else {
            self = .notLoaded
            return
        }
        // The job's own line is indented once; nested blocks (its sockets, its endpoints) are indented further.
        let running = output.split(separator: "\n").contains { $0 == "\tstate = running" }
        self = running ? .running : .loaded
    }
}

/// The job's process, from `launchctl print`; nil when it has none.
public func jobPid(printOutput output: String) -> Int32? {
    let prefix = "\tpid = "
    let line = output.split(separator: "\n").first { $0.hasPrefix(prefix) }
    return line.flatMap { Int32($0.dropFirst(prefix.count)) }
}

/// The process ids `lsof -t` and `pgrep` print, one per line.
public func processIds(_ output: String) -> [Int32] {
    output.split(whereSeparator: \.isWhitespace).compactMap { Int32($0) }.filter { $0 > 0 }
}

/// Whether everything listening on the node's port is the node: its job, or a child of it when the job doesn't exec.
/// The node's key goes to nothing else, so a program that takes the port can't collect it.
public func listenersAreNode(_ listeners: [Int32], job: Int32?, children: [Int32]) -> Bool {
    guard let job, !listeners.isEmpty else { return false }
    return listeners.allSatisfy { $0 == job || children.contains($0) }
}

/// launchd names the job in XPC_SERVICE_NAME. An app opened from Finder gets "application.<bundle id>..." there.
public func startedByLaunchd(environment: [String: String]) -> Bool {
    environment["XPC_SERVICE_NAME"] == iconLabel
}

/// What brings a stopped job back: load its login item, start what is loaded, or nothing.
public func startCommand(state: JobState, label: String, agent: String, uid: UInt32) -> [String]? {
    switch state {
    case .notLoaded: return ["bootstrap", "gui/\(uid)", agent]
    case .loaded: return ["kickstart", "gui/\(uid)/\(label)"]
    case .running: return nil
    }
}
