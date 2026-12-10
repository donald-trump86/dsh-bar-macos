#!/usr/bin/env python3
"""Exercise production probe/ownership/recovery code with isolated I/O seams.

No live Web, auth logs or home-directory state are touched. HTTP transport,
TCP/lsof/ps observations and the eventual recovery launch are controlled; the
status, ownership, callback and recovery decisions are extracted verbatim.
"""
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parent.parent
SOURCE = (REPO / "Sources/ServiceManager.swift").read_text()


def extract(marker, indent="    "):
    start = SOURCE.index(indent + marker)
    end = SOURCE.index("\n" + indent + "}", start) + len(indent) + 2
    return SOURCE[start:end]


models = extract("enum ServicePhase:", "") + "\n" + extract("struct ServiceSnapshot:", "")
members = [extract(marker) for marker in (
    "private enum ProbeResult", "private enum StopResult",
    "private struct ManagedServiceRecord", "private func preflightRestart(",
    "private func updateSnapshot(", "func performWhenLifecycleIdle(",
    "private func scheduleLifecycleIdleActions(", "func checkStatus(", "private func probe(",
    "private func applyProbe(", "private enum PortGate", "private enum ManagedProcessState",
    "private func managedProcessState(", "private func managedProcessIsAlive(",
    "private func applyUnansweredProbe(",
    "func addStatusObserver(",
    "private static func loadManagedRecord(",
    "private func saveManagedRecord(",
    "private func clearManagedRecord(", "private func finishStop(",
    "func stopService(", "func stopServiceForQuit(", "private func handleUnexpectedExit(",
    "private func scheduleAutoRestart(", "private func pruneAutoRestartAttempts(",
    "func cancelPendingAutoRestart(", "func acknowledgeUnexpectedExit(",
    "private func beginIntentionalStop(", "private func endIntentionalStop(",
    "func startService(", "private func beginLaunch(", "private func launchAndWait(",
    "private func listenerPID(", "private func processStartDate(", "private func parseElapsedTime(",
    "var baseUrl:", "func openBrowser(", "func restartService(",
    "func restartUnmanagedService(", "private enum ExternalStopOutcome",
    "private func unmanagedRefusalReason(", "private func finishUnmanagedStop(",
)]
# Optional only to allow a red run against the pre-fix production source.
if "    private func matchesManagedIdentity(" in SOURCE:
    members.append(extract("private func matchesManagedIdentity("))
if "    private func refuseRestartOnUnansweredGate(" in SOURCE:
    members.append(extract("private func refuseRestartOnUnansweredGate("))
if "    private func refuseLaunchOnUnansweredGate(" in SOURCE:
    members.append(extract("private func refuseLaunchOnUnansweredGate("))
if "    private func runHelper(" in SOURCE:
    members.append(extract("private func runHelper("))
if "    private func terminateUnreachableProcess(" in SOURCE:
    members.append(extract("private func terminateUnreachableProcess("))
if "    private func markStopped(" in SOURCE:
    members.append(extract("private func markStopped("))
if "    private var isStoppedIdle:" in SOURCE:
    members.append(extract("private var isStoppedIdle:"))
constants = "\n".join(re.findall(
    r"^    (?:private static let harnessMarkers|private static let probeMissGracePeriod|private static let helper(?:Timeout|KillGrace)|static let autoRestart(?:MaxAttempts|Window|Backoff)|private var lifecycleIdle(?:Actions|DrainScheduled)).*$",
    SOURCE, re.M))
# The harness exposes members to assertions; function bodies are unchanged.
members = "\n".join(members).replace("private ", "")
# The two helpers that fork `lsof` and `ps` are compiled in beside the seams
# above under other names, so every other case still observes `observedPID` /
# `observedStart` without a fork, and the deadline cases below can run the
# real bodies against fixture executables.
for seam, real in (("    func listenerPID(on port: Int) -> Int32? {", "    func forkedListenerPID(on port: Int) -> Int32? {"),
                   ("    func processStartDate(pid: Int32) -> Date? {", "    func forkedProcessStartDate(pid: Int32) -> Date? {")):
    assert members.count(seam) == 1, f"production declaration changed: {seam.strip()}"
    members = members.replace(seam, real)
# Only the executable path is swapped for a fixture-controlled one, so no
# case ever forks the host's lsof or ps.
# A liveness check reads the start time through a seam, so a case can send it
# to the real `ps` helper (and its deadline) without disturbing other cases.
_liveness = "        guard let startedAt = processStartDate(pid: record.pid) else { return .unverifiable }"
assert members.count(_liveness) == 1, "production liveness check no longer reads the start time here"
members = members.replace(_liveness, "        guard let startedAt = livenessStart(pid: record.pid) else { return .unverifiable }")
for literal, seam in (('runHelper(executable: "/usr/sbin/lsof"', "runHelper(executable: Self.lsofPath"),
                      ('runHelper(executable: "/bin/ps"', "runHelper(executable: Self.psPath")):
    assert members.count(literal) == 1, f"production helper no longer runs {literal}"
    members = members.replace(literal, seam)
keys = sorted(set(re.findall(r"L\(\.(\w+)", members)) | {"serviceUnreachable"})
header = r'''import Foundation
import Darwin
final class SettingsManager {
    static let shared = SettingsManager()
    var port = 3080
    var autoRestartEnabled = true
}
final class NSWorkspace {
    static let shared = NSWorkspace()
    var lastURL: URL?
    func open(_ url: URL) { lastURL = url }
    func urlForApplication(withBundleIdentifier bundleIdentifier: String) -> URL? { nil }
}
final class BrowserLauncher {
    static let shared = BrowserLauncher()
    func open(_ url: URL) { NSWorkspace.shared.open(url) }
}
final class ServiceNotifier {
    static let shared = ServiceNotifier()
    var exits = 0
    var recoveries = 0
    func requestAuthorizationIfNeeded() {}
    func notifyUnexpectedExit(pid: Int32?, port: Int) { exits += 1 }
    func notifyGaveUp() {}
    func notifyAutoRestarted(attempt: Int) { recoveries += 1 }
}
// Stands in for the host: production `kill(pid, 0)` only ever asks this set.
// The one exception is a child the deadline cases spawned themselves and
// named here: the code under test has to kill it, so that signal is real.
enum ProbeLiveness {
    static var pids: Set<Int32> = []
    static var signalable: Set<Int32> = []
    static var signalled: [(pid: Int32, sig: Int32)] = []
}
func kill(_ pid: pid_t, _ sig: Int32) -> Int32 {
    if ProbeLiveness.pids.contains(pid) { return 0 }
    guard ProbeLiveness.signalable.contains(pid) else { return -1 }
    ProbeLiveness.signalled.append((pid, sig))
    return Darwin.kill(pid, sig)
}
'''
transport = r'''
final class ProbeTransport: URLProtocol {
    static var body: String? = nil
    static var status: Int = 200
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        if let body = Self.body {
            let response = HTTPURLResponse(url: request.url!, statusCode: Self.status,
                                           httpVersion: "HTTP/1.1", headerFields: nil)!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(body.utf8))
            client?.urlProtocolDidFinishLoading(self)
        } else {
            client?.urlProtocol(self, didFailWithError: URLError(.timedOut))
        }
    }
    override func stopLoading() {}
}
// A stand-in whose only differences are `isRunning` and an identity of its own:
// NSTask raises unless a subclass restates `processIdentifier`. It reports
// PID 0 like the plain stand-in and never signals anything.
final class RunningStandInProcess: Process, @unchecked Sendable {
    override var isRunning: Bool { true }
    override var processIdentifier: Int32 { 0 }
}
// Our launched child that outlived its port. Its PID is the recorded one, so
// production identity checks read it as alive; `terminate()` makes it read as
// exited and the test observes the end through that, not through a signal.
final class UnreachableChildProcess: Process, @unchecked Sendable {
    let pid: Int32
    var alive = true
    init(pid: Int32) { self.pid = pid; super.init() }
    override var isRunning: Bool { alive }
    override var processIdentifier: Int32 { pid }
    override func terminate() { alive = false; stopped += 1 }
    var stopped = 0
}
final class LogWriterProcess {
    var authenticatedURL: URL? = nil
}
final class ServiceManager {
    static let installCommand = "unused"
    static let dshDirectoryURL = URL(fileURLWithPath: CommandLine.arguments[1])
    static var managedRecordURL: URL { dshDirectoryURL.appendingPathComponent("record.json") }
    var pidFileURL: URL { Self.dshDirectoryURL.appendingPathComponent("pid") }
    var port: Int { SettingsManager.shared.port }
    var snapshot = ServiceSnapshot(phase: .checking, port: 3080, pid: nil,
        startedAt: nil, dshPath: nil, dshVersion: nil, message: nil, isManaged: false)
    var statusObservers: [UUID: (ServiceSnapshot) -> Void] = [:]
    var checkInFlight = false
    var pendingCheckCompletions: [(Bool) -> Void] = []
    var probeMissSince: Date?
    var authenticatedURL: URL?
    var managedRecord: ManagedServiceRecord?
    var intentionalStopInFlight = false
    var unconfirmedStopPending = false
    var lastUnexpectedExit: Date?
    var lastUnexpectedExitPID: Int32?
    var recoverySuspended = false
    var autoRestartAttempts: [Date] = []
    var autoRestartWorkItem: DispatchWorkItem?
    var autoRestartEnabled: Bool { SettingsManager.shared.autoRestartEnabled }
    var launchedProcess: Process?
    var launchedLogWriter: LogWriterProcess?
    var listening = true
    var observedPID: Int32? = 1234
    var observedStart: Date? = Date(timeIntervalSince1970: 1_000_000)
    var launchCount = 0
    var detectionCount = 0
    var inertLaunchSucceeds = false
    var launchAnswersAsHarness = true
    var launchListenerPID: Int32? = nil   // nil: the stand-in child itself answers
    var launchListenerUnidentified = false
    var launchChildRunning = false
    // When set, liveness checks run the real `ps` helper against `psPath`
    // instead of the `observedStart` seam.
    var livenessViaPs = false
    var detectedDshVersion: String? = "test"
    var installedVersionAfterLaunch: String?
    var installedVersionOnNextProbe: String?
    var stopCount = 0
    var stopResult: StopResult = .none
    var externalStopResult: ExternalStopOutcome = .stopped
    // Executables the real `lsof` / `ps` helpers run; nothing forks unless a
    // case replaces these.
    static var lsofPath = "/unused/lsof"
    // Calls of the listener seam from the main thread; the poll must make none.
    static var mainThreadLookups = 0
    static var psPath = "/unused/ps"
    // Liveness checks made on the main thread; the poll must make none, since
    // a restored record makes each one fork `ps`.
    static var mainThreadLiveness = 0
    let session: URLSession
    init() {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [ProbeTransport.self]
        session = URLSession(configuration: config)
    }
    func isPortListening(_ port: Int) -> Bool {
        if let version = installedVersionOnNextProbe {
            installedVersionOnNextProbe = nil
            // Publish before the preflight worker can enqueue its refusal restore.
            DispatchQueue.main.async {
                self.updateSnapshot {
                    $0.dshPath = "/updated/dsh"
                    $0.dshVersion = version
                }
            }
        }
        return listening
    }
    // The real three-way gate is covered by probe-gate-check.sh against real
    // sockets; here its verdict is a seam the scenarios set per manager. The
    // default still runs through `isPortListening`, because that is where the
    // installed-version-on-next-probe seam above fires.
    var gate: PortGate? = nil
    // Gates answered in order, one per port check; `gate` is used once it is empty.
    var gateQueue: [PortGate] = []
    func portGate(_ port: Int) -> PortGate {
        if !gateQueue.isEmpty { return gateQueue.removeFirst() }
        return gate ?? (isPortListening(port) ? .open : .closed)
    }
    func listenerPID(on port: Int) -> Int32? {
        if Thread.isMainThread { Self.mainThreadLookups += 1 }
        return observedPID
    }
    func processStartDate(pid: Int32) -> Date? { observedStart }
    func livenessStart(pid: Int32) -> Date? {
        if Thread.isMainThread { Self.mainThreadLiveness += 1 }
        return livenessViaPs ? forkedProcessStartDate(pid: pid) : observedStart
    }
    func findDshBinary() -> String? { "/fake/dsh" }
    func runStopScript(port: Int) -> StopResult { stopCount += 1; return stopResult }
    func runExternalStopScript(port: Int, pid: Int32) -> ExternalStopOutcome {
        stopCount += 1
        return externalStopResult
    }
    func readDshVersion(at path: String) -> String? { detectedDshVersion }
    func detectDshInstallation() { detectionCount += 1 } // No host inspection in this fixture.
    func launchProcess(path: String, port: Int) throws -> (Process, LogWriterProcess) {
        launchCount += 1
        guard inertLaunchSucceeds else { throw NSError(domain: "IsolatedTestLaunch", code: 1) }
        // Never run, so it signals nothing: a plain Process reads as exited, and
        // PID 0 stands in for the launched child. Only the kept-child case needs
        // it to read as alive.
        let process: Process = launchChildRunning ? RunningStandInProcess() : Process()
        observedPID = launchListenerUnidentified ? nil : (launchListenerPID ?? process.processIdentifier)
        listening = true
        if launchAnswersAsHarness { ProbeTransport.body = "dsh web" }
        if let installedVersionAfterLaunch {
            detectedDshVersion = installedVersionAfterLaunch
            // A newer disk inspection publishes while the captured-A launch waits.
            DispatchQueue.main.async {
                self.updateSnapshot {
                    $0.dshPath = "/updated/dsh"
                    $0.dshVersion = installedVersionAfterLaunch
                }
            }
        }
        return (process, LogWriterProcess())
    }
    static var failedLaunchCleanups = 0
    static func terminateFailedLaunch(_ process: Process) {
        // A launch stand-in is never run, so its cleanup must never signal
        // anything. The unreachable child is the one stand-in that reads as
        // alive: ending it is the code under test, and `terminate()` only
        // flips its own flag.
        if process is UnreachableChildProcess {
            process.terminate()
            failedLaunchCleanups += 1
            return
        }
        expect(!process.isRunning, "test cleanup was asked to terminate a running process")
        failedLaunchCleanups += 1
    }
'''
checks = r'''
func expect(_ value: Bool, _ message: String) {
    if !value {
        FileHandle.standardError.write(Data(("FAIL: " + message + "\n").utf8))
        exit(1)
    }
}
func pump(until condition: () -> Bool, seconds: TimeInterval = 5) {
    let deadline = Date().addingTimeInterval(seconds)
    while !condition(), Date() < deadline {
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.01))
    }
    expect(condition(), "asynchronous status/recovery callback timed out")
}
let ownedPID: Int32 = 1234
let ownedStart = Date(timeIntervalSince1970: 1_000_000)
let versionA = "1.0.0"
let versionB = "2.0.0"
let auth = URL(string: "http://127.0.0.1:3080/?token=synthetic-test-only")!
func fixture() -> ServiceManager {
    let manager = ServiceManager()
    var record = ServiceManager.ManagedServiceRecord(pid: ownedPID, port: 3080,
        startedAt: ownedStart, executablePath: "/fake/dsh")
    record.dshVersion = versionA
    manager.saveManagedRecord(record)
    try! "1234".write(to: manager.pidFileURL, atomically: true, encoding: .utf8)
    manager.authenticatedURL = auth
    manager.snapshot = .init(phase: .running, port: 3080, pid: ownedPID,
        startedAt: ownedStart, dshPath: "/fake/dsh", dshVersion: versionA,
        message: nil, isManaged: true)
    manager.snapshot.runningDshVersion = versionA
    ProbeTransport.body = nil
    return manager
}
func poll(_ manager: ServiceManager, expectedHealthy: Bool) {
    var completions: [Bool] = []
    manager.checkStatus { completions.append($0) }
    manager.checkStatus { completions.append($0) }
    pump(until: { completions.count == 2 })
    expect(completions == [expectedHealthy, expectedHealthy], "coalesced callbacks misreported HTTP health")
}
func retained(_ manager: ServiceManager) {
    expect(manager.managedRecord?.pid == ownedPID, "HTTP failure erased owned record")
    expect(manager.managedRecord?.dshVersion == versionA
           && ServiceManager.loadManagedRecord()?.dshVersion == versionA,
           "probe or installed-version refresh rewrote the launch version")
    expect(manager.authenticatedURL == auth, "HTTP failure erased owned auth URL")
    expect(FileManager.default.fileExists(atPath: ServiceManager.managedRecordURL.path),
           "HTTP failure erased persisted record")
    expect(FileManager.default.fileExists(atPath: manager.pidFileURL.path), "HTTP failure erased PID file")
}
func cleared(_ manager: ServiceManager) {
    expect(manager.managedRecord == nil && manager.authenticatedURL == nil,
           "conclusive identity change retained record/auth")
    expect(!FileManager.default.fileExists(atPath: ServiceManager.managedRecordURL.path),
           "conclusive identity change retained persisted record")
    expect(!FileManager.default.fileExists(atPath: manager.pidFileURL.path),
           "conclusive identity change retained PID file")
    expect(!manager.snapshot.isManaged, "identity mismatch claimed management")
    expect(manager.snapshot.runningDshVersion == nil && !manager.snapshot.needsVersionRestart,
           "cleared identity retained a running version or restart notice")
}
let legacyData = try! JSONSerialization.data(withJSONObject: [
    "pid": Int(ownedPID), "port": 3080,
    "startedAt": ownedStart.timeIntervalSinceReferenceDate,
    "executablePath": "/fake/dsh",
])
try! legacyData.write(to: ServiceManager.managedRecordURL)
guard let legacyRecord = ServiceManager.loadManagedRecord() else {
    fatalError("legacy managed record without dshVersion did not decode")
}
expect(legacyRecord.pid == ownedPID && legacyRecord.port == 3080
       && legacyRecord.startedAt == ownedStart && legacyRecord.executablePath == "/fake/dsh"
       && legacyRecord.dshVersion == nil, "legacy record lost identity or invented a launch version")
let legacy = ServiceManager()
legacy.managedRecord = legacyRecord
legacy.snapshot.dshVersion = versionB
ProbeTransport.body = "dsh web"
poll(legacy, expectedHealthy: true)
expect(legacy.snapshot.isManaged && legacy.snapshot.runningDshVersion == nil
       && !legacy.snapshot.needsVersionRestart,
       "legacy record borrowed installed CLI version or demanded an unproven restart")
expect(ServiceManager.loadManagedRecord()?.dshVersion == nil,
       "healthy legacy probe backfilled a version without a managed launch")
var knownRecord = legacyRecord
knownRecord.dshVersion = versionA
legacy.saveManagedRecord(knownRecord)
let roundTripped = ServiceManager.loadManagedRecord()
expect(roundTripped?.dshVersion == versionA && roundTripped?.pid == ownedPID
       && roundTripped?.startedAt == ownedStart,
       "known launch version did not survive actual JSON save/load")
let restored = ServiceManager()
restored.managedRecord = roundTripped
restored.snapshot.dshVersion = versionB
poll(restored, expectedHealthy: true)
expect(restored.snapshot.runningDshVersion == versionA && restored.snapshot.needsVersionRestart,
       "app relaunch could not recover installed/running divergence from verified identity")
print("PASS legacy record decodes unknown; known version round-trips and restores after identity verification")

let manager = fixture()
var observed: [ServiceSnapshot] = []
manager.statusObservers[UUID()] = { observed.append($0) }
poll(manager, expectedHealthy: false)
retained(manager)
expect(manager.snapshot.phase == .portConflict && !manager.snapshot.isManaged,
       "HTTP failure falsely claimed healthy/managed service or free port")
expect(manager.snapshot.runningDshVersion == nil && !manager.snapshot.needsVersionRestart,
       "HTTP conflict retained a service version that is not currently verified")
expect(observed.last?.phase == .portConflict && observed.last?.isManaged == false,
       "observer did not receive truthful unhealthy status")
expect(manager.lastUnexpectedExit == nil && manager.launchCount == 0,
       "temporary HTTP failure was treated as crash")
// Repeated misses must not turn a listening port into stopped/free.
poll(manager, expectedHealthy: false)
retained(manager)
ProbeTransport.body = "<script>window.__DSH_BOOT__ = {};</script>"
poll(manager, expectedHealthy: true)
expect(manager.snapshot.isRunning && manager.snapshot.isManaged, "healthy same PID was permanently external")
expect(manager.snapshot.runningDshVersion == versionA && !manager.snapshot.needsVersionRestart,
       "same PID recovery lost known launch version or demanded restart for equal versions")
retained(manager)
manager.updateSnapshot { $0.dshVersion = nil }
expect(manager.snapshot.runningDshVersion == versionA && !manager.snapshot.needsVersionRestart,
       "unknown installed version invented a mismatch or erased the running version")
manager.updateSnapshot { $0.dshVersion = versionB }
expect(manager.snapshot.runningDshVersion == versionA && manager.snapshot.needsVersionRestart,
       "installed A -> B falsely changed the running version or suppressed restart")
poll(manager, expectedHealthy: true)
retained(manager)
expect(manager.snapshot.dshVersion == versionB && manager.snapshot.runningDshVersion == versionA
       && manager.snapshot.needsVersionRestart,
       "same PID poll replaced launch version A with installed version B")
var unowned = manager.snapshot
unowned.isManaged = false
expect(!unowned.needsVersionRestart, "unmanaged snapshot demanded a version restart")
for phase: ServicePhase in [.checking, .starting, .stopping, .restarting, .portConflict, .error, .stopped] {
    var inactive = manager.snapshot
    inactive.phase = phase
    expect(!inactive.needsVersionRestart, "non-running phase demanded a version restart")
}
manager.listening = false
poll(manager, expectedHealthy: false) // The first miss only opens the grace period.
expect(manager.snapshot.isRunning && manager.managedRecord != nil, "grace period did not hold")
expect(manager.snapshot.runningDshVersion == versionA && manager.snapshot.needsVersionRestart,
       "first miss discarded the known running version or pending restart")
// The managed process is gone (`ProbeLiveness.pids` is empty), so a miss that
// has already outlasted the grace period is confirmed against the process.
manager.probeMissSince = Date().addingTimeInterval(-7)
poll(manager, expectedHealthy: false)
expect(manager.snapshot.phase == .stopped && manager.managedRecord == nil,
       "actual exit did not release owned record")
expect(manager.snapshot.runningDshVersion == nil && !manager.snapshot.needsVersionRestart,
       "stopped service retained a running version or version restart notice")
expect(manager.lastUnexpectedExitPID == ownedPID && ServiceNotifier.shared.exits == 1,
       "actual exit lost owned crash attribution")
pump(until: { manager.snapshot.phase == .error && manager.launchCount == 1 })
expect(manager.autoRestartAttempts.count == 2 && manager.lastUnexpectedExit != nil,
       "actual exit did not run recovery or preserve notice")
expect(manager.authenticatedURL == nil, "real new launch failure retained stale auth")
manager.cancelPendingAutoRestart()
print("PASS HTTP failure -> retained record/auth -> healthy managed -> actual exit/recovery")

for healthy in [false, true] {
    for reused in [false, true] {
        let changed = fixture()
        changed.updateSnapshot { $0.dshVersion = versionB }
        ProbeTransport.body = healthy ? "DeepSeek Harness" : nil
        changed.observedPID = reused ? ownedPID : 9999
        changed.observedStart = reused ? ownedStart.addingTimeInterval(5) : ownedStart
        poll(changed, expectedHealthy: healthy)
        cleared(changed)
        changed.listening = false
        poll(changed, expectedHealthy: false)
        if changed.snapshot.isRunning {
            changed.probeMissSince = Date().addingTimeInterval(-7)
            poll(changed, expectedHealthy: false)
        }
        expect(changed.snapshot.phase == .stopped, "released port did not report a stopped service")
        expect(changed.lastUnexpectedExit == nil && changed.launchCount == 0,
               "different/reused process was auto-recovered as ours")
    }
}
print("PASS changed PID and >=5s reused start time clear identity on unhealthy and healthy probes")

for missingPID in [false, true] {
    let uncertain = fixture()
    uncertain.updateSnapshot { $0.dshVersion = versionB }
    uncertain.observedPID = missingPID ? nil : ownedPID
    uncertain.observedStart = nil
    poll(uncertain, expectedHealthy: false)
    retained(uncertain)
    ProbeTransport.body = "dsh web"
    poll(uncertain, expectedHealthy: true)
    retained(uncertain)
    expect(!uncertain.snapshot.isManaged, "missing PID/start fingerprint falsely claimed management")
    expect(uncertain.snapshot.runningDshVersion == nil && !uncertain.snapshot.needsVersionRestart,
           "uncertain identity exposed a saved version or claimed a known mismatch")
    uncertain.stopService { success, _ in expect(!success, "unverified process stop was allowed") }
    expect(uncertain.stopCount == 0, "unverified identity reached stop script")
    uncertain.observedPID = ownedPID
    uncertain.observedStart = ownedStart
    poll(uncertain, expectedHealthy: true)
    expect(uncertain.snapshot.isManaged, "restored fingerprint could not re-recognize management")
    expect(uncertain.snapshot.dshVersion == versionB && uncertain.snapshot.runningDshVersion == versionA
           && uncertain.snapshot.needsVersionRestart,
           "restored fingerprint adopted installed B instead of retained launch version A")
}
print("PASS inconclusive PID/start retains identity without granting management/control")

// The harness answered but `lsof` named nobody: an unknown listener over an
// agreeing record and process must stay managed.
let silentListener = fixture()
silentListener.observedPID = nil
ProbeLiveness.pids = [ownedPID]   // the recorded process still resolves, so liveness agrees
ProbeTransport.body = "dsh web"
ServiceManager.mainThreadLiveness = 0
poll(silentListener, expectedHealthy: true)
retained(silentListener)
expect(silentListener.snapshot.phase == .running && silentListener.snapshot.isManaged,
       "an unknown listener over an agreeing record and process dropped management: \(silentListener.snapshot.phase) isManaged=\(silentListener.snapshot.isManaged)")
expect(silentListener.snapshot.message != L(.externalService),
       "an unknown listener over an agreeing record was reported as external: \(String(describing: silentListener.snapshot.message))")
// The claim rests on the recorded process, so the snapshot keeps that PID:
// `openBrowser` matches the record against the snapshot before trusting the
// authenticated URL.
expect(silentListener.snapshot.pid == ownedPID,
       "an unknown listener over an agreeing record dropped the PID the claim rests on: \(String(describing: silentListener.snapshot.pid))")
// A restored record is checked through `ps`, which can hang for the helper
// deadline; the poll already read that answer on its own queue.
expect(ServiceManager.mainThreadLiveness == 0,
       "an unknown listener over a restored record checked liveness on the main thread \(ServiceManager.mainThreadLiveness) time(s)")
ProbeLiveness.pids = []
print("PASS a harness answer with no listener PID keeps an agreeing record managed")

// The other half of the rule: nobody was named and the recorded process is
// gone, so the claim has nothing to rest on. `guard let pid else { return true }`
// would pass the whole suite without this.
let deadListener = fixture()
deadListener.observedPID = nil
ProbeLiveness.pids = []   // the recorded process is gone
ProbeTransport.body = "dsh web"
ServiceManager.mainThreadLiveness = 0
poll(deadListener, expectedHealthy: true)
retained(deadListener)
expect(deadListener.snapshot.phase == .running && !deadListener.snapshot.isManaged,
       "an unknown listener over a dead recorded process claimed management")
expect(deadListener.snapshot.message == L(.externalService),
       "an unknown listener over a dead recorded process was not reported as external: \(String(describing: deadListener.snapshot.message))")
expect(deadListener.snapshot.pid == nil,
       "an unknown listener over a dead recorded process reported a PID it never observed: \(String(describing: deadListener.snapshot.pid))")
expect(ServiceManager.mainThreadLiveness == 0,
       "an unknown listener over a dead recorded process checked liveness on the main thread \(ServiceManager.mainThreadLiveness) time(s)")
print("PASS a harness answer with no listener PID over a dead process stays external")

for missingPID in [false, true] {
    let uncertainExit = fixture()
    uncertainExit.observedPID = missingPID ? nil : ownedPID
    uncertainExit.observedStart = nil
    poll(uncertainExit, expectedHealthy: false)
    retained(uncertainExit)
    uncertainExit.listening = false
    uncertainExit.probeMissSince = Date().addingTimeInterval(-7)
    poll(uncertainExit, expectedHealthy: false)
    expect(uncertainExit.lastUnexpectedExitPID == ownedPID && uncertainExit.autoRestartWorkItem != nil,
           "inconclusive probe erased identity needed for later exit/recovery")
    uncertainExit.cancelPendingAutoRestart()
}
print("PASS later unavailable after unknown PID/start still attributes and schedules owned recovery")

for pid: Int32? in [nil, 8888] {
    let busy = ServiceManager()
    busy.observedPID = pid
    ProbeTransport.body = nil
    let probe = busy.probe(port: 3081)
    expect(!probe.isHarness, "unrelated busy port answered healthy")
    if case .unavailable = probe { expect(false, "unknown listening port looked free for launch") }
    busy.applyProbe(probe, port: 3081)
    expect(busy.snapshot.phase == .portConflict && !busy.snapshot.isManaged,
           "unrelated busy port did not remain unavailable")
    expect(busy.preflightRestart(currentPort: 3080, targetPort: 3081) != nil,
           "restart preflight accepted unrelated busy target port")
    busy.stopService { success, _ in expect(!success, "foreign process stop was allowed") }
    expect(busy.stopCount == 0, "foreign process reached stop script")
}
print("PASS unrelated/unknown listening ports remain occupied and foreign processes uncontrollable")

let external = ServiceManager()
external.clearManagedRecord()
external.snapshot.dshVersion = versionB
ProbeTransport.body = "dsh web"
poll(external, expectedHealthy: true)
expect(external.snapshot.isRunning && !external.snapshot.isManaged
       && external.snapshot.runningDshVersion == nil && !external.snapshot.needsVersionRestart,
       "external service borrowed installed CLI version or claimed a known mismatch")
expect(external.managedRecord == nil && ServiceManager.loadManagedRecord() == nil,
       "healthy external service created a managed launch record")
print("PASS healthy external service remains unknown without writing launch provenance")

let stopping = fixture()
let unresponsive = stopping.probe(port: 3080)
stopping.finishStop(result: .failed("stop failed"), probe: unresponsive, port: 3080) { success, _ in
    expect(!success, "unresponsive live process falsely reported stopped")
}
retained(stopping)
expect(stopping.snapshot.phase == .portConflict && !stopping.snapshot.isManaged,
       "failed stop reported healthy/managed or free")
expect(stopping.snapshot.runningDshVersion == nil && !stopping.snapshot.needsVersionRestart,
       "failed stop conflict retained a running version or known mismatch")
let stopped = fixture()
stopped.updateSnapshot { $0.dshVersion = versionB }
stopped.finishStop(result: .stopped, probe: .unavailable, port: 3080) { success, _ in
    expect(success, "synthetic successful stop did not finish")
}
cleared(stopped)
expect(stopped.snapshot.phase == .stopped, "successful stop did not publish stopped")
print("PASS failed stop preserves identity without version claim; successful stop clears launch state")

// A stop script that reports success while the post-stop probe cannot answer
// must not be read as a clean stop: the question "is the port free?" is still
// open, so nothing may be terminated, the managed identity must survive, and
// the callback must say the port could not be confirmed free.
let unconfirmed = fixture()
let keptChild = UnreachableChildProcess(pid: ownedPID)
let keptWriter = LogWriterProcess()
unconfirmed.launchedProcess = keptChild
unconfirmed.launchedLogWriter = keptWriter
unconfirmed.stopResult = .stopped
unconfirmed.gate = .inconclusive
unconfirmed.observedPID = nil
let pidsBefore = ProbeLiveness.pids
let signalledBefore = ProbeLiveness.signalled.count
let cleanupsBefore = ServiceManager.failedLaunchCleanups
ProbeLiveness.pids = [ownedPID]   // the recorded child still resolves and is running
LRecorder.reset()
var unconfirmedStops: [(Bool, String?)] = []
unconfirmed.stopService { success, message in unconfirmedStops.append((success, message)) }
pump(until: { !unconfirmedStops.isEmpty })
expect(unconfirmed.stopCount == 1, "the stop script did not run exactly once")
expect(unconfirmedStops.count == 1 && unconfirmedStops[0].0 == false,
       "a stop whose post-stop probe could not answer was reported as a clean stop")
expect(unconfirmed.snapshot.phase == .error,
       "a stop whose post-stop probe could not answer did not publish the error phase")
expect(unconfirmedStops[0].1 == "restartStoppedCouldNotConfirmFree"
       && unconfirmed.snapshot.message == "restartStoppedCouldNotConfirmFree",
       "an unconfirmed stop did not explain that the port could not be confirmed free")
expect(LRecorder.calls.contains { $0.key == "restartStoppedCouldNotConfirmFree"
                                  && $0.values["port"] == "3080" },
       "the unconfirmed-stop message did not name the port")
expect(!LRecorder.calls.contains { $0.key == "portUsedByAnotherApp" },
       "an unanswered post-stop probe was reported as a foreign listener")
expect(unconfirmed.managedRecord?.pid == ownedPID
       && ServiceManager.loadManagedRecord()?.pid == ownedPID,
       "an unconfirmed stop erased the managed record")
expect(FileManager.default.fileExists(atPath: ServiceManager.managedRecordURL.path),
       "an unconfirmed stop erased the persisted managed record")
expect(FileManager.default.fileExists(atPath: unconfirmed.pidFileURL.path),
       "an unconfirmed stop erased the PID file")
expect(unconfirmed.authenticatedURL == auth,
       "an unconfirmed stop erased the authenticated URL")
expect(unconfirmed.launchedProcess === keptChild as Process
       && unconfirmed.launchedLogWriter === keptWriter,
       "an unconfirmed stop dropped the launched process or its log writer")
expect(keptChild.stopped == 0 && keptChild.alive
       && ServiceManager.failedLaunchCleanups == cleanupsBefore
       && ProbeLiveness.signalled.count == signalledBefore,
       "an unconfirmed stop terminated the managed process")
expect(unconfirmed.snapshot.isManaged,
       "an unconfirmed stop stopped claiming a service it still owns")
ProbeLiveness.pids = pidsBefore
print("PASS a stop whose post-stop probe cannot answer keeps the managed service and reports the unconfirmed port")

// The refused stop was the user's own request, and the poll that finally
// answers it must not turn that answer into a crash: once the recorded process
// is confirmed gone the service is published as stopped, but nothing is
// notified and no automatic restart is queued for a service the user asked to
// stop. The refusal keeps the record, so before the fix the next poll past the
// grace period reclassified the disappearance as an unexpected exit.
let exitsBeforeVerdict = ServiceNotifier.shared.exits
ProbeLiveness.pids = []                                      // the recorded process is really gone
unconfirmed.probeMissSince = Date().addingTimeInterval(-7)   // past the grace period
poll(unconfirmed, expectedHealthy: false)
expect(unconfirmed.lastUnexpectedExit == nil && unconfirmed.lastUnexpectedExitPID == nil
       && ServiceNotifier.shared.exits == exitsBeforeVerdict
       && unconfirmed.autoRestartWorkItem == nil && unconfirmed.autoRestartAttempts.isEmpty,
       "a refused stop was reclassified as a crash and queued for automatic recovery")
expect(unconfirmed.snapshot.phase == .stopped && !unconfirmed.snapshot.isManaged
       && unconfirmed.snapshot.message == nil,
       "the disappearance that answers a refused stop was not published as a plain stopped state")
cleared(unconfirmed)
print("PASS a refused stop whose process is then confirmed gone is not reported as a crash")

// The expectation covers the refused stop only: a service started after it is
// a new one, and losing that one is a crash again — whichever way the port
// answers.
for gate in [ServiceManager.PortGate.inconclusive, .closed] {
    let afterRefusal = fixture()
    afterRefusal.finishStop(result: .stopped, probe: .indeterminate(pid: nil), port: 3080) { success, _ in
        expect(!success, "a stop whose post-stop probe could not answer was reported as a clean stop")
    }
    var relaunched = ServiceManager.ManagedServiceRecord(pid: 4321, port: 3080,
        startedAt: ownedStart, executablePath: "/fake/dsh")
    relaunched.dshVersion = versionA
    afterRefusal.saveManagedRecord(relaunched)
    afterRefusal.snapshot = .init(phase: .running, port: 3080, pid: 4321,
        startedAt: ownedStart, dshPath: "/fake/dsh", dshVersion: versionA,
        message: nil, isManaged: true)
    afterRefusal.snapshot.runningDshVersion = versionA
    afterRefusal.gate = gate
    afterRefusal.observedPID = nil
    ProbeLiveness.pids = []
    afterRefusal.probeMissSince = Date().addingTimeInterval(-7)
    let exitsBeforeLoss = ServiceNotifier.shared.exits
    poll(afterRefusal, expectedHealthy: false)
    expect(afterRefusal.lastUnexpectedExitPID == 4321
           && ServiceNotifier.shared.exits == exitsBeforeLoss + 1
           && afterRefusal.autoRestartWorkItem != nil,
           "a service started after a refused stop lost its crash report")
    afterRefusal.cancelPendingAutoRestart()
}
ProbeLiveness.pids = pidsBefore
print("PASS a service started after a refused stop still reports its own exit")

// The refused stop keeps the record, and the very next poll may find the
// service answering again. That answer re-proves the identity, so nothing of
// the refused request is pending any more: a service that dies afterwards was
// lost without being asked to, and has to be reported like any other.
let recovered = fixture()
recovered.finishStop(result: .stopped, probe: .indeterminate(pid: nil), port: 3080) { success, _ in
    expect(!success, "a stop whose post-stop probe could not answer was reported as a clean stop")
}
ProbeLiveness.pids = [ownedPID]   // the recorded process is alive
ProbeTransport.body = "dsh web"   // and answers as the harness
poll(recovered, expectedHealthy: true)
expect(recovered.snapshot.phase == .running && recovered.snapshot.isManaged
       && recovered.snapshot.pid == ownedPID,
       "a service that answered after a refused stop was not published as the managed service")
let refusalStillPending = recovered.unconfirmedStopPending
// It dies later, unasked.
ProbeTransport.body = nil
recovered.gate = .closed
recovered.observedPID = nil
ProbeLiveness.pids = []
recovered.probeMissSince = Date().addingTimeInterval(-7)
let exitsBeforeCrash = ServiceNotifier.shared.exits
poll(recovered, expectedHealthy: false)
expect(recovered.lastUnexpectedExitPID == ownedPID
       && ServiceNotifier.shared.exits == exitsBeforeCrash + 1
       && recovered.autoRestartWorkItem != nil,
       "a service that recovered from a refused stop lost its crash report")
expect(!refusalStillPending,
       "a service proven healthy after a refused stop still carried the refusal")
recovered.cancelPendingAutoRestart()
ProbeLiveness.pids = pidsBefore
print("PASS a service that recovers from a refused stop reports its own crash again")

// Only an answer that is *ours* can end a refused stop. `lsof` naming nobody
// while the recorded process is gone means some other harness is answering the
// port: that says nothing about the service the user asked to stop, so the
// refusal has to stay pending. When that listener dies afterwards, the
// disappearance still answers our own request — never a crash, never a restart.
let foreignAnswer = fixture()
foreignAnswer.finishStop(result: .stopped, probe: .indeterminate(pid: nil), port: 3080) { success, _ in
    expect(!success, "a stop whose post-stop probe could not answer was reported as a clean stop")
}
foreignAnswer.observedPID = nil     // `lsof` names nobody
ProbeLiveness.pids = []            // and the recorded process is gone
ProbeTransport.body = "dsh web"    // while another harness answers the port
poll(foreignAnswer, expectedHealthy: true)
expect(foreignAnswer.snapshot.phase == .running && !foreignAnswer.snapshot.isManaged,
       "a harness answer over a dead recorded process claimed the managed service")
retained(foreignAnswer)
// That listener dies later; the service the user asked to stop is already gone.
ProbeTransport.body = nil
foreignAnswer.gate = .closed
foreignAnswer.probeMissSince = Date().addingTimeInterval(-7)
let exitsBeforeForeignDeath = ServiceNotifier.shared.exits
poll(foreignAnswer, expectedHealthy: false)
expect(foreignAnswer.lastUnexpectedExit == nil && foreignAnswer.lastUnexpectedExitPID == nil
       && ServiceNotifier.shared.exits == exitsBeforeForeignDeath
       && foreignAnswer.autoRestartWorkItem == nil && foreignAnswer.autoRestartAttempts.isEmpty,
       "a refused stop answered by someone else's harness was reclassified as a crash")
expect(foreignAnswer.snapshot.phase == .stopped && !foreignAnswer.snapshot.isManaged
       && foreignAnswer.snapshot.message == nil,
       "the disappearance after someone else's answer was not published as a plain stopped state")
cleared(foreignAnswer)
ProbeLiveness.pids = pidsBefore
print("PASS a refused stop answered by someone else's harness is not reported as a crash")

func startOccupied(_ manager: ServiceManager) {
    var callbacks: [Bool] = []
    manager.startService { success, message in
        callbacks.append(success)
        expect(message != nil, "occupied Start did not explain refusal")
    }
    pump(until: { !callbacks.isEmpty })
    expect(callbacks == [false] && manager.launchCount == 0,
           "occupied Start spawned a second process or misreported callback")
    expect(!manager.snapshot.phase.isBusy, "occupied Start stranded busy phase")
}
for missingPID in [false, true] {
    let occupiedOwned = fixture()
    occupiedOwned.observedPID = missingPID ? nil : ownedPID
    poll(occupiedOwned, expectedHealthy: false)
    startOccupied(occupiedOwned)
    retained(occupiedOwned)
    expect(occupiedOwned.snapshot.phase == .portConflict && !occupiedOwned.snapshot.isManaged,
           "occupied Start falsely granted management/health")
}
for pid: Int32? in [nil, 8888] {
    let occupiedForeign = ServiceManager()
    occupiedForeign.observedPID = pid
    ProbeTransport.body = nil
    startOccupied(occupiedForeign)
    expect(occupiedForeign.snapshot.phase == .portConflict && !occupiedForeign.snapshot.isManaged,
           "foreign occupied Start did not stay conflicted")
}
let healthyExisting = fixture()
ProbeTransport.body = "DeepSeek Harness"
startOccupied(healthyExisting)
retained(healthyExisting)
expect(healthyExisting.snapshot.isManaged && healthyExisting.snapshot.isRunning,
       "healthy existing Start lost verified managed status")
print("PASS real Start/pre-spawn guard refuses occupied ports once, preserves owned auth and resets busy")

for missingPID in [false, true] {
    let privateAuth = fixture()
    privateAuth.observedPID = missingPID ? nil : ownedPID
    privateAuth.observedStart = nil
    poll(privateAuth, expectedHealthy: false)
    privateAuth.openBrowser()
    expect(NSWorkspace.shared.lastURL == privateAuth.baseUrl, "unhealthy listener received retained token")
    ProbeTransport.body = "dsh web"
    poll(privateAuth, expectedHealthy: true)
    privateAuth.openBrowser()
    expect(NSWorkspace.shared.lastURL == privateAuth.baseUrl, "unverified healthy listener received retained token")
    privateAuth.observedPID = ownedPID
    privateAuth.observedStart = ownedStart
    poll(privateAuth, expectedHealthy: true)
    privateAuth.openBrowser()
    expect(NSWorkspace.shared.lastURL == auth, "verified recovery lost retained token")
    privateAuth.authenticatedURL = URL(string: "http://127.0.0.1:3081/?token=wrong-port")!
    privateAuth.openBrowser()
    expect(NSWorkspace.shared.lastURL == privateAuth.baseUrl, "cached credential crossed ports")
}
let lateAuth = fixture()
lateAuth.authenticatedURL = nil
lateAuth.launchedProcess = Process() // Never run: a harmless PID 0 stand-in for our child.
lateAuth.launchedLogWriter = LogWriterProcess()
lateAuth.launchedLogWriter?.authenticatedURL = auth
let childPID = lateAuth.launchedProcess!.processIdentifier
lateAuth.saveManagedRecord(.init(pid: childPID, port: 3080, startedAt: ownedStart, executablePath: "/fake/dsh"))
lateAuth.snapshot.pid = childPID
lateAuth.snapshot.isManaged = false
lateAuth.openBrowser()
expect(NSWorkspace.shared.lastURL == lateAuth.baseUrl, "unverified listener received late launch token")
lateAuth.snapshot.isManaged = true
lateAuth.snapshot.phase = .restarting
lateAuth.openBrowser()
expect(NSWorkspace.shared.lastURL == lateAuth.baseUrl, "busy/stopping identity received late launch token")
lateAuth.snapshot.phase = .running
lateAuth.openBrowser()
expect(NSWorkspace.shared.lastURL == auth, "verified child lost late launch token")
lateAuth.snapshot.pid = childPID + 1
lateAuth.openBrowser()
expect(NSWorkspace.shared.lastURL == lateAuth.baseUrl, "mismatched PID received late launch token")
lateAuth.snapshot.pid = childPID
lateAuth.snapshot.startedAt = ownedStart.addingTimeInterval(5)
lateAuth.openBrowser()
expect(NSWorkspace.shared.lastURL == lateAuth.baseUrl, "mismatched fingerprint received late launch token")
print("PASS retained/late credentials stay private until managed port/PID/start match")

// Exercise actual restart callbacks and open immediately, with no status poll
// between refusal and browser use. Observations stand in for post-stop evidence.
for result: ServiceManager.StopResult in [.failed("synthetic stop failure"), .stopped, .none, .foreign] {
    let cases: [(Int32?, Date?, String?, Bool, Bool)] = [
        (9999, ownedStart, nil, false, true),
        (9999, ownedStart, "dsh web", false, true),
        (ownedPID, ownedStart.addingTimeInterval(5), "dsh web", false, true),
        (nil, nil, nil, false, false),
        (nil, nil, "dsh web", false, false),
        (ownedPID, nil, "dsh web", false, false),
        (ownedPID, ownedStart, nil, false, false),
        (ownedPID, ownedStart, "dsh web", true, false),
    ]
    for (pid, start, body, trusted, changed) in cases {
        let refusing = fixture()
        refusing.stopResult = result
        refusing.observedPID = pid
        refusing.observedStart = start
        ProbeTransport.body = body
        var callbacks: [Bool] = []
        refusing.restartService { success, message in
            callbacks.append(success)
            expect(message != nil, "restart refusal lost explanation")
        }
        expect(refusing.intentionalStopInFlight, "restart did not suppress intentional exit recovery")
        pump(until: { !callbacks.isEmpty })
        refusing.openBrowser() // BEFORE any later poll can reconcile the evidence.
        expect(NSWorkspace.shared.lastURL == (trusted ? auth : refusing.baseUrl),
               "restart refusal sent old auth to replacement/unverified listener")
        expect(callbacks == [false] && refusing.stopCount == 1 && refusing.launchCount == 0,
               "restart refusal callback/control/spawn count was wrong")
        expect(!refusing.intentionalStopInFlight && !refusing.snapshot.phase.isBusy,
               "restart refusal did not reset intentional-stop/busy state")
        expect(refusing.snapshot.isManaged == trusted && refusing.snapshot.pid == pid,
               "restart refusal restored old trust instead of observed identity")
        expect(refusing.snapshot.phase == (body == nil ? .portConflict : .running),
               "restart refusal ignored observed HTTP health")
        expect(refusing.lastUnexpectedExit == nil && refusing.autoRestartWorkItem == nil,
               "restart refusal treated intentional stop as crash")
        if changed { cleared(refusing) } else { retained(refusing) }
    }
}
print("PASS actual restart stopped/none/failed/foreign refuses with reconciled identity and immediate auth safety")
for result: ServiceManager.StopResult in [.failed("synthetic stop failure"), .foreign] {
    let vanished = fixture()
    vanished.listening = false
    vanished.stopResult = result
    var callbacks: [Bool] = []
    vanished.restartService { success, _ in callbacks.append(success) }
    pump(until: { !callbacks.isEmpty })
    vanished.openBrowser()
    expect(callbacks == [false] && vanished.snapshot.phase == .stopped,
           "failed/refused stop ignored observed vacancy")
    expect(!vanished.intentionalStopInFlight && vanished.lastUnexpectedExit == nil && vanished.autoRestartWorkItem == nil,
           "failed/refused intentional stop incorrectly scheduled recovery")
    expect(NSWorkspace.shared.lastURL == vanished.baseUrl && vanished.launchCount == 0,
           "failed/refused stop with vacancy retained auth or launched")
    cleared(vanished)
}
print("PASS failed/foreign restart observed vacancy clears trust without launch or crash recovery")

for managed in [true, false] {
    let preflight = fixture()
    if !managed {
        preflight.clearManagedRecord()
        preflight.authenticatedURL = nil
        preflight.snapshot.isManaged = false
        preflight.snapshot.runningDshVersion = nil
    }
    SettingsManager.shared.port = 3081 // Occupied destination: refuse before touching 3080.
    preflight.installedVersionOnNextProbe = versionB
    ProbeTransport.body = "dsh web"
    var newerInstallationPublished = false
    preflight.statusObservers[UUID()] = { snapshot in
        if snapshot.phase == .restarting && snapshot.dshVersion == versionB {
            newerInstallationPublished = true
        }
        if newerInstallationPublished {
            expect(snapshot.dshPath == "/updated/dsh" && snapshot.dshVersion == versionB,
                   "preflight refusal rolled back a newer installed path/version")
        }
    }
    var callbacks: [Bool] = []
    let finish: (Bool, String?) -> Void = { success, message in
        callbacks.append(success)
        expect(message != nil, "preflight refusal lost its explanation")
    }
    if managed {
        preflight.restartService(completion: finish)
    } else {
        preflight.restartUnmanagedService(pid: ownedPID, completion: finish)
    }
    pump(until: { !callbacks.isEmpty })
    expect(newerInstallationPublished && callbacks == [false]
           && preflight.stopCount == 0 && preflight.launchCount == 0,
           "refused preflight stopped/launched a process or missed the concurrent installation")
    expect(preflight.snapshot.isRunning && preflight.snapshot.port == 3080
           && preflight.snapshot.pid == ownedPID && preflight.snapshot.isManaged == managed
           && !preflight.intentionalStopInFlight,
           "preflight refusal failed to restore the untouched service")
    expect(preflight.snapshot.runningDshVersion == (managed ? versionA : nil)
           && preflight.snapshot.needsVersionRestart == managed,
           "preflight refusal lost managed version divergence or invented an external version")
    if managed {
        retained(preflight)
    } else {
        expect(preflight.managedRecord == nil && preflight.authenticatedURL == nil
               && ServiceManager.loadManagedRecord() == nil,
               "external preflight refusal created launch provenance or auth")
    }
    SettingsManager.shared.port = 3080
}
print("PASS managed/external preflight refusal retains newer installed facts and restores service identity")

let launching = ServiceManager()
launching.clearManagedRecord()
launching.listening = false
launching.inertLaunchSucceeds = true
launching.detectedDshVersion = versionA
launching.installedVersionAfterLaunch = versionB
launching.snapshot.dshPath = "/fake/dsh"
launching.snapshot.dshVersion = versionA
var launchCallbacks: [Bool] = []
var newerInstallationPublished = false
launching.statusObservers[UUID()] = { snapshot in
    if snapshot.phase == .starting && snapshot.dshVersion == versionB {
        newerInstallationPublished = true
    }
    if newerInstallationPublished {
        expect(snapshot.dshPath == "/updated/dsh" && snapshot.dshVersion == versionB,
               "late launch result rolled back newer installed path/version")
    }
    if snapshot.isRunning {
        expect(ServiceManager.loadManagedRecord()?.dshVersion == versionA,
               "running observer saw service before launch version was persisted")
    }
}
launching.startService { success, message in
    launchCallbacks.append(success)
    expect(message == nil, "inert successful launch reported a failure")
}
pump(until: { !launchCallbacks.isEmpty })
expect(launchCallbacks == [true] && launching.launchCount == 1 && launching.snapshot.isManaged,
       "actual Start did not complete exactly one inert managed launch")
expect(newerInstallationPublished && launching.detectionCount == 1,
       "successful launch failed to request one disk refresh after the newer installation published")
expect(launching.snapshot.dshVersion == versionB && launching.snapshot.runningDshVersion == versionA
       && launching.snapshot.needsVersionRestart
       && ServiceManager.loadManagedRecord()?.dshVersion == versionA,
       "successful launch overwrote newer installed version or lost captured running version")
poll(launching, expectedHealthy: true)
expect(launching.snapshot.dshVersion == versionB && launching.snapshot.runningDshVersion == versionA
       && launching.snapshot.needsVersionRestart
       && ServiceManager.loadManagedRecord()?.dshVersion == versionA,
       "post-launch probe replaced the running or persisted launch version")
launching.finishStop(result: .stopped, probe: .unavailable, port: 3080) { success, _ in
    expect(success, "inert child cleanup did not finish")
}
cleared(launching)
print("PASS actual Start persists pre-spawn version without rolling back a newer installed path/version")

for status in [200, 401] {
    ProbeTransport.status = status
    ProbeTransport.body = "<html><head><title>Connect to this Host</title></head><body><dsh-device-pairing client-id=\"x\"></dsh-device-pairing></body></html>"
    let loginPage = ServiceManager()
    loginPage.clearManagedRecord()
    poll(loginPage, expectedHealthy: true)
    expect(loginPage.snapshot.isRunning && !loginPage.snapshot.isManaged,
           "dsh 0.2.3 login page (status \(status)) was not recognised as DeepSeek Harness")
}
ProbeTransport.status = 200
ProbeTransport.body = "<html><head><title>Welcome to nginx!</title></head></html>"
let nginx = ServiceManager()
nginx.clearManagedRecord()
poll(nginx, expectedHealthy: false)
expect(nginx.snapshot.phase == .portConflict, "unrelated HTML page was mistaken for DeepSeek Harness")
print("PASS dsh 0.2.3 login page is harness; unrelated HTML stays foreign")

expect(ServiceManager.failedLaunchCleanups == 0,
       "a check before the unready own child unexpectedly reached launch cleanup")
let unready = ServiceManager()
unready.clearManagedRecord()
unready.listening = false
unready.inertLaunchSucceeds = true
unready.launchAnswersAsHarness = false
unready.detectedDshVersion = versionA
unready.snapshot.dshPath = "/fake/dsh"
unready.snapshot.dshVersion = versionA
ProbeTransport.body = "<title>nginx</title>"   // our child listens but never answers as harness
var unreadyCallbacks: [Bool] = []
unready.startService { success, message in
    unreadyCallbacks.append(success)
    expect(!success && message == "serviceNotReady",
           "own child was blamed as a port conflict: \(message ?? "nil")")
}
pump(until: { !unreadyCallbacks.isEmpty }, seconds: 20)
expect(unreadyCallbacks.count == 1 && unready.snapshot.phase == .error
       && unready.managedRecord == nil && ServiceManager.loadManagedRecord() == nil,
       "unready own child left a conflicting phase or a managed record")
expect(ServiceManager.failedLaunchCleanups == 1, "unready own child was not torn down exactly once")
ProbeTransport.body = "dsh web"
print("PASS unready own child reports serviceNotReady, not a port conflict")

// Another program's PID answers on the port our child was launched at: the
// rewritten branch must still name that PID as a port conflict.
let squatted = ServiceManager()
squatted.clearManagedRecord()
squatted.listening = false
squatted.inertLaunchSucceeds = true
squatted.launchAnswersAsHarness = false
squatted.launchListenerPID = 8888
squatted.detectedDshVersion = versionA
squatted.snapshot.dshPath = "/fake/dsh"
squatted.snapshot.dshVersion = versionA
ProbeTransport.body = "<title>nginx</title>"
var squattedCallbacks: [Bool] = []
squatted.startService { success, message in
    squattedCallbacks.append(success)
    expect(!success && message == "portUsedByPID",
           "foreign listener PID was not reported as a port conflict: \(message ?? "nil")")
}
pump(until: { !squattedCallbacks.isEmpty }, seconds: 20)
expect(squattedCallbacks.count == 1 && squatted.snapshot.phase == .portConflict
       && squatted.snapshot.pid == 8888 && !squatted.snapshot.isManaged,
       "other-PID port conflict lost its phase or PID")
print("PASS a listener with another PID is still reported as used by that PID")

// The stand-in child is never run, so it reports as not running: an
// unidentified listener that outlives it is foreign and keeps the old wording.
let unidentified = ServiceManager()
unidentified.clearManagedRecord()
unidentified.listening = false
unidentified.inertLaunchSucceeds = true
unidentified.launchAnswersAsHarness = false
unidentified.launchListenerUnidentified = true
unidentified.detectedDshVersion = versionA
unidentified.snapshot.dshPath = "/fake/dsh"
unidentified.snapshot.dshVersion = versionA
ProbeTransport.body = "<title>nginx</title>"
var unidentifiedCallbacks: [Bool] = []
unidentified.startService { success, message in
    unidentifiedCallbacks.append(success)
    expect(!success && message == "portAlreadyInUse",
           "unidentified listener after the child exited was not reported as a port in use: \(message ?? "nil")")
}
pump(until: { !unidentifiedCallbacks.isEmpty }, seconds: 20)
expect(unidentifiedCallbacks.count == 1 && unidentified.snapshot.phase == .portConflict
       && unidentified.snapshot.pid == nil && !unidentified.snapshot.isManaged,
       "unidentified listener after the child exited lost its port-conflict phase")
print("PASS an unidentified listener that outlives the child stays a port conflict")

// lsof gave no listener PID, yet the harness answered and the child we
// spawned is still alive: it is our healthy Web, so it must be kept.
let unknownListener = ServiceManager()
unknownListener.clearManagedRecord()
unknownListener.listening = false
unknownListener.inertLaunchSucceeds = true
unknownListener.launchListenerUnidentified = true
unknownListener.launchChildRunning = true
unknownListener.detectedDshVersion = versionA
unknownListener.snapshot.dshPath = "/fake/dsh"
unknownListener.snapshot.dshVersion = versionA
ProbeTransport.body = "dsh web"
let cleanupsBeforeUnknownListener = ServiceManager.failedLaunchCleanups
var unknownListenerCallbacks: [Bool] = []
unknownListener.startService { success, message in
    unknownListenerCallbacks.append(success)
    expect(success && message == nil,
           "a harness answer with no listener PID was not kept as a success: \(message ?? "nil")")
}
pump(until: { !unknownListenerCallbacks.isEmpty }, seconds: 20)
expect(ServiceManager.failedLaunchCleanups == cleanupsBeforeUnknownListener,
       "a healthy child was terminated because lsof reported no listener PID")
expect(unknownListenerCallbacks.count == 1 && unknownListener.snapshot.phase == .running
       && unknownListener.snapshot.isManaged && unknownListener.snapshot.pid == unknownListener.launchedProcess?.processIdentifier
       && unknownListener.managedRecord?.pid == unknownListener.launchedProcess?.processIdentifier
       && ServiceManager.loadManagedRecord()?.pid == unknownListener.launchedProcess?.processIdentifier,
       "kept child with an unknown listener lost its running phase, management or record PID")
print("PASS a harness answer with an unknown listener PID keeps the running child as managed")

// The port gate could not answer: that is not evidence of anything, so a
// running managed service keeps its phase and record, and a stopped one is
// not promoted. Two misses in a row must be enough to expose the old
// one-miss debounce treating the gate like a refusal.
let exitsBeforeInconclusive = ServiceNotifier.shared.exits
let unsure = fixture()
unsure.gate = .inconclusive
unsure.applyProbe(unsure.probe(port: 3080), port: 3080)
unsure.applyProbe(unsure.probe(port: 3080), port: 3080)
expect(unsure.snapshot.isRunning && unsure.snapshot.isManaged && unsure.managedRecord != nil
       && ServiceNotifier.shared.exits == exitsBeforeInconclusive && unsure.lastUnexpectedExit == nil
       && unsure.authenticatedURL == auth,
       "inconclusive gate was treated as a stopped service")
let closed = ServiceManager()
closed.clearManagedRecord()
closed.gate = .inconclusive
closed.applyProbe(closed.probe(port: 3080), port: 3080)
expect(closed.snapshot.phase == .checking, "inconclusive gate changed a stopped service")
print("PASS inconclusive gate leaves running and stopped services untouched")

// `probe` must only call a port free on an explicit refusal. Everything else
// carries whatever PID lsof knows, so an inconclusive tick can never look
// like a launchable port.
let gateCases: [(ServiceManager.PortGate, Int32?)] = [(.closed, nil), (.open, 4321), (.inconclusive, 4321)]
for (gate, expectedPID) in gateCases {
    let verdict = ServiceManager()
    verdict.clearManagedRecord()
    verdict.gate = gate
    verdict.observedPID = expectedPID
    ProbeTransport.body = nil
    let probe = verdict.probe(port: 3080)
    switch (gate, probe) {
    case (.closed, .unavailable), (.open, .foreign):
        break
    case let (_, .indeterminate(pid)):
        expect(gate == .inconclusive && pid == expectedPID,
               "indeterminate probe lost the gate verdict or its listener PID")
    default:
        expect(false, "gate \(gate) produced \(probe)")
    }
}
print("PASS probe maps closed to unavailable, open to the HTTP path, inconclusive to indeterminate(pid:)")

// The real `lsof` / `ps` helpers run under a deadline: one that hangs must not
// hold the status poll, and with it the menu bar, forever. The fixture
// executables live beside the record; the paths above are put back afterwards.
func fixtureCommand(_ name: String) -> String {
    ServiceManager.dshDirectoryURL.appendingPathComponent(name).path
}
func waitFor(_ message: String, until condition: () -> Bool) {
    let deadline = Date().addingTimeInterval(5)
    while !condition(), Date() < deadline {
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.01))
    }
    expect(condition(), message)
}

// A helper that ignores the polite terminate() must be killed, and must be
// gone by the time the helper gives up. The child writes its PID first, so
// the test can allow a real signal to that process and no other.
ServiceManager.lsofPath = fixtureCommand("lsof-hang")
let hangPIDFile = ServiceManager.dshDirectoryURL.appendingPathComponent("lsof-hang.pid")
try? FileManager.default.removeItem(at: hangPIDFile)
let hung = ServiceManager()
var hungAnswer: Int32?
var hungDone = false
let hungStarted = Date()
DispatchQueue.global(qos: .utility).async {
    hungAnswer = hung.forkedListenerPID(on: 3080)
    hungDone = true
}
waitFor("the hanging lsof child never started", until: { FileManager.default.fileExists(atPath: hangPIDFile.path) })
let hungPID = Int32(try! String(contentsOf: hangPIDFile, encoding: .utf8)
    .trimmingCharacters(in: .whitespacesAndNewlines))!
ProbeLiveness.signalable = [hungPID]
waitFor("a hanging lsof held the listener helper for more than 5 s", until: { hungDone })
let hungElapsed = Date().timeIntervalSince(hungStarted)
expect(hungAnswer == nil && hungElapsed >= 3 && hungElapsed < 5,
       "a hanging lsof was not given up on at its 3 s deadline: \(String(describing: hungAnswer)) after \(hungElapsed)s")
expect(ProbeLiveness.signalled.contains { $0.pid == hungPID && $0.sig == SIGKILL },
       "a hanging lsof that ignored terminate() was not sent SIGKILL")
// SIGKILL is sent inside the deadline; the kernel reaps the child a moment
// later, so liveness is polled rather than sampled once.
waitFor("the hanging lsof child outlived the helper that gave up on it",
        until: { Darwin.kill(hungPID, 0) == -1 && errno == ESRCH })
ProbeLiveness.signalable = []
ServiceManager.lsofPath = "/unused/lsof"
print("PASS a hanging lsof is terminated, then killed, and the listener helper gives up within 5 s")

// A helper that answers is read as before: its first value, or its elapsed
// time, trimmed. One that exits with an error says nothing.
ServiceManager.lsofPath = fixtureCommand("lsof-pad")
let padded = ServiceManager()
expect(padded.forkedListenerPID(on: 3080) == 4321,
       "listener helper did not return lsof output trimmed: \(String(describing: padded.forkedListenerPID(on: 3080)))")
ServiceManager.lsofPath = fixtureCommand("lsof-fail")
expect(padded.forkedListenerPID(on: 3080) == nil,
       "listener helper trusted the output of an lsof that exited with an error")
ServiceManager.psPath = fixtureCommand("ps-fail")
expect(padded.forkedProcessStartDate(pid: ownedPID) == nil,
       "start-time helper trusted the output of a ps that exited with an error")
ServiceManager.psPath = fixtureCommand("ps-pad")
let started = padded.forkedProcessStartDate(pid: ownedPID)
expect(started.map { abs(Date().timeIntervalSince($0) - 62) < 3 } == true,
       "start-time helper did not return ps output trimmed: \(String(describing: started))")
ServiceManager.lsofPath = "/unused/lsof"
ServiceManager.psPath = "/unused/ps"
print("PASS lsof and ps helpers return trimmed output and nil after an error exit")

// An unavailable or indeterminate port is not a verdict on its own. A managed
// service is declared stopped only after the misses have lasted longer than the
// grace period AND the recorded process is no longer alive.
func missPast(_ manager: ServiceManager, _ result: ServiceManager.ProbeResult) {
    manager.applyProbe(result, port: 3080)
    manager.probeMissSince = Date().addingTimeInterval(-7)
    manager.applyProbe(result, port: 3080)
}

let exitsBefore = ServiceNotifier.shared.exits
let held = fixture()
ProbeLiveness.pids = [ownedPID]
for _ in 0..<5 { missPast(held, .indeterminate(pid: ownedPID)) }
for _ in 0..<5 { missPast(held, .unavailable) }
// Held as unreachable (phase `.error`), never as stopped: the record and
// its management stay, and no exit is reported.
expect(held.snapshot.phase == .error && held.snapshot.isManaged && held.managedRecord != nil
       && ServiceNotifier.shared.exits == exitsBefore && held.autoRestartWorkItem == nil,
       "alive managed process was declared stopped while its port was inconclusive")
ProbeTransport.body = "dsh web"
poll(held, expectedHealthy: true)
expect(held.probeMissSince == nil, "healthy probe did not clear the miss timer")
print("PASS alive managed process survives any run of inconclusive probes")

let reused = fixture()
ProbeLiveness.pids = [ownedPID]
reused.observedStart = ownedStart.addingTimeInterval(60)   // same PID, a different process
missPast(reused, .unavailable)
expect(reused.snapshot.phase == .stopped && reused.lastUnexpectedExitPID == ownedPID,
       "reused PID kept a dead managed service marked running")
reused.cancelPendingAutoRestart()

// A record restored from disk has no `Process` object, so liveness rests on
// `ps`. A `ps` that fails or does not answer in time has not said the process
// is gone: the service is held as unreachable, never reported stopped.
let psSilent = fixture()
psSilent.launchedProcess = nil   // restored from disk
ProbeLiveness.pids = [ownedPID]
let exitsAtPsSilence = ServiceNotifier.shared.exits
ServiceManager.psPath = fixtureCommand("ps-fail")
psSilent.livenessViaPs = true
missPast(psSilent, .unavailable)
ServiceManager.psPath = "/unused/ps"
expect(psSilent.snapshot.phase == .error && psSilent.snapshot.message == L(.serviceUnreachable, ["port": "3080"])
       && psSilent.managedRecord?.pid == ownedPID && psSilent.snapshot.isManaged
       && ServiceNotifier.shared.exits == exitsAtPsSilence && psSilent.autoRestartWorkItem == nil,
       "a failed ps was taken as proof that the managed process is gone: \(psSilent.snapshot.phase)")
print("PASS a ps failure past the grace period holds the service as unreachable")

let gone = fixture()
ProbeLiveness.pids = []
let exitsAtStart = ServiceNotifier.shared.exits
gone.applyProbe(.unavailable, port: 3080)
expect(gone.snapshot.isRunning, "first miss declared the service stopped")
gone.probeMissSince = Date().addingTimeInterval(-5.5)
gone.applyProbe(.unavailable, port: 3080)
expect(gone.snapshot.isRunning, "service declared stopped before the grace period")
gone.probeMissSince = Date().addingTimeInterval(-6.5)
gone.applyProbe(.unavailable, port: 3080)
expect(gone.snapshot.phase == .stopped && gone.managedRecord == nil
       && gone.lastUnexpectedExitPID == ownedPID && ServiceNotifier.shared.exits == exitsAtStart + 1
       && gone.autoRestartWorkItem != nil, "real exit was not reported once with recovery")
gone.cancelPendingAutoRestart()
print("PASS real exit is reported once after the grace period and starts recovery")

// The liveness cross-check belongs to the port we manage. The process may
// still be alive while the port being probed is another one, and that miss
// must be answered from the grace period alone.
let otherPort = fixture()
ProbeLiveness.pids = [ownedPID]
otherPort.applyProbe(.unavailable, port: 3080)
otherPort.probeMissSince = Date().addingTimeInterval(-7)
otherPort.applyProbe(.unavailable, port: 3081)
expect(otherPort.snapshot.phase == .stopped && otherPort.lastUnexpectedExitPID == nil
       && otherPort.autoRestartWorkItem == nil && otherPort.managedRecord?.pid == ownedPID,
       "a miss on an unmanaged port was excused by the managed process, or blamed on it")
otherPort.cancelPendingAutoRestart()
ProbeLiveness.pids = []
print("PASS liveness only excuses a miss on the managed port")

// Our own child has exited but still holds its PID (not yet reaped): `kill`
// succeeds and the start time would still match, yet the `Process` we launched
// says it is gone. That must count as dead.
let exited = fixture()
exited.launchedProcess = Process() // Never run: PID 0 stands in for the launched child.
let exitedPID = exited.launchedProcess!.processIdentifier
exited.saveManagedRecord(.init(pid: exitedPID, port: 3080, startedAt: ownedStart, executablePath: "/fake/dsh"))
exited.snapshot.pid = exitedPID
ProbeLiveness.pids = [exitedPID]
missPast(exited, .unavailable)
expect(exited.snapshot.phase == .stopped && exited.lastUnexpectedExitPID == exitedPID,
       "an exited child that still holds its PID was kept marked running")
exited.cancelPendingAutoRestart()
ProbeLiveness.pids = []
print("PASS an exited child is not kept alive by its PID or start time alone")

// Past the grace period a miss is still not proof of a crash. The service is
// declared stopped only when the loss is confirmed: the recorded process is
// gone, or the port now belongs to a listener with another PID. A process
// that is alive but not answering is reported as unreachable instead, and
// keeps its record.
func unreachablePast(_ manager: ServiceManager, _ result: ServiceManager.ProbeResult,
                     alive: Bool, what: String) {
    manager.applyProbe(result, port: 3080)
    manager.probeMissSince = Date().addingTimeInterval(-7)
    manager.applyProbe(result, port: 3080)
    expect(manager.snapshot.phase == .error && manager.snapshot.isManaged
           && manager.managedRecord?.pid == ownedPID && manager.snapshot.pid == ownedPID
           && manager.snapshot.message == L(.serviceUnreachable, ["port": "3080"]),
           "\(what): \(manager.snapshot.phase), record \(String(describing: manager.managedRecord?.pid)), message \(String(describing: manager.snapshot.message))")
    expect(manager.probeMissSince.map { abs(Date().timeIntervalSince($0)) < 2 } == true,
           "\(what) did not restart the miss clock")
    expect(manager.autoRestartWorkItem == nil, "\(what) scheduled recovery for a live process")
}

let silent = fixture()
ProbeLiveness.pids = [ownedPID]
let exitsBeforeSilent = ServiceNotifier.shared.exits
unreachablePast(silent, .unavailable, alive: true, what: "an unavailable port with the process alive")
expect(ServiceNotifier.shared.exits == exitsBeforeSilent, "an unreachable service was reported as a crash")
print("PASS an unavailable port past the grace period keeps an alive managed service as unreachable")

let vanished = fixture()
ProbeLiveness.pids = []
let exitsAtVanish = ServiceNotifier.shared.exits
missPast(vanished, .unavailable)
expect(vanished.snapshot.phase == .stopped && vanished.managedRecord == nil
       && !vanished.snapshot.isManaged && vanished.lastUnexpectedExitPID == ownedPID
       && ServiceNotifier.shared.exits == exitsAtVanish + 1 && vanished.autoRestartWorkItem != nil,
       "an unavailable port with the process gone was not reported as stopped")
vanished.cancelPendingAutoRestart()
print("PASS an unavailable port past the grace period with the process gone reports stopped")

let silentGate = fixture()
ProbeLiveness.pids = [ownedPID]
silentGate.observedPID = nil
unreachablePast(silentGate, .indeterminate(pid: nil), alive: true,
                what: "an inconclusive gate with the process alive")
print("PASS an inconclusive gate past the grace period keeps an alive managed service as unreachable")

let taken = fixture()
ProbeLiveness.pids = [ownedPID]
taken.observedPID = 9999
let exitsAtTake = ServiceNotifier.shared.exits
// Misses run past the grace period while the port is answering to another
// process: the port is someone else's now, whatever our process is doing.
taken.applyProbe(.unavailable, port: 3080)
taken.probeMissSince = Date().addingTimeInterval(-7)
taken.applyProbe(.unavailable, port: 3080)
expect(taken.snapshot.phase == .portConflict && taken.managedRecord == nil
       && !taken.snapshot.isManaged && taken.snapshot.message == L(.portUsedByPID, ["port": "3080", "pid": "9999"])
       && taken.snapshot.pid == 9999 && ServiceNotifier.shared.exits == exitsAtTake && taken.autoRestartWorkItem == nil,
       "a listener with another PID was not reported as a port conflict: \(taken.snapshot.phase)")
print("PASS a listener with another PID past the grace period reports a port conflict")
ProbeLiveness.pids = []

// An unreachable service is still ours to stop: the process is alive, so
// quitting must still stop it rather than leave it running.
let quitUnreachable = fixture()
ProbeLiveness.pids = [ownedPID]
let unreachableChild = UnreachableChildProcess(pid: ownedPID)
quitUnreachable.launchedProcess = unreachableChild
quitUnreachable.applyProbe(.unavailable, port: 3080)
quitUnreachable.probeMissSince = Date().addingTimeInterval(-7)
quitUnreachable.applyProbe(.unavailable, port: 3080)
expect(quitUnreachable.snapshot.phase == .error, "unreachable phase was not set")
var quitAnswers: [(Bool, String?)] = []
quitUnreachable.stopServiceForQuit { quitAnswers.append(($0, $1)) }
pump(until: { !quitAnswers.isEmpty })
expect(quitUnreachable.stopCount == 1, "Quit and Stop left an unreachable managed process running")
// The stop script only kills a listener. An unreachable process is none, so
// it survives the script; the stop must then end it by identity, and nothing
// of it may be left to manage once the stop reports success.
// The stand-in child ends through `terminate()`, which is the identity-based
// path the production code takes for a process it launched.
expect(unreachableChild.stopped == 1 && !unreachableChild.isRunning,
       "Quit and Stop reported success while the unreachable process was still alive")
expect(quitUnreachable.snapshot.phase == .stopped && !quitUnreachable.snapshot.isManaged
       && quitUnreachable.managedRecord == nil && quitUnreachable.launchedProcess == nil,
       "Quit and Stop left an unreachable service still managed: \(quitUnreachable.snapshot.phase)")
quitUnreachable.cancelPendingAutoRestart()
print("PASS quitting stops an unreachable managed service by identity when it is not listening")

// A Start on a service we still hold (unreachable, in the error phase) must
// not launch a second `dsh web` beside the live one: it takes the restart
// path, which stops the old process first.
let retryStart = fixture()
ProbeLiveness.pids = [ownedPID]
let retryChild = UnreachableChildProcess(pid: ownedPID)
retryStart.launchedProcess = retryChild
retryStart.applyProbe(.unavailable, port: 3080)
retryStart.probeMissSince = Date().addingTimeInterval(-7)
retryStart.applyProbe(.unavailable, port: 3080)
expect(retryStart.snapshot.phase == .error, "unreachable phase was not set")
retryStart.listening = false
retryStart.stopResult = .none
retryStart.inertLaunchSucceeds = true
retryStart.launchChildRunning = false
var retryAnswers: [(Bool, String?)] = []
retryStart.startService { retryAnswers.append(($0, $1)) }
pump(until: { !retryAnswers.isEmpty }, seconds: 20)
expect(retryStart.stopCount == 1, "Retry Start launched without stopping the live unreachable process")
expect(retryChild.stopped == 1, "Retry Start left the live unreachable process running: \(retryAnswers)")
expect(retryStart.launchCount == 1 && retryAnswers.first?.0 == true,
       "Retry Start did not relaunch after the stop: \(retryAnswers)")
ProbeLiveness.pids = []
print("PASS Retry Start on an unreachable service stops the live process before launching")

// `applyProbe` runs on the main queue. The listener lookup forks `lsof`, which
// may hang for the helper deadline, so it must never run there: the poll
// resolves the listener on its own queue and hands the answer over.
let offMain = fixture()
ProbeLiveness.pids = [ownedPID]
offMain.probeMissSince = Date().addingTimeInterval(-7)
ServiceManager.lsofPath = fixtureCommand("lsof-pad")
offMain.listening = false   // the gate refuses: `.unavailable`
ServiceManager.mainThreadLookups = 0
var polled = false
offMain.checkStatus { _ in polled = true }
pump(until: { polled })
expect(ServiceManager.mainThreadLookups == 0,
       "the poll looked up the listener PID on the main thread \(ServiceManager.mainThreadLookups) time(s)")
expect(offMain.snapshot.phase == .error && offMain.managedRecord?.pid == ownedPID,
       "an unavailable managed service was not held as unreachable through the poll: \(offMain.snapshot.phase)")
ServiceManager.lsofPath = "/unused/lsof"
print("PASS the poll resolves the listener PID off the main thread")

// The real unreachable situation: nobody listens on the port, so the off-main
// lookup answers nothing. The poll has already looked, and no later step of
// it may fork `lsof` on the main thread to look again.
let offMainNoListener = fixture()
offMainNoListener.observedPID = nil
ProbeLiveness.pids = [ownedPID]
offMainNoListener.probeMissSince = Date().addingTimeInterval(-7)
offMainNoListener.listening = false   // the gate refuses: `.unavailable`
ServiceManager.mainThreadLookups = 0
var polledNoListener = false
offMainNoListener.checkStatus { _ in polledNoListener = true }
pump(until: { polledNoListener })
expect(ServiceManager.mainThreadLookups == 0,
       "with no listener on the port, the poll looked the listener PID up on the main thread \(ServiceManager.mainThreadLookups) time(s)")
expect(offMainNoListener.snapshot.phase == .error && offMainNoListener.managedRecord?.pid == ownedPID,
       "an unavailable managed service with no listener was not held as unreachable: \(offMainNoListener.snapshot.phase)")
print("PASS with no listener on the port, the poll still never looks it up on the main thread")

// A record restored from disk is checked through `ps`, which can hang for the
// helper deadline. The poll must make that check on its own queue, never on
// the main one, for as long as the service is held past the grace period.
let offMainRestored = fixture()
offMainRestored.observedPID = nil
offMainRestored.launchedProcess = nil   // restored from disk
ProbeLiveness.pids = [ownedPID]
offMainRestored.probeMissSince = Date().addingTimeInterval(-7)
offMainRestored.listening = false   // the gate refuses: `.unavailable`
ServiceManager.mainThreadLiveness = 0
var polledRestored = false
offMainRestored.checkStatus { _ in polledRestored = true }
pump(until: { polledRestored })
expect(ServiceManager.mainThreadLiveness == 0,
       "with a record restored from disk, the poll checked liveness on the main thread \(ServiceManager.mainThreadLiveness) time(s)")
expect(offMainRestored.snapshot.phase == .error && offMainRestored.managedRecord?.pid == ownedPID,
       "an unavailable managed service restored from disk was not held as unreachable: \(offMainRestored.snapshot.phase)")
print("PASS with a record restored from disk, the poll checks liveness off the main thread")

// An inconclusive gate carries its own listener answer, so the poll only
// looked nothing up; the state of the recorded process was then read on the
// main thread, forking `ps` there on every check past the grace period.
let offMainInconclusive = fixture()
offMainInconclusive.observedPID = nil
offMainInconclusive.launchedProcess = nil   // restored from disk
ProbeLiveness.pids = [ownedPID]
offMainInconclusive.probeMissSince = Date().addingTimeInterval(-7)
offMainInconclusive.gate = .inconclusive
ServiceManager.mainThreadLiveness = 0
var polledInconclusive = false
offMainInconclusive.checkStatus { _ in polledInconclusive = true }
pump(until: { polledInconclusive })
expect(ServiceManager.mainThreadLiveness == 0,
       "after an inconclusive gate, the poll checked liveness on the main thread \(ServiceManager.mainThreadLiveness) time(s)")
expect(offMainInconclusive.snapshot.phase == .error && offMainInconclusive.managedRecord?.pid == ownedPID,
       "an inconclusive managed poll did not hold the service as unreachable: \(offMainInconclusive.snapshot.phase)")
print("PASS after an inconclusive gate, the poll checks liveness off the main thread")

// The poll reads its answers on a background queue and applies them on the
// main one, so a relaunch can replace the record in between. The answers
// were computed for the old record: applied to the new one, a stale "gone"
// would clear the new record and report a crash that did not happen.
let relaunched = fixture()
relaunched.launchedProcess = nil   // a record restored from disk: liveness via `ps`
ProbeLiveness.pids = [ownedPID]   // the PID resolves, so the answer rests on `ps`
relaunched.observedPID = nil
relaunched.probeMissSince = Date().addingTimeInterval(-7)
relaunched.listening = false   // the gate refuses: `.unavailable`
relaunched.livenessViaPs = true
ServiceManager.psPath = fixtureCommand("ps-slow")   // answers after 1.5 s: gone
let exitsAtRelaunch = ServiceNotifier.shared.exits
var pollRelaunched = false
relaunched.checkStatus { _ in pollRelaunched = true }
RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.6))
// The relaunch finishes while the poll is still waiting for `ps`.
let newRecord = ServiceManager.ManagedServiceRecord(pid: 4321, port: 3080,
    startedAt: ownedStart.addingTimeInterval(60), executablePath: "/fake/dsh")
relaunched.saveManagedRecord(newRecord)
relaunched.updateSnapshot { $0.pid = 4321; $0.startedAt = newRecord.startedAt }
pump(until: { pollRelaunched }, seconds: 8)
expect(relaunched.managedRecord?.pid == 4321 && relaunched.snapshot.isManaged && relaunched.snapshot.phase == .running
       && relaunched.snapshot.pid == 4321,
       "a stale poll answer was applied to a relaunched process: \(relaunched.snapshot.phase) isManaged=\(relaunched.snapshot.isManaged) record=\(String(describing: relaunched.managedRecord?.pid))")
expect(ServiceNotifier.shared.exits == exitsAtRelaunch && relaunched.autoRestartWorkItem == nil && relaunched.stopCount == 0,
       "a stale poll answer reported a crash of the relaunched process")
ServiceManager.psPath = "/unused/ps"
print("PASS a poll answer computed for an older record is not applied to a relaunched process")

// A Start or Restart that waits on a port gate which cannot answer must not
// leave the app in a busy phase: the poll applies no probe while busy, so
// Start/Stop/Restart would all refuse with opInProgress and the idle actions
// (quit, update relaunch) would never run. Recovery would be relaunch only.
let gatePID: Int32 = 2468
func refuseBusyGate(_ manager: ServiceManager, what: String, recordPID: Int32?,
                    expected: String = "portCouldNotConfirmFree", previousPhase: ServicePhase? = nil) {
    var done = false
    var idleRan = false
    manager.performWhenLifecycleIdle { idleRan = true }
    let before = manager.snapshot
    let authBefore = manager.authenticatedURL
    let answer: (Bool, String?) -> Void = { success, message in
        expect(!success && message == expected,
               "\(what) on an inconclusive gate misreported the refusal: \(String(describing: message))")
        done = true
    }
    if before.isRunning { manager.restartService(completion: answer) }
    else { manager.startService(completion: answer) }
    pump(until: { done })
    expect(!manager.snapshot.phase.isBusy, "\(what) on an inconclusive gate stranded a busy phase")
    pump(until: { idleRan })
    expect(idleRan, "\(what) on an inconclusive gate never drained the idle actions")
    // A refusal where nothing was stopped changes nothing but the message:
    // phase, identity, the persisted record and the authenticated URL are as
    // they were before. A Start from the initial "checking" phase is reported
    // as stopped, which is the same state seen by a person. A running service
    // goes through a restart, whose own stop succeeded before the gate
    // refused: it is stopped, and its record and URL are gone.
    var untouched = before
    if let previousPhase { untouched.phase = previousPhase }
    // Only a restart whose own stop succeeded leaves the service stopped.
    let wasStopped = expected == "restartStoppedCouldNotConfirmFree"
    if wasStopped {
        untouched.phase = .stopped
        untouched.pid = nil
        untouched.startedAt = nil
        untouched.isManaged = false
        untouched.runningDshVersion = nil
    }
    untouched.message = manager.snapshot.message
    expect(manager.snapshot == untouched && manager.managedRecord?.pid == (wasStopped ? nil : recordPID),
           "\(what) on an inconclusive gate overwrote the previous state: \(manager.snapshot)")
    // A refusal after a stop leaves nothing that a later poll could read as a
    // process we launched, or it would report a false "stopped unexpectedly".
    if wasStopped {
        expect(manager.managedRecord == nil,
               "\(what) on an inconclusive gate kept a dead record")
        expect(manager.authenticatedURL == nil,
               "\(what) kept the authenticated URL of a service it stopped")
    } else {
        expect(manager.authenticatedURL == authBefore,
               "\(what) on an inconclusive gate lost the authenticated URL")
    }
    expect(manager.launchCount == 0 && manager.stopCount == (before.isRunning ? 1 : 0),
           "\(what) on an inconclusive gate touched a process")
}
// 1. Start from stopped. 2. Start from "checking" or "error": the phase a
// refused Start overwrote is put back, and nothing else changes.
for previous in [ServicePhase.stopped, .checking, .error] {
    let blocked = ServiceManager()
    blocked.clearManagedRecord()   // nothing is running
    blocked.snapshot.phase = previous
    blocked.snapshot.message = nil
    blocked.listening = false
    blocked.gate = .inconclusive
    blocked.observedPID = gatePID
    ProbeTransport.body = nil
    refuseBusyGate(blocked, what: "Start (from \(previous))", recordPID: nil, previousPhase: previous)
}
// 3. Restart when the stop failed and the follow-up probe is inconclusive.
// 4. Restart when the stop was refused as foreign. In both the stop did not
// happen, so the previous state is restored and only the message changes.
for stopResult: ServiceManager.StopResult in [.failed("synthetic stop failure"), .foreign] {
    let blocked = fixture()
    blocked.listening = false
    blocked.gate = .inconclusive
    blocked.observedPID = gatePID
    blocked.stopResult = stopResult
    ProbeTransport.body = nil
    refuseBusyGate(blocked, what: "Restart (\(stopResult))", recordPID: ownedPID)
}
// 5. Restart after the old service stopped and the gate cannot confirm the
// port is free. The stop was ours and succeeded, so the service is stopped:
// the record goes, nothing is launched and the message says the service was
// not started again.
let stoppedBlocked = fixture()
stoppedBlocked.listening = false
stoppedBlocked.gate = .inconclusive
stoppedBlocked.observedPID = gatePID
stoppedBlocked.stopResult = .none
var stoppedAnswered = false
var stoppedIdleRan = false
stoppedBlocked.performWhenLifecycleIdle { stoppedIdleRan = true }
stoppedBlocked.restartService { success, message in
    expect(!success && message == "restartStoppedCouldNotConfirmFree",
           "restart after a successful stop on an inconclusive gate misreported the outcome")
    stoppedAnswered = true
}
pump(until: { stoppedAnswered })
pump(until: { stoppedIdleRan })
expect(!stoppedBlocked.snapshot.phase.isBusy && stoppedBlocked.snapshot.phase == .stopped
       && !stoppedBlocked.snapshot.isManaged && stoppedBlocked.snapshot.pid == nil
       && stoppedBlocked.managedRecord == nil && stoppedBlocked.authenticatedURL == nil
       && stoppedBlocked.launchCount == 0 && stoppedBlocked.stopCount == 1 && stoppedIdleRan,
       "restart after a successful stop on an inconclusive gate launched or kept a dead record")
ProbeTransport.body = nil
// 6. Restart of an external service: the external stop succeeded, but the gate
// cannot confirm the port is free. Nothing is launched and no busy phase remains.
let externalBlocked = fixture()
// A record with the external PID can exist without management. It must not
// outlive the refused restart.
externalBlocked.saveManagedRecord(.init(pid: gatePID, port: 3080, startedAt: ownedStart,
                                        executablePath: "/fake/dsh"))
externalBlocked.snapshot.isManaged = false
externalBlocked.snapshot.runningDshVersion = nil
externalBlocked.snapshot.pid = gatePID   // the external service this restart names
externalBlocked.listening = false
externalBlocked.gate = .inconclusive
externalBlocked.observedPID = gatePID
externalBlocked.authenticatedURL = URL(string: "http://127.0.0.1:3080/?token=external-test-only")!
var externalAnswered = false
var externalIdleRan = false
externalBlocked.performWhenLifecycleIdle { externalIdleRan = true }
externalBlocked.restartUnmanagedService(pid: gatePID) { success, message in
    expect(!success && message == "restartStoppedCouldNotConfirmFree",
           "external restart on an inconclusive gate misreported the outcome")
    externalAnswered = true
}
pump(until: { externalAnswered })
pump(until: { externalIdleRan })
expect(!externalBlocked.snapshot.phase.isBusy && externalBlocked.snapshot.phase == .stopped
       && !externalBlocked.snapshot.isManaged && externalBlocked.snapshot.pid == nil
       && externalBlocked.managedRecord == nil
       && externalBlocked.authenticatedURL == nil
       && externalBlocked.launchCount == 0 && externalBlocked.stopCount == 1 && externalIdleRan,
       "external restart on an inconclusive gate stranded a busy phase or launched")
ProbeTransport.body = nil
// 7. Restart whose stop succeeded and whose launch gate cannot answer. The
// launch ends the busy phase itself; the authenticated URL belongs to the
// process that was stopped and is not restored.
let launchBlocked = fixture()
ServiceManager.failedLaunchCleanups = 0   // an earlier case leaves its own teardown counted
launchBlocked.stopResult = .none
launchBlocked.inertLaunchSucceeds = true
launchBlocked.gateQueue = [.closed, .inconclusive]
var launchAnswered = false
var launchIdleRan = false
launchBlocked.performWhenLifecycleIdle { launchIdleRan = true }
launchBlocked.restartService { success, message in
    expect(!success && message == "restartStoppedCouldNotConfirmFree", "restart on an inconclusive launch gate misreported the outcome")
    launchAnswered = true
}
pump(until: { launchAnswered })
pump(until: { launchIdleRan })
expect(!launchBlocked.snapshot.phase.isBusy && launchBlocked.snapshot.phase == .stopped
       && launchBlocked.launchCount == 0 && launchBlocked.managedRecord == nil
       && launchBlocked.authenticatedURL == nil && launchIdleRan,
       "restart on an inconclusive launch gate stranded a busy phase or kept the old identity")
expect(ServiceManager.failedLaunchCleanups == 0,
       "restart on an inconclusive launch gate spawned a process")
ServiceManager.failedLaunchCleanups = 0
ProbeTransport.body = nil
// 8. The launch gate after an external stop. A record with the killed PID can
// exist without management, and it must not survive the refusal: the next
// conclusive poll would read it as a process we launched that exited.
let externalLaunchBlocked = fixture()
externalLaunchBlocked.snapshot.isManaged = false
externalLaunchBlocked.snapshot.runningDshVersion = nil
externalLaunchBlocked.snapshot.pid = gatePID   // the external service this restart names
externalLaunchBlocked.saveManagedRecord(.init(pid: gatePID, port: 3080, startedAt: ownedStart,
                                              executablePath: "/fake/dsh"))
externalLaunchBlocked.listening = false
externalLaunchBlocked.gateQueue = [.closed, .inconclusive]
var externalLaunchAnswered = false
var externalLaunchIdleRan = false
externalLaunchBlocked.performWhenLifecycleIdle { externalLaunchIdleRan = true }
externalLaunchBlocked.restartUnmanagedService(pid: gatePID) { success, message in
    expect(!success && message == "restartStoppedCouldNotConfirmFree",
           "external restart on an inconclusive launch gate misreported the outcome")
    externalLaunchAnswered = true
}
pump(until: { externalLaunchAnswered })
pump(until: { externalLaunchIdleRan })
expect(!externalLaunchBlocked.snapshot.phase.isBusy && externalLaunchBlocked.snapshot.phase == .stopped
       && externalLaunchBlocked.launchCount == 0 && externalLaunchBlocked.managedRecord == nil
       && externalLaunchBlocked.authenticatedURL == nil && externalLaunchIdleRan,
       "external restart on an inconclusive launch gate kept a dead record or stranded a busy phase")
expect(ServiceManager.failedLaunchCleanups == 0,
       "external restart on an inconclusive launch gate spawned a process")
ServiceManager.failedLaunchCleanups = 0
ProbeTransport.body = nil
// The poll after the refusal finds nothing listening and must report a plain
// stop, not the exit of a process DSH Bar never launched.
externalLaunchBlocked.gateQueue = []
externalLaunchBlocked.gate = .closed
externalLaunchBlocked.intentionalStopInFlight = false
externalLaunchBlocked.applyProbe(.unavailable, port: 3080)
expect(externalLaunchBlocked.lastUnexpectedExit == nil && externalLaunchBlocked.autoRestartWorkItem == nil,
       "a refused external restart left a record the next poll read as a crash")
print("PASS Start and Restart on an inconclusive gate leave no busy phase and touch nothing")

// An automatic recovery reaches the same launch gate. When it cannot answer,
// the phase must leave `.starting` as well: the recovery item only runs while
// nothing is busy, so a stranded phase would also end automatic recovery.
let recoveryBlocked = fixture()
ProbeLiveness.pids = []   // the managed process has really exited
recoveryBlocked.applyProbe(.unavailable, port: 3080)
recoveryBlocked.probeMissSince = Date().addingTimeInterval(-6.5)
recoveryBlocked.listening = false
recoveryBlocked.gate = .inconclusive
ProbeTransport.body = nil
recoveryBlocked.applyProbe(.unavailable, port: 3080)
expect(recoveryBlocked.snapshot.phase == .stopped && recoveryBlocked.autoRestartWorkItem != nil,
       "real exit did not reach the recovery item")
// The first attempt waits one second (the shortest backoff), then the launch
// gate refuses it and schedules the next attempt.
pump(until: { recoveryBlocked.autoRestartAttempts.count >= 2 }, seconds: 8)
expect(!recoveryBlocked.snapshot.phase.isBusy && recoveryBlocked.launchCount == 0
       && recoveryBlocked.lastUnexpectedExitPID != nil && recoveryBlocked.autoRestartWorkItem != nil,
       "automatic recovery stayed busy on an inconclusive gate, launched, or lost the crash recovery")
recoveryBlocked.cancelPendingAutoRestart()
print("PASS automatic recovery on an inconclusive gate leaves no busy phase and retries")

// A restart onto a different port first proves the new port free. When that
// check cannot answer, the restart is refused and the running service is left
// alone; it is not reported as "already in use".
for managed in [true, false] {
    let moved = fixture()
    if !managed {
        moved.clearManagedRecord()
        moved.authenticatedURL = nil
        moved.snapshot.isManaged = false
        moved.snapshot.runningDshVersion = nil
    }
    let stateBeforeMove = moved.snapshot
    SettingsManager.shared.port = 3081 // The destination's check cannot answer.
    moved.gateQueue = [.inconclusive, .closed]
    var movedAnswered = false
    if managed {
        moved.restartService { success, message in
            expect(!success && message == "portCouldNotConfirmFree",
                   "a managed restart onto an unconfirmed port misreported the refusal: \(String(describing: message))")
            movedAnswered = true
        }
    } else {
        moved.restartUnmanagedService(pid: ownedPID) { success, message in
            expect(!success && message == "portCouldNotConfirmFree",
                   "an external restart onto an unconfirmed port misreported the refusal: \(String(describing: message))")
            movedAnswered = true
        }
    }
    pump(until: { movedAnswered })
    // The refusal sets a message; every other field is as it was.
    var refused = stateBeforeMove
    refused.message = moved.snapshot.message
    expect(moved.snapshot == refused && moved.snapshot.message == "portCouldNotConfirmFree"
           && moved.stopCount == 0 && moved.launchCount == 0
           && !moved.intentionalStopInFlight,
           "a restart onto an unconfirmed port touched the running service")
    SettingsManager.shared.port = 3080
}
print("PASS a restart onto a port that cannot be confirmed free is refused and leaves the service alone")

// A service that is already stopped and idle has nothing left to say: the
// snapshot already holds every value the stopped path writes. The poll still
// meets an unavailable port every two seconds, and each of those misses used
// to publish the same snapshot again and wake every observer. The callback
// `addStatusObserver` makes on registration is the baseline, and the only one
// this observer may ever receive.
let idle = ServiceManager()
idle.snapshot = .init(phase: .stopped, port: 3080, pid: nil, startedAt: nil,
                      dshPath: nil, dshVersion: nil, message: nil, isManaged: false)
var idlePublishes = 0
_ = idle.addStatusObserver { _ in idlePublishes += 1 }
for _ in 0..<3 {
    idle.applyProbe(.unavailable, port: 3080)
}
expect(idlePublishes == 1,
       "a stopped idle service republished its snapshot to every observer: \(idlePublishes) callbacks")
expect(idle.snapshot.phase == .stopped && idle.snapshot.pid == nil
       && idle.snapshot.startedAt == nil && idle.snapshot.message == nil
       && !idle.snapshot.isManaged && idle.snapshot.port == 3080
       && idle.probeMissSince == nil && idle.lastUnexpectedExit == nil
       && idle.autoRestartWorkItem == nil,
       "a stopped idle service drifted, or was read as a crash, while it published nothing")
print("PASS a stopped idle service publishes nothing when its port keeps answering unavailable")

// Idle is judged on what the stopped path writes, the configured port
// included: a stopped snapshot that still names another port has something to
// say, and says it once.
SettingsManager.shared.port = 3081
idle.applyProbe(.unavailable, port: 3080)
expect(idlePublishes == 2 && idle.snapshot.port == 3081,
       "a stopped snapshot naming another port was left unpublished: \(idlePublishes) callbacks")
SettingsManager.shared.port = 3080
idle.applyProbe(.unavailable, port: 3080)
expect(idlePublishes == 3 && idle.snapshot.port == 3080,
       "a stopped snapshot was not brought back to the configured port: \(idlePublishes) callbacks")
idle.applyProbe(.unavailable, port: 3080)
expect(idlePublishes == 3,
       "a stopped idle service republished after its port was corrected: \(idlePublishes) callbacks")

// The other side of the same condition: a service that is not idle still
// publishes. A running managed service whose recorded process is gone, and
// whose port keeps answering unavailable past the grace period, is published
// as stopped and then as the unexpected exit it is.
let busy = fixture()
ProbeLiveness.pids = []   // the recorded process has really exited
var busyPublishes = 0
_ = busy.addStatusObserver { _ in busyPublishes += 1 }
busy.applyProbe(.unavailable, port: 3080)
expect(busyPublishes == 1, "a first miss inside the grace period published a status change")
busy.probeMissSince = Date().addingTimeInterval(-7)
busy.applyProbe(.unavailable, port: 3080)
expect(busy.snapshot.phase == .stopped && busyPublishes == 3,
       "a confirmed loss of a running service stopped publishing: \(busyPublishes) callbacks")
busy.cancelPendingAutoRestart()
print("PASS a running service that is confirmed lost still publishes stopped and its exit")

// Only the publish is conditional. A stopped snapshot can still carry the
// record and the authenticated URL of a service that was ours: the unanswered
// probe drops both and reports the exit exactly as before, and the next miss
// publishes the cleared crash message before the service goes quiet.
let stale = fixture()
stale.snapshot = .init(phase: .stopped, port: 3080, pid: nil, startedAt: nil,
                       dshPath: nil, dshVersion: nil, message: nil, isManaged: false)
ProbeLiveness.pids = []
let exitsAtStale = ServiceNotifier.shared.exits
var stalePublishes = 0
_ = stale.addStatusObserver { _ in stalePublishes += 1 }
stale.applyProbe(.unavailable, port: 3080)
expect(stalePublishes == 2 && stale.lastUnexpectedExitPID == ownedPID
       && ServiceNotifier.shared.exits == exitsAtStale + 1 && stale.autoRestartWorkItem != nil,
       "a stopped service that still had our record did not report the exit: \(stalePublishes) callbacks")
cleared(stale)
stale.applyProbe(.unavailable, port: 3080)
expect(stalePublishes == 3 && stale.snapshot.message == nil
       && stale.lastUnexpectedExitPID == ownedPID
       && ServiceNotifier.shared.exits == exitsAtStale + 1,
       "the miss after an exit report did not publish the cleared message: \(stalePublishes) callbacks")
stale.applyProbe(.unavailable, port: 3080)
expect(stalePublishes == 3,
       "a stopped idle service published again once its message was cleared: \(stalePublishes) callbacks")
stale.cancelPendingAutoRestart()
ProbeLiveness.pids = []
print("PASS a stopped service that still held our record is cleared and reported as before")
'''
program = (header + "enum Key: String { case " + ", ".join(keys) + " }\n"
           # `L` still answers the bare key, so every existing case is unchanged;
           # the recorder only lets a case assert which interpolation values a
           # message was built with. The lock keeps it safe from worker queues.
           + "enum LRecorder {\n"
             "    static let lock = NSLock()\n"
             "    static var calls: [(key: String, values: [String: String])] = []\n"
             "    static func reset() { lock.lock(); calls = []; lock.unlock() }\n"
             "    static func record(_ key: String, _ values: [String: String]) {\n"
             "        lock.lock(); calls.append((key, values)); lock.unlock()\n"
             "    }\n"
             "}\n"
             "func L(_ key: Key, _ values: [String: String] = [:]) -> String {\n"
             "    LRecorder.record(key.rawValue, values)\n"
             "    return key.rawValue\n"
             "}\n"
           + models + transport + constants + "\n" + members + "\n}\n"
           + extract("private final class HTTPProbeBox", "") + checks)
# Ignore inherited shared build caches: all products stay in this unique temp root.
with tempfile.TemporaryDirectory(prefix="dsh-service-identity-", dir="/tmp") as temporary:
    root = Path(temporary).resolve()
    assert root.parent == Path("/tmp").resolve() and root.name.startswith("dsh-service-identity-")
    assert REPO not in root.parents, "test cache must stay outside the checkout/build"
    main = root / "main.swift"
    main.write_text(program)
    binary = root / "identity-check"
    subprocess.run(["swiftc", "-Onone", "-module-cache-path", str(root / "modules"),
                    str(main), "-o", str(binary)], check=True, timeout=120)
    state = root / "state"
    state.mkdir()
    # Executables for the real lsof/ps helpers. The hanging one ignores the
    # SIGTERM that `terminate()` sends, so only SIGKILL ends it. It also stops
    # once orphaned, so a run that fails before the kill leaves nothing behind.
    hang = state / "lsof-hang"
    hang.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + " -c "
                    + shlex.quote("import os, signal, sys, time\n"
                                  "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                                  "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
                                  "while os.getppid() != 1:\n"
                                  "    time.sleep(0.5)") + " "
                    + shlex.quote(str(state / "lsof-hang.pid")) + "\n")
    (state / "lsof-pad").write_text("#!/bin/sh\nprintf '  4321 \\n\\n'\n")
    (state / "lsof-fail").write_text("#!/bin/sh\nprintf '4321\\n'\nexit 3\n")
    (state / "ps-fail").write_text("#!/bin/sh\nprintf '01:02\\n'\nexit 3\n")
    (state / "ps-pad").write_text("#!/bin/sh\nprintf '  01:02  \\n'\n")
    # Answers the start time of a long-gone process, slowly: the poll that
    # asked is still in flight while the record changes underneath it.
    (state / "ps-slow").write_text("#!/bin/sh\nsleep 1.5\nprintf '  01:02  \\n'\n")
    for script in ("lsof-hang", "lsof-pad", "lsof-fail", "ps-fail", "ps-pad", "ps-slow"):
        (state / script).chmod(0o700)
    subprocess.run([str(binary), str(state)], check=True, timeout=60)
    # Re-verify the exact cleanup target before TemporaryDirectory removes it.
    assert root.resolve() == Path(temporary).resolve() and root.parent == Path("/tmp").resolve()
assert not root.exists(), "temporary test cache was not cleaned up"
print("PASS isolated temporary cache cleaned up")
