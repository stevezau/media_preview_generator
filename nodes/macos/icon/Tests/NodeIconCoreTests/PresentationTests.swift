import XCTest

@testable import NodeIconCore

private func app(_ state: String = "connected", paused: Bool? = false, problem: String = "", url: String = "http://a:8080")
    -> AppConnection
{
    AppConnection(url: url, state: state, problem: problem, paused: paused)
}

private func status(_ app: AppConnection?, files: Int = 0, asked: Double? = nil) -> Observation {
    let running = (0..<files).map { RunningFile(file: "f\($0).mkv", op: "preview.frames", percent: 41.7) }
    return .answered(NodeStatus(name: "mac", version: "5.8.0", running: running, app: app, askedSeconds: asked))
}

final class PresentationTests: XCTestCase {
    private func check(_ observation: Observation, _ look: Look, _ line: String, file: StaticString = #filePath, at: UInt = #line) {
        let summary = summarize(observation)
        XCTAssertEqual(summary.look, look, file: file, line: at)
        XCTAssertEqual(summary.statusLine, line, file: file, line: at)
    }

    func testEveryStateOfAWorkerNodeThatCallsTheApp() {
        check(status(app()), .idle, "Connected, waiting for work")
        check(status(app(), files: 1), .working, "Working on 1 file")
        check(status(app(), files: 2), .working, "Working on 2 files")
        check(status(app(paused: nil), files: 2), .working, "Working on 2 files")
        check(status(app(paused: true)), .paused, "Paused. Takes no new files")
        check(status(app(paused: true), files: 1), .paused, "Paused. Finishing 1 file")
        check(status(app("connecting")), .idle, "Starting…")
        check(status(app("connecting", problem: "no route")), .trouble, "Not connected to the app")
        check(status(app("refused", problem: "bad code")), .trouble, "Not connected to the app")
        check(status(app("something new")), .trouble, "Not connected to the app")
        check(.silent(processRunning: true, starting: true), .idle, "Starting…")
        check(.silent(processRunning: true, starting: false), .trouble, "Not answering")
        check(.silent(processRunning: false, starting: true), .trouble, "Stopped")
        check(.silent(processRunning: false, starting: false), .trouble, "Stopped")
        XCTAssertTrue(isStarting(silentFor: 59))
        XCTAssertFalse(isStarting(silentFor: 60))
        let stopping = NodeStatus(
            name: "mac", version: "1", stopping: true, running: [], app: app(), askedSeconds: nil)
        check(.answered(stopping), .idle, "Stopping…")
        XCTAssertNil(summarize(.answered(stopping)).paused)
    }

    func testWhatEachHTTPStatusMeans() {
        let body = Data(#"{"running":[]}"#.utf8)
        XCTAssertEqual(
            observation(httpStatus: 200, body: body),
            .answered(NodeStatus(name: "", version: "", running: [], app: nil, askedSeconds: nil)))
        XCTAssertNil(observation(httpStatus: 200, body: Data("x".utf8)))
        XCTAssertNil(observation(httpStatus: 429, body: body))
        XCTAssertNil(observation(httpStatus: 500, body: body))
        check(observation(httpStatus: 404, body: body)!, .idle, "Running. Update this node to see what it does.")
        check(observation(httpStatus: 401, body: body)!, .trouble, "The node refused the icon's key.")
    }

    func testANewProcessStartsItsSilenceAgain() {
        let first = Date(timeIntervalSince1970: 100)
        let later = Date(timeIntervalSince1970: 400)
        let silence = Silence(previous: nil, pid: 7, now: first)
        XCTAssertEqual(Silence(previous: silence, pid: 7, now: later).since, first)
        XCTAssertEqual(Silence(previous: silence, pid: 8, now: later).since, later)
    }

    func testANodeTheAppCalls() {
        check(status(nil), .idle, "Ready. The app hasn't asked yet")
        check(status(nil, asked: -1), .idle, "Ready. The app hasn't asked yet")
        check(status(nil, asked: 0), .idle, "Ready. The app asked just now")
        check(status(nil, asked: 75), .idle, "Ready. The app asked 1 min ago")
        check(status(nil, asked: 7300), .idle, "Ready. The app asked 2 h ago")
        check(status(nil, asked: 90_000), .idle, "Ready. The app asked 1 day ago")
        check(status(nil, asked: 1e300), .idle, "Ready. The app asked 11574 days ago")
        check(status(nil, files: 3), .working, "Working on 3 files")
        let summary = summarize(status(nil))
        XCTAssertNil(summary.paused)
        XCTAssertNil(summary.appPage)
    }

    func testPauseAndOpenTheApp() {
        XCTAssertEqual(summarize(status(app())).paused, false)
        XCTAssertEqual(summarize(status(app(paused: true))).paused, true)
        XCTAssertNil(summarize(status(app(paused: nil))).paused)
        XCTAssertNil(summarize(status(app("connecting", paused: true, problem: "no route"))).paused)
        XCTAssertEqual(summarize(status(app())).appPage?.absoluteString, "http://a:8080/nodes")
        XCTAssertEqual(
            summarize(status(app(url: "https://h/mpg"))).appPage?.absoluteString, "https://h/mpg/nodes")
        for url in ["", "file:///etc/passwd", "a:8080", "javascript:alert(1)", "http://"] {
            XCTAssertNil(summarize(status(app(url: url))).appPage, url)
        }
    }

    func testFileLines() {
        XCTAssertEqual(summarize(status(app(), files: 1)).files, ["f0.mkv · Previews 41%"])
        let many = summarize(status(app(), files: 7)).files
        XCTAssertEqual(many.count, 5)
        XCTAssertEqual(many.last, "and 3 more")
        let odd = NodeStatus(
            name: "", version: "", running: [RunningFile(file: "x", op: "new.op", percent: 250)], app: nil,
            askedSeconds: nil)
        XCTAssertEqual(summarize(.answered(odd)).files, ["x · 100%"])
        XCTAssertNil(summarize(.answered(odd)).identity)
        XCTAssertEqual(summarize(status(app())).identity, "mac, version 5.8.0")
        XCTAssertEqual(shortened("abcdefghij", to: 7), "abc…hij")
        XCTAssertEqual(shortened("abc", to: 7), "abc")
    }

    func testJobKinds() {
        XCTAssertEqual(jobKind("preview.frames"), "Previews")
        XCTAssertEqual(jobKind("loudness.analyze"), "Plex loudness")
        XCTAssertEqual(jobKind("voice.analyze"), "Plex voice activity")
        for op in ["intro.fingerprint", "intro.end_picture", "intro.title_text", "credits.find"] {
            XCTAssertEqual(jobKind(op), "Intro & Credits", op)
        }
        XCTAssertNil(jobKind(""))
    }

    func testBothNodesOnOneMacShowTheMostUrgentLook() {
        let order: [Look] = [.trouble, .paused, .working, .idle]
        for (index, urgent) in order.enumerated() {
            for other in order[index...] {
                for pair in [(urgent, other), (other, urgent)] {
                    let model = MenuModel(nodes: [
                        (.worker, NodeSummary(look: pair.0, statusLine: "w")),
                        (.plexDatabase, NodeSummary(look: pair.1, statusLine: "p")),
                    ])
                    XCTAssertEqual(model.look, urgent)
                }
            }
        }
    }

    func testMenuOfOneWorkerNode() {
        let model = MenuModel(nodes: [(.worker, summarize(status(app(), files: 1)))])
        XCTAssertEqual(
            model.rows,
            [
                .text("Working on 1 file"), .text("f0.mkv · Previews 41%"), .text("mac, version 5.8.0"), .separator,
                .action("Pause", .setPaused(true, .worker)),
                .action("Open the app", .openApp(URL(string: "http://a:8080/nodes")!)),
                .action("Show log", .showLog(.worker)), .action("Restart", .restart(.worker)), .separator,
                .action("Quit", .quit),
            ])
    }

    func testMenuOfTwoNodesNamesEachAndQuitsOnce() {
        let model = MenuModel(nodes: [
            (.worker, summarize(status(app(paused: true, problem: "")))),
            (.plexDatabase, summarize(status(nil))),
        ])
        XCTAssertEqual(
            model.rows,
            [
                .header("Worker node"), .text("Paused. Takes no new files"), .text("mac, version 5.8.0"), .separator,
                .action("Resume", .setPaused(false, .worker)),
                .action("Open the app", .openApp(URL(string: "http://a:8080/nodes")!)),
                .action("Show log", .showLog(.worker)), .action("Restart", .restart(.worker)), .separator,
                .header("Plex database node"), .text("Ready. The app hasn't asked yet"), .text("mac, version 5.8.0"),
                .separator, .action("Show log", .showLog(.plexDatabase)),
                .action("Restart", .restart(.plexDatabase)), .separator, .action("Quit", .quit),
            ])
        XCTAssertEqual(model.summaryLine, "Paused. Takes no new files")
    }

    func testTheNodesReasonIsBelowTheStatusAndWraps() {
        let reason = String(repeating: "word ", count: 30)
        let model = MenuModel(nodes: [(.worker, summarize(status(app("connecting", problem: reason))))])
        XCTAssertEqual(model.rows[0], .text("Not connected to the app"))
        XCTAssertEqual(model.rows[1], .text(String(repeating: "word ", count: 12).dropLast().description))
        XCTAssertEqual(wrapped(""), [])
    }

    func testNoNodeInstalled() {
        let model = MenuModel(nodes: [])
        XCTAssertEqual(model.look, .trouble)
        XCTAssertEqual(model.rows, [.text("No node is installed"), .separator, .action("Quit", .quit)])
    }
}
