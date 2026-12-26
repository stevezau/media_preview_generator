import XCTest

@testable import NodeIconCore

private func plist(_ body: [String: Any]) -> Data {
    try! PropertyListSerialization.data(fromPropertyList: body, format: .xml, options: 0)
}

final class InstalledNodeTests: XCTestCase {
    private let home = "/Users/me"
    private let support = "/Users/me/Library/Application Support/MediaPreviewGenerator"

    func testWorkerReadsItsEnvironment() {
        let agent = plist([
            "EnvironmentVariables": ["NODE_PORT": "9500", "CONFIG_DIR": "/cfg"], "StandardErrorPath": "/logs/err.log",
        ])
        let node = InstalledNode(kind: .worker, agent: agent, home: home)
        XCTAssertEqual(node.port, 9500)
        XCTAssertEqual(node.identityPath, "/cfg/node.json")
        XCTAssertEqual(node.logPath, "/logs/err.log")
        XCTAssertEqual(node.statusURL.absoluteString, "http://127.0.0.1:9500/v1/status")
        XCTAssertEqual(node.pauseURL.absoluteString, "http://127.0.0.1:9500/v1/pause")
    }

    func testPlexDatabaseNodeReadsItsArguments() {
        let agent = plist([
            "ProgramArguments": ["/x/PlexDbNode", "--port", "9495", "--config-dir", "/data", "--plex-config-dir", "/p"]
        ])
        let node = InstalledNode(kind: .plexDatabase, agent: agent, home: home)
        XCTAssertEqual(node.port, 9495)
        XCTAssertEqual(node.configDir, "/data")
        XCTAssertEqual(node.logPath, "/data/logs/node.log")
    }

    func testMalformedLoginItemsGetTheInstallersDefaults() {
        let broken: [Data] = [
            Data(), Data("not a plist".utf8), plist([:]),
            plist(["EnvironmentVariables": "x", "ProgramArguments": "y"]),
            plist(["EnvironmentVariables": ["NODE_PORT": "70000"], "ProgramArguments": ["p", "--port", "abc"]]),
            plist(["ProgramArguments": ["p", "--config-dir"]]),
        ]
        for data in broken {
            let worker = InstalledNode(kind: .worker, agent: data, home: home)
            XCTAssertEqual(worker.port, 9494)
            XCTAssertEqual(worker.configDir, "\(support)/WorkerNode/config")
            XCTAssertEqual(worker.logPath, "\(support)/WorkerNode/logs/node.err.log")
            let database = InstalledNode(kind: .plexDatabase, agent: data, home: home)
            XCTAssertEqual(database.port, 9494)
            XCTAssertEqual(database.configDir, "\(support)/node")
        }
    }

    func testKeyFromNodeJson() {
        XCTAssertEqual(nodeKey(fromIdentity: Data(#"{"id":"a","key":"Ab-_9"}"#.utf8)), "Ab-_9")
        for bad in ["", "[]", "{}", #"{"key":5}"#, #"{"key":""}"#, #"{"key":"a b"}"#, #"{"key":"a\nb"}"#, "{"] {
            XCTAssertNil(nodeKey(fromIdentity: Data(bad.utf8)), bad)
        }
    }

    func testJobStateAndStarting() {
        let running = "gui/501/x = {\n\tactive count = 1\n\tstate = running\n}"
        let waiting = "gui/501/x = {\n\tstate = spawn scheduled\n\t\tstate = running\n}"
        XCTAssertEqual(JobState(printStatus: 0, output: running), .running)
        XCTAssertEqual(JobState(printStatus: 0, output: waiting), .loaded)
        XCTAssertEqual(JobState(printStatus: 113, output: running), .notLoaded)
        XCTAssertEqual(
            startCommand(state: .notLoaded, label: "l", agent: "/a.plist", uid: 501),
            ["bootstrap", "gui/501", "/a.plist"])
        XCTAssertEqual(
            startCommand(state: .loaded, label: "l", agent: "/a.plist", uid: 501), ["kickstart", "gui/501/l"])
        XCTAssertNil(startCommand(state: .running, label: "l", agent: "/a.plist", uid: 501))
    }

    func testWhoStartedTheIcon() {
        XCTAssertTrue(startedByLaunchd(environment: ["XPC_SERVICE_NAME": iconLabel]))
        XCTAssertFalse(startedByLaunchd(environment: ["XPC_SERVICE_NAME": "application.\(iconLabel).1.2"]))
        XCTAssertFalse(startedByLaunchd(environment: [:]))
    }
}
