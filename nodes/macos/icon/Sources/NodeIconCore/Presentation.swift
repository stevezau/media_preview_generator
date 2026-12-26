import Foundation

/// The icon's four looks, least urgent first: with two nodes the later one wins.
public enum Look: Int, Comparable {
    case idle
    case working
    case paused
    case trouble

    public static func < (left: Look, right: Look) -> Bool { left.rawValue < right.rawValue }
}

/// What asking a node gave.
public enum Observation: Equatable {
    case answered(NodeStatus)
    /// A node from a release without /v1/status: it works, and says nothing.
    case outdated
    /// The node didn't take the key from its own node.json.
    case refused
    /// No status. Whether launchd has the node's process running, and whether it has only just stopped answering, as a
    /// node that is starting does.
    case silent(processRunning: Bool, starting: Bool)
}

/// What the menu says about one node.
public struct NodeSummary: Equatable {
    public var look: Look
    public var statusLine: String
    public var reason: String?
    public var files: [String] = []
    public var identity: String?
    /// true: offer Resume. false: offer Pause. nil: offer neither.
    public var paused: Bool?
    public var appPage: URL?
}

let listedFiles = 4

/// A node that has just started finds its GPUs before it answers.
public func isStarting(silentFor seconds: TimeInterval) -> Bool { seconds < 60 }

/// What an HTTP answer to /v1/status says; nil when it counts as no answer.
public func observation(httpStatus: Int, body: Data) -> Observation? {
    switch httpStatus {
    case 200: return NodeStatus(data: body).map(Observation.answered)
    case 401: return .refused
    case 404: return .outdated
    default: return nil
    }
}

/// Since when a node's process has given no status. A new process starts the count again, so that a restarted node
/// reads as starting.
public struct Silence: Equatable {
    public let pid: Int32?
    public let since: Date

    public init(previous: Silence?, pid: Int32?, now: Date) {
        self.pid = pid
        since = previous.flatMap { $0.pid == pid ? $0.since : nil } ?? now
    }
}

public func summarize(_ observation: Observation) -> NodeSummary {
    switch observation {
    case .silent(let processRunning, let starting):
        if !processRunning { return NodeSummary(look: .trouble, statusLine: "Stopped") }
        return starting
            ? NodeSummary(look: .idle, statusLine: "Starting…")
            : NodeSummary(look: .trouble, statusLine: "Not answering")
    case .outdated:
        return NodeSummary(look: .idle, statusLine: "Running. Update this node to see what it does.")
    case .refused:
        return NodeSummary(look: .trouble, statusLine: "The node refused the icon's key.")
    case .answered(let status):
        return summarize(status)
    }
}

private func summarize(_ status: NodeStatus) -> NodeSummary {
    var summary = NodeSummary(look: .idle, statusLine: "")
    let count = status.running.count
    summary.files = fileLines(status.running)
    let version = status.version.isEmpty ? "" : "version \(status.version)"
    summary.identity = nonEmpty([status.name, version].filter { !$0.isEmpty }.joined(separator: ", "))
    if status.stopping {
        summary.statusLine = "Stopping…"
        return summary
    }
    guard let app = status.app else {
        // The app calls this node, so all it knows of the app is when that last happened.
        summary.look = count > 0 ? .working : .idle
        summary.statusLine = count > 0 ? "Working on \(files(count))" : askedLine(status.askedSeconds)
        return summary
    }
    // The app holds the switch, so it can be turned only while the node reaches the app.
    summary.paused = app.state == "connected" ? app.paused : nil
    summary.appPage = appPage(app.url)
    summary.reason = nonEmpty(app.problem)
    if app.state != "connected" {
        // A node that has only just started is connecting and has nothing wrong to report.
        if app.state == "connecting" && app.problem.isEmpty {
            summary.statusLine = "Starting…"
        } else {
            summary.look = .trouble
            summary.statusLine = "Not connected to the app"
        }
    } else if app.paused == true {
        summary.look = .paused
        summary.statusLine = count > 0 ? "Paused. Finishing \(files(count))" : "Paused. Takes no new files"
    } else {
        summary.look = count > 0 ? .working : .idle
        summary.statusLine = count > 0 ? "Working on \(files(count))" : "Connected, waiting for work"
    }
    return summary
}

private func files(_ count: Int) -> String { count == 1 ? "1 file" : "\(count) files" }

private func askedLine(_ seconds: Double?) -> String {
    guard let seconds, seconds >= 0 else { return "Ready. The app hasn't asked yet" }
    // Capped so an absurd number can't overflow the conversion.
    let whole = Int(min(seconds, 1e9))
    let ago: String
    if whole < 60 {
        ago = "just now"
    } else if whole < 3600 {
        ago = "\(whole / 60) min ago"
    } else if whole < 86400 {
        ago = "\(whole / 3600) h ago"
    } else {
        ago = whole < 172_800 ? "1 day ago" : "\(whole / 86400) days ago"
    }
    return "Ready. The app asked \(ago)"
}

/// The app's name for the kind of job an op belongs to (job_kinds.JOB_KIND_LABELS).
func jobKind(_ op: String) -> String? {
    switch op {
    case "preview.frames": return "Previews"
    case "loudness.analyze": return "Plex loudness"
    case "voice.analyze": return "Plex voice activity"
    case "intro.fingerprint", "intro.end_picture", "intro.title_text", "credits.find": return "Intro & Credits"
    default: return nil
    }
}

private func fileLines(_ running: [RunningFile]) -> [String] {
    var lines = running.prefix(listedFiles).map { task -> String in
        let percent = "\(Int(min(max(task.percent, 0), 100)))%"
        let detail = [jobKind(task.op), percent].compactMap { $0 }.joined(separator: " ")
        return "\(shortened(task.file)) · \(detail)"
    }
    if running.count > listedFiles { lines.append("and \(running.count - listedFiles) more") }
    return lines
}

/// The middle goes: a file name's start names the show and its end the episode and type.
func shortened(_ name: String, to length: Int = 48) -> String {
    guard name.count > length else { return name }
    let kept = length - 1
    return "\(name.prefix(kept - kept / 2))…\(name.suffix(kept / 2))"
}

/// The app's Nodes page. Only an http(s) address is ever opened.
func appPage(_ address: String) -> URL? {
    guard let url = URL(string: address), let scheme = url.scheme?.lowercased(), ["http", "https"].contains(scheme),
        nonEmpty(url.host) != nil
    else { return nil }
    return url.appendingPathComponent("nodes")
}

/// A menu item is one line, so a long reason becomes several.
func wrapped(_ text: String, width: Int = 60) -> [String] {
    var lines: [String] = []
    var line = ""
    for word in text.split(whereSeparator: \.isWhitespace) {
        if !line.isEmpty && line.count + 1 + word.count > width {
            lines.append(line)
            line = ""
        }
        line += line.isEmpty ? String(word) : " \(word)"
    }
    if !line.isEmpty { lines.append(line) }
    return lines
}
