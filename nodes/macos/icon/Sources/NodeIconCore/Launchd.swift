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
