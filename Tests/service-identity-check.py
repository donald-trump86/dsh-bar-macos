#!/usr/bin/env python3
"""Exercise production probe/ownership/recovery code with isolated I/O seams.

No live Web, auth logs or home-directory state are touched. HTTP transport,
TCP/lsof/ps observations and the eventual recovery launch are controlled; the
status, ownership, callback and recovery decisions are extracted verbatim.
"""
from pathlib import Path
import re
import subprocess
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
    "private func applyProbe(", "private enum PortGate", "private func managedProcessIsAlive(",
    "private static func loadManagedRecord(",
    "private func saveManagedRecord(",
    "private func clearManagedRecord(", "private func finishStop(",
    "func stopService(", "private func handleUnexpectedExit(",
    "private func scheduleAutoRestart(", "private func pruneAutoRestartAttempts(",
    "func cancelPendingAutoRestart(", "func acknowledgeUnexpectedExit(",
    "private func beginIntentionalStop(", "private func endIntentionalStop(",
    "func startService(", "private func beginLaunch(", "private func launchAndWait(",
    "var baseUrl:", "func openBrowser(", "func restartService(",
    "func restartUnmanagedService(", "private enum ExternalStopOutcome",
    "private func unmanagedRefusalReason(", "private func finishUnmanagedStop(",
)]
# Optional only to allow a red run against the pre-fix production source.
if "    private func matchesManagedIdentity(" in SOURCE:
    members.append(extract("private func matchesManagedIdentity("))
constants = "\n".join(re.findall(
    r"^    (?:private static let harnessMarkers|private static let probeMissGracePeriod|static let autoRestart(?:MaxAttempts|Window|Backoff)|private var lifecycleIdle(?:Actions|DrainScheduled)).*$",
    SOURCE, re.M))
# The harness exposes members to assertions; function bodies are unchanged.
members = "\n".join(members).replace("private ", "")
keys = sorted(set(re.findall(r"L\(\.(\w+)", members)))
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
enum ProbeLiveness { static var pids: Set<Int32> = [] }
func kill(_ pid: pid_t, _ sig: Int32) -> Int32 { ProbeLiveness.pids.contains(pid) ? 0 : -1 }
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
    var detectedDshVersion: String? = "test"
    var installedVersionAfterLaunch: String?
    var installedVersionOnNextProbe: String?
    var stopCount = 0
    var stopResult: StopResult = .none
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
    func portGate(_ port: Int) -> PortGate { gate ?? (isPortListening(port) ? .open : .closed) }
    func listenerPID(on port: Int) -> Int32? { observedPID }
    func processStartDate(pid: Int32) -> Date? { observedStart }
    func findDshBinary() -> String? { "/fake/dsh" }
    func runStopScript(port: Int) -> StopResult { stopCount += 1; return stopResult }
    func runExternalStopScript(port: Int, pid: Int32) -> ExternalStopOutcome {
        stopCount += 1
        return .refused("unexpected external stop")
    }
    func readDshVersion(at path: String) -> String? { detectedDshVersion }
    func detectDshInstallation() { detectionCount += 1 } // No host inspection in this fixture.
    func launchProcess(path: String, port: Int) throws -> (Process, LogWriterProcess) {
        launchCount += 1
        guard inertLaunchSucceeds else { throw NSError(domain: "IsolatedTestLaunch", code: 1) }
        let process = Process() // Never run: PID 0 stands in for the launched child.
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
        // The stand-in child is never run, so cleanup must never signal anything.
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
expect(held.snapshot.isRunning && held.snapshot.isManaged && held.managedRecord != nil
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
'''
program = (header + "enum Key: String { case " + ", ".join(keys) + " }\n"
           + "func L(_ key: Key, _ values: [String: String] = [:]) -> String { key.rawValue }\n"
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
    subprocess.run([str(binary), str(state)], check=True, timeout=30)
    # Re-verify the exact cleanup target before TemporaryDirectory removes it.
    assert root.resolve() == Path(temporary).resolve() and root.parent == Path("/tmp").resolve()
assert not root.exists(), "temporary test cache was not cleaned up"
print("PASS isolated temporary cache cleaned up")
