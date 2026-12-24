// skillctl as a Mac app: a window around the panel. The work is done by skillctl.py, which runs in the background with
// the Python inside this app, uses the same files as the command line, and stops when the app does.
import Cocoa
import WebKit

final class App: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate {
    private let sky = NSColor(srgbRed: 0x1C / 255, green: 0x1A / 255, blue: 0xB4 / 255, alpha: 1)   // the panel's header
    private let project = "https://github.com/greek-zzf/skillctl"
    private let store = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("skill-sources")
    private let log = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/skillctl.log")
    private var window: NSWindow!
    private var web: WKWebView!
    private let opening = NSTextField(labelWithString: "正在打开…")
    private var server: Process?
    private var lifeline: Pipe?   // the server's input: it stops when this closes, even if the app crashed
    private var address: URL?
    private var quitting = false

    // MARK: window

    func applicationDidFinishLaunching(_ note: Notification) {
        NSApp.mainMenu = menu()
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1320, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "skillctl"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true   // one surface with the panel's header
        window.backgroundColor = sky
        window.appearance = NSAppearance(named: .darkAqua)
        window.minSize = NSSize(width: 760, height: 560)
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.center()
        window.setFrameAutosaveName("main")

        web = WKWebView(frame: window.contentView!.bounds)
        web.appearance = NSAppearance(named: .aqua)
        web.autoresizingMask = [.width, .height]
        web.navigationDelegate = self
        web.uiDelegate = self
        web.isHidden = true
        window.contentView!.addSubview(web)
        opening.textColor = .white
        opening.font = .systemFont(ofSize: 15, weight: .medium)
        opening.translatesAutoresizingMaskIntoConstraints = false
        window.contentView!.addSubview(opening)
        NSLayoutConstraint.activate([opening.centerXAnchor.constraint(equalTo: window.contentView!.centerXAnchor),
                                     opening.centerYAnchor.constraint(equalTo: window.contentView!.centerYAnchor)])
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        start()
    }

    func applicationShouldHandleReopen(_ app: NSApplication, hasVisibleWindows: Bool) -> Bool {
        window.makeKeyAndOrderFront(nil)
        return true
    }

    func applicationSupportsSecureRestorableState(_ app: NSApplication) -> Bool { true }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        NSApp.terminate(nil)
        return false
    }

    /// Asks before leaving when something was chosen but not confirmed yet. What is already running is finished in the background.
    func applicationShouldTerminate(_ app: NSApplication) -> NSApplication.TerminateReply {
        if quitting || address == nil || web.isHidden { return .terminateNow }
        web.evaluateJavaScript("window.unconfirmed ? window.unconfirmed() : 0") { [self] value, _ in
            let count = (value as? NSNumber)?.intValue ?? 0
            let leave = count == 0 || ask("还有 \(count) 处改动没确认", "现在退出，这些改动不会生效。", "退出", "再看看")
            app.reply(toApplicationShouldTerminate: leave)
        }
        return .terminateLater
    }

    func applicationWillTerminate(_ note: Notification) {
        quitting = true
        try? lifeline?.fileHandleForWriting.close()
    }

    private func ask(_ title: String, _ text: String, _ yes: String, _ no: String) -> Bool {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = text
        alert.addButton(withTitle: yes)
        alert.addButton(withTitle: no).keyEquivalent = "\u{1b}"   // Esc
        return alert.runModal() == .alertFirstButtonReturn
    }

    // MARK: server

    private func start() {
        address = nil
        web.isHidden = true
        opening.isHidden = false
        let inside = Bundle.main.resourceURL!, process = Process(), input = Pipe(), output = Pipe()
        process.executableURL = inside.appendingPathComponent("python/bin/python3.13")
        // -I: nothing of another Python is used; -B: nothing is written into the app, that would break its signature
        process.arguments = ["-I", "-B", "-X", "utf8", "-c",
                             "import runpy, sys; sys.path.insert(0, sys.argv.pop()); runpy.run_module('skillctl', run_name='__main__')",
                             "ui", "--app", inside.appendingPathComponent("skillctl").path]
        process.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
        process.standardInput = input
        process.standardOutput = output
        try? FileManager.default.createDirectory(at: log.deletingLastPathComponent(), withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: log.path, contents: nil)
        process.standardError = (try? FileHandle(forWritingTo: log)) ?? FileHandle.nullDevice
        var said = ""
        output.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty { handle.readabilityHandler = nil; return }
            said += String(decoding: data, as: UTF8.self)
            guard let found = said.range(of: #"http://127\.0\.0\.1:\d+(?=\s)"#, options: .regularExpression) else { return }
            let url = URL(string: String(said[found]))!
            said = ""
            DispatchQueue.main.async { self?.show(url) }
        }
        process.terminationHandler = { [weak self] stopped in
            DispatchQueue.main.async { if self?.server === stopped { self?.serverStopped() } }
        }
        server = process
        lifeline = input
        do { try process.run() } catch { serverStopped() }
    }

    private func show(_ url: URL) {
        guard address != url else { return }
        address = url
        web.load(URLRequest(url: url))
    }

    private func serverStopped() {
        server = nil
        if quitting { return }
        let last = ((try? String(contentsOf: log, encoding: .utf8)) ?? "").split(separator: "\n").suffix(3).joined(separator: "\n")
        if ask("skillctl 停下来了", "你的 skill 都还在，重新打开就能继续。\(last.isEmpty ? "" : "\n\n" + last)", "重新打开", "退出") {
            start()
        } else {
            quitting = true
            NSApp.terminate(nil)
        }
    }

    // MARK: page

    func webView(_ web: WKWebView, didFinish navigation: WKNavigation!) {
        web.isHidden = false
        opening.isHidden = true
        window.makeFirstResponder(web)
    }

    func webViewWebContentProcessDidTerminate(_ web: WKWebView) { web.reload() }

    /// Only the panel is shown here; everything else opens in the browser.
    @objc(webView:decidePolicyForNavigationAction:decisionHandler:)
    func webView(_ web: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url, action.targetFrame != nil else { return decisionHandler(.allow) }   // no frame: see below
        if url.host == address?.host && url.port == address?.port { return decisionHandler(.allow) }
        openOutside(url)
        decisionHandler(.cancel)
    }

    func webView(_ web: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url { openOutside(url) }
        return nil
    }

    private func openOutside(_ url: URL) {
        if url.scheme == "https" || url.scheme == "http" { NSWorkspace.shared.open(url) }
    }

    /// 上传本地包: choose a ZIP file, or a folder.
    @objc(webView:runOpenPanelWithParameters:initiatedByFrame:completionHandler:)
    func webView(_ web: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.appearance = NSApp.effectiveAppearance   // light or dark like the system, not like the title bar
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.canChooseFiles = !parameters.allowsDirectories
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.beginSheetModal(for: window) { completionHandler($0 == .OK ? panel.urls : nil) }
    }

    // MARK: menu

    private func menu() -> NSMenu {
        func item(_ title: String, _ action: Selector?, _ key: String = "", _ keys: NSEvent.ModifierFlags = .command, _ target: AnyObject? = nil) -> NSMenuItem {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
            item.keyEquivalentModifierMask = keys
            item.target = target
            return item
        }
        let bar = NSMenu()
        func add(_ title: String, _ items: [NSMenuItem]) -> NSMenu {
            let menu = NSMenu(title: title), top = NSMenuItem()
            items.forEach(menu.addItem)
            top.submenu = menu
            bar.addItem(top)
            return menu
        }
        let line = { NSMenuItem.separator() }
        _ = add("skillctl", [
            item("关于 skillctl", #selector(NSApplication.orderFrontStandardAboutPanel(_:))),
            item("看看有没有新版本", #selector(openReleases), "", .command, self), line(),
            item("隐藏 skillctl", #selector(NSApplication.hide(_:)), "h"),
            item("隐藏其他", #selector(NSApplication.hideOtherApplications(_:)), "h", [.command, .option]),
            item("全部显示", #selector(NSApplication.unhideAllApplications(_:))), line(),
            item("退出 skillctl", #selector(NSApplication.terminate(_:)), "q")])
        _ = add("编辑", [
            item("撤销", Selector(("undo:")), "z"), item("重做", Selector(("redo:")), "z", [.command, .shift]), line(),
            item("剪切", #selector(NSText.cut(_:)), "x"), item("拷贝", #selector(NSText.copy(_:)), "c"),
            item("粘贴", #selector(NSText.paste(_:)), "v"), item("全选", #selector(NSText.selectAll(_:)), "a")])
        _ = add("显示", [
            item("重新载入", #selector(reload), "r", .command, self), line(),
            item("放大", #selector(zoomIn), "+", .command, self), item("缩小", #selector(zoomOut), "-", .command, self),
            item("实际大小", #selector(zoomNormal), "0", .command, self), line(),
            item("进入全屏幕", #selector(NSWindow.toggleFullScreen(_:)), "f", [.command, .control])])
        NSApp.windowsMenu = add("窗口", [
            item("最小化", #selector(NSWindow.performMiniaturize(_:)), "m"), item("缩放", #selector(NSWindow.performZoom(_:))),
            item("关闭", #selector(NSWindow.performClose(_:)), "w")])
        NSApp.helpMenu = add("帮助", [
            item("使用说明", #selector(openGuide), "", .command, self),
            item("打开存放 skill 的文件夹", #selector(openStore), "", .command, self),
            item("查看出错记录", #selector(openLog), "", .command, self)])
        return bar
    }

    @objc private func reload() { if address != nil { web.reload() } }
    @objc private func zoomIn() { web.pageZoom = min(web.pageZoom + 0.1, 2) }
    @objc private func zoomOut() { web.pageZoom = max(web.pageZoom - 0.1, 0.6) }
    @objc private func zoomNormal() { web.pageZoom = 1 }
    @objc private func openReleases() { openOutside(URL(string: project + "/releases")!) }
    @objc private func openGuide() { openOutside(URL(string: project + "#readme")!) }
    @objc private func openStore() { NSWorkspace.shared.open(store) }
    @objc private func openLog() { NSWorkspace.shared.open(log) }
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
