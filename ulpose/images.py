"""Guest images: boot assets built once from Alpine release files, and root disks made from OCI images."""
import gzip
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import Error, vm
from .vm import HOME, PKG, lock

# Alpine 3.22 for its 6.12 LTS kernel: newer kernels pass programs a startup field (AT_HWCAP3) that aborts the
# Rosetta shipped with macOS 15 ("unhandled auxillary vector type 29"), which would rule out x86_64 guests.
ALPINE = "https://dl-cdn.alpinelinux.org/alpine/v3.22/releases/aarch64/"
ALPINE_FILES = {  # release files never change, unlike packages in the rolling repositories
    "netboot-3.22.8/vmlinuz-virt": "ebf299aa6829b15166008db24b076ac0a8b3e778c72ed66be488742aaf05d741",
    "netboot-3.22.8/initramfs-virt": "0f7da92ca19e6b87b8f0a250e3ce84cc8335c16b2369b18d96f68cc486d638b8",
    "netboot-3.22.8/modloop-virt": "fb554a7704d5abbb7a8f2dcd8d6b09f67ceaef86a1ffa5576a9dc6a1a65ec320",
    "alpine-minirootfs-3.22.8-aarch64.tar.gz": "36091efacd083c1cf5a8c837272530bff4fc72db1fbfdef559f52de0d890bca4",
}
DISK_GB = 8  # logical size of a root disk; the file is sparse, so it only uses what the guest writes


def download(request, sha256, dest):
    """Streams a URL to dest, checking its SHA-256 before the file becomes visible."""
    for attempt in range(3):
        tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
        try:
            h = hashlib.sha256()
            with urllib.request.urlopen(request, timeout=60) as r, open(tmp, "wb") as f:
                while chunk := r.read(1 << 20):
                    h.update(chunk)
                    f.write(chunk)
            if h.hexdigest() == sha256:
                tmp.rename(dest)
                return dest
            problem = f"checksum mismatch: got {h.hexdigest()}, wanted {sha256}"
        except (OSError, urllib.error.URLError) as e:
            problem = str(e)
        tmp.unlink(missing_ok=True)
        time.sleep(attempt)
    url = request if isinstance(request, str) else request.full_url
    raise Error(f"download failed for {url.split('?')[0]}: {problem}")


def cpio(entries):
    """newc archive from (path, mode, data) tuples; the kernel unpacks this as an initramfs."""
    out = bytearray()
    for ino, (name, mode, data) in enumerate([*entries, ("TRAILER!!!", 0, b"")], 1):
        path = name.encode() + b"\0"
        out += b"070701" + b"".join(b"%08X" % v for v in (ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(path), 0)) + path
        out += bytes(-len(out) % 4) + data
        out += bytes(-len(out) % 4)
    return bytes(out)


def _tar_as_cpio(path):
    kinds = {tarfile.DIRTYPE: 0o040000, tarfile.SYMTYPE: 0o120000, tarfile.REGTYPE: 0o100000}
    with tarfile.open(path) as t:
        for m in t:
            if m.type in kinds:
                data = t.extractfile(m).read() if m.isreg() else m.linkname.encode() if m.issym() else b""
                yield m.name.removeprefix("./"), kinds[m.type] | m.mode, data


def boot_assets():
    """Directory with Image, initrd and tools.img. Rebuilt when the guest scripts or pins change."""
    key_file = HOME / "id_ed25519"
    guest = PKG / "guest"
    with lock("boot"):
        if not key_file.exists():
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "ulpose", "-f", key_file], check=True)
        pub = key_file.with_suffix(".pub").read_bytes()
        h = hashlib.sha256(json.dumps(ALPINE_FILES).encode() + pub)
        for f in sorted(guest.iterdir()):
            h.update(f.read_bytes())
        out = HOME / "boot" / h.hexdigest()[:12]
        if out.exists():
            return out
        cache = HOME / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        src = {}
        for rel, sha in ALPINE_FILES.items():
            src[rel.split("/")[-1]] = f = cache / sha
            if not f.exists():
                download(ALPINE + rel, sha, f)
        with tempfile.TemporaryDirectory(dir=HOME, prefix="b") as tmp:
            tmp = Path(tmp)
            share = tmp / "out"
            shutil.copytree(guest, share / "guest")
            (share / "id.pub").write_bytes(pub)
            # Alpine's arm64 kernel is a self-extracting EFI image; Virtualization.framework wants the raw one.
            z = src["vmlinuz-virt"].read_bytes()
            offset, size = struct.unpack("<II", z[8:16])
            (share / "Image").write_bytes(gzip.decompress(z[offset:offset + size]))
            files = [*_tar_as_cpio(src["alpine-minirootfs-3.22.8-aarch64.tar.gz"]),
                     ("init", 0o100755, (guest / "mkboot").read_bytes())]
            (tmp / "initrd").write_bytes(src["initramfs-virt"].read_bytes() + gzip.compress(cpio(files), 1))
            vm.configure(tmp, kernel=share / "Image", initrd=tmp / "initrd", disks=[(src["modloop-virt"], True)],
                         cpus=4, memory_mb=1024, guest_env={}, shares=[("out", share, False)], net=True)
            vm.run_to_completion(tmp, 180)
            out.parent.mkdir(exist_ok=True)
            for extra in ("guest", "id.pub"):
                p = share / extra
                shutil.rmtree(p) if p.is_dir() else p.unlink()
            share.rename(out)
    return out


class Registry:
    """The few OCI registry calls needed to fetch a public image anonymously."""
    INDEX = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
    MANIFEST = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")

    def __init__(self, ref):
        m = re.fullmatch(r"(?:([a-z0-9-]+(?:\.[a-z0-9-]+)+(?::\d+)?)/)?([a-z0-9._/-]+?)(?::([\w.-]+))?(?:@(sha256:[0-9a-f]{64}))?", ref)
        if not m:
            raise Error(f"not a valid image reference: {ref}")
        host, repo, tag, digest = m.groups()
        self.host = host if host and host != "docker.io" else "registry-1.docker.io"
        self.repo = repo if host or "/" in repo else f"library/{repo}"
        self.want = digest or tag or "latest"
        self.token = None

    def request(self, path, accept=()):
        r = urllib.request.Request(f"https://{self.host}/v2/{self.repo}/{path}", headers={"Accept": ", ".join(accept)} if accept else {})
        if self.token:  # unredirected: blob downloads redirect to a CDN that must not see the token
            r.add_unredirected_header("Authorization", f"Bearer {self.token}")
        return r

    def login(self):
        try:
            urllib.request.urlopen(self.request(f"manifests/{self.want}", self.INDEX + self.MANIFEST), timeout=30).close()
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise Error(f"registry {self.host} answered {e.code} for {self.repo}:{self.want}") from None
            ch = dict(re.findall(r'(\w+)="([^"]*)"', e.headers.get("WWW-Authenticate", "")))
            if "realm" not in ch:
                raise Error(f"registry {self.host} needs a login method that ulpose does not support") from None
            q = urllib.parse.urlencode({"service": ch.get("service", ""), "scope": f"repository:{self.repo}:pull"})
            with urllib.request.urlopen(f"{ch['realm']}?{q}", timeout=30) as r:
                body = json.load(r)
            self.token = body.get("token") or body.get("access_token")

    def manifest(self, digest):
        try:
            with urllib.request.urlopen(self.request(f"manifests/{digest}", self.INDEX + self.MANIFEST), timeout=30) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raise Error(f"image {self.repo}:{self.want} not available from {self.host} (HTTP {e.code})") from None
        found = "sha256:" + hashlib.sha256(raw).hexdigest()
        if digest.startswith("sha256:") and found != digest:
            raise Error(f"manifest digest mismatch for {self.repo}")
        return json.loads(raw), found

    def blob(self, digest):
        sha = digest.removeprefix("sha256:")
        dest = HOME / "cache" / sha
        dest.parent.mkdir(parents=True, exist_ok=True)
        return dest if dest.exists() else download(self.request(f"blobs/{digest}"), sha, dest)


def slug(ref, arch):
    """Local name for ref. It ends in a checksum, because different references can look the same once simplified and cut short."""
    name = re.sub(r"[^a-z0-9.]+", "-", f"{ref}-{arch}".lower()).strip("-")
    return f"{name[:63]}-{hashlib.sha256(f'{ref} {arch}'.encode()).hexdigest()[:16]}"


def path(name):
    return HOME / "images" / f"{name}.img"


def info(name):
    return json.loads(path(name).with_suffix(".json").read_text())


def saved(name):
    """Whether this is a local image. A name with a slash never is: it could lead to a file elsewhere on the host."""
    return "/" not in name and path(name).with_suffix(".json").exists()


def available():
    return sorted(p.stem for p in (HOME / "images").glob("*.json"))


def save(name, disk, meta):
    """Publishes a disk as an image. The clone shares blocks with its source until either changes."""
    dest = path(name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    clone(disk, tmp)
    tmp.rename(dest)
    describe(name, meta)


def describe(name, meta):
    """Makes an image known by this name. On a Linux host this file is all there is here: Podman or Docker keep the content."""
    tmp = path(name).with_suffix(".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps({**meta, "name": name, "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, indent=1))
    tmp.rename(path(name).with_suffix(".json"))  # atomic, because other processes may be reading it


def remove(name):
    """Deletes a local image, including what Podman or Docker keep for it."""
    meta = info(name)
    if shutil.which(meta.get("cli", "")):
        kept = ("volume", meta["volume"]) if "volume" in meta else ("image", meta["container"])
        subprocess.run([meta["cli"], kept[0], "rm", kept[1]], capture_output=True)
        if subprocess.run([meta["cli"], kept[0], "inspect", kept[1]], capture_output=True).returncode == 0:
            raise Error(f"image {name} is still in use by an environment")
    path(name).unlink(missing_ok=True)
    path(name).with_suffix(".json").unlink(missing_ok=True)


def clone(src, dst):
    """APFS copy-on-write copy: instant, and uses no extra space until written to."""
    Path(dst).unlink(missing_ok=True)
    subprocess.run(["cp", "-c", src, dst], check=True)


def ensure(ref, arch):
    """Name of the local image for ref: a saved snapshot, or an OCI image pulled and converted on first use."""
    if saved(ref):
        if info(ref)["arch"] != arch:
            raise Error(f"image {ref} is {info(ref)['arch']}, not {arch}")
        return ref
    name = slug(ref, arch)
    with lock(f"image-{name}"):
        if path(name).with_suffix(".json").exists():
            return name
        reg = Registry(ref)
        reg.login()
        man, digest = reg.manifest(reg.want)
        oci = {"arm64": "arm64", "x86_64": "amd64"}[arch]
        if man.get("mediaType") in Registry.INDEX or "manifests" in man:
            match = [m["digest"] for m in man["manifests"] if m["platform"]["os"] == "linux" and m["platform"]["architecture"] == oci]
            if match:
                man, _ = reg.manifest(match[0])
        else:  # a reference can also name the image for one processor type
            match = json.loads(reg.blob(man["config"]["digest"]).read_bytes()).get("architecture") == oci
        if not match:
            raise Error(f"{ref} has no linux/{oci} variant")
        bad = [x["mediaType"] for x in man["layers"] if not x["mediaType"].endswith(("gzip", "+gzip"))]
        if bad:
            raise Error(f"{ref} uses unsupported layer type {bad[0]}")
        conf = json.loads(reg.blob(man["config"]["digest"]).read_bytes()).get("config", {})
        layers = [reg.blob(x["digest"]) for x in man["layers"]]
        boot = boot_assets()
        with tempfile.TemporaryDirectory(dir=HOME, prefix="b") as tmp:
            tmp = Path(tmp)
            (tmp / "in").mkdir()
            for f in layers:
                clone(f, tmp / "in" / f.name)
            (tmp / "in" / "layers").write_text("".join(f"{f.name}\n" for f in layers))
            with open(tmp / "disk.img", "wb") as f:
                f.truncate(DISK_GB << 30)
            vm.configure(tmp, kernel=boot / "Image", initrd=boot / "initrd",
                         disks=[(tmp / "disk.img", False), (boot / "tools.img", True)], cpus=4, memory_mb=1024,
                         guest_env={"U_BUILD": 1, "oops": "panic"},  # after a kernel error, start over instead of hanging
                         shares=[("in", tmp / "in", True)])
            vm.run_to_completion(tmp, 600)
            save(name, tmp / "disk.img", {"ref": ref, "digest": digest, "arch": arch, "env": conf.get("Env") or [],
                                          "workdir": conf.get("WorkingDir") or "/", "parent": None})
        for f in layers:
            f.unlink(missing_ok=True)  # the image now holds the content; keep the cache small
    return name
