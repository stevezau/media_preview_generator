import AppKit

let application = NSApplication.shared
let delegate = AppDelegate()
application.delegate = delegate
// No Dock icon, also when run outside its bundle.
application.setActivationPolicy(.accessory)
application.run()
