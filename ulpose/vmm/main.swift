// ulpose-vmm: one process runs one Linux microVM on Apple's Virtualization framework.
//   ulpose-vmm <dir>      reads <dir>/vm.json, serves <dir>/ssh.sock (guest VSOCK port 22) and <dir>/ctl.sock
import Foundation
import Virtualization

struct Config: Codable {
    struct Disk: Codable { var path: String; var readOnly: Bool }
    struct Share: Codable { var tag: String; var path: String; var readOnly: Bool }
    var kernel, initrd, cmdline, mac, machineID: String
    var cpus, idleSeconds: Int
    var memoryMB, balloonMB: UInt64
    var disks: [Disk]
    var shares: [Share]
    var net, rosetta, nested, discardOnIdle: Bool
}

func fail(_ msg: String) -> Never {
    FileHandle.standardError.write("ulpose-vmm: \(msg)\n".data(using: .utf8)!)
    exit(1)
}

func makeConfiguration(_ c: Config, _ dir: URL) throws -> VZVirtualMachineConfiguration {
    let v = VZVirtualMachineConfiguration()
    v.cpuCount = c.cpus
    v.memorySize = c.memoryMB << 20

    let boot = VZLinuxBootLoader(kernelURL: URL(fileURLWithPath: c.kernel))
    boot.initialRamdiskURL = URL(fileURLWithPath: c.initrd)
    boot.commandLine = c.cmdline
    v.bootLoader = boot

    let platform = VZGenericPlatformConfiguration()
    if let d = Data(base64Encoded: c.machineID), let id = VZGenericMachineIdentifier(dataRepresentation: d) {
        platform.machineIdentifier = id
    }
    if c.nested, #available(macOS 15, *) { platform.isNestedVirtualizationEnabled = true }
    v.platform = platform

    v.storageDevices = try c.disks.map {
        // .fsync keeps ext4 barriers honest without paying for F_FULLFSYNC on every flush.
        VZVirtioBlockDeviceConfiguration(attachment: try VZDiskImageStorageDeviceAttachment(
            url: URL(fileURLWithPath: $0.path), readOnly: $0.readOnly,
            cachingMode: .automatic, synchronizationMode: .fsync))
    }
    v.directorySharingDevices = c.shares.map {
        let fs = VZVirtioFileSystemDeviceConfiguration(tag: $0.tag)
        fs.share = VZSingleDirectoryShare(directory: VZSharedDirectory(url: URL(fileURLWithPath: $0.path), readOnly: $0.readOnly))
        return fs
    }
    if c.rosetta {
        let fs = VZVirtioFileSystemDeviceConfiguration(tag: "rosetta")
        fs.share = try VZLinuxRosettaDirectoryShare()
        v.directorySharingDevices.append(fs)
    }
    if c.net {
        let n = VZVirtioNetworkDeviceConfiguration()
        n.attachment = VZNATNetworkDeviceAttachment()
        guard let mac = VZMACAddress(string: c.mac) else { fail("bad MAC \(c.mac)") }
        n.macAddress = mac
        v.networkDevices = [n]
    }
    let log = dir.appendingPathComponent("console.log")
    FileManager.default.createFile(atPath: log.path, contents: nil)
    let console = VZVirtioConsoleDeviceSerialPortConfiguration()
    console.attachment = VZFileHandleSerialPortAttachment(
        fileHandleForReading: nil, fileHandleForWriting: try FileHandle(forWritingTo: log))
    v.serialPorts = [console]
    v.socketDevices = [VZVirtioSocketDeviceConfiguration()]
    v.memoryBalloonDevices = [VZVirtioTraditionalMemoryBalloonDeviceConfiguration()]
    v.entropyDevices = [VZVirtioEntropyDeviceConfiguration()]
    try v.validate()
    return v
}

func listen(_ url: URL, _ onAccept: @escaping (Int32) -> Void) -> DispatchSourceRead {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let path = url.path.utf8CString
    guard path.count <= MemoryLayout.size(ofValue: addr.sun_path) else { fail("socket path too long: \(url.path)") }
    withUnsafeMutableBytes(of: &addr.sun_path) { p in path.withUnsafeBytes { p.copyMemory(from: $0) } }
    unlink(url.path)
    let ok = withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
    }
    guard ok == 0, Darwin.listen(fd, 64) == 0 else { fail("cannot listen on \(url.path): \(String(cString: strerror(errno)))") }
    let src = DispatchSource.makeReadSource(fileDescriptor: fd, queue: .main)
    src.setEventHandler {
        let c = accept(fd, nil, nil)
        if c >= 0 { onAccept(c) }
    }
    src.resume()
    return src
}

/// Copies both directions until each side has closed, passing half-closes through.
func relay(_ a: Int32, _ b: Int32, done: @escaping () -> Void) {
    let group = DispatchGroup()
    for (from, to) in [(a, b), (b, a)] {
        group.enter()
        Thread.detachNewThread {
            let size = 65536
            let buf = UnsafeMutableRawPointer.allocate(byteCount: size, alignment: 16)
            defer { buf.deallocate(); shutdown(to, SHUT_WR); shutdown(from, SHUT_RD); group.leave() }
            while true {
                let n = read(from, buf, size)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 { return }
                var off = 0
                while off < n {
                    let w = write(to, buf + off, n - off)
                    if w < 0 && errno == EINTR { continue }
                    if w <= 0 { return }
                    off += w
                }
            }
        }
    }
    group.notify(queue: .main, execute: done)
}

final class Runner: NSObject, VZVirtualMachineDelegate {
    let vm: VZVirtualMachine
    let cfg: Config
    let state: URL
    var sources: [DispatchSourceRead] = []
    var active = 0
    var idleSince = Date()

    init(_ cfg: Config, _ dir: URL) throws {
        self.cfg = cfg
        state = dir.appendingPathComponent("state.vzsave")
        let conf = try makeConfiguration(cfg, dir)
        vm = VZVirtualMachine(configuration: conf)
        super.init()
        vm.delegate = self
        // Sockets exist before the guest is up: early clients simply wait in connectGuest.
        sources = [listen(dir.appendingPathComponent("ssh.sock")) { [unowned self] in self.connectGuest($0) },
                   listen(dir.appendingPathComponent("ctl.sock")) { [unowned self] in self.control($0) }]
    }

    func start() {
        if FileManager.default.fileExists(atPath: state.path) {
            vm.restoreMachineStateFrom(url: state) { err in
                // A saved state matches the disk only once; a second restore would corrupt it.
                try? FileManager.default.removeItem(at: self.state)
                if let err { fail("restore failed: \(err)") }
                self.vm.resume { if case .failure(let e) = $0 { fail("resume failed: \(e)") } }
            }
        } else {
            vm.start {
                if case .failure(let e) = $0 { fail("start failed: \(e)") }
                // Memory the guest has touched never returns to macOS, so hold it back from the start: the guest
                // deflates the balloon by itself when it would otherwise run out (VIRTIO_BALLOON_F_DEFLATE_ON_OOM).
                if self.cfg.balloonMB > 0 {
                    (self.vm.memoryBalloonDevices[0] as! VZVirtioTraditionalMemoryBalloonDevice).targetVirtualMachineMemorySize = self.cfg.balloonMB << 20
                }
            }
        }
        if cfg.idleSeconds > 0 {
            let t = DispatchSource.makeTimerSource(queue: .main)
            t.schedule(deadline: .now() + 1, repeating: 1)
            t.setEventHandler { [unowned self] in
                if self.active == 0, Date().timeIntervalSince(self.idleSince) > Double(self.cfg.idleSeconds) {
                    print("idle for \(self.cfg.idleSeconds)s, stopping")
                    if self.cfg.discardOnIdle { self.vm.stop { _ in exit(0) } } else { self.shutdown() }
                }
            }
            t.resume()
            idleTimer = t
        }
    }
    var idleTimer: DispatchSourceTimer?
    var closing: VZVirtioSocketConnection?  // dropping it would reset the connection before the guest reacts

    var sock: VZVirtioSocketDevice { vm.socketDevices[0] as! VZVirtioSocketDevice }

    func connectGuest(_ client: Int32, port: UInt32 = 22, until deadline: Date = Date() + 30) {
        guard vm.state == .running else {
            if Date() > deadline { close(client); return }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.005) { self.connectGuest(client, port: port, until: deadline) }
            return
        }
        sock.connect(toPort: port) { result in
            switch result {
            case .success(let conn):
                self.active += 1
                relay(client, conn.fileDescriptor) {
                    close(client); conn.close()
                    self.active -= 1; self.idleSince = Date()
                }
            case .failure:
                if Date() > deadline { close(client); return }
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.005) { self.connectGuest(client, port: port, until: deadline) }
            }
        }
    }

    /// Asks the guest to sync and power off (VSOCK port 23); pulls the plug after 5s.
    func shutdown() {
        guard vm.state == .running else { exit(0) }
        sock.connect(toPort: 23) {
            if case .success(let conn) = $0 { self.closing = conn } else { self.vm.stop { _ in exit(0) } }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 5) { self.vm.stop { _ in exit(0) } }
    }

    func control(_ fd: Int32) {
        DispatchQueue.global().async {
            var buf = [UInt8](repeating: 0, count: 256)
            let n = read(fd, &buf, 255)
            let words = String(decoding: buf[..<max(n, 0)], as: UTF8.self).split(whereSeparator: \.isWhitespace).map(String.init)
            DispatchQueue.main.async { self.command(words) { r in
                let out = (try! JSONSerialization.data(withJSONObject: r)) + [10]
                _ = out.withUnsafeBytes { write(fd, $0.baseAddress, $0.count) }
                close(fd)
            } }
        }
    }

    func command(_ w: [String], _ reply: @escaping ([String: Any]) -> Void) {
        switch w.first {
        case "status":
            reply(["state": vm.state.rawValue, "connections": active,
                   "idleSeconds": active > 0 ? 0 : Int(Date().timeIntervalSince(idleSince))])
        case "shutdown":
            reply(["ok": true]); shutdown()
        case "kill":
            vm.stop { _ in reply(["ok": true]); exit(0) }
        case "suspend":
            vm.pause { r in
                if case .failure(let e) = r { reply(["error": "pause: \(e)"]); return }
                self.vm.saveMachineStateTo(url: self.state) { err in
                    if let err {
                        try? FileManager.default.removeItem(at: self.state)
                        self.vm.resume { _ in reply(["error": "save: \(err)"]) }
                    } else { reply(["ok": true]); exit(0) }
                }
            }
        default:
            reply(["error": "unknown command"])
        }
    }

    func guestDidStop(_ vm: VZVirtualMachine) { exit(0) }
    func virtualMachine(_ vm: VZVirtualMachine, didStopWithError error: Error) { fail("guest stopped: \(error)") }
}

signal(SIGPIPE, SIG_IGN)
setvbuf(stdout, nil, _IONBF, 0)
if CommandLine.arguments.contains("--probe") {
    var nested = false
    if #available(macOS 15, *) { nested = VZGenericPlatformConfiguration.isNestedVirtualizationSupported }
    print("{\"vz\":\(VZVirtualMachine.isSupported),\"nested\":\(nested),\"rosetta\":\(VZLinuxRosettaDirectoryShare.availability == .installed),"
        + "\"machineID\":\"\(VZGenericMachineIdentifier().dataRepresentation.base64EncodedString())\",\"mac\":\"\(VZMACAddress.randomLocallyAdministered().string)\"}")
    exit(0)
}
guard CommandLine.arguments.count == 2 else { fail("usage: ulpose-vmm <dir> | --probe") }
let dir = URL(fileURLWithPath: CommandLine.arguments[1])
do {
    let cfg = try JSONDecoder().decode(Config.self, from: Data(contentsOf: dir.appendingPathComponent("vm.json")))
    let runner = try Runner(cfg, dir)
    runner.start()
    withExtendedLifetime(runner) { dispatchMain() }
} catch { fail("\(error)") }
