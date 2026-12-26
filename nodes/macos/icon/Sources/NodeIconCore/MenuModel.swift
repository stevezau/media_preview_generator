import Foundation

public enum MenuAction: Equatable {
    case setPaused(Bool, NodeKind)
    case openApp(URL)
    case showLog(NodeKind)
    case restart(NodeKind)
    case quit
}

public enum MenuRow: Equatable {
    case header(String)
    case text(String)
    case separator
    case action(String, MenuAction)
}

public struct MenuModel: Equatable {
    public let look: Look
    public let summaryLine: String
    public let rows: [MenuRow]

    /// One section per node; a node is named only when there are two.
    public init(nodes: [(NodeKind, NodeSummary)]) {
        let worst = nodes.max { $0.1.look < $1.1.look }
        look = worst?.1.look ?? .trouble
        summaryLine = worst?.1.statusLine ?? "No node is installed"
        var rows: [MenuRow] = []
        if nodes.isEmpty { rows.append(.text("No node is installed")) }
        for (index, (kind, summary)) in nodes.enumerated() {
            if index > 0 { rows.append(.separator) }
            if nodes.count > 1 { rows.append(.header(kind.title)) }
            rows.append(.text(summary.statusLine))
            rows += wrapped(summary.reason ?? "").map(MenuRow.text)
            rows += summary.files.map(MenuRow.text)
            if let identity = summary.identity { rows.append(.text(identity)) }
            rows.append(.separator)
            if let paused = summary.paused {
                rows.append(.action(paused ? "Resume" : "Pause", .setPaused(!paused, kind)))
            }
            if let page = summary.appPage { rows.append(.action("Open the app", .openApp(page))) }
            rows.append(.action("Show log", .showLog(kind)))
            rows.append(.action("Restart", .restart(kind)))
        }
        rows.append(.separator)
        rows.append(.action("Quit", .quit))
        self.rows = rows
    }
}
