import Foundation

/// The two nodes a Mac can run, and where each one's installer puts things.
public enum NodeKind: CaseIterable {
    case worker
    case plexDatabase

    public var label: String {
        switch self {
        case .worker: return "dev.mediapreviewgenerator.workernode"
        case .plexDatabase: return "dev.mediapreviewgenerator.plexdbnode"
        }
    }

    public var title: String {
        switch self {
        case .worker: return "Worker node"
        case .plexDatabase: return "Plex database node"
        }
    }
}

public let defaultNodePort = 9494

public func agentPath(label: String, home: String) -> String {
    "\(home)/Library/LaunchAgents/\(label).plist"
}

/// One node installed for this user: what its login item says about reaching it.
public struct InstalledNode: Equatable {
    public let kind: NodeKind
    public let port: Int
    public let configDir: String
    public let logPath: String

    public var statusURL: URL { url("v1/status") }
    public var pauseURL: URL { url("v1/pause") }
    public var identityPath: String { "\(configDir)/node.json" }

    // The port is a checked number, so the string is always a URL.
    private func url(_ path: String) -> URL { URL(string: "http://127.0.0.1:\(port)/\(path)")! }

    /// A login item that can't be read still names an installed node: it gets the installer's defaults, and shows
    /// as stopped or unreachable if they are wrong.
    public init(kind: NodeKind, agent: Data, home: String) {
        let plist = (try? PropertyListSerialization.propertyList(from: agent, format: nil)) as? [String: Any] ?? [:]
        let environment = plist["EnvironmentVariables"] as? [String: Any] ?? [:]
        let arguments = plist["ProgramArguments"] as? [String] ?? []
        let support = "\(home)/Library/Application Support/MediaPreviewGenerator"
        self.kind = kind
        switch kind {
        case .worker:
            // install-worker.sh passes both as environment variables.
            port = validPort(environment["NODE_PORT"] as? String)
            configDir = nonEmpty(environment["CONFIG_DIR"] as? String) ?? "\(support)/WorkerNode/config"
            logPath = nonEmpty(plist["StandardErrorPath"] as? String) ?? "\(support)/WorkerNode/logs/node.err.log"
        case .plexDatabase:
            // install.sh passes both as arguments, and the program writes its own log.
            port = validPort(value(of: "--port", in: arguments))
            let folder = nonEmpty(value(of: "--config-dir", in: arguments)) ?? "\(support)/node"
            configDir = folder
            logPath = "\(folder)/logs/node.log"
        }
    }
}

private func value(of flag: String, in arguments: [String]) -> String? {
    guard let index = arguments.firstIndex(of: flag), index + 1 < arguments.count else { return nil }
    return arguments[index + 1]
}

private func validPort(_ text: String?) -> Int {
    guard let text, let port = Int(text), (1...65535).contains(port) else { return defaultNodePort }
    return port
}

func nonEmpty(_ text: String?) -> String? {
    guard let text, !text.isEmpty else { return nil }
    return text
}

/// The node's own key from its node.json, or nil. Only printable ASCII without spaces goes into a header.
public func nodeKey(fromIdentity data: Data) -> String? {
    guard let object = jsonObject(data), let key = nonEmpty(object["key"] as? String),
        key.unicodeScalars.allSatisfy({ (0x21...0x7E).contains($0.value) })
    else { return nil }
    return key
}

func jsonObject(_ data: Data) -> [String: Any]? {
    (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
}
