import Foundation
import NodeIconCore

/// Confirms that the program on a node's port is that node, before it is sent the node's key.
final class PortOwner {
    private let lock = NSLock()
    /// The process last confirmed on each port, and when. Looking costs three programs, so it is done again only after
    /// a while, once that process is gone, or when a request has failed.
    private var confirmed: [Int: (pid: Int32, at: Date)] = [:]
    private static let trustedFor: TimeInterval = 30

    func confirms(_ node: InstalledNode) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if let last = confirmed[node.port], kill(last.pid, 0) == 0, -last.at.timeIntervalSinceNow < Self.trustedFor {
            return true
        }
        confirmed[node.port] = nil
        guard let job = Launchctl.pid(node.kind.label) else { return false }
        let listeners = processIds(
            Launchctl.run(["-nP", "-a", "-iTCP:\(node.port)", "-sTCP:LISTEN", "-t"], program: "/usr/sbin/lsof").output)
        let children = processIds(Launchctl.run(["-P", "\(job)"], program: "/usr/bin/pgrep").output)
        guard let first = listeners.first, listenersAreNode(listeners, job: job, children: children) else {
            return false
        }
        confirmed[node.port] = (first, Date())
        return true
    }

    func forget(_ node: InstalledNode) {
        lock.lock()
        defer { lock.unlock() }
        confirmed[node.port] = nil
    }
}
