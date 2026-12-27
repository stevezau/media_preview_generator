import Foundation

public struct RunningFile: Equatable {
    public let file: String
    public let op: String
    public let percent: Double

    public init(file: String, op: String, percent: Double) {
        self.file = file
        self.op = op
        self.percent = percent
    }
}

/// The connection of a node that calls the app. A node added by address has none.
public struct AppConnection: Equatable {
    public let url: String
    public let state: String
    public let problem: String
    /// The app's switch for this node; nil until the app has said.
    public let paused: Bool?

    public init(url: String, state: String, problem: String, paused: Bool?) {
        self.url = url
        self.state = state
        self.problem = problem
        self.paused = paused
    }
}

/// A node's answer to GET /v1/status.
public struct NodeStatus: Equatable {
    public let name: String
    public let version: String
    /// The node is shutting down.
    public let stopping: Bool
    public let running: [RunningFile]
    public let app: AppConnection?
    /// Seconds since the app last called the node.
    public let askedSeconds: Double?

    public init(
        name: String, version: String, stopping: Bool = false, running: [RunningFile], app: AppConnection?,
        askedSeconds: Double?
    ) {
        self.name = name
        self.version = version
        self.stopping = stopping
        self.running = running
        self.app = app
        self.askedSeconds = askedSeconds
    }

    /// nil when the answer isn't a status at all. A single bad field is left out.
    public init?(data: Data) {
        guard let object = jsonObject(data), let running = object["running"] as? [Any] else { return nil }
        let node = object["node"] as? [String: Any] ?? [:]
        name = object["name"] as? String ?? node["name"] as? String ?? ""
        version = object["version"] as? String ?? node["version"] as? String ?? ""
        stopping = boolean(object["stopping"]) ?? false
        self.running = running.compactMap { entry in
            guard let fields = entry as? [String: Any], let file = fields["file"] as? String else { return nil }
            return RunningFile(
                file: file, op: fields["op"] as? String ?? "", percent: number(fields["percent"]) ?? 0)
        }
        app = (object["app"] as? [String: Any]).map { fields in
            AppConnection(
                url: fields["url"] as? String ?? "", state: fields["state"] as? String ?? "",
                problem: fields["problem"] as? String ?? "", paused: boolean(fields["paused"]))
        }
        askedSeconds = number(object["asked_s"])
    }
}

// JSONSerialization hands numbers and booleans over as NSNumber, and either casts to the other.
private func isBoolean(_ value: NSNumber) -> Bool { CFGetTypeID(value) == CFBooleanGetTypeID() }

private func boolean(_ value: Any?) -> Bool? {
    guard let value = value as? NSNumber, isBoolean(value) else { return nil }
    return value.boolValue
}

private func number(_ value: Any?) -> Double? {
    guard let value = value as? NSNumber, !isBoolean(value), value.doubleValue.isFinite else { return nil }
    return value.doubleValue
}

/// What happened to a POST /v1/pause: nil when the app took it, else why it didn't.
public func pauseFailure(status: Int?, body: Data?) -> String? {
    guard let status else { return "The node didn't answer." }
    let object = body.flatMap(jsonObject) ?? [:]
    if status == 200, boolean(object["paused"]) != nil { return nil }
    let error = object["error"] as? [String: Any]
    return nonEmpty(error?["message"] as? String) ?? "The node answered HTTP \(status)."
}
