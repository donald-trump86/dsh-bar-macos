#!/usr/bin/env python3
"""Render the real dashboard offscreen with inert services/settings/updater.

No application entry point, real settings, service process, network or display
capture is used. Swift build products/cache are temporary; PNGs remain under
build/settings-preview for inspection.
"""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dashboard_fixture", ROOT / "Tests/dashboard-ui-fixture.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)

checks = r'''
_ = NSApplication.shared
NSApplication.shared.applicationIconImage = NSImage(contentsOfFile: CommandLine.arguments[2])
let output = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
let panel = DashboardWindowController()
let window = panel.window!
window.setFrameOrigin(NSPoint(x: -10000, y: -10000))
let model = DshVersionController.shared
var requestedWidth: CGFloat = 540
func descendants(_ view: NSView) -> [NSView] {
    [view] + view.subviews.flatMap { descendants($0) }
}
func layout() {
    pump(0.05)
    for _ in 0..<3 {
        window.contentView!.updateConstraintsForSubtreeIfNeeded()
        window.contentView!.layoutSubtreeIfNeeded()
    }
}
func document() -> NSView {
    (window.contentView!.subviews.first { $0 is NSScrollView } as! NSScrollView).documentView!
}
func capture(_ view: NSView, _ name: String) {
    let bounds = view.bounds
    expect(bounds.width > 0 && bounds.height > 0, "empty capture \(name)")
    guard let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil,
        pixelsWide: Int(ceil(bounds.width * 2)), pixelsHigh: Int(ceil(bounds.height * 2)),
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
        colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0),
        let context = NSGraphicsContext(bitmapImageRep: bitmap) else { fatalError("no bitmap for \(name)") }
    bitmap.size = bounds.size
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = context
    window.effectiveAppearance.performAsCurrentDrawingAppearance {
        // Hidden visual-effect views have no WindowServer material backing.
        // Paint the semantic fallback in pixels before caching the real views.
        context.cgContext.setFillColor(NSColor.windowBackgroundColor.cgColor)
        context.cgContext.fill(CGRect(x: 0, y: 0, width: bitmap.pixelsWide, height: bitmap.pixelsHigh))
    }
    NSGraphicsContext.restoreGraphicsState()
    window.effectiveAppearance.performAsCurrentDrawingAppearance {
        view.cacheDisplay(in: bounds, to: bitmap)
    }
    guard let png = bitmap.representation(using: .png, properties: [:]) else { fatalError("PNG encode") }
    expect(png.count > 4000, "blank/tiny PNG: \(name)")
    try! png.write(to: output.appendingPathComponent(name + ".png"))
}
func geometry(_ name: String, active: Bool) {
    layout()
    let doc = document()
    expect(abs(window.contentView!.bounds.width - requestedWidth) < 1,
           "window expanded beyond requested width: \(name), requested=\(requestedWidth), actual=\(window.contentView!.bounds.width)")
    if active, let container = panel.tagLogText.textContainer {
        panel.tagLogText.layoutManager?.ensureLayout(for: container)
        let used = panel.tagLogText.layoutManager!.usedRect(for: container)
        expect(used.height >= 40 && panel.tagLogText.string.contains("中文安装日志"), "actual multiline log not laid out: \(name)")
    }
    let scroll = window.contentView!.subviews.first { $0 is NSScrollView } as! NSScrollView
    expect(abs(doc.bounds.width - scroll.contentView.bounds.width) < 2, "document width drift: \(name), document=\(doc.bounds), clip=\(scroll.contentView.bounds)")
    expect(doc.bounds.height > 800, "settings document collapsed: \(name), height=\(doc.bounds.height)")
    expect(panel.tagPopup.bounds.width >= 160, "channel popup title area collapsed: \(name), width=\(panel.tagPopup.bounds.width)")
    expect(panel.tagPopup.selectedItem?.title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false,
           "available channel selection has no visible title: \(name)")
    expect(panel.browserPopup.bounds.width >= 160, "browser picker title area collapsed: \(name), width=\(panel.browserPopup.bounds.width)")
    let controls: [(String, NSView)] = [
        ("port", panel.portField), ("port reset", panel.portResetButton),
        ("launch at login", panel.launchAtLoginCheckbox), ("hotkey", panel.hotKeyButton),
        ("hotkey reset", panel.hotKeyResetButton), ("DSH action", panel.dshActionButton),
        ("channel popup", panel.tagPopup), ("install", panel.tagInstallButton),
        ("update check", panel.updateCheckButton), ("auto update", panel.autoUpdateCheckbox),
        ("recovery", panel.autoRestartCheckbox), ("notification action", panel.notificationActionButton),
        ("permissions guide", panel.permissionsGuideButton), ("language", panel.languagePopup),
        ("browser picker", panel.browserPopup)
    ] + (active ? [("cancel", panel.tagCancelButton), ("progress", panel.tagInstallProgress),
                   ("metrics", panel.tagInstallMetricsLabel), ("log disclosure", panel.tagDetailsButton),
                   ("log", panel.tagLogScroll)] : [])
    for (label, control) in controls {
        expect(control.isDescendant(of: doc), "control absent from actual dashboard: \(label)")
        expect(!control.isHiddenOrHasHiddenAncestor, "control hidden: \(label), \(name)")
        let rect = control.convert(control.bounds, to: doc)
        expect(rect.width >= 4 && rect.height >= 4, "zero-size control: \(label), \(name), \(rect)")
        expect(rect.minX >= -1 && rect.maxX <= doc.bounds.width + 1 && rect.minY >= -1 && rect.maxY <= doc.bounds.height + 1,
               "control outside document: \(label), \(name), \(rect), document=\(doc.bounds)")
    }
    let labels = descendants(doc).compactMap { $0 as? NSTextField }.filter { !$0.isHiddenOrHasHiddenAncestor }
    for label in labels where !label.stringValue.isEmpty {
        let rect = label.convert(label.bounds, to: doc)
        expect(rect.width > 1 && rect.height > 1, "zero-size label '\(label.stringValue)' in \(name)")
        expect(rect.minX >= -1 && rect.maxX <= doc.bounds.width + 1, "label outside width '\(label.stringValue)' in \(name)")
        if label.maximumNumberOfLines == 0 && label.lineBreakMode == .byWordWrapping {
            let height = (label.stringValue as NSString).boundingRect(
                with: NSSize(width: max(1, label.bounds.width), height: 10000),
                options: [.usesLineFragmentOrigin, .usesFontLeading],
                attributes: [.font: label.font ?? NSFont.systemFont(ofSize: 12)]).height
            expect(label.bounds.height + 3 >= height, "clipped wrapping label '\(label.stringValue)' in \(name): height \(label.bounds.height), needs \(height)")
        }
    }
    for key: Localization.Key in [.settingsService, .settingsVersions, .settingsGeneral,
                                  .serverPort, .automaticRecovery, .dshCommandLine, .installChannel,
                                  .barUpdates, .launchAtLogin, .globalShortcut, .notifications,
                                  .permissionsAccess, .permissionsAccessDesc, .language,
                                  .openWebBrowser] {
        expect(labels.contains { $0.stringValue == L(key) }, "missing grouped setting title \(key): \(name)")
    }
    // Settings rows must keep their control column separate from wrapping text.
    let rowControls: [(Localization.Key, NSView)] = [
        (.globalShortcut, panel.hotKeyButton), (.permissionsAccess, panel.permissionsGuideButton),
        (.language, panel.languagePopup), (.openWebBrowser, panel.browserPopup)
    ]
    for (key, button) in rowControls {
        let label = labels.first { $0.stringValue == L(key) }!
        let titleRect = label.convert(label.bounds, to: doc)
        let buttonRect = button.convert(button.bounds, to: doc)
        expect(titleRect.maxX + 8 <= buttonRect.minX, "setting title overlaps control: \(key), \(name)")
    }
    let groups = descendants(doc).compactMap { $0 as? NSTextField }.filter {
        [L(.settingsService), L(.settingsVersions), L(.settingsGeneral)].contains($0.stringValue)
    }.map { $0.convert($0.bounds, to: doc).midY }
    expect(groups.count == 3 && groups[0] > groups[1] && groups[1] > groups[2], "group ordering/rows collapsed: \(name)")
    print("geometry \(name): \(Int(doc.bounds.width))×\(Int(doc.bounds.height)), \(controls.count) controls")
}
let service = ServiceManager.shared
service.snapshot.phase = .running
service.snapshot.dshVersion = "2.0.0"
service.snapshot.runningDshVersion = "1.0.0"
// Registry results may arrive before command detection, including on first open.
panel.tagProbeState = .loaded(tags: ["next": "2.0.0"], installedVersion: nil)
panel.updateState(service.snapshot)
expect(panel.tagPopup.selectedItem?.title == L(.tagInstalledSuffix, ["tag": "next", "version": "2.0.0"]),
       "new installed version did not update the already-loaded channel marker")
expect(!panel.tagInstallButton.isEnabled, "already-installed sole channel still offers installation")
service.snapshot.dshVersion = "1.0.0"
panel.updateState(service.snapshot)
expect(panel.tagPopup.selectedItem?.title == "next — 2.0.0" && panel.tagInstallButton.isEnabled,
       "later disk recheck did not clear stale marker and offer the newer channel")
service.snapshot.dshVersion = "2.0.0"
panel.loadTagOptions()
panel.updateState(service.snapshot)
expect(panel.serviceDetailsLabel.stringValue.contains(L(.dshRunningVersion, ["version": "1.0.0"])), "service row used installed version")
expect(panel.tagInfoLabel.stringValue == L(.installDoneRestartNotice), "installed/running mismatch lacks restart notice")
panel.loadTagOptions()
expect(panel.tagInfoLabel.stringValue == L(.installDoneRestartNotice), "channel refresh cleared restart notice")
service.snapshot.runningDshVersion = "2.0.0"
panel.updateState(service.snapshot)
expect(panel.tagInfoLabel.stringValue != L(.installDoneRestartNotice), "same running version retained restart notice")
service.snapshot.runningDshVersion = nil
panel.updateState(service.snapshot)
expect(panel.serviceDetailsLabel.stringValue.contains(L(.dshRunningVersionUnknown)), "unknown running version inferred from disk")
service.snapshot.runningDshVersion = "1.0.0"
service.environmentDiagnostics = EnvironmentDiagnostics(
    dsh: CommandDiagnostic(path: "/fixture/bin/dsh", version: "2.0.0"),
    node: CommandDiagnostic(path: "/fixture/bin/node", version: "v24.1.0"),
    npm: CommandDiagnostic(path: "/fixture/bin/npm", version: "11.0.0"), searchPath: "/fixture/bin:/usr/bin:/bin")
let beforeDetection = service.detectionCalls
panel.didClickDiagnostics()
panel.didClickDiagnostics()
let diagnostics = DiagnosticsWindowController.shared
let diagnosticWindow = diagnostics.window!
expect(Set(PermissionsFixture.shownWindows).count == 1, "diagnostics did not reuse its window")
expect(service.detectionCalls == beforeDetection + 2 && service.checkCalls == 2, "diagnostics entry did not recheck command/service state")
expect(!diagnosticWindow.isVisible, "fixture exposed diagnostics window")
for language: AppLanguage in [.english, .chinese] {
    SettingsManager.shared.language = language
    Localization.shared.apply(language: language)
    pump(0.1)
    for (style, appearance) in [("light", NSAppearance.Name.aqua), ("dark", .darkAqua)] {
        window.appearance = NSAppearance(named: appearance)
        diagnosticWindow.appearance = NSAppearance(named: appearance)
        diagnosticWindow.setContentSize(NSSize(width: 620, height: 440))
        diagnostics.refresh()
        pump(0.05)
        diagnosticWindow.contentView!.layoutSubtreeIfNeeded()
        expect(diagnosticWindow.title == L(.diagnosticsTitle), "diagnostics title did not follow language")
        expect(diagnostics.reportView.string.contains(L(.diagnosticsRestartAdvice,
            ["running": "1.0.0", "installed": "2.0.0"])), "diagnostics findings did not follow language")
        expect(diagnostics.reportView.bounds.width > 500 && diagnostics.reportView.bounds.height > 100, "diagnostics report collapsed")
        for button in [diagnostics.recheckButton, diagnostics.copyButton, diagnostics.logsButton, diagnostics.permissionsButton] {
            let frame = button.convert(button.bounds, to: diagnosticWindow.contentView!)
            expect(frame.minX >= 0 && frame.maxX <= 620 && frame.minY >= 0, "diagnostics button outside minimum width")
            expect(button.bounds.width + 1 >= button.intrinsicContentSize.width, "diagnostics button title clipped")
        }
        capture(diagnosticWindow.contentView!, "\(language.rawValue)-\(style)-diagnostics")
        for width in [540, 580] {
            let stem = "\(language.rawValue)-\(style)-\(width)"
            requestedWidth = CGFloat(width)
            window.setContentSize(NSSize(width: width, height: width == 540 ? 540 : 800))
            model.installActivity = nil
            model.lastInstallLog = ""
            panel.installOutcome = nil
            panel.showsInstallDetails = false
            panel.setupUI()
            panel.updateState(ServiceManager.shared.snapshot)
            panel.updateNotificationRow()
            panel.loadTagOptions()
            geometry(stem + "-idle", active: false)
            capture(document(), stem + "-idle-document")
            model.installActivity = InstallActivity(tag: "next", startedAt: ProcessInfo.processInfo.systemUptime - 65,
                phase: .downloading, bytesReceived: 1_000_000, totalBytes: 4_000_000,
                bytesPerSecond: 500_000, outputTail: "Resolving next → 2.0.0\nVerified SHA-512\nInstalling dependencies…\n中文安装日志", version: "2.0.0")
            panel.showsInstallDetails = true
            panel.refreshTagRow()
            geometry(stem + "-download", active: true)
            expect(!panel.tagInstallProgress.isIndeterminate && panel.tagInstallProgress.doubleValue == 0.25, "actual progress bar did not render snapshot")
            capture(document(), stem + "-download-document")
            capture(window.contentView!, stem + "-compact-window")
            model.installActivity?.totalBytes = nil
            panel.refreshInstallProgress()
            geometry(stem + "-unknown", active: true)
            expect(panel.tagInstallProgress.isIndeterminate && !panel.tagInstallMetricsLabel.stringValue.contains("%"), "unknown download UI fabricated percent")
            model.installActivity?.phase = .installing
            panel.refreshInstallProgress()
            geometry(stem + "-dependencies", active: true)
            expect(!panel.tagInstallMetricsLabel.stringValue.contains("/s"), "dependency UI shows archive rate")
            model.installActivity?.phase = .cancelling
            panel.refreshInstallProgress()
            geometry(stem + "-cancelling", active: true)
            expect(!panel.tagCancelButton.isEnabled, "actual cancel button remains enabled")
            panel.stopInstallProgress()
        }
    }
}
// Exercise the real notification-driven rebuild, with the same task snapshot.
let beforeLanguage = model.installActivity
Localization.shared.apply(language: .english)
pump(0.1)
expect(model.installActivity == beforeLanguage, "language rebuild reset install snapshot")
geometry("language-rebuild", active: true)
expect(panel.tagInstallStatusLabel.stringValue.contains("Cancelling"), "language rebuild retained old task text")
// Browser row: list contents, and that a rebuild keeps the choice. Both run
// once, outside `geometry`: storing a preference inside it would make every
// later rebuild start from something other than the system default.
SettingsManager.shared.preferredBrowserBundleIdentifier = nil
panel.setupUI()
panel.updateState(ServiceManager.shared.snapshot)
let browserItems = panel.browserPopup.itemArray.map { $0.title }
expect(panel.browserPopup.numberOfItems == 3, "browser picker items: \(browserItems)")
expect(panel.browserPopup.selectedItem?.representedObject as? String == "",
       "system default must be the first, pre-selected item")
expect(browserItems[1] == "Google Chrome" && browserItems[2] == "Google Chrome for Testing",
       "detected browsers missing or unsorted: \(browserItems)")
expect(browserItems[0] == "System default (Google Chrome)",
       "system default item must name the handler: \(browserItems[0])")
// Without a resolvable handler the first item still has to say something.
BrowserLauncher.shared.preferredDefaultName = nil
panel.setupUI()
expect(panel.browserPopup.itemArray.first?.title == "System default",
       "a missing default handler must fall back to the plain title")
BrowserLauncher.shared.preferredDefaultName = "Google Chrome"
panel.setupUI()
// A language rebuild (setupUI) must not drop the choice.
SettingsManager.shared.preferredBrowserBundleIdentifier = "com.example.chrome"
panel.setupUI()
panel.updateState(ServiceManager.shared.snapshot)
expect(panel.browserPopup.selectedItem?.representedObject as? String == "com.example.chrome",
       "language rebuild reset the chosen browser")
// A remembered browser that is no longer listed falls back to the first item,
// not to an empty selection.
SettingsManager.shared.preferredBrowserBundleIdentifier = "com.example.uninstalled"
panel.setupUI()
expect(panel.browserPopup.selectedItem?.representedObject as? String == "",
       "a stale preference must fall back to the system default item")
// The action handler must persist the choice through the ordinary key.
panel.browserPopup.selectItem(at: 1)
panel.didChangeBrowser()
expect(SettingsManager.shared.preferredBrowserBundleIdentifier == "com.example.chrome",
       "choosing a browser must persist its bundle identifier")
panel.browserPopup.selectItem(at: 0)
panel.didChangeBrowser()
expect(SettingsManager.shared.preferredBrowserBundleIdentifier == nil,
       "choosing the system default must clear the preference, not store an empty name")
SettingsManager.shared.preferredBrowserBundleIdentifier = nil
// A failed registry probe turns the row's action button into Retry; clicking
// it runs a fresh probe and restores the channel picker.
model.fetchCalls = 0
model.fetchTagsResults = [.failure(.timedOut), .success(["next": "2.0.0"])]
model.installActivity = nil
panel.tagProbeState = .failed(.timedOut)
panel.refreshTagRow()
expect(panel.tagInfoLabel.stringValue == L(.tagProbeTimedOut),
       "timed-out probe reason not shown in the real row")
expect(panel.tagInstallButton.title == L(.retry) && panel.tagInstallButton.isEnabled,
       "failed probe did not turn the action button into Retry")
expect(!panel.tagPopup.isEnabled, "channel picker enabled after a failed probe")
panel.tagInstallButton.performClick(nil)
expect(model.fetchCalls == 1, "Retry did not start a fresh probe")
expect(panel.tagInstallButton.title == L(.retry) && panel.tagInstallButton.isEnabled,
       "a retry that times out again must still offer Retry")
panel.tagInstallButton.performClick(nil)
expect(model.fetchCalls == 2, "a second Retry did not probe again")
expect(panel.tagPopup.isEnabled && panel.tagPopup.numberOfItems == 1,
       "Retry did not restore the channel picker")
expect(panel.tagInstallButton.title == L(.installEllipsis),
       "successful Retry left a stale button title")
expect(!window.isVisible, "fixture made dashboard visible")
print("PASS settings layout: actual complete dashboard, 540/580 widths, English/Chinese, light/dark, idle/download/unknown/install/cancel, language rebuild, service version provenance, failed-probe Retry, reusable diagnostics window at minimum width; 28 PNGs at \(output.path)")
'''

fixture.compile_run(checks, full_dashboard=True,
                    arguments=[ROOT / "build/settings-preview", ROOT / "Resources/icon.png"])
