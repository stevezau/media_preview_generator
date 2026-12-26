// swift-tools-version:5.9
import PackageDescription

let package = Package(
    name: "MediaPreviewNode",
    platforms: [.macOS(.v13)],
    targets: [
        // Everything that can be decided without a screen, so it can be tested.
        .target(name: "NodeIconCore"),
        .executableTarget(name: "MediaPreviewNode", dependencies: ["NodeIconCore"]),
        .testTarget(name: "NodeIconCoreTests", dependencies: ["NodeIconCore"]),
    ]
)
