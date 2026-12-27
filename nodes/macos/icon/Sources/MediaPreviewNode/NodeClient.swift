import Foundation
import NodeIconCore

/// Asks the nodes on this Mac, with each one's own key, once the port is confirmed theirs. Nothing here logs anything.
enum NodeClient {
    private static let session: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        // These are this Mac's own ports: never through a proxy.
        configuration.connectionProxyDictionary = [:]
        return URLSession(configuration: configuration)
    }()

    private static let owner = PortOwner()

    static func installedNodes(home: String = NSHomeDirectory()) -> [InstalledNode] {
        NodeKind.allCases.compactMap { kind in
            let path = agentPath(label: kind.label, home: home)
            guard FileManager.default.fileExists(atPath: path) else { return nil }
            return InstalledNode(kind: kind, agent: FileManager.default.contents(atPath: path) ?? Data(), home: home)
        }
    }

    /// What the node said of its status, or nil when it said nothing.
    static func status(of node: InstalledNode) -> Observation? {
        let answer = send(node, to: node.statusURL, body: nil, timeout: 3)
        return answer.flatMap { observation(httpStatus: $0.status, body: $0.body) }
    }

    /// nil when the app took the switch, else why it didn't.
    static func setPaused(_ paused: Bool, on node: InstalledNode) -> String? {
        let body = try? JSONSerialization.data(withJSONObject: ["paused": paused])
        // Longer than a status: the node asks the app before it answers.
        let answer = send(node, to: node.pauseURL, body: body, timeout: 20)
        return pauseFailure(status: answer?.status, body: answer?.body)
    }

    private static func send(_ node: InstalledNode, to url: URL, body: Data?, timeout: TimeInterval)
        -> (status: Int, body: Data)?
    {
        // Anything else on the port gets nothing at all, and counts as no answer.
        guard owner.confirms(node) else { return nil }
        var request = URLRequest(url: url, timeoutInterval: timeout)
        // Read every time: a reinstall can change it.
        let identity = FileManager.default.contents(atPath: node.identityPath)
        if let key = identity.flatMap(nodeKey(fromIdentity:)) {
            request.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization")
        }
        request.setValue("1", forHTTPHeaderField: "X-MPG-Node-Protocol")
        if let body {
            request.httpMethod = "POST"
            request.httpBody = body
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let done = DispatchSemaphore(value: 0)
        var answer: (status: Int, body: Data)?
        session.dataTask(with: request) { data, response, _ in
            if let response = response as? HTTPURLResponse { answer = (response.statusCode, data ?? Data()) }
            done.signal()
        }.resume()
        done.wait()
        if answer?.status != 200 { owner.forget(node) }
        return answer
    }
}
