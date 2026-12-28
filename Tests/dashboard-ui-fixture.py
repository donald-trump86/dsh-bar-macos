"""Inert dependencies for compiling actual dashboard UI; no app entry point."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def extract(source, pattern):
    match = re.search(pattern, source, re.MULTILINE | re.DOTALL)
    if not match:
        raise AssertionError(f"production source not found: {pattern}")
    return match.group(0)


STUBS = r'''
import Cocoa
import Carbon
final class SettingsManager {
    static let shared = SettingsManager()
    var language: AppLanguage = .english
    var preferredDshTag: String? = "next"
    var port = 3080
    var globalHotKeyDisplayString = "⌃ ⌥ ⌘ D"
    var isLaunchAtLoginEnabled = false
    var autoRestartEnabled = true
    var preferredBrowserBundleIdentifier: String? = nil
    var onHotKeyChanged: (() -> Void)?
    func addPortObserver(_ callback: @escaping (Int) -> Void) -> UUID { UUID() }
    func updateGlobalHotKey(keyCode: UInt32, modifiers: UInt32, display: String) {}
    func resetHotKeyToDefault() {}
}
final class DshVersionController {
    static let shared = DshVersionController()
    var installActivity: InstallActivity?
    var isTerminating = false
    var lastInstallLog = ""
    var isInstalling: Bool { installActivity != nil }
    var cancelCalls = 0
    var installCalls = 0
    var fetchCalls = 0
    var fetchTagsResults: [Result<[String: String], ProbeFailure>] = []
    func cancelInstall() { cancelCalls += 1; installActivity?.phase = .cancelling }
    static func validTag(_ tag: String) -> Bool { true }
    static func installCommand(forTag tag: String) -> String? { "inert fixture" }
    func fetchTags(completion: @escaping (Result<[String: String], ProbeFailure>) -> Void) {
        fetchCalls += 1
        completion(fetchTagsResults.isEmpty
            ? .success(["latest": "1.0.0", "next": "2.0.0"])
            : fetchTagsResults.removeFirst())
    }
    func install(tag: String, completion: @escaping (Result<String, Error>) -> Void) { installCalls += 1 }
}
enum ServicePhase {
    case running, checking, starting, stopping, restarting, portConflict, error, stopped
    var isBusy: Bool { [.starting, .stopping, .restarting].contains(self) }
}
struct ServiceSnapshot {
    var phase: ServicePhase = .stopped
    var port = 3080
    var pid: Int32? = nil
    var uptime: TimeInterval? = nil
    var dshVersion: String? = "1.0.0"
    var message: String? = nil
    var dshPath: String? = "/fixture/bin/dsh"
    var isManaged = true
    var runningDshVersion: String? = "1.0.0"
    var isRunning: Bool { phase == .running }
    var needsVersionRestart: Bool {
        guard isRunning, isManaged, let dshVersion, let runningDshVersion else { return false }
        return dshVersion != runningDshVersion
    }
}
final class ServiceManager {
    static let shared = ServiceManager()
    var snapshot = ServiceSnapshot()
    var recoveryNotice: String? = nil
    var dshDetectionComplete = true
    var environmentDiagnostics: EnvironmentDiagnostics?
    var diagnosticsSummary = "Inert diagnostic report"
    var autoRestartEnabled = true
    var isRunning: Bool { snapshot.isRunning }
    var hasUnmanagedService = false
    var startCalls = 0
    var stopCalls = 0
    var restartCalls = 0
    func addStatusObserver(_ callback: @escaping (ServiceSnapshot) -> Void) -> UUID { UUID() }
    var detectionCalls = 0
    var checkCalls = 0
    func removeStatusObserver(_ token: UUID) {}
    func checkStatus() { checkCalls += 1 }
    func detectDshInstallation(completion: ((Bool) -> Void)? = nil) {
        detectionCalls += 1
        completion?(snapshot.dshPath != nil)
    }
    func openBrowser() {}
    func stopService(completion: (Bool, String?) -> Void) { stopCalls += 1 }
    func startService(completion: (Bool, String?) -> Void) { startCalls += 1 }
    func restartService(completion: (Bool, String?) -> Void) { restartCalls += 1 }
    func stopUnmanagedService(pid: Int32, completion: (Bool, String?) -> Void) { stopCalls += 1 }
    func restartUnmanagedService(pid: Int32, completion: (Bool, String?) -> Void) { restartCalls += 1 }
    func copyURLToClipboard() {}
    func copyDiagnosticsToClipboard() {}
    func cancelPendingAutoRestart() {}
}
final class UpdateManager {
    static let shared = UpdateManager()
    var currentVersion = "1.2.3"
    var canCheckForUpdates = true
    var automaticallyChecksForUpdates = true
    func checkForUpdates(_ sender: Any?) {}
}
final class HotKeyManager {
    static let shared = HotKeyManager()
    var lastRegistrationStatus: OSStatus? = nil
    func unregister(id: UInt32) {}
    func isAvailable(keyCode: UInt32, modifiers: UInt32) -> Bool { false }
}
final class ServiceNotifier {
    enum Availability {
        case available, unknown, denied, unusable
        var shortDescription: String { L(.notifAvailable) }
    }
    static let shared = ServiceNotifier()
    var availability = Availability.available
    func addObserver(_ callback: @escaping () -> Void) -> UUID { UUID() }
    func removeObserver(_ token: UUID) {}
    func requestAuthorizationIfNeeded(completion: () -> Void) {}
    func refreshAvailability() {}
    func openSystemNotificationSettings() {}
}
enum ExternalServicePrompt {
    enum Action { case stop, restart }
    static func confirm(action: Action, completion: (Bool) -> Void) {}
}
enum DshInstallAssistant {
    static var presentCalls = 0
    static func present() { presentCalls += 1 }
}
final class LogWindowController {
    static let shared = LogWindowController()
    func showWindow(_ sender: Any?) {}
}
enum PermissionsFixture {
    static var openResults: [Bool] = []
    static var openedURLs: [URL] = []
    static var revealedURLs: [URL] = []
    static var shownWindows: [ObjectIdentifier] = []
    static var activationCalls = 0
    static func open(_ url: URL) -> Bool {
        openedURLs.append(url)
        return openResults.isEmpty ? false : openResults.removeFirst()
    }
    static func reveal(_ urls: [URL]) { revealedURLs += urls }
    static func show(_ window: NSWindow?) {
        if let window = window { shownWindows.append(ObjectIdentifier(window)) }
    }
    static func activate() { activationCalls += 1 }
}
struct BrowserCandidate: Equatable {
    let bundleIdentifier: String
    let displayName: String
    let applicationURL: URL
}
final class BrowserLauncher {
    static let shared = BrowserLauncher()
    var preferredDefaultName: String? = "Google Chrome"
    var detected: [BrowserCandidate] = [
        BrowserCandidate(bundleIdentifier: "com.example.chrome", displayName: "Google Chrome",
                         applicationURL: URL(fileURLWithPath: "/Applications/Google Chrome.app")),
        BrowserCandidate(bundleIdentifier: "com.example.chrome.testing", displayName: "Google Chrome for Testing",
                         applicationURL: URL(fileURLWithPath: "/Applications/Google Chrome for Testing.app"))
    ]
    func options() -> [BrowserCandidate] { detected }
    func systemDefaultBrowserName() -> String? { preferredDefaultName }
    func open(_ url: URL) {}
}
func expect(_ condition: @autoclosure () -> Bool, _ message: String) {
    if !condition() {
        FileHandle.standardError.write(Data(("FAIL: " + message + "\n").utf8))
        exit(1)
    }
}
func pump(_ seconds: TimeInterval, mode: RunLoop.Mode = .default) {
    let deadline = Date().addingTimeInterval(seconds)
    while Date() < deadline {
        _ = RunLoop.main.run(mode: mode, before: Date().addingTimeInterval(0.01))
    }
}
'''


def compile_run(main, dashboard=None, full_dashboard=False, arguments=()):
    source = (ROOT / "Sources/DashboardWindow.swift").read_text()
    controller = (ROOT / "Sources/DshVersionController.swift").read_text()
    # Only value declarations are taken from the backend, never its controller.
    declarations = controller[:controller.index("final class DshVersionController {")]
    if full_dashboard:
        dashboard = source.replace("private ", "")
    permissions = (ROOT / "Sources/PermissionsWindow.swift").read_text()
    # Keep production layout/actions intact; never open Settings/Finder or activate
    # the host app from an offscreen test window.
    replacements = {
        "NSWorkspace.shared.open($0)": "PermissionsFixture.open($0)",
        "NSWorkspace.shared.activateFileViewerSelecting([Bundle.main.bundleURL])":
            "PermissionsFixture.reveal([Bundle.main.bundleURL])",
        "window?.makeKeyAndOrderFront(nil)": "PermissionsFixture.show(window)",
        "NSApplication.shared.activate(ignoringOtherApps: true)": "PermissionsFixture.activate()",
    }
    for boundary, inert in replacements.items():
        if permissions.count(boundary) != 1:
            raise AssertionError(f"permissions side-effect boundary changed: {boundary}")
        permissions = permissions.replace(boundary, inert)
    diagnostics = (ROOT / "Sources/DiagnosticsWindow.swift").read_text().replace("private ", "")
    for boundary, inert in {
        "        showWindow(nil)": "        PermissionsFixture.show(window)",
        "window?.makeKeyAndOrderFront(nil)": "PermissionsFixture.show(window)",
        "NSApp.activate(ignoringOtherApps: true)": "PermissionsFixture.activate()",
    }.items():
        if diagnostics.count(boundary) != 1:
            raise AssertionError(f"diagnostics side-effect boundary changed: {boundary}")
        diagnostics = diagnostics.replace(boundary, inert)
    with tempfile.TemporaryDirectory(prefix="dsh-dashboard-ui-") as directory:
        work = Path(directory)
        cache = work / "module-cache"
        cache.mkdir()
        (work / "Dashboard.swift").write_text(dashboard)
        (work / "Declarations.swift").write_text(declarations)
        (work / "Localization.swift").write_text((ROOT / "Sources/Localization.swift").read_text())
        (work / "Permissions.swift").write_text(permissions)
        (work / "Diagnostics.swift").write_text(diagnostics)
        for name in ("EnvironmentDiagnostics.swift", "InstallProcess.swift"):
            (work / name).write_text((ROOT / "Sources" / name).read_text())
        (work / "Fixture.swift").write_text(STUBS)
        (work / "main.swift").write_text("import Cocoa\n" + main)
        env = dict(os.environ, CLANG_MODULE_CACHE_PATH=str(cache),
                   SWIFT_MODULECACHE_PATH=str(cache))
        binary = work / "ui-check"
        subprocess.run(["swiftc", "-Onone", "-module-cache-path", str(cache),
                        *map(str, work.glob("*.swift")), "-o", str(binary)],
                       env=env, check=True, timeout=120)
        result = subprocess.run([str(binary), *map(str, arguments)], env=env,
                                capture_output=True, text=True, timeout=45)
        if result.returncode:
            raise AssertionError(f"AppKit fixture exited {result.returncode}:\n"
                                 + result.stdout + result.stderr)
        if "Unable to simultaneously satisfy constraints" in result.stderr:
            raise AssertionError(result.stderr)
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
