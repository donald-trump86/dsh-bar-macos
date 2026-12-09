#!/usr/bin/env bash
# Truth table for the polling gate in ServiceManager.portGate.
#
# The gate decides the menu bar's phase on every 2-second tick, so a wrong
# answer is a wrong status light. The function is extracted from the real
# source rather than copied here, so a change to the implementation is what
# gets tested — a duplicated copy would happily pass while the app was broken.
#
# `portGate` answers open / closed / inconclusive, and only `closed` may be
# read as "the port is free"; `isPortListening` is the Bool wrapper over it.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SOURCE="$REPO/Sources/ServiceManager.swift"

if ! grep -q "private func isPortListening" "$SOURCE"; then
    echo "isPortListening not found in $SOURCE" >&2
    exit 1
fi

CACHE="${TMPDIR:-/tmp}/dsh-bar-probe-gate"
mkdir -p "$CACHE"
trap 'rm -rf "$CACHE"' EXIT

# Take the function verbatim, de-indent it, and drop the `private` that a
# top-level script cannot use.
sed -n '/private func isPortListening/,/^    }/p' "$SOURCE" \
    | sed -e 's/^    //' -e 's/^private func /func /' > "$CACHE/gate.swift"

# The timeout constant lives next to the function; a stale value in the test
# would hide a regression, so take that from the source too.
sed -n 's/^    private static let portProbeTimeoutMilliseconds: Int32 = /let portProbeTimeoutMilliseconds: Int32 = /p' \
    "$SOURCE" | sed 's/^    //' > "$CACHE/timeout.swift"

# The gate is three verdicts now; the Bool wrapper is kept for the callers
# that only ask "may I treat this port as free?".
sed -n '/private enum PortGate/,/^    }/p' "$SOURCE" \
    | sed -e 's/^    //' -e 's/^private enum /enum /' > "$CACHE/verdict.swift"
sed -n '/private func portGate(/,/^    }/p' "$SOURCE" \
    | sed -e 's/^    //' -e 's/^private func /func /' > "$CACHE/three-way.swift"

if [[ ! -s "$CACHE/gate.swift" || ! -s "$CACHE/verdict.swift" || ! -s "$CACHE/three-way.swift" \
      || ! -s "$CACHE/timeout.swift" ]]; then
    echo "could not extract the gate or its timeout from $SOURCE" >&2
    exit 1
fi

# The functions refer to the constant as `Self.…` because they live on the
# class in the app; a top-level script has no `Self`.
sed -i '' 's/Self\.portProbeTimeoutMilliseconds/portProbeTimeoutMilliseconds/' \
    "$CACHE/gate.swift" "$CACHE/three-way.swift"

cat > "$CACHE/main.swift" <<'SWIFT'
import Foundation

SWIFT
cat "$CACHE/timeout.swift" "$CACHE/verdict.swift" "$CACHE/three-way.swift" "$CACHE/gate.swift" >> "$CACHE/main.swift"
cat >> "$CACHE/main.swift" <<'SWIFT'

func listener(_ port: UInt16) -> Int32 {
    let fd = socket(AF_INET, SOCK_STREAM, 0)
    var addr = sockaddr_in()
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_port = port.bigEndian
    addr.sin_addr.s_addr = inet_addr("127.0.0.1")
    withUnsafePointer(to: &addr) { pointer in
        pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { generic in
            _ = bind(fd, generic, socklen_t(MemoryLayout<sockaddr_in>.size))
            _ = listen(fd, 1)
        }
    }
    return fd
}

// `listener` never accepts, so every connection made here stays queued in
// the kernel's accept backlog until the listener is closed.
func fillBacklog(_ port: Int) -> [Int32] {
    var held: [Int32] = []
    for _ in 0..<2 {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = UInt16(port).bigEndian
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        _ = withUnsafePointer(to: &addr) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { generic in
                Darwin.connect(fd, generic, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        held.append(fd)
    }
    return held
}

let closedPort = 45711
let livePort = 45712
let buriedPort = 45713

// Nothing is bound: the gate must report "nothing here" so the stopped state
// costs one syscall and no lsof fork.
assert(portGate(closedPort) == .closed, "closed port was not reported as closed")
assert(!isPortListening(closedPort), "closed port reported as listening")

// A real listener: the gate must let the probe through to the HTTP check.
// `listener` never accepts and `listen(fd, 1)` holds one queued connection, so
// a second connect to the same socket is reset (see the backlog check below).
// Each live check therefore gets its own listener.
let server = listener(UInt16(livePort))
assert(portGate(livePort) == .open, "live listener not detected as open")

// Closing it again must flip straight back, with no cached result to go stale.
close(server)
assert(portGate(livePort) == .closed, "closed-after-listen still reported as open")

// The Bool wrapper follows the same verdict.
let wrapped = listener(UInt16(livePort))
assert(isPortListening(livePort), "live listener not detected")

close(wrapped)
assert(!isPortListening(livePort), "closed-after-listen still reported as listening")

// A refused connect on loopback returns immediately rather than consuming the
// whole poll timeout; if this regresses, every stopped tick costs 200ms.
let started = Date()
for _ in 0..<20 { _ = portGate(closedPort) }
let perProbe = Date().timeIntervalSince(started) / 20
assert(perProbe < 0.05, "refused probe too slow: \(perProbe)s")

// A full accept backlog is a live service that cannot take the connection
// right now. The gate must not call that "nobody is listening". Measured on
// macOS: the kernel resets the surplus connection, so this is the SO_ERROR
// branch answering with ECONNRESET — an error that is not a refusal.
let buried = listener(UInt16(buriedPort))
let held = fillBacklog(buriedPort)   // two sockets that connect and are never accepted or closed
assert(portGate(buriedPort) == .inconclusive, "full accept backlog was not reported as inconclusive")
held.forEach { close($0) }
close(buried)

// Known limits on this machine (measured: a loopback connect to a closed port
// always returns EINPROGRESS, and the refusal arrives through SO_ERROR):
// - The timeout half of the poll branch (poll returning 0, or EINTR) is never
//   exercised. Testing it needs a firewall rule to drop SYNs to 127.0.0.1,
//   which is not something a test should do to the machine it runs on.
// - The connect-errno branch is never exercised, so a bug that reads a
//   refused or foreign connect error wrongly still passes.
// The SO_ERROR half is exercised: with 0 by the live listener, with
// ECONNREFUSED by the closed port and with ECONNRESET by the full backlog.
print("PASS")
SWIFT

MODULE_CACHE="${CLANG_MODULE_CACHE_PATH:-$CACHE/modulecache}"
mkdir -p "$MODULE_CACHE"
# Not -O: the optimiser compiles every `assert` out, which would leave a
# script that cannot fail however wrong the gate is.
swiftc -Onone -module-cache-path "$MODULE_CACHE" "$CACHE/main.swift" -o "$CACHE/probe-gate" 2>"$CACHE/build.log" || {
    echo "could not compile the gate check:" >&2
    cat "$CACHE/build.log" >&2
    exit 1
}

"$CACHE/probe-gate"
