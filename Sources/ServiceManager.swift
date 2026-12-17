import Foundation
import AppKit

enum ServicePhase: String, Equatable {
    case checking
    case stopped
    case starting
    case running
    case stopping
    case restarting
    case portConflict
    case error

    var isBusy: Bool {
        switch self {
        case .starting, .stopping, .restarting:
            return true
        default:
            return false
        }
    }
}

struct ServiceSnapshot: Equatable {
    var phase: ServicePhase
    var port: Int
    var pid: Int32?
    var startedAt: Date?
    var dshPath: String?
    var dshVersion: String?
    var message: String?
    var isManaged: Bool
    var runningDshVersion: String? = nil

    var isRunning: Bool { phase == .running }

    var needsVersionRestart: Bool {
        guard isRunning, isManaged, let dshVersion, let runningDshVersion else { return false }
        return dshVersion != runningDshVersion
    }

    var uptime: TimeInterval? {
        guard let startedAt else { return nil }
        return max(0, Date().timeIntervalSince(startedAt))
    }
}

final class ServiceManager {
    static let shared = ServiceManager()
    static let installCommand = "npm install -g @deepseek-ai/dsh"

    var port: Int { SettingsManager.shared.port }

    var baseUrl: URL {
        let activePort = snapshot.isRunning ? snapshot.port : port
        return URL(string: "http://127.0.0.1:\(activePort)")!
    }

    private(set) var snapshot: ServiceSnapshot
    private(set) var dshDetectionComplete = false
    private(set) var environmentDiagnostics: EnvironmentDiagnostics?
    private var dshDetectionInFlight = false
    private var dshRecheckRequested = false
    private var pendingDshDetections: [(Bool) -> Void] = []
    var isRunning: Bool { snapshot.isRunning }

    private var statusObservers: [UUID: (ServiceSnapshot) -> Void] = [:]
    private var lifecycleIdleActions: [() -> Void] = []
    private var lifecycleIdleDrainScheduled = false
    private var portObserverToken: UUID?
    private var timer: Timer?
    private var wakeObserver: NSObjectProtocol?
    private var checkInFlight = false
    private var pendingCheckCompletions: [(Bool) -> Void] = []
    private var probeMissSince: Date?
    private let session: URLSession
    private var launchedProcess: Process?
    private var launchedLogWriter: LogWriterProcess?
    private var authenticatedURL: URL?
    private var managedRecord: ManagedServiceRecord?

    // MARK: - Reliability state
    //
    // A managed service can disappear for two very different reasons: the user
    // asked us to stop it, or it died on its own. Anything that reacts to the
    // loss (notifications, auto-restart) must be able to tell them apart, and
    // the second case must keep enough identity to know the service was ours.

    /// Set while a stop/restart this app initiated is in flight, so the listener
    /// going away is not mistaken for a crash.
    private var intentionalStopInFlight = false

    /// Set when a stop we asked for was refused because the post-stop probe
    /// could not confirm the port is free. The record stays, so the next poll
    /// may confirm the process is gone; that disappearance answers our own
    /// request and must not be reported as a crash or auto-restarted.
    private var unconfirmedStopPending = false

    /// When the last *managed* run ended without us asking. Surfaced in the UI.
    private(set) var lastUnexpectedExit: Date?
    private(set) var lastUnexpectedExitPID: Int32?
    /// Set once the recovery budget for the current window is spent. Kept until
    /// the user acts, because `snapshot.message` is wiped by the next probe.
    private(set) var recoverySuspended = false
    /// Timestamps of automatic restarts already attempted, for the rate limit.
    private var autoRestartAttempts: [Date] = []
    private var autoRestartWorkItem: DispatchWorkItem?
    /// Attempts allowed inside `autoRestartWindow`, with backoff between them.
    static let autoRestartMaxAttempts = 3
    static let autoRestartWindow: TimeInterval = 600
    static let autoRestartBackoff: [TimeInterval] = [1, 4, 16]
    /// User-facing switch for crash recovery.
    var autoRestartEnabled: Bool {
        get { SettingsManager.shared.autoRestartEnabled }
        set { SettingsManager.shared.autoRestartEnabled = newValue }
    }

    private enum ProbeResult {
        case harness(pid: Int32?, startedAt: Date?)
        case foreign(pid: Int32?)
        /// The port gate could not answer. Nothing here says whether the
        /// service is up or down, so this must never read as a free port.
        case indeterminate(pid: Int32?)
        case unavailable

        var isHarness: Bool {
            if case .harness = self { return true }
            return false
        }
    }

    private enum StopResult {
        case stopped
        case foreign
        case none
        case failed(String)
    }

    /// Everything that must be true *before* an existing service is stopped.
    ///
    /// Both restart paths run this first, because a check that fails after the
    /// stop leaves the user worse off than before they clicked: the working
    /// service is gone and the replacement never starts. Returns a reason when
    /// the restart must be refused, or `nil` when it is safe to proceed.
    private func preflightRestart(currentPort: Int, targetPort: Int) -> String? {
        if targetPort != currentPort {
            switch probe(port: targetPort) {
            case .unavailable:
                break
            case .indeterminate:
                return L(.portCouldNotConfirmFree, ["port": "\(targetPort)"])
            default:
                return L(.portBusyLeftRunning, ["port": "\(targetPort)", "current": "\(currentPort)"])
            }
        }
        guard findDshBinary() != nil else {
            // The likeliest cause is an uninstalled or shadowed CLI (for example
            // after switching Node versions with nvm/fnm). Refuse rather than
            // tear down a service we would not be able to bring back.
            return L(.dshMissingLeftAlone, ["command": Self.installCommand])
        }
        return nil
    }

    private struct ManagedServiceRecord: Codable {
        let pid: Int32
        let port: Int
        let startedAt: Date
        let executablePath: String
        var dshVersion: String? = nil
    }

    private init() {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 1.0
        config.timeoutIntervalForResource = 1.0
        session = URLSession(configuration: config)
        let restoredRecord = Self.loadManagedRecord()
        managedRecord = restoredRecord
        snapshot = ServiceSnapshot(
            phase: .checking,
            port: restoredRecord?.port ?? SettingsManager.shared.port,
            pid: restoredRecord?.pid,
            startedAt: restoredRecord?.startedAt,
            dshPath: nil,
            dshVersion: nil,
            message: nil,
            isManaged: false
        )

        portObserverToken = SettingsManager.shared.addPortObserver { [weak self] newPort in
            guard let self else { return }
            if self.snapshot.phase.isBusy {
                self.updateSnapshot {
                    $0.message = L(.portChangedAppliesLater, ["port": "\(newPort)"])
                }
            } else if self.snapshot.isRunning {
                // Keep the actual running port until the user restarts. Otherwise
                // changing the configured port would orphan the old listener.
                self.updateSnapshot {
                    $0.message = newPort == $0.port
                        ? nil
                        : L(.portChangedRestartToApply, ["port": "\(newPort)"])
                }
            } else {
                self.updateSnapshot {
                    $0.port = newPort
                    $0.phase = .checking
                    $0.pid = nil
                    $0.startedAt = nil
                    $0.message = nil
                }
                self.checkStatus()
            }
        }
    }

    @discardableResult
    func addStatusObserver(_ observer: @escaping (ServiceSnapshot) -> Void) -> UUID {
        let token = UUID()
        statusObservers[token] = observer
        observer(snapshot)
        return token
    }

    func removeStatusObserver(_ token: UUID) {
        statusObservers.removeValue(forKey: token)
    }

    /// Publishes the one stopped state every path that ends in "nothing of ours
    /// is running" must publish: the phase, the configured port, no process
    /// identity, no ownership claim and an optional message. `updateSnapshot`
    /// drops the running version itself, because a stopped snapshot is never
    /// running or managed.
    private func markStopped(message: String?) {
        updateSnapshot {
            $0.phase = .stopped
            $0.port = SettingsManager.shared.port
            $0.pid = nil
            $0.startedAt = nil
            $0.message = message
            $0.isManaged = false
        }
    }

    /// Whether the snapshot already is the stopped idle state, so the tail block of `applyUnansweredProbe` has nothing to publish.
    private var isStoppedIdle: Bool {
        snapshot.phase == .stopped
            && snapshot.pid == nil
            && snapshot.startedAt == nil
            && snapshot.message == nil
            && snapshot.isManaged == false
            && snapshot.port == SettingsManager.shared.port
    }

    private func updateSnapshot(_ mutation: (inout ServiceSnapshot) -> Void) {
        precondition(Thread.isMainThread)
        mutation(&snapshot)
        if !snapshot.isRunning || !snapshot.isManaged {
            snapshot.runningDshVersion = nil
        }
        for observer in Array(statusObservers.values) {
            observer(snapshot)
        }
        scheduleLifecycleIdleActions()
    }

    /// Wait for ownership persistence/cleanup before quit or update relaunch.
    /// Dispatch even when idle, so termination never replies before returning.
    func performWhenLifecycleIdle(_ action: @escaping () -> Void) {
        precondition(Thread.isMainThread)
        lifecycleIdleActions.append(action)
        scheduleLifecycleIdleActions()
    }

    private func scheduleLifecycleIdleActions() {
        precondition(Thread.isMainThread)
        guard !snapshot.phase.isBusy, !lifecycleIdleActions.isEmpty,
              !lifecycleIdleDrainScheduled else { return }
        lifecycleIdleDrainScheduled = true
        DispatchQueue.main.async {
            defer {
                self.lifecycleIdleDrainScheduled = false
                self.scheduleLifecycleIdleActions()
            }
            // Observers or earlier actions may have started another operation.
            while !self.snapshot.phase.isBusy, !self.lifecycleIdleActions.isEmpty {
                let action = self.lifecycleIdleActions.removeFirst()
                action()
            }
        }
    }

    func startMonitoring(interval: TimeInterval = 2.0) {
        detectDshInstallation()
        checkStatus()
        timer?.invalidate()
        let monitorTimer = Timer(timeInterval: interval, repeats: true) { [weak self] _ in
            self?.checkStatus()
        }
        timer = monitorTimer
        RunLoop.main.add(monitorTimer, forMode: .common)

        // Timers do not fire while the machine sleeps, so the menu bar can
        // show a stale phase for however long the lid stayed closed.
        wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.checkStatus()
        }
    }

    func stopMonitoring() {
        timer?.invalidate()
        timer = nil
        // A repeat call to startMonitoring would otherwise stack up observers
        // that nothing can remove, since only the newest one is kept.
        if let observer = wakeObserver {
            NSWorkspace.shared.notificationCenter.removeObserver(observer)
            wakeObserver = nil
        }
    }

    // MARK: - DSH Installation

    func detectDshInstallation(completion: ((Bool) -> Void)? = nil) {
        precondition(Thread.isMainThread)
        if let completion { pendingDshDetections.append(completion) }
        if dshDetectionInFlight {
            // A package install may have finished during this inspection. Run
            // again before publishing, rather than overwrite it with old data.
            dshRecheckRequested = true
            return
        }
        dshDetectionInFlight = true
        dshDetectionComplete = false
        updateSnapshot { _ in }
        let environment = Self.commandEnvironment()
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let diagnostics = EnvironmentDiagnostics.inspect(environment: environment)
            DispatchQueue.main.async {
                guard let self else { return }
                self.dshDetectionInFlight = false
                if self.dshRecheckRequested {
                    self.dshRecheckRequested = false
                    self.detectDshInstallation()
                    return
                }
                self.environmentDiagnostics = diagnostics
                self.dshDetectionComplete = true
                self.updateSnapshot {
                    $0.dshPath = diagnostics.dsh.path
                    $0.dshVersion = diagnostics.dsh.version
                }
                let completions = self.pendingDshDetections
                self.pendingDshDetections.removeAll()
                for completion in completions { completion(diagnostics.dsh.path != nil) }
            }
        }
    }

    func findDshBinary() -> String? {
        findExecutable(named: "dsh")
    }

    func findNpmBinary() -> String? {
        findExecutable(named: "npm")
    }

    private func findExecutable(named name: String) -> String? {
        EnvironmentDiagnostics.findExecutable(named: name, environment: Self.commandEnvironment())
    }

    private func readDshVersion(at path: String) -> String? {
        EnvironmentDiagnostics.version(at: path, environment: Self.commandEnvironment())
    }

    static func commandEnvironment() -> [String: String] {
        var environment = ProcessInfo.processInfo.environment
        let home = NSHomeDirectory()
        let preferredPaths = [
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
            "\(home)/.local/bin",
            "\(home)/.npm-global/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin"
        ]
        let inheritedPath = environment["PATH"] ?? ""
        environment["PATH"] = (preferredPaths + [inheritedPath])
            .filter { !$0.isEmpty }
            .joined(separator: ":")
        environment["LANG"] = "en_US.UTF-8"
        environment["LC_ALL"] = "en_US.UTF-8"
        return environment
    }

    // MARK: - Status Monitoring

    // dsh >= 0.2.3 serves a login page at "/" that carries none of the first
    // three markers; its <title> and custom element identify it instead.
    // `probe` and `externalStopScript` lowercase the body, so keep these lowercase.
    private static let harnessMarkers = ["dsh web", "__dsh_boot__", "deepseek harness", "connect to this host", "<dsh-device-pairing"]

    func checkStatus(completion: ((Bool) -> Void)? = nil) {
        if let completion {
            pendingCheckCompletions.append(completion)
        }
        guard !checkInFlight else { return }
        checkInFlight = true
        let checkedPort = snapshot.isRunning ? snapshot.port : (managedRecord?.port ?? port)
        // Whether the port is ours decides how an unanswered poll is read. It
        // is captured here, because the record may change while the probe runs.
        let ownedPort = managedRecord?.port == checkedPort
        // The answers below describe the record as it is now. The record can
        // be replaced by a relaunch before they are applied, so its identity
        // is kept to check that they still describe it then.
        let checkedRecord = managedRecord

        DispatchQueue.global(qos: .utility).async { [weak self] in
            guard let self else { return }
            let result = self.probe(port: checkedPort)
            // An unanswered port says nothing about who holds it or whether
            // the recorded process lives. Both answers fork a helper (`lsof`,
            // `ps`), and either can hang for the whole helper deadline, so
            // both are read here, never on the main queue.
            var listener: Int32?? = nil
            var state: ManagedProcessState? = nil
            if ownedPort {
                // An inconclusive gate already asked, and carries its answer.
                if case .unavailable = result { listener = self.listenerPID(on: checkedPort) }
                // A record restored from disk is identified through `ps`.
                state = self.managedProcessState()
            }
            DispatchQueue.main.async {
                self.checkInFlight = false
                let expectedPort = self.snapshot.isRunning
                    ? self.snapshot.port
                    : (self.managedRecord?.port ?? self.port)
                // A record replaced while this poll ran (a relaunch) is not
                // the one its answers were computed for: applying them would
                // read a stale "gone" as the loss of the new process. The
                // poll is dropped whole; the next one starts from the new
                // record.
                let sameRecord = self.managedRecord?.pid == checkedRecord?.pid
                    && self.managedRecord?.startedAt == checkedRecord?.startedAt
                if !self.snapshot.phase.isBusy, expectedPort == checkedPort, sameRecord {
                    self.applyProbe(result, listenerPID: listener, state: state, port: checkedPort)
                }
                let completions = self.pendingCheckCompletions
                self.pendingCheckCompletions.removeAll()
                completions.forEach { $0(result.isHarness) }
            }
        }
    }

    private func probe(port: Int) -> ProbeResult {
        // Gate on a bare TCP connect before spending an HTTP round trip and a
        // forked `lsof`. While the service is stopped — the state this app
        // spends most of its life in — a refused connect answers the only
        // question the poll has, for the cost of one syscall instead of a
        // process spawn per tick.
        switch portGate(port) {
        case .closed:
            return .unavailable
        case .inconclusive:
            // A refusal is the only verdict that means "nobody is listening".
            // Anything else (a transient connect error, a poll timeout) leaves
            // the question open, and the listener PID is the only evidence.
            return .indeterminate(pid: listenerPID(on: port))
        case .open:
            break
        }

        guard let url = URL(string: "http://127.0.0.1:\(port)") else {
            return .foreign(pid: nil)
        }

        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.timeoutInterval = 1.0

        // URLSession delivers its callback on a delegate queue, so both the
        // timeout path and the callback path race on this box. A lock keeps the
        // read/write ordered, and the task is cancelled if the wait expires.
        let box = HTTPProbeBox()
        let semaphore = DispatchSemaphore(value: 0)
        let task = session.dataTask(with: request) { data, response, _ in
            box.store(data: data, response: response as? HTTPURLResponse)
            semaphore.signal()
        }
        task.resume()
        let finished = semaphore.wait(timeout: .now() + 1.5) == .success
        if !finished {
            task.cancel()
        }

        let listenerPID = listenerPID(on: port)
        let outcome = box.snapshot()
        if let httpResponse = outcome.response {
            let body = String(data: outcome.data ?? Data(), encoding: .utf8)?.lowercased() ?? ""
            let reachable = (200...599).contains(httpResponse.statusCode)
            if reachable, Self.harnessMarkers.contains(where: body.contains) {
                return .harness(pid: listenerPID, startedAt: listenerPID.flatMap(processStartDate))
            }
            return .foreign(pid: listenerPID)
        }

        // TCP accepted the connection. An HTTP timeout or missing lsof PID
        // cannot make that occupied port safe for a new launch.
        return .foreign(pid: listenerPID)
    }

    /// Health and ownership are independent: keep a previously verified record
    /// through inconclusive observations, but only claim management on a match.
    /// `state` is the liveness answer a caller already read off the main queue
    /// (the status poll does); a caller that passes none — a one-shot user
    /// action — reads it here.
    private func matchesManagedIdentity(pid: Int32?, startedAt: Date?, port: Int,
                                        state: ManagedProcessState? = nil) -> Bool {
        guard let record = managedRecord, record.port == port else { return false }
        // An unknown listener is not a different listener. `lsof` answers
        // nothing when it times out or loses the race with the listener, and
        // that silence used to make our own Web look external for a poll,
        // refusing Stop and Restart. The listener is the unknown here: what
        // agrees is the record and the process, with each other, so they carry
        // the claim; a known PID or start time that differs is still
        // conclusive and clears it below.
        guard let pid else { return (state ?? managedProcessState()) == .alive }
        if record.pid != pid || startedAt.map({ abs($0.timeIntervalSince(record.startedAt)) >= 5 }) == true {
            clearManagedRecord()
            authenticatedURL = nil
            return false
        }
        return startedAt != nil
    }

    /// `lookedUp` is the answer of a listener lookup the caller already made
    /// off the main queue for an `.unavailable` result. It is `nil` when the
    /// caller did not look, and `some(nil)` when it looked and found nobody:
    /// only the first case makes the unanswered probe look on its own (which
    /// then only a caller on a background queue ever does).
    private func applyProbe(_ result: ProbeResult, listenerPID lookedUp: Int32?? = nil,
                            state resolved: ManagedProcessState? = nil, port: Int) {
        switch result {
        case let .harness(pid, startedAt):
            probeMissSince = nil
            let isManaged = matchesManagedIdentity(pid: pid, startedAt: startedAt, port: port, state: resolved)
            if isManaged {
                // The port answers as *our* service again, so a stop that was
                // refused did not take effect and nothing of it is pending: the
                // identity is re-proved here, and a loss seen later is a loss
                // nobody asked for. An answer that is not ours — another harness
                // on the port while `lsof` names nobody and the recorded process
                // is gone — proves nothing about the service the user asked to
                // stop, so the refusal stays pending and is still not a crash.
                unconfirmedStopPending = false
            }
            if managedRecord?.port != port {
                authenticatedURL = nil
            }
            updateSnapshot {
                $0.phase = .running
                $0.port = port
                // The claim rests on the recorded process when `lsof` named
                // nobody, so the PID it rests on is kept: `openBrowser` matches
                // the record against the snapshot before trusting the
                // authenticated URL, and an unmanaged poll still reports the
                // PID it observed (or none).
                $0.pid = pid ?? (isManaged ? managedRecord?.pid : nil)
                $0.startedAt = startedAt ?? $0.startedAt
                $0.message = isManaged ? nil : L(.externalService)
                $0.isManaged = isManaged
                $0.runningDshVersion = isManaged ? managedRecord?.dshVersion : nil
            }
        case let .foreign(pid):
            probeMissSince = nil
            if managedRecord?.port == port {
                _ = matchesManagedIdentity(pid: pid, startedAt: pid.flatMap(processStartDate),
                                           port: port, state: resolved)
            }
            if managedRecord?.port != port {
                authenticatedURL = nil
            }
            updateSnapshot {
                $0.phase = .portConflict
                $0.port = port
                $0.pid = pid
                $0.startedAt = nil
                $0.message = pid.map { L(.portUsedByPID, ["port": "\(port)", "pid": "\($0)"]) }
                    ?? L(.portAlreadyInUse, ["port": "\(port)"])
                $0.isManaged = false
            }
        case let .indeterminate(pid):
            applyUnansweredProbe(listenerPID: pid, state: resolved, result: result, port: port)
        case .unavailable:
            applyUnansweredProbe(listenerPID: lookedUp, state: resolved, result: .unavailable, port: port)
        }
    }

    /// A port that did not answer as the service, or did not answer at all.
    private func applyUnansweredProbe(listenerPID lookedUp: Int32?? = nil, state resolved: ManagedProcessState? = nil,
                                       result: ProbeResult, port: Int) {
        // Neither result proves the port is free, and a refusal can even
        // arrive while the service is alive under load. A running service
        // is therefore held for a grace period measured in time (not ticks,
        // so a poll-rate change cannot shorten it) and declared gone only
        // once the loss is confirmed against the process and the port.
        // An unreachable service (`serviceUnreachable`) is in the error
        // phase but is still held: it keeps its record and the same clock.
        let isHeld = snapshot.isRunning || (snapshot.phase == .error && managedRecord != nil)
        if isHeld {
            let missedAt = probeMissSince ?? Date()
            probeMissSince = missedAt
            guard Date().timeIntervalSince(missedAt) >= Self.probeMissGracePeriod else { return }
            if managedRecord?.port == port {
                // `.unavailable` says nothing about who holds the port, so
                // ask; an inconclusive gate already carries its answer.
                // The poll has already looked, and passes what it found,
                // `nil` included. Any other caller has not looked: it is on a
                // background queue, so the lookup is made here.
                var found: Int32?
                switch result {
                case let .indeterminate(pid): found = pid          // the gate asked already
                case .unavailable: found = lookedUp ?? listenerPID(on: port)
                default: break
                }
                // A dead process is a confirmed loss whatever the port says
                // (an exited child can leave a stale PID behind), so it falls
                // through to the stopped path below.
                switch resolved ?? managedProcessState() {
                case .alive:
                    if let found, let record = managedRecord, found != record.pid {
                        // The port answers the door to someone else: say so,
                        // as for any other foreign listener, without calling
                        // it a crash of ours.
                        clearManagedRecord()
                        authenticatedURL = nil
                        probeMissSince = nil
                        updateSnapshot {
                            $0.phase = .portConflict
                            $0.port = port
                            $0.pid = found
                            $0.message = L(.portUsedByPID, ["port": "\(port)", "pid": "\(found)"])
                            $0.startedAt = nil
                            $0.isManaged = false
                        }
                        return
                    }
                    // Alive and still the owner of the port, but not
                    // answering: a degraded state, not a crash. Keep the
                    // record, say so, and restart the clock so the next
                    // check is a full grace period away.
                    probeMissSince = Date()
                    updateSnapshot { $0.phase = .error; $0.message = L(.serviceUnreachable, ["port": "\(port)"]) }
                    return
                case .unverifiable:
                    // `ps` failed or did not answer, so the question is open:
                    // the same hold as for a live process, with the record kept.
                    probeMissSince = Date()
                    updateSnapshot { $0.phase = .error; $0.message = L(.serviceUnreachable, ["port": "\(port)"]) }
                    return
                case .gone:
                    break   // a confirmed loss: the stopped path below
                }
            }
        } else if case .indeterminate = result {
            // Nothing is claimed to be running, so there is no service to
            // lose: an unanswered question still changes nothing here. A
            // Start or Restart that meets an unanswered gate ends its own
            // busy phase (`refuseLaunchOnUnansweredGate`).
            probeMissSince = nil
            return
        }
        probeMissSince = nil
        authenticatedURL = nil
        // Decide *before* the identity is dropped whether this disappearance
        // was ours to expect. Only an unrequested loss of a service we
        // started counts as a crash.
        let ownedByUs = managedRecord?.port == port
        let wasIntentional = intentionalStopInFlight
        // A refused stop kept the record on purpose. Once the next poll proves
        // the process is gone, that is the outcome the user asked for, so the
        // answer is consumed here and never reaches the crash path.
        let wasUnconfirmedStop = unconfirmedStopPending
        unconfirmedStopPending = false
        let lostPID = snapshot.pid ?? managedRecord?.pid
        if ownedByUs {
            clearManagedRecord()
        }
        // A service that is already stopped and idle has nothing new to say,
        // and the poll meets an unavailable port every two seconds: publish
        // only when the snapshot does not yet hold what this path writes.
        if !isStoppedIdle {
            markStopped(message: nil)
        }
        if ownedByUs, !wasIntentional, !wasUnconfirmedStop {
            handleUnexpectedExit(pid: lostPID, port: port)
        }
    }

    /// What could be established about the *recorded* managed process.
    private enum ManagedProcessState {
        /// The PID resolves and is still the process we launched.
        case alive
        /// The PID is gone, or belongs to a process started at another time.
        case gone
        /// The PID resolves but its start time could not be read (`ps` failed
        /// or timed out), so neither answer is proven.
        case unverifiable
    }

    private func managedProcessState() -> ManagedProcessState {
        guard let record = managedRecord, kill(record.pid, 0) == 0 else { return .gone }
        if let launchedProcess, launchedProcess.processIdentifier == record.pid {
            return launchedProcess.isRunning ? .alive : .gone
        }
        // A record restored from disk has no `Process` object, so identity
        // rests on the time `ps` reports: a PID another process has reused
        // fails it. No answer is not an answer.
        guard let startedAt = processStartDate(pid: record.pid) else { return .unverifiable }
        return abs(startedAt.timeIntervalSince(record.startedAt)) < 5 ? .alive : .gone
    }

    /// Positive evidence that the *recorded* managed process is still the one
    /// we launched (see `managedProcessState`).
    private func managedProcessIsAlive() -> Bool {
        managedProcessState() == .alive
    }

    /// What one `connect()` to the port proved.
    private enum PortGate {
        /// Something answered the handshake: a listener is there.
        case open
        /// The kernel refused: nobody is listening. The only verdict that may
        /// free the port for a new launch.
        case closed
        /// The question was not answered (a transient error or a timeout).
        case inconclusive
    }

    /// Answers "is anybody listening here?" without a fork, and says so when
    /// it could not find out.
    private func portGate(_ port: Int) -> PortGate {
        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = in_port_t(UInt16(port).bigEndian)
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")

        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return .inconclusive }
        defer { close(fd) }

        // A blocking connect has no timeout on Darwin, and this probe gates the
        // whole poll — one silent drop would hang the check that owns
        // `checkInFlight` and freeze the menu bar at its last phase. Poll a
        // non-blocking socket instead so a dropped packet costs 200ms, not a
        // hang. Localhost answers in microseconds, so this only ever cuts off
        // the pathological case.
        let flags = fcntl(fd, F_GETFL, 0)
        _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK)

        let result = withUnsafePointer(to: &addr) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { generic in
                Darwin.connect(fd, generic, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        if result == 0 { return .open }
        // Only a refusal is a real answer. Anything other than "still in
        // progress" is an error this probe cannot interpret.
        guard result == -1, errno == EINPROGRESS else {
            return errno == ECONNREFUSED ? .closed : .inconclusive
        }

        var descriptor = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
        let ready = withUnsafeMutablePointer(to: &descriptor) { pointer in
            poll(pointer, 1, Self.portProbeTimeoutMilliseconds)
        }
        guard ready > 0 else { return .inconclusive }

        // POLLOUT only means the handshake finished; SO_ERROR carries the
        // verdict, and it is read exactly once because connect consumes it.
        var pendingError: Int32 = 0
        var length = socklen_t(MemoryLayout<Int32>.size)
        let checked = withUnsafeMutablePointer(to: &pendingError) { pointer in
            getsockopt(fd, SOL_SOCKET, SO_ERROR, pointer, &length)
        }
        guard checked == 0 else { return .inconclusive }
        if pendingError == ECONNREFUSED { return .closed }
        return pendingError == 0 ? .open : .inconclusive
    }

    /// `true` only for a proven listener; an inconclusive gate reads as `false`.
    /// Production no longer calls this (the poll gate uses `portGate`); the
    /// identity harness extracts it as a seam.
    private func isPortListening(_ port: Int) -> Bool {
        portGate(port) == .open
    }

    private static let portProbeTimeoutMilliseconds: Int32 = 200

    /// How long a running service's port must stay unavailable or inconclusive
    /// before the poll is allowed to act on it (a six-second budget, i.e. three
    /// missed 2-second ticks at the shortest poll interval).
    private static let probeMissGracePeriod: TimeInterval = 6.0

    /// Total time `lsof` or `ps` may take before the poll gives up on it,
    /// termination included.
    private static let helperTimeout: TimeInterval = 3.0
    /// How much of the deadline is left for a helper that ignores SIGTERM.
    /// The poll's worst case stays under one poll interval plus the grace
    /// period (2 s + 6 s), so the whole helper runs inside its deadline.
    private static let helperKillGrace: TimeInterval = 0.5

    /// Runs a short-lived command and returns its trimmed standard output.
    /// `nil` when it fails to start, exits with a non-zero status or does not
    /// finish within `helperTimeout`: these helpers back the status poll, and
    /// one that blocks would hold `checkInFlight` and freeze the menu bar at
    /// its last phase for as long as it hangs.
    private func runHelper(executable: String, arguments: [String]) -> String? {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = FileHandle.nullDevice

        let semaphore = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in semaphore.signal() }
        do {
            try process.run()
        } catch {
            return nil
        }

        let deadline = DispatchTime.now() + Self.helperTimeout
        if semaphore.wait(timeout: deadline - Self.helperKillGrace) != .success {
            // SIGTERM first, as lsof and ps exit promptly on it; SIGKILL only
            // for a child that ignores the polite request, and still inside
            // the deadline so the poll's worst case does not grow.
            if process.isRunning { process.terminate() }
            if semaphore.wait(timeout: deadline) != .success, process.isRunning {
                kill(process.processIdentifier, SIGKILL)
            }
            // The pipe is closed unread: nothing waits on a child that was
            // just killed, so the caller is never held past the deadline.
            try? pipe.fileHandleForWriting.close()
        } else {
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            guard process.terminationStatus == 0 else { return nil }
            return String(data: data, encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return nil
    }

    private func listenerPID(on port: Int) -> Int32? {
        guard let output = runHelper(executable: "/usr/sbin/lsof",
                                     arguments: ["-nP", "-tiTCP:\(port)", "-sTCP:LISTEN"]) else { return nil }
        return output.split(whereSeparator: \.isNewline).first.flatMap { Int32($0) }
    }

    private func processStartDate(pid: Int32) -> Date? {
        guard let elapsed = runHelper(executable: "/bin/ps",
                                      arguments: ["-p", "\(pid)", "-o", "etime="]),
              let seconds = parseElapsedTime(elapsed) else { return nil }
        return Date().addingTimeInterval(-seconds)
    }

    private func parseElapsedTime(_ value: String) -> TimeInterval? {
        guard !value.isEmpty else { return nil }
        let dayParts = value.split(separator: "-", maxSplits: 1).map(String.init)
        let days: Int
        let timePart: String
        if dayParts.count == 2 {
            days = Int(dayParts[0]) ?? 0
            timePart = dayParts[1]
        } else {
            days = 0
            timePart = dayParts[0]
        }

        let components = timePart.split(separator: ":").compactMap { Int($0) }
        guard components.count == 2 || components.count == 3 else { return nil }
        let hours = components.count == 3 ? components[0] : 0
        let minutes = components.count == 3 ? components[1] : components[0]
        let seconds = components.count == 3 ? components[2] : components[1]
        return TimeInterval(days * 86_400 + hours * 3_600 + minutes * 60 + seconds)
    }

    // MARK: - Files

    private static var dshDirectoryURL: URL {
        URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent(".dsh")
    }

    private static var managedRecordURL: URL {
        dshDirectoryURL.appendingPathComponent("dsh-bar-service.json")
    }

    private static func loadManagedRecord() -> ManagedServiceRecord? {
        guard let data = try? Data(contentsOf: managedRecordURL) else { return nil }
        return try? JSONDecoder().decode(ManagedServiceRecord.self, from: data)
    }

    private func saveManagedRecord(_ record: ManagedServiceRecord) {
        let directory = Self.dshDirectoryURL
        try? FileManager.default.createDirectory(
            at: directory,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
        if let data = try? JSONEncoder().encode(record) {
            try? data.write(to: Self.managedRecordURL, options: .atomic)
            try? FileManager.default.setAttributes(
                [.posixPermissions: 0o600],
                ofItemAtPath: Self.managedRecordURL.path
            )
        }
        // A new record is a new service: whatever a refused stop left pending
        // belongs to the previous one and must not swallow this one's crash.
        unconfirmedStopPending = false
        managedRecord = record
    }

    private func clearManagedRecord() {
        managedRecord = nil
        try? FileManager.default.removeItem(at: Self.managedRecordURL)
        try? FileManager.default.removeItem(at: pidFileURL)
    }

    var logDirectory: URL {
        let directory = Self.dshDirectoryURL.appendingPathComponent("logs")
        if !FileManager.default.fileExists(atPath: directory.path) {
            try? FileManager.default.createDirectory(
                at: directory,
                withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700]
            )
        }
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
        return directory
    }

    var logFileURL: URL {
        logDirectory.appendingPathComponent("dsh-web.log")
    }

    var pidFileURL: URL {
        let directory = Self.dshDirectoryURL
        if !FileManager.default.fileExists(atPath: directory.path) {
            try? FileManager.default.createDirectory(
                at: directory,
                withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700]
            )
        }
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
        return directory.appendingPathComponent("dsh-web.pid")
    }

    // MARK: - Service Lifecycle

    func startService(completion: @escaping (Bool, String?) -> Void) {
        // A service we still hold is alive but not answering
        // (`serviceUnreachable`): starting beside it would orphan it. The
        // restart path stops it first and then launches.
        if !snapshot.phase.isBusy, managedRecord != nil, managedProcessIsAlive() {
            restartService(completion: completion)
            return
        }
        beginLaunch(acknowledgeCrash: true, completion: completion)
    }

    /// Shared launch entry point.
    ///
    /// `acknowledgeCrash` separates the two callers that matter: a person
    /// clicking Start has seen the notice, whereas a recovery restart has not —
    /// and must not erase the only evidence that the service ever died. That
    /// matters most exactly when notifications are unavailable, which is the
    /// normal case for an ad-hoc signed build.
    private func beginLaunch(acknowledgeCrash: Bool, completion: @escaping (Bool, String?) -> Void) {
        guard !snapshot.phase.isBusy else {
            completion(false, L(.opInProgress))
            return
        }
        if acknowledgeCrash {
            // The first start is the moment notifications become relevant, so
            // that is when macOS is asked — not on launch, and not every time.
            ServiceNotifier.shared.requestAuthorizationIfNeeded()
            acknowledgeUnexpectedExit()
        }
        let previousPhase = snapshot.phase
        updateSnapshot {
            $0.phase = .starting
            $0.message = nil
        }
        launchAndWait(previousPhase: previousPhase, completion: completion)
    }

    /// Describes a crash that is still unacknowledged, so the UI can show it
    /// after an automatic recovery has already made the service look healthy.
    var recoveryNotice: String? {
        if recoverySuspended {
            return L(.recoveryPaused)
        }
        guard let when = lastUnexpectedExit else { return nil }
        let formatter = DateFormatter()
        formatter.dateStyle = .none
        formatter.timeStyle = .short
        return L(.recoveredAfterExit, ["time": formatter.string(from: when)])
    }

    /// Clears the crash notice once the user has acted on it. Starting the
    /// service again also resets the recovery budget.
    func acknowledgeUnexpectedExit() {
        recoverySuspended = false
        guard lastUnexpectedExit != nil else { return }
        lastUnexpectedExit = nil
        lastUnexpectedExitPID = nil
    }

    func stopService(completion: @escaping (Bool, String?) -> Void) {
        guard !snapshot.phase.isBusy else {
            completion(false, L(.opInProgress))
            return
        }
        guard snapshot.isManaged else {
            completion(false, L(.notStartedByUsWontStop))
            return
        }
        let currentPort = snapshot.port
        // The user is taking control: a disappearance from here on is expected,
        // a recovery that was already queued must not fire underneath them, and
        // the previous crash notice has been seen.
        cancelPendingAutoRestart()
        acknowledgeUnexpectedExit()
        beginIntentionalStop()
        updateSnapshot {
            $0.phase = .stopping
            $0.message = nil
        }

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            let result = self.runStopScript(port: currentPort)
            Thread.sleep(forTimeInterval: 0.35)
            let probe = self.probe(port: currentPort)
            DispatchQueue.main.async {
                self.endIntentionalStop()
                self.finishStop(result: result, probe: probe, port: currentPort, completion: completion)
            }
        }
    }

    /// Ends a refused restart whose port gate could not answer. The service
    /// state and its persisted record are left alone: the pre-restart snapshot
    /// and authenticated URL are restored (keeping newer installed facts), only
    /// the message explains the refusal, and the busy phase ends so the app
    /// stays usable. Used only where nothing was stopped, so the previous
    /// "running" state is still the truth.
    private func refuseRestartOnUnansweredGate(previousSnapshot: ServiceSnapshot, port: Int,
                                               authenticatedURL previousAuthenticatedURL: URL?,
                                               completion: (Bool, String?) -> Void) {
        updateSnapshot {
            let installedPath = $0.dshPath
            let installedVersion = $0.dshVersion
            $0 = previousSnapshot
            $0.dshPath = installedPath
            $0.dshVersion = installedVersion
            $0.message = L(.portCouldNotConfirmFree, ["port": "\(port)"])
        }
        if managedRecord?.port == port {
            self.authenticatedURL = previousAuthenticatedURL
        }
        completion(false, snapshot.message)
    }

    func restartService(completion: @escaping (Bool, String?) -> Void) {
        guard !snapshot.phase.isBusy else {
            completion(false, L(.opInProgress))
            return
        }
        guard snapshot.isManaged else {
            completion(false, L(.notStartedByUsCannotRestart))
            return
        }
        let previousSnapshot = snapshot
        let previousAuthenticatedURL = authenticatedURL
        let currentPort = snapshot.isRunning ? snapshot.port : port
        let targetPort = port
        cancelPendingAutoRestart()
        authenticatedURL = nil
        // Everything from here until `finish` runs is our own doing, so a
        // listener that goes missing mid-restart is never a crash.
        beginIntentionalStop()
        let finish: (Bool, String?) -> Void = { [weak self] success, message in
            self?.endIntentionalStop()
            completion(success, message)
        }
        updateSnapshot {
            $0.phase = .restarting
            $0.message = nil
        }

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            if let reason = self.preflightRestart(currentPort: currentPort, targetPort: targetPort) {
                DispatchQueue.main.async {
                    self.authenticatedURL = previousAuthenticatedURL
                    self.updateSnapshot {
                        let installedPath = $0.dshPath
                        let installedVersion = $0.dshVersion
                        $0 = previousSnapshot
                        $0.dshPath = installedPath
                        $0.dshVersion = installedVersion
                        $0.message = reason
                    }
                    finish(false, reason)
                }
                return
            }

            let stopResult = self.runStopScript(port: currentPort)
            if case let .failed(reason) = stopResult {
                let failedProbe = self.probe(port: currentPort)
                DispatchQueue.main.async {
                    let message = reason.isEmpty ? L(.failedToStopExisting) : reason
                    if case .indeterminate = failedProbe {
                        self.refuseRestartOnUnansweredGate(previousSnapshot: previousSnapshot, port: currentPort,
                                                           authenticatedURL: previousAuthenticatedURL, completion: finish)
                        return
                    }
                    self.applyProbe(failedProbe, port: currentPort)
                    if self.managedRecord?.port == currentPort {
                        self.authenticatedURL = previousAuthenticatedURL
                    }
                    self.updateSnapshot { $0.message = message }
                    finish(false, message)
                }
                return
            }
            if case .foreign = stopResult {
                let foreignProbe = self.probe(port: currentPort)
                DispatchQueue.main.async {
                    if case .indeterminate = foreignProbe {
                        self.refuseRestartOnUnansweredGate(previousSnapshot: previousSnapshot, port: currentPort,
                                                           authenticatedURL: previousAuthenticatedURL, completion: finish)
                        return
                    }
                    self.applyProbe(foreignProbe, port: currentPort)
                    if self.managedRecord?.port == currentPort {
                        self.authenticatedURL = previousAuthenticatedURL
                    }
                    let message = self.snapshot.isManaged ? L(.failedToStopExisting)
                        : L(.listenerNoLongerMatches, ["port": "\(currentPort)"])
                    self.updateSnapshot { $0.message = message }
                    finish(false, message)
                }
                return
            }

            Thread.sleep(forTimeInterval: 0.6)
            let stoppedProbe = self.probe(port: currentPort)
            if case .indeterminate = stoppedProbe {
                // The stop script ran, but the gate cannot confirm the port is
                // free. Relaunching would risk two services, so the restart is
                // refused. The stop was ours and it reported success, so this
                // is a stopped service, not one that is still running.
                DispatchQueue.main.async {
                    self.clearManagedRecord()
                    self.markStopped(
                        message: L(.restartStoppedCouldNotConfirmFree, ["port": "\(currentPort)"])
                    )
                    finish(false, self.snapshot.message)
                }
                return
            }
            guard case .unavailable = stoppedProbe else {
                DispatchQueue.main.async {
                    let message = L(.oldStillListening, ["port": "\(currentPort)"])
                    // A refused restart must reflect the listener we observed,
                    // not resurrect the pre-stop snapshot's ownership proof.
                    self.applyProbe(stoppedProbe, port: currentPort)
                    if self.managedRecord?.port == currentPort {
                        self.authenticatedURL = previousAuthenticatedURL
                    }
                    self.updateSnapshot { $0.message = message }
                    finish(false, message)
                }
                return
            }

            DispatchQueue.main.async {
                // The stop script only kills a listener. A process that
                // outlived its port is not one, so the script answered NONE
                // and left it alive: end it by identity before the relaunch.
                self.terminateUnreachableProcess()
                self.clearManagedRecord()
                self.launchAndWait(stoppedBeforeLaunch: true, completion: finish)
            }
        }
    }

    // MARK: - Services started outside DSH Bar

    /// Details shown before an external service is touched. The user has to see
    /// exactly which process is about to be terminated, so the command line is
    /// resolved on request rather than guessed from the port.
    struct ExternalServiceInfo {
        let pid: Int32
        let port: Int
        let command: String
    }

    var hasUnmanagedService: Bool {
        snapshot.isRunning && !snapshot.isManaged
    }

    func describeUnmanagedService(completion: @escaping (ExternalServiceInfo?) -> Void) {
        let current = snapshot
        guard current.isRunning, !current.isManaged, let pid = current.pid else {
            completion(nil)
            return
        }
        let activePort = current.port
        DispatchQueue.global(qos: .userInitiated).async {
            let command = Self.commandLine(for: pid)
            DispatchQueue.main.async {
                completion(
                    ExternalServiceInfo(
                        pid: pid,
                        port: activePort,
                        command: command ?? L(.pidLabel, ["pid": "\(pid)"])
                    )
                )
            }
        }
    }

    /// Terminates a service the user confirmed, even though DSH Bar did not
    /// start it. The request always carries an explicit PID, and the script
    /// re-verifies that this PID is the *only* listener on the port and that it
    /// really answers as DeepSeek Harness before signalling it.
    func stopUnmanagedService(pid: Int32, completion: @escaping (Bool, String?) -> Void) {
        guard !snapshot.phase.isBusy else {
            completion(false, L(.opInProgress))
            return
        }
        guard snapshot.isRunning, !snapshot.isManaged else {
            completion(false, unmanagedRefusalReason())
            return
        }
        guard snapshot.pid == pid else {
            completion(false, L(.notTheServiceAnymore))
            return
        }
        let currentPort = snapshot.port
        cancelPendingAutoRestart()
        beginIntentionalStop()
        updateSnapshot {
            $0.phase = .stopping
            $0.message = nil
        }

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            let outcome = self.runExternalStopScript(port: currentPort, pid: pid)
            Thread.sleep(forTimeInterval: 0.35)
            let probe = self.probe(port: currentPort)
            DispatchQueue.main.async {
                self.finishUnmanagedStop(
                    outcome: outcome,
                    probe: probe,
                    port: currentPort,
                    completion: completion
                )
            }
        }
    }

    /// Stops the externally started service and relaunches it under DSH Bar's
    /// management, so later Stop/Restart work without any terminal round trip.
    func restartUnmanagedService(pid: Int32, completion: @escaping (Bool, String?) -> Void) {
        guard !snapshot.phase.isBusy else {
            completion(false, L(.opInProgress))
            return
        }
        guard snapshot.isRunning, !snapshot.isManaged else {
            completion(false, unmanagedRefusalReason())
            return
        }
        guard snapshot.pid == pid else {
            completion(false, L(.notTheServiceAnymore))
            return
        }
        let currentPort = snapshot.port
        let targetPort = port
        let previousSnapshot = snapshot
        authenticatedURL = nil
        // Same guard as a managed restart: nothing in this restart applies an
        // "unavailable" probe today, but the stop below is our own doing and
        // must never be reported as an unexpected exit.
        beginIntentionalStop()
        let completion: (Bool, String?) -> Void = { [weak self] success, message in
            self?.endIntentionalStop()
            completion(success, message)
        }
        updateSnapshot {
            $0.phase = .restarting
            $0.message = nil
        }

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            // Refuse BEFORE touching the external service: it is not ours to
            // kill if we cannot put an equivalent one back in its place.
            if let reason = self.preflightRestart(currentPort: currentPort, targetPort: targetPort) {
                DispatchQueue.main.async {
                    self.updateSnapshot {
                        let installedPath = $0.dshPath
                        let installedVersion = $0.dshVersion
                        $0 = previousSnapshot
                        $0.dshPath = installedPath
                        $0.dshVersion = installedVersion
                        $0.message = reason
                        $0.isManaged = false
                    }
                    completion(false, reason)
                }
                return
            }

            let outcome = self.runExternalStopScript(port: currentPort, pid: pid)
            guard case .stopped = outcome else {
                DispatchQueue.main.async {
                    self.finishUnmanagedStop(
                        outcome: outcome,
                        probe: self.probe(port: currentPort),
                        port: currentPort,
                        completion: completion
                    )
                }
                return
            }

            Thread.sleep(forTimeInterval: 0.6)
            let stoppedProbe = self.probe(port: currentPort)
            if case .indeterminate = stoppedProbe {
                // The external service was stopped, but the gate cannot confirm
                // the port is free. Do not relaunch onto a possibly occupied
                // port, and do not claim the old service is "still listening".
                DispatchQueue.main.async {
                    self.clearManagedRecord()
                    self.markStopped(
                        message: L(.restartStoppedCouldNotConfirmFree, ["port": "\(currentPort)"])
                    )
                    completion(false, self.snapshot.message)
                }
                return
            }
            guard case .unavailable = stoppedProbe else {
                DispatchQueue.main.async {
                    let message = L(.externalStillListening, ["port": "\(currentPort)"])
                    self.updateSnapshot {
                        $0.phase = .portConflict
                        $0.message = message
                        $0.isManaged = false
                    }
                    completion(false, message)
                }
                return
            }

            DispatchQueue.main.async {
                // The external service is gone. Keep no record that a later
                // poll could mistake for a process we launched: it would turn
                // the next refused launch into a false "stopped unexpectedly".
                self.clearManagedRecord()
                self.launchAndWait(stoppedBeforeLaunch: true, completion: completion)
            }
        }
    }

    private enum ExternalStopOutcome {
        case stopped
        case refused(String)
    }

    /// Explains why an external stop/restart request was rejected, so the alert
    /// names the real condition instead of a generic failure.
    private func unmanagedRefusalReason() -> String {
        switch snapshot.phase {
        case .portConflict:
            return L(.portHeldNotHarness, ["port": "\(snapshot.port)"])
        case .running:
            return L(.startedByUsUseNormal)
        default:
            return L(.nothingToStop)
        }
    }

    private func finishUnmanagedStop(
        outcome: ExternalStopOutcome,
        probe: ProbeResult,
        port: Int,
        completion: @escaping (Bool, String?) -> Void
    ) {
        switch outcome {
        case let .refused(reason):
            updateSnapshot {
                $0.phase = .running
                $0.message = reason
                $0.isManaged = false
            }
            completion(false, reason)
        case .stopped:
            if case .harness = probe {
                let message = L(.terminatedButStillServing, ["port": "\(port)"])
                updateSnapshot {
                    $0.phase = .portConflict
                    $0.message = message
                    $0.isManaged = false
                }
                completion(false, message)
                return
            }
            if case let .foreign(pid) = probe {
                let message = pid.map { L(.portNowHeldByPID, ["port": "\(port)", "pid": "\($0)"]) }
                    ?? L(.portNowHeldByOther, ["port": "\(port)"])
                updateSnapshot {
                    $0.phase = .portConflict
                    $0.pid = pid
                    $0.startedAt = nil
                    $0.message = message
                    $0.isManaged = false
                }
                completion(false, message)
                return
            }
            launchedProcess = nil
            launchedLogWriter = nil
            authenticatedURL = nil
            clearManagedRecord()
            markStopped(message: nil)
            completion(true, nil)
        }
    }

    private func runExternalStopScript(port: Int, pid: Int32) -> ExternalStopOutcome {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/bash")
        process.arguments = [
            "-c", Self.externalStopScript,
            "dsh-stop-external",
            "\(port)",
            "\(pid)"
        ] + Self.harnessMarkers
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe

        do {
            try process.run()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            let result = String(data: data, encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines)
                .split(separator: "\n")
                .last
                .map(String.init) ?? ""
            switch result {
            case "STOPPED":
                return .stopped
            case "NONE":
                return .refused(L(.processAlreadyGone))
            case "MULTIPLE-LISTENERS":
                return .refused(L(.severalListeners, ["port": "\(port)"]))
            case "NOT-LISTENER":
                return .refused(L(.pidNotListener, ["pid": "\(pid)", "port": "\(port)"]))
            case "NOT-HARNESS":
                return .refused(L(.pidNotHarness, ["pid": "\(pid)"]))
            case "FORBIDDEN":
                return .refused(L(.pidBelongsToOtherUser, ["pid": "\(pid)"]))
            default:
                return .refused(result.isEmpty ? L(.failedToStopExternal) : result)
            }
        } catch {
            return .refused(error.localizedDescription)
        }
    }

    private static func commandLine(for pid: Int32) -> String? {
        guard let output = Self.shared.runHelper(executable: "/bin/ps",
                                                 arguments: ["-p", "\(pid)", "-o", "command="]),
              !output.isEmpty else { return nil }
        return output
    }

    /// Ends a Start or Restart that stopped at the launch gate because that
    /// gate could not answer. Nothing was started. The caller says whether it
    /// had already stopped the service: then that is reported, and nothing is
    /// left running. Otherwise the phase that the Start overwrote is put back,
    /// because nothing was probed, stopped or started that could change it.
    private func refuseLaunchOnUnansweredGate(stoppedBeforeLaunch: Bool, previousPhase: ServicePhase, port: Int,
                                               completion: (Bool, String?) -> Void) {
        if stoppedBeforeLaunch {
            // The record and the authenticated URL were already dropped by the
            // caller that stopped the service, before its launch gate ran.
            markStopped(message: L(.restartStoppedCouldNotConfirmFree, ["port": "\(port)"]))
        } else {
            updateSnapshot {
                $0.phase = previousPhase
                $0.message = L(.portCouldNotConfirmFree, ["port": "\(port)"])
            }
        }
        completion(false, snapshot.message)
    }

    /// `stoppedBeforeLaunch` is true when the caller stopped the service to
    /// get here. `previousPhase` is the phase a Start overwrote, so a refused
    /// Start can put it back instead of claiming a state that was never probed.
    private func launchAndWait(stoppedBeforeLaunch: Bool = false, previousPhase: ServicePhase? = nil,
                               completion: @escaping (Bool, String?) -> Void) {
        // Captured on the main queue. The gate's refusal reads them back there,
        // so a Start that overwrote a phase can put it back.
        let stoppedBeforeLaunch = stoppedBeforeLaunch
        let launchPreviousPhase = previousPhase ?? snapshot.phase
        let currentPort = port
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            guard let dshPath = self.findDshBinary() else {
                DispatchQueue.main.async {
                    let message = L(.dshNotInstalled, ["command": Self.installCommand])
                    self.updateSnapshot {
                        $0.phase = .error
                        $0.dshPath = nil
                        $0.dshVersion = nil
                        $0.message = message
                    }
                    completion(false, message)
                }
                return
            }

            let existingProbe = self.probe(port: currentPort)
            if case .indeterminate = existingProbe {
                // The launch gate cannot answer. Nothing was started, and the
                // busy phase must end here, because the poll applies no probe
                // while busy.
                DispatchQueue.main.async {
                    self.refuseLaunchOnUnansweredGate(stoppedBeforeLaunch: stoppedBeforeLaunch,
                                                       previousPhase: launchPreviousPhase,
                                                       port: currentPort, completion: completion)
                }
                return
            }
            guard case .unavailable = existingProbe else {
                DispatchQueue.main.async {
                    self.applyProbe(existingProbe, port: currentPort)
                    completion(false, self.snapshot.message ?? L(.portAlreadyInUse, ["port": "\(currentPort)"]))
                }
                return
            }
            // Only discard the old URL when it is safe to attempt a new launch.
            DispatchQueue.main.async { self.authenticatedURL = nil }
            let version = self.readDshVersion(at: dshPath)
            do {
                let launchedAt = Date()
                let (process, logger) = try self.launchProcess(path: dshPath, port: currentPort)
                var finalProbe: ProbeResult = .unavailable
                for _ in 0..<30 {
                    Thread.sleep(forTimeInterval: 0.5)
                    finalProbe = self.probe(port: currentPort)
                    if finalProbe.isHarness { break }
                    if case .foreign = finalProbe, !process.isRunning { break }
                }
                // All failed probes must tear down our newly spawned Web on
                // this background queue before dropping its persisted identity.
                // Otherwise a TERM-ignoring process also strands the logger lock.
                // `lsof` can come back without a listener PID although the harness
                // answered. Then a child of ours that is still alive is the only
                // candidate listener, so keep it rather than kill a healthy Web.
                if case let .harness(pid, _) = finalProbe,
                   pid == process.processIdentifier || (pid == nil && process.isRunning) {
                    // Our real Web owns the listener; keep it and its logger.
                } else {
                    Self.terminateFailedLaunch(process)
                }
                let launchAuthenticatedURL = logger.authenticatedURL

                DispatchQueue.main.async {
                    self.launchedProcess = process
                    self.launchedLogWriter = logger
                    switch finalProbe {
                    case let .harness(pid, detectedStart):
                        // An unidentified listener is only ours while the child
                        // we spawned is still alive; once it has exited, someone
                        // else owns the port.
                        guard pid == process.processIdentifier || (pid == nil && process.isRunning) else {
                            self.clearManagedRecord()
                            let message = L(.portServedByOther, ["port": "\(currentPort)"])
                            self.updateSnapshot {
                                $0.phase = .portConflict
                                $0.port = currentPort
                                $0.pid = pid
                                $0.startedAt = detectedStart
                                $0.message = message
                                $0.isManaged = false
                            }
                            completion(false, message)
                            return
                        }
                        // Store the *process's* start time, not the moment we
                        // called spawn: probes compare this against `ps etime`,
                        // and using our own call time would fold node's cold
                        // start into the comparison. A slow start would then
                        // look like PID reuse and silently demote a healthy
                        // managed service to external.
                        let record = ManagedServiceRecord(
                            pid: process.processIdentifier,
                            port: currentPort,
                            startedAt: detectedStart ?? launchedAt,
                            executablePath: dshPath,
                            dshVersion: version
                        )
                        self.saveManagedRecord(record)
                        self.authenticatedURL = launchAuthenticatedURL
                        self.updateSnapshot {
                            $0.phase = .running
                            $0.port = currentPort
                            $0.pid = process.processIdentifier
                            $0.startedAt = detectedStart ?? launchedAt
                            $0.message = SettingsManager.shared.port == currentPort
                                ? nil
                                : L(.portChangedRestartToApply, ["port": "\(SettingsManager.shared.port)"])
                            $0.isManaged = true
                            $0.runningDshVersion = version
                        }
                        // The launch version belongs to this process. A newer
                        // installation may already have been detected while it
                        // started; refresh disk state without rolling it back.
                        self.detectDshInstallation()
                        completion(true, nil)
                    case let .foreign(pid):
                        self.clearManagedRecord()
                        // The child we just spawned owns the listener but never
                        // answered as the harness: it is unready, not a squatter.
                        // An unidentified listener is only ours while the child
                        // is still alive; once it has exited, someone else owns the port.
                        guard pid == process.processIdentifier || (pid == nil && process.isRunning) else {
                            let message = pid.map { L(.portUsedByPID, ["port": "\(currentPort)", "pid": "\($0)"]) }
                                ?? L(.portAlreadyInUse, ["port": "\(currentPort)"])
                            self.updateSnapshot {
                                $0.phase = .portConflict
                                $0.pid = pid
                                $0.startedAt = nil
                                $0.message = message
                                $0.isManaged = false
                            }
                            completion(false, message)
                            return
                        }
                        let message = L(.serviceNotReady, ["port": "\(currentPort)"])
                        self.updateSnapshot {
                            $0.phase = .error
                            $0.pid = nil
                            $0.startedAt = nil
                            $0.message = message
                            $0.isManaged = false
                        }
                        completion(false, message)
                    // A closed port and an unanswered one both mean the child
                    // we spawned never answered: unready, never a port conflict.
                    case .indeterminate, .unavailable:
                        self.clearManagedRecord()
                        let message = L(.serviceNotReady, ["port": "\(currentPort)"])
                        self.updateSnapshot {
                            $0.phase = .error
                            $0.pid = nil
                            $0.startedAt = nil
                            $0.message = message
                            $0.isManaged = false
                        }
                        completion(false, message)
                    }
                }
            } catch {
                // A failed launch must not leave the app busy: the caller may be a
                // restart, whose busy phase otherwise waits for a probe that the
                // busy poll never applies.
                DispatchQueue.main.async {
                    let message = L(.launchFailed, ["reason": error.localizedDescription])
                    self.updateSnapshot {
                        $0.phase = .error
                        $0.message = message
                    }
                    completion(false, message)
                }
            }
        }
    }

    private func launchProcess(path: String, port: Int) throws -> (Process, LogWriterProcess) {
        let logger = try LogWriterProcess.start(logURL: logFileURL, port: port)
        // Web owns its copied stdout/stderr descriptors after spawn; Bar must
        // not keep a write end alive or prevent the logger from seeing EOF.
        defer { logger.closeParentPipeHandles() }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: path)
        process.arguments = ["web", "--no-open"] + (port == 3080 ? [] : ["--port", "\(port)"])
        process.environment = Self.commandEnvironment()
        process.standardOutput = logger.outputHandle
        process.standardError = logger.outputHandle
        do {
            try process.run()
            try "\(process.processIdentifier)\n".write(
                to: pidFileURL,
                atomically: true,
                encoding: .utf8
            )
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: pidFileURL.path)
            return (process, logger)
        } catch {
            Self.terminateFailedLaunch(process)
            throw error
        }
    }

    /// Only for a Process spawned by this launch, never for a discovered PID.
    /// Run on the launch queue, not the main UI thread.
    private static func terminateFailedLaunch(_ process: Process) {
        guard process.isRunning else { return }
        process.terminate()
        let deadline = ProcessInfo.processInfo.systemUptime + 2
        while process.isRunning, ProcessInfo.processInfo.systemUptime < deadline {
            Thread.sleep(forTimeInterval: 0.02)
        }
        if process.isRunning { kill(process.processIdentifier, SIGKILL) }
        process.waitUntilExit()
    }

    private func runStopScript(port: Int) -> StopResult {
        let startEpoch = managedRecord.map { "\(Int($0.startedAt.timeIntervalSince1970))" } ?? ""
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/bash")
        process.arguments = [
            "-c", Self.stopScript,
            "dsh-stop",
            pidFileURL.path,
            "\(port)",
            startEpoch
        ]
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe

        do {
            try process.run()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            let result = String(data: data, encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines)
                .split(separator: "\n")
                .last
                .map(String.init) ?? ""
            switch result {
            case "STOPPED": return .stopped
            case "FOREIGN-LISTENER", "UNVERIFIED-PID": return .foreign
            case "NONE": return .none
            default: return .failed(result)
            }
        } catch {
            return .failed(error.localizedDescription)
        }
    }

    private func finishStop(
        result: StopResult,
        probe: ProbeResult,
        port: Int,
        completion: @escaping (Bool, String?) -> Void
    ) {
        switch (result, probe) {
        case (_, .harness):
            applyProbe(probe, port: port)
            let message = L(.stillResponding, ["port": "\(port)"])
            updateSnapshot {
                $0.phase = .error
                $0.message = message
            }
            completion(false, message)
        case (.foreign, _), (_, .foreign):
            if case .none = result, managedProcessIsAlive() {
                // The script found no listener to kill and something still
                // answers the port, but the recorded process is alive and not
                // listening (`serviceUnreachable`): end it by identity before
                // deciding anything from the probe.
                terminateUnreachableProcess()
                launchedProcess = nil
                launchedLogWriter = nil
                authenticatedURL = nil
                clearManagedRecord()
                markStopped(message: nil)
                completion(true, nil)
                return
            }
            if case .foreign = probe {
                // A failed HTTP probe is not proof that the owned process left.
                applyProbe(probe, port: port)
                completion(false, snapshot.message)
                return
            }
            let message = L(.portUsedByAnotherApp, ["port": "\(port)"])
            authenticatedURL = nil
            clearManagedRecord()
            updateSnapshot {
                $0.phase = .portConflict
                $0.startedAt = nil
                $0.message = message
                $0.isManaged = false
            }
            completion(false, message)
        case let (.failed(reason), _):
            let message = reason.isEmpty ? L(.failedToStopService) : reason
            updateSnapshot {
                $0.phase = .error
                $0.message = message
            }
            completion(false, message)
        case (_, .indeterminate):
            // The script claims it stopped the service, but the post-stop probe
            // could not answer whether the port is free. A refusal is the only
            // verdict that may release the port, so an unanswered question
            // proves nothing: nothing is terminated, the launched handles and
            // the managed record stay exactly as they are, and the next poll
            // decides. Only the phase and the message change.
            unconfirmedStopPending = true
            let message = L(.restartStoppedCouldNotConfirmFree, ["port": "\(port)"])
            updateSnapshot {
                $0.phase = .error
                $0.message = message
            }
            completion(false, message)
        default:
            // The stop script only kills the recorded PID when it is still the
            // listener. An unreachable process (`serviceUnreachable`) is not
            // listening, so the script answers NONE and leaves it alive: end
            // it by identity here, the way a failed launch is cleaned up.
            terminateUnreachableProcess()
            launchedProcess = nil
            launchedLogWriter = nil
            authenticatedURL = nil
            // Drop the persisted identity too, so a later launch never probes or
            // claims a port that this app has already released.
            clearManagedRecord()
            markStopped(message: nil)
            completion(true, nil)
        }
    }

    /// Ends a managed process that outlived its port. It is ours (`Process`
    /// object or matching start time), so it is signalled directly; a process
    /// whose identity no longer matches is left alone. Runs on the main queue
    /// after `runStopScript`, which never blocks longer than its own deadline.
    private func terminateUnreachableProcess() {
        guard managedProcessIsAlive(), let pid = managedRecord?.pid else { return }
        if let launchedProcess, launchedProcess.processIdentifier == pid {
            Self.terminateFailedLaunch(launchedProcess)
        } else if kill(pid, SIGKILL) == 0 {
            // A record restored from disk has no `Process` object to wait on.
            let deadline = ProcessInfo.processInfo.systemUptime + Self.helperKillGrace
            while kill(pid, 0) == 0, ProcessInfo.processInfo.systemUptime < deadline {
                Thread.sleep(forTimeInterval: 0.02)
            }
        }
    }

    private static let stopScript = """
    PIDFILE="$1"; PORT="$2"; START_EPOCH="$3"
    export PATH="/usr/sbin:/sbin:/usr/bin:/bin:/opt/homebrew/bin:$PATH"

    etime_seconds() {
      t="$1"
      [ -n "$t" ] || { echo ""; return; }
      # Validate the complete shape before splitting: Bash otherwise accepts
      # empty fields, variable names and expressions as arithmetic operands.
      case "$t" in
        *-*) [[ "$t" =~ ^[0-9]+-[0-9]+:[0-9]+:[0-9]+$ ]] || { echo ""; return; } ;;
        *) [[ "$t" =~ ^[0-9]+:[0-9]+(:[0-9]+)?$ ]] || { echo ""; return; } ;;
      esac
      d=0
      case "$t" in
        *-*) d="${t%%-*}"; t="${t#*-}" ;;
      esac
      oldIFS="$IFS"; IFS=:
      set -- $t
      IFS="$oldIFS"
      case $# in
        3) echo $(( 10#$d * 86400 + 10#$1 * 3600 + 10#$2 * 60 + 10#$3 )) ;;
        2) echo $(( 10#$d * 86400 + 10#$1 * 60 + 10#$2 )) ;;
        *) echo "" ;;
      esac
    }

    # Only the process this app recorded is a candidate. Anything else on the
    # port is reported as foreign and left completely alone.
    p=""
    if [ -f "$PIDFILE" ]; then
      candidate=$(tr -dc '0-9' < "$PIDFILE" 2>/dev/null || true)
      if [ -n "$candidate" ] && kill -0 "$candidate" 2>/dev/null; then
        listeners=$(lsof -ti :"$PORT" -sTCP:LISTEN 2>/dev/null || true)
        case " $listeners " in
          *" $candidate "*) p="$candidate" ;;
        esac
      fi
    fi

    if [ -z "$p" ]; then
      rm -f "$PIDFILE"
      if [ -n "$(lsof -ti :"$PORT" -sTCP:LISTEN 2>/dev/null || true)" ]; then
        echo "FOREIGN-LISTENER"; exit 5
      fi
      echo "NONE"; exit 4
    fi

    # Guard against PID reuse: the live process start time must match the
    # recorded launch time, otherwise this is a different process. A missing
    # fingerprint is treated as unverifiable rather than as "no check needed".
    if [ -z "$START_EPOCH" ]; then
      echo "UNVERIFIED-PID"; exit 6
    fi
    actual=$(ps -p "$p" -o etime= 2>/dev/null | tr -d ' ')
    actual_s=$(etime_seconds "$actual")
    if [ -z "$actual_s" ]; then
      echo "UNVERIFIED-PID"; exit 6
    fi
    now=$(date +%s)
    expected=$(( now - START_EPOCH ))
    drift=$(( actual_s - expected ))
    [ "$drift" -lt 0 ] && drift=$(( -drift ))
    if [ "$drift" -gt 30 ]; then
      echo "UNVERIFIED-PID"; exit 6
    fi

    kill "$p" 2>/dev/null || true
    i=0
    while [ $i -lt 20 ]; do
      kill -0 "$p" 2>/dev/null || break
      sleep 0.15
      i=$((i + 1))
    done
    if kill -0 "$p" 2>/dev/null; then
      kill -9 "$p" 2>/dev/null || true
      sleep 0.3
    fi
    rm -f "$PIDFILE"
    echo "STOPPED"
    exit 0
    """

    /// Terminates a service the user explicitly confirmed, even though DSH Bar
    /// did not start it. Safety comes from re-checking, inside the script, that
    /// the caller-supplied PID owns its process, is the *only* listener on the
    /// port, and really answers as DeepSeek Harness.
    private static let externalStopScript = """
    PORT="$1"; PID="$2"
    export PATH="/usr/sbin:/sbin:/usr/bin:/bin:/opt/homebrew/bin:$PATH"

    alive() {
      st=$(ps -p "$1" -o stat= 2>/dev/null | tr -d ' ')
      [ -n "$st" ] || return 1
      case "$st" in Z*) return 1 ;; esac
      return 0
    }

    is_harness_http() {
      # dsh 0.3's pairing tag sits past 4 KB of inline CSS; markers come from harnessMarkers.
      body=$(curl -s --max-time 2 "http://127.0.0.1:$PORT/" 2>/dev/null | head -c 65536 | LC_ALL=C tr 'A-Z' 'a-z')
      for marker in "$@"; do
        [ -n "$marker" ] || continue
        case "$body" in
          *"$marker"*) return 0 ;;
        esac
      done
      return 1
    }

    case "$PID" in
      ''|*[!0-9]*) echo "NO-PID"; exit 9 ;;
    esac
    shift 2
    alive "$PID" || { echo "NONE"; exit 4; }

    owner=$(ps -p "$PID" -o user= 2>/dev/null | tr -d ' ')
    [ "$owner" = "$(id -un)" ] || { echo "FORBIDDEN"; exit 7; }

    listeners=$(lsof -ti :"$PORT" -sTCP:LISTEN 2>/dev/null || true)
    [ -n "$listeners" ] || { echo "NONE"; exit 4; }

    case " $listeners " in
      *" $PID "*) ;;
      *) echo "NOT-LISTENER"; exit 8 ;;
    esac

    count=$(echo "$listeners" | wc -l | tr -d ' ')
    [ "$count" = "1" ] || { echo "MULTIPLE-LISTENERS"; exit 10; }

    is_harness_http "$@" || { echo "NOT-HARNESS"; exit 11; }

    kill "$PID" 2>/dev/null || true
    i=0
    while [ $i -lt 20 ]; do
      alive "$PID" || break
      sleep 0.15
      i=$((i + 1))
    done
    if alive "$PID"; then
      kill -9 "$PID" 2>/dev/null || true
      sleep 0.3
    fi

    alive "$PID" && { echo "STILL-RUNNING"; exit 12; }
    echo "STOPPED"
    exit 0
    """

    // MARK: - Unexpected exit and recovery

    /// A service we started vanished without being asked to. Notify, then try a
    /// bounded restart. External services are deliberately never resurrected:
    /// their lifetime belongs to the terminal that started them, where a
    /// deliberate Ctrl-C is indistinguishable from a crash.
    private func handleUnexpectedExit(pid: Int32?, port: Int) {
        lastUnexpectedExit = Date()
        lastUnexpectedExitPID = pid
        let description = pid.map { L(.pidLabel, ["pid": "\($0)"]) } ?? L(.theService)
        let message = L(.stoppedUnexpectedly, ["who": description, "port": "\(port)"])
        updateSnapshot {
            $0.phase = .stopped
            $0.message = message
        }
        ServiceNotifier.shared.notifyUnexpectedExit(pid: pid, port: port)
        scheduleAutoRestart()
    }

    private func scheduleAutoRestart() {
        guard autoRestartEnabled else { return }
        pruneAutoRestartAttempts()
        guard autoRestartAttempts.count < Self.autoRestartMaxAttempts else {
            // Already recovered as often as we allow in this window. Stop, and
            // record it durably instead of looping forever.
            recoverySuspended = true
            updateSnapshot {
                $0.message = L(.keepsStopping, [
                    "attempts": "\(Self.autoRestartMaxAttempts)",
                    "minutes": "\(Int(Self.autoRestartWindow / 60))"
                ])
            }
            ServiceNotifier.shared.notifyGaveUp()
            return
        }

        let index = min(autoRestartAttempts.count, Self.autoRestartBackoff.count - 1)
        let delay = Self.autoRestartBackoff[index]
        autoRestartAttempts.append(Date())

        let item = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.autoRestartWorkItem = nil
            // The user may have started it themselves, or stopped everything, in
            // the meantime. Only act if the service is still down.
            guard !self.snapshot.isRunning, !self.snapshot.phase.isBusy else { return }
            self.beginLaunch(acknowledgeCrash: false) { success, message in
                if success {
                    ServiceNotifier.shared.notifyAutoRestarted(
                        attempt: self.autoRestartAttempts.count
                    )
                } else {
                    ServiceNotifier.shared.notifyUnexpectedExit(pid: nil, port: self.port)
                    self.scheduleAutoRestart()
                }
            }
        }
        autoRestartWorkItem = item
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: item)
    }

    /// Drops attempts that fell outside the rate-limit window.
    private func pruneAutoRestartAttempts() {
        let cutoff = Date().addingTimeInterval(-Self.autoRestartWindow)
        autoRestartAttempts.removeAll { $0 < cutoff }
    }

    /// Cancels a queued recovery. Called whenever the user takes control, so a
    /// deliberate stop is never undone by a pending automatic restart.
    func cancelPendingAutoRestart() {
        autoRestartWorkItem?.cancel()
        autoRestartWorkItem = nil
        autoRestartAttempts.removeAll()
    }

    /// Marks the next disappearance as expected. Paired with
    /// `endIntentionalStop()` on every exit path of a stop/restart.
    private func beginIntentionalStop() {
        intentionalStopInFlight = true
    }

    private func endIntentionalStop() {
        intentionalStopInFlight = false
    }

    /// Called on quit so nothing fires while the app is being torn down. The
    /// managed record is intentionally left on disk: that is what lets a later
    /// launch re-adopt a service that is still running.
    func prepareForTermination() {
        stopMonitoring()
        autoRestartWorkItem?.cancel()
        autoRestartWorkItem = nil
    }

    /// Quit path that also stops the service DSH Bar started.
    func stopServiceForQuit(completion: @escaping (Bool, String?) -> Void) {
        cancelPendingAutoRestart()
        // Phase, not the record: an unreachable managed process
        // (`serviceUnreachable`) is in the error phase, but is still ours to
        // stop, and `isManaged` stays true while its record is kept.
        guard snapshot.isManaged else {
            // Nothing of ours is running; quitting must not touch a service the
            // user started elsewhere.
            completion(true, nil)
            return
        }
        stopService(completion: completion)
    }

    // MARK: - User Actions

    func openBrowser() {
        // Retained credentials are private until health and identity match again.
        guard snapshot.isRunning, snapshot.isManaged, let record = managedRecord,
              record.port == snapshot.port, record.pid == snapshot.pid,
              let startedAt = snapshot.startedAt,
              abs(startedAt.timeIntervalSince(record.startedAt)) < 5 else {
            BrowserLauncher.shared.open(baseUrl)
            return
        }
        let currentLaunchURL = snapshot.pid == launchedProcess?.processIdentifier
            ? launchedLogWriter?.authenticatedURL : nil
        let url = authenticatedURL ?? currentLaunchURL ?? baseUrl
        BrowserLauncher.shared.open(url.port == snapshot.port ? url : baseUrl)
    }

    /// Replaces the process token in log text so the exported/shared view never
    /// leaks it. Used by the live log window and the log redaction preview.
    static func redactingProcessTokens(in text: String) -> String {
        guard let regex = try? NSRegularExpression(
            pattern: "(https?://(?:127\\.0\\.0\\.1|localhost):[0-9]+(?:/[^\\s\\\"'?#]*)?)[?][^\\s\\\"']*",
            options: [.caseInsensitive]
        ) else {
            return text
        }
        return regex.stringByReplacingMatches(
            in: text,
            range: NSRange(text.startIndex..., in: text),
            withTemplate: "$1<redacted>"
        )
    }

    func revealLogFile() {
        let url = logFileURL
        if FileManager.default.fileExists(atPath: url.path) {
            NSWorkspace.shared.activateFileViewerSelecting([url])
        } else {
            NSWorkspace.shared.open(logDirectory)
        }
    }

    func copyURLToClipboard() {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(baseUrl.absoluteString, forType: .string)
    }

    /// A paste-ready bug report: what this machine is running, what state the
    /// service is in, and whether the hot key is actually live. It is assembled
    /// from current state and the latest environment inspection, then passed through the same
    /// token redactor the log window uses, so a captured URL can never leak the
    /// process token into a public issue.
    var diagnosticsSummary: String {
        let settings = SettingsManager.shared
        let status = HotKeyManager.shared.lastRegistrationStatus
        let hotKey = "\(settings.globalHotKeyDisplayString) (\(settings.globalHotKeyModifiers), \(settings.globalHotKeyKeyCode))"
        let hotKeyState = status.map { "FAILED (OSStatus \($0))" } ?? "registered"

        var lines = [
            "DeepSeek Harness Bar \(Self.applicationVersion)",
            "macOS \(ProcessInfo.processInfo.operatingSystemVersionString)",
            "Arch: \(Self.currentArchitecture)",
            "",
            "Service:",
            "  phase: \(snapshot.phase.rawValue)",
            "  port: \(snapshot.port)",
            "  managed by app: \(snapshot.isManaged)",
            "  pid: \(snapshot.pid.map(String.init) ?? "none")",
            "  uptime: \(snapshot.uptime.map { "\(Int($0))s" } ?? "n/a")",
            "  running DSH version (recorded at launch): \(snapshot.runningDshVersion ?? "unknown")",
            "  restart for installed version: \(snapshot.needsVersionRestart)",
            "  message: \(snapshot.message ?? "none")",
            "",
            "DSH CLI:",
            "  path: \(snapshot.dshPath ?? "not found")",
            "  version: \(snapshot.dshVersion ?? "unknown")",
            "",
            "Global hot key:",
            "  \(hotKey)",
            "  state: \(hotKeyState)",
            "",
            "Notifications: \(ServiceNotifier.shared.availability.shortDescription)",
            "Language: \(settings.language.rawValue)"
        ]
        lines += ["", "Environment inspection: \(dshDetectionComplete ? "complete" : "in progress")"]
        if let diagnostics = environmentDiagnostics {
            lines += [diagnostics.report, "", "Findings:"]
            lines += diagnostics.findings(for: snapshot).map { "  - \($0)" }
        }
        return Self.redactingProcessTokens(in: lines.joined(separator: "\n"))
    }

    func copyDiagnosticsToClipboard() {
        let summary = diagnosticsSummary
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(summary, forType: .string)
    }

    static var applicationVersion: String {
        let info = Bundle.main.infoDictionary
        let version = info?["CFBundleShortVersionString"] as? String ?? "0"
        let build = info?["CFBundleVersion"] as? String ?? version
        return "\(version) (\(build))"
    }

    private static var currentArchitecture: String {
        #if arch(arm64)
        return "arm64"
        #else
        return "x86_64"
        #endif
    }
}

/// Thread-safe holder for the result of a bounded HTTP probe. The URLSession
/// callback and the `probe(port:)` timeout path both touch it, so access is
/// serialized instead of relying on unsynchronized value capture.
private final class HTTPProbeBox {
    private let lock = NSLock()
    private var data: Data?
    private var response: HTTPURLResponse?

    func store(data: Data?, response: HTTPURLResponse?) {
        lock.lock()
        defer { lock.unlock() }
        self.data = data
        self.response = response
    }

    func snapshot() -> (data: Data?, response: HTTPURLResponse?) {
        lock.lock()
        defer { lock.unlock() }
        return (data, response)
    }
}
