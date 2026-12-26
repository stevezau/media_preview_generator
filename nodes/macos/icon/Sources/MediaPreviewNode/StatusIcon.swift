import AppKit
import NodeIconCore

/// The menu bar picture: a film frame with what the node is doing inside. A template image, so the system colours it
/// for a light or dark menu bar.
enum StatusIcon {
    static func image(_ look: Look) -> NSImage {
        let image = NSImage(size: NSSize(width: 18, height: 18), flipped: false) { _ in
            NSColor.black.set()
            let frame = NSBezierPath(
                roundedRect: NSRect(x: 1.5, y: 3, width: 15, height: 12), xRadius: 3, yRadius: 3)
            frame.lineWidth = 1.5
            frame.stroke()
            switch look {
            case .idle: playTriangle()
            case .working:
                playTriangle()
                dot()
            case .paused:
                for x in [6.25, 9.75] { NSRect(x: x, y: 6, width: 2, height: 6).fill() }
            case .trouble:
                NSRect(x: 8, y: 8.25, width: 2, height: 4.75).fill()
                NSRect(x: 8, y: 5, width: 2, height: 2).fill()
            }
            return true
        }
        image.isTemplate = true
        return image
    }

    private static func playTriangle() {
        let triangle = NSBezierPath()
        triangle.move(to: NSPoint(x: 7, y: 6))
        triangle.line(to: NSPoint(x: 12, y: 9))
        triangle.line(to: NSPoint(x: 7, y: 12))
        triangle.close()
        triangle.fill()
    }

    private static func dot() {
        // A cleared ring keeps the dot apart from the frame behind it.
        NSGraphicsContext.current?.compositingOperation = .clear
        NSBezierPath(ovalIn: NSRect(x: 10, y: 0, width: 8, height: 8)).fill()
        NSGraphicsContext.current?.compositingOperation = .sourceOver
        NSBezierPath(ovalIn: NSRect(x: 11.25, y: 1.25, width: 5.5, height: 5.5)).fill()
    }
}
