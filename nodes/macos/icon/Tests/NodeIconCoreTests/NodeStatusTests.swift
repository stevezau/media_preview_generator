import XCTest

@testable import NodeIconCore

final class NodeStatusTests: XCTestCase {
    private func parse(_ json: String) -> NodeStatus? { NodeStatus(data: Data(json.utf8)) }

    func testAFullAnswer() {
        let status = parse(
            #"""
            {"ok":true,"name":"mac","version":"5.8.0","roles":["worker"],"stopping":false,
             "running":[{"file":"a.mkv","op":"voice.analyze","percent":12.5}],
             "app":{"url":"http://a","state":"connected","problem":"","paused":true},"asked_s":null}
            """#)
        XCTAssertEqual(
            status,
            NodeStatus(
                name: "mac", version: "5.8.0",
                running: [RunningFile(file: "a.mkv", op: "voice.analyze", percent: 12.5)],
                app: AppConnection(url: "http://a", state: "connected", problem: "", paused: true),
                askedSeconds: nil))
    }

    func testNameAndVersionFromTheNodeBlock() {
        let status = parse(#"{"node":{"name":"n","version":"1"},"running":[],"app":null,"asked_s":3}"#)
        XCTAssertEqual(status, NodeStatus(name: "n", version: "1", running: [], app: nil, askedSeconds: 3))
    }

    func testBadFieldsAreLeftOut() {
        let status = parse(
            #"""
            {"name":5,"running":[1,{},{"file":"a","percent":"x","op":2},{"file":"b","percent":true}],
             "app":{"url":1,"state":null,"paused":1},"asked_s":true}
            """#)
        XCTAssertEqual(
            status,
            NodeStatus(
                name: "", version: "",
                running: [RunningFile(file: "a", op: "", percent: 0), RunningFile(file: "b", op: "", percent: 0)],
                app: AppConnection(url: "", state: "", problem: "", paused: nil), askedSeconds: nil))
        XCTAssertNil(parse(#"{"running":[],"app":"x"}"#)?.app)
    }

    func testAnswersThatAreNoStatus() {
        for bad in ["", "{", "[]", "null", "<html>", "{}", #"{"ok":false}"#, #"{"running":3}"#] {
            XCTAssertNil(parse(bad), bad)
        }
    }

    func testPauseAnswers() {
        func failure(_ status: Int?, _ body: String) -> String? {
            pauseFailure(status: status, body: Data(body.utf8))
        }
        XCTAssertNil(failure(200, #"{"ok":true,"paused":false}"#))
        XCTAssertEqual(failure(409, #"{"error":{"message":"Pause it in the app."}}"#), "Pause it in the app.")
        XCTAssertEqual(failure(502, "nonsense"), "The node answered HTTP 502.")
        XCTAssertEqual(failure(200, "{}"), "The node answered HTTP 200.")
        XCTAssertEqual(pauseFailure(status: nil, body: nil), "The node didn't answer.")
    }
}
