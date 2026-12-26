import AppKit
import NodeIconCore

/// The menu bar item: asks the nodes on a timer and does what the menu is told.
final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private var statusItem: NSStatusItem?
    private let menu = NSMenu()
    private var model: MenuModel?
    private var timer: Timer?
    private var asking = false
    /// Since when each node has given no status. Only the refresh under way touches it.
    private var silent: [NodeKind: Silence] = [:]
    /// An action is under way: a second press does nothing.
    private var busy = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        if startedByLaunchd(environment: ProcessInfo.processInfo.environment) {
            show()
        } else {
            openedByHand()
        }
    }

    /// Opened again while already running.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        DispatchQueue.global().async {
            let problem = Self.startNodes()
            DispatchQueue.main.async {
                if let problem { self.report("Couldn't start the node", problem) }
            }
        }
        return false
    }

    /// Opening the app is how a quit node comes back. The icon itself then belongs to launchd, as at login, so that
    /// this copy leaves once that one is started.
    private func openedByHand() {
        DispatchQueue.global().async {
            let problem = Self.startNodes()
            let agent = agentPath(label: iconLabel, home: NSHomeDirectory())
            let handedOver =
                FileManager.default.fileExists(atPath: agent) && Launchctl.start(label: iconLabel, agent: agent) == nil
                && Launchctl.state(iconLabel) != .notLoaded
            DispatchQueue.main.async {
                if let problem { self.report("Couldn't start the node", problem) }
                if handedOver {
                    NSApp.terminate(nil)
                } else {
                    self.show()
                }
            }
        }
    }

    private static func startNodes() -> String? {
        var problem: String?
        for node in NodeClient.installedNodes() {
            let agent = agentPath(label: node.kind.label, home: NSHomeDirectory())
            problem = Launchctl.start(label: node.kind.label, agent: agent) ?? problem
        }
        return problem
    }

    private func show() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.button?.image = StatusIcon.image(.idle)
        item.button?.setAccessibilityLabel("Media Preview Node")
        menu.delegate = self
        menu.autoenablesItems = false
        item.menu = menu
        statusItem = item
        let starting = summarize(.silent(processRunning: true, starting: true))
        render(MenuModel(nodes: NodeClient.installedNodes().map { ($0.kind, starting) }))
        refresh()
        schedule(every: 5)
    }

    func menuWillOpen(_ menu: NSMenu) {
        refresh()
        schedule(every: 2)
    }

    func menuDidClose(_ menu: NSMenu) {
        schedule(every: 5)
    }

    private func schedule(every seconds: TimeInterval) {
        timer?.invalidate()
        let timer = Timer(timeInterval: seconds, repeats: true) { [weak self] _ in self?.refresh() }
        // The common modes include menu tracking, so an open menu keeps updating.
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer
    }

    private func refresh() {
        guard !asking else { return }
        asking = true
        DispatchQueue.global().async {
            let summaries = NodeClient.installedNodes().map { ($0.kind, summarize(self.observe($0))) }
            DispatchQueue.main.async {
                self.asking = false
                self.render(MenuModel(nodes: summaries))
            }
        }
    }

    private func observe(_ node: InstalledNode) -> Observation {
        if let answer = NodeClient.status(of: node) {
            silent[node.kind] = nil
            return answer
        }
        guard Launchctl.state(node.kind.label) == .running else {
            silent[node.kind] = nil
            return .silent(processRunning: false, starting: false)
        }
        let silence = Silence(previous: silent[node.kind], pid: Launchctl.pid(node.kind.label), now: Date())
        silent[node.kind] = silence
        return .silent(processRunning: true, starting: isStarting(silentFor: Date().timeIntervalSince(silence.since)))
    }

    private func render(_ model: MenuModel) {
        guard model != self.model else { return }
        self.model = model
        statusItem?.button?.image = StatusIcon.image(model.look)
        statusItem?.button?.toolTip = "Media Preview Node: \(model.summaryLine)"
        menu.removeAllItems()
        for row in model.rows { menu.addItem(item(for: row)) }
    }

    private func item(for row: MenuRow) -> NSMenuItem {
        switch row {
        case .separator:
            return .separator()
        case .header(let title):
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            item.attributedTitle = NSAttributedString(
                string: title, attributes: [.font: NSFont.boldSystemFont(ofSize: NSFont.smallSystemFontSize)])
            item.isEnabled = false
            return item
        case .text(let text):
            let item = NSMenuItem(title: text, action: nil, keyEquivalent: "")
            item.isEnabled = false
            return item
        case .action(let title, let action):
            let item = NSMenuItem(title: title, action: #selector(chosen(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = action
            return item
        }
    }

    @objc private func chosen(_ sender: NSMenuItem) {
        guard let action = sender.representedObject as? MenuAction else { return }
        switch action {
        case .openApp(let page):
            if !NSWorkspace.shared.open(page) { report("Couldn't open the app", page.absoluteString) }
        case .showLog(let kind):
            showLog(kind)
        case .setPaused(let paused, let kind):
            perform(paused ? "Couldn't pause the node" : "Couldn't resume the node") {
                guard let node = Self.node(kind) else { return "It isn't installed any more." }
                return NodeClient.setPaused(paused, on: node)
            }
        case .restart(let kind):
            perform("Couldn't restart the node") {
                Launchctl.restart(label: kind.label, agent: agentPath(label: kind.label, home: NSHomeDirectory()))
            }
        case .quit:
            quit()
        }
    }

    private static func node(_ kind: NodeKind) -> InstalledNode? {
        NodeClient.installedNodes().first { $0.kind == kind }
    }

    private func showLog(_ kind: NodeKind) {
        guard let path = Self.node(kind)?.logPath, FileManager.default.fileExists(atPath: path),
            NSWorkspace.shared.open(URL(fileURLWithPath: path))
        else {
            report("Couldn't show the log", "There is no log to open yet.")
            return
        }
    }

    private func perform(_ failureTitle: String, _ work: @escaping () -> String?) {
        guard !busy else { return }
        busy = true
        DispatchQueue.global().async {
            let problem = work()
            DispatchQueue.main.async {
                self.busy = false
                if let problem { self.report(failureTitle, problem) }
                self.refresh()
            }
        }
    }

    /// The nodes and the icon stop until the next login, or until the app is opened.
    private func quit() {
        guard !busy else { return }
        busy = true
        DispatchQueue.global().async {
            let problem = NodeClient.installedNodes().compactMap { Launchctl.stop(label: $0.kind.label) }.first
            if problem == nil { Launchctl.unloadSelf() }
            DispatchQueue.main.async {
                self.busy = false
                if let problem {
                    self.report("Couldn't stop the node", problem)
                    return
                }
                NSApp.terminate(nil)
            }
        }
    }

    private func report(_ title: String, _ reason: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = reason
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }
}
