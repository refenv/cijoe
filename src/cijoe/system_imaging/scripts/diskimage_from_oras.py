#!/usr/bin/env python3
"""
Create a disk image from an oras:// artifact
============================================

Materializes the qcow2 disk-image for system-imaging entries that declare an
``oras`` source, such as nosi guest-images published to an OCI registry::

    [system-imaging.images.ubuntu-2604-x86_64]
    oras.url = "oras://ghcr.io/safl/nosi/ubuntu-2604-headless@sha256:<digest>"
    disk.path = "{{ local.env.HOME }}/system_imaging/disk/ubuntu-2604-x86_64.qcow2"

oras artifacts have no stable download URL, so the reference is resolved with the
withcache oras adapter (the anonymous bearer-token flow) to a registry blob URL
plus an auth header. The blob is pulled with curl, which retries and resumes,
then decompressed and converted to the qcow2 at ``disk.path``. A withcache curl
shim, if one is configured in the environment, caches the transfer transparently.

The pulled blob is compared with the digest the registry names for it, by its
sha256, before anything is made from it; a blob that differs is discarded. It is
kept next to the qcow2, named by the qcow2 and that digest, until the image is
staged, and once decompressed, the decompressed blob is kept in its place. So a
staging that fails after the pull, say for lack of disk space, is retried from
what is kept instead of from the registry, and an interrupted pull is resumed, or
started over where the server cannot resume it.

Runs that stage the same ``disk.path`` at once take turns, by a lock on the
``.lock`` file next to it; the later ones then find the image staged.

The image is converted next to ``disk.path`` and renamed into place. The image
staged before it is unlinked, never written to, so a guest whose boot drive is
backed by it keeps a disk that does not change for as long as it runs.

The pull is skipped when the pinned image is already staged, keyed on the content
digest recorded in a stamp next to the qcow2; bumping the digest in the config
re-stages. A tag, ``oras://...:v1.2.3``, is staged once: an image staged from the
reference the config names now, which is kept next to the qcow2 too, is used as
it is, without asking the registry. So a staged image needs no network, whichever
way it is pinned.

A tag can be moved, and a staged image does not show it. With ``refresh``, the
registry is asked which digest the tag names now, and the image is staged again
if that is not the one staged. Without the registry, ``refresh`` settles for the
staged image. ``refresh`` is off unless asked for, and it is always on where the
environment sets ``CI``, as CI systems do, whatever the step says. Elsewhere, a
step asks for it with::

    with:
      refresh: true

The qcow2 is grown by ``disk.grow`` (default ``8G``) beyond the image, as
headroom the guest's rootfs grows into at boot; a guest that builds large
software in place asks for more, ``disk.grow = "32G"``. A size other than the
default is kept in the stamp too, so changing it re-stages.

Restrict which images are built with a case-insensitive fnmatch ``pattern``::

    with:
      pattern: "ubuntu-2604*"

Retargetable: False
-------------------

This script only runs on the initiator; it writes to the local filesystem.
"""
import errno
import fcntl
import gzip
import hashlib
import logging as log
import os
import tempfile
import zlib
from argparse import ArgumentParser
from contextlib import contextmanager
from fnmatch import fnmatch
from pathlib import Path

from withcache import oras

from cijoe.qemu.wrapper import qemu_img


def as_bool(value: str) -> bool:
    """Whether 'value', of a step's 'with' or of the environment, says yes"""

    return value.lower() in ("1", "true", "yes", "on")


def add_args(parser: ArgumentParser):
    parser.add_argument("--pattern", type=str, help="Pattern for image names to build")
    parser.add_argument(
        "--refresh",
        type=as_bool,
        nargs="?",
        const=True,
        default=False,
        help="Ask the registry whether a staged tag has moved; always on in CI",
    )


GROW = "8G"
BLOCK_SIZE = 1 << 20
CURL_RANGE_ERROR = 33  # the server does not support resuming


def staged(digest: str, grow: str) -> str:
    """What the stamp of an image staged from 'digest', grown by 'grow', holds; the
    default growth is left out, so stamps written before it was configurable hold"""

    return digest if grow == GROW else f"{digest} +{grow}"


def stamp_of(disk_path: Path) -> str:
    """What the stamp of the image at 'disk_path' holds; nothing without an image"""

    stamp = Path(f"{disk_path}.digest")
    return stamp.read_text().strip() if disk_path.exists() and stamp.exists() else ""


@contextmanager
def locked(disk_path: Path):
    """Keep other runs from staging 'disk_path'; waits for one that is at it"""

    # The lock file is left behind; removing it would let a run lock a new file
    # while another holds the removed one
    with open(f"{disk_path}.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info(f"another run is staging {disk_path}; waiting for it")
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def sha256_of(path: Path) -> str:
    """The digest of the file at 'path', in the form a registry names it"""

    sha = hashlib.sha256()
    with open(path, "rb") as file:
        while chunk := file.read(BLOCK_SIZE):
            sha.update(chunk)
    return f"sha256:{sha.hexdigest()}"


def fetch(cijoe, resolved, blob: Path):
    """Have the blob that 'resolved' names at 'blob', verified against its digest"""

    if blob.exists():
        log.info(f"blob already pulled to {blob}; skipping pull")
        return 0

    # An earlier run may have completed the pull but stopped before the rename
    # below; checking for that avoids a request to the registry
    part = blob.with_name(f"{blob.name}.part")
    if not (part.exists() and sha256_of(part) == resolved.digest):
        hdrs = " ".join(f"-H '{key}: {val}'" for key, val in resolved.headers.items())
        curl = "curl -fL --retry 5 --retry-all-errors"
        pull = f"{hdrs} -o {part} '{resolved.blob_url}'"
        err, _ = cijoe.run_local(f"{curl} -C - {pull}")
        if err == CURL_RANGE_ERROR:
            log.warning(f"cannot resume {part}; pulling it from the start")
            part.unlink(missing_ok=True)
            err, _ = cijoe.run_local(f"{curl} {pull}")
        if err:
            log.error(f"curl({resolved.blob_url}): failed; a rerun resumes at {part}")
            return err

        if (digest := sha256_of(part)) != resolved.digest:
            log.error(f"{part} is {digest}, expected {resolved.digest}; discarding")
            part.unlink()
            return errno.EIO

    part.rename(blob)
    return 0


def gunzip(src: Path, dst: Path):
    """Decompress 'src' to 'dst' sparsely; disk images are mostly zeros"""

    zero_block = b"\0" * BLOCK_SIZE
    with gzip.open(src, "rb") as compressed, open(dst, "wb") as out:
        while chunk := compressed.read(BLOCK_SIZE):
            if len(chunk) == BLOCK_SIZE and chunk == zero_block:
                out.seek(BLOCK_SIZE, 1)
            else:
                out.write(chunk)
        out.truncate()


def stage(cijoe, resolved, url: str, disk_path: Path, grow: str):
    """Pull the blob that 'resolved' names, and convert it to 'disk_path'"""

    stamp = Path(f"{disk_path}.digest")
    origin = Path(f"{disk_path}.ref")
    store = disk_path.parent

    # What is left of staging other content to this disk is of no use now, and
    # large. What is kept for other disks in the same directory is theirs.
    kept = f"{disk_path.name}.sha256-"
    name = f"{disk_path.name}.{resolved.digest.replace(':', '-')}"
    blob, raw = store / f"{name}.blob", store / f"{name}.raw"
    for other in list(store.iterdir()):
        if other.name.startswith(kept) and not other.name.startswith(name):
            other.unlink()

    # gzip-compressed artifacts are decompressed, anything else is handed to the
    # converter as-is. The decompressed blob takes the blob's place; holding both
    # until the image is converted would take the room that the image needs.
    if not raw.exists():
        if err := fetch(cijoe, resolved, blob):
            return err
        with open(blob, "rb") as peek:
            gzipped = peek.read(2) == b"\x1f\x8b"
        if gzipped:
            part = raw.with_name(f"{raw.name}.part")
            try:
                gunzip(blob, part)
            except (OSError, EOFError, zlib.error) as exc:
                log.error(f"gunzip({blob}): {exc}")
                part.unlink(missing_ok=True)
                return getattr(exc, "errno", None) or errno.EIO
            part.rename(raw)
            blob.unlink()
    src, src_fmt = (raw, "-f raw ") if raw.exists() else (blob, "")

    # Workdir on disk_path's filesystem; a /tmp overlay may be too small for the
    # image, and the rename into place must not cross filesystems.
    with tempfile.TemporaryDirectory(dir=store) as workdir:
        # Make room for the image by unlinking the one it replaces. A guest
        # running off that one keeps it open, and thereby intact.
        for path in (stamp, origin, disk_path):
            path.unlink(missing_ok=True)

        qcow2 = Path(workdir) / "image.qcow2"
        if err := qemu_img(cijoe, f"convert {src_fmt}{src} -O qcow2 {qcow2}")[0]:
            log.error(f"qemu-img convert({src} -> {qcow2}): failed")
            return err

        # Headroom for the guest; cloud-init growpart grows the rootfs at boot.
        if err := qemu_img(cijoe, f"resize {qcow2} +{grow}")[0]:
            log.error(f"qemu-img resize({qcow2}): failed")
            return err

        qcow2.replace(disk_path)

    stamp.write_text(staged(resolved.digest, grow))
    origin.write_text(url)
    src.unlink()
    qemu_img(cijoe, f"info {disk_path}")
    return 0


def diskimage_from_oras(cijoe, image: dict, refresh: bool = False):
    """Resolve the oras source, pull it, and convert it to the disk image"""

    if not (oras_src := image.get("oras", {})):
        return None  # not an oras-sourced image; nothing to do
    if not (url := oras_src.get("url")):
        log.error("missing .oras.url entry in configuration file")
        return errno.EINVAL

    disk = image.get("disk", {})
    if not (disk_path := disk.get("path")):
        log.error("missing .disk.path entry in configuration file")
        return errno.EINVAL
    disk_path = Path(disk_path)
    grow = disk.get("grow", GROW)

    try:
        ref = oras.parse_ref(url)
    except oras.OrasError as exc:
        log.error(f"invalid .oras.url: {exc}")
        return errno.EINVAL

    # What is staged is told by the stamps next to the qcow2: the content digest,
    # with the growth when it is not the default, and the reference it was
    # staged from. A digest names its content, so an image staged from it is the
    # image. A tag is taken to name what it did when it was staged, unless
    # 'refresh' asks the registry.
    origin = Path(f"{disk_path}.ref")
    stamped = stamp_of(disk_path)
    if ref.digest:
        is_staged = stamped == staged(ref.digest, grow)
        refresh = False
    else:
        is_staged = (
            bool(stamped)
            and (stamped.partition(" +")[2] or GROW) == grow
            and origin.exists()
            and origin.read_text().strip() == url
        )
    if is_staged and not refresh:
        log.info(f"image already staged at {disk_path} from {url}; skipping pull")
        return 0

    try:
        resolved = oras.resolve_ref(ref)
    except oras.OrasError as exc:
        if is_staged:
            log.warning(f"cannot resolve {url} ({exc}); using staged {disk_path}")
            return 0
        log.error(f"cannot resolve {url}: {exc}")
        return errno.EHOSTUNREACH

    disk_path.parent.mkdir(parents=True, exist_ok=True)
    with locked(disk_path):
        # The tag may name what is staged from another reference, or the run that
        # was waited for, if any, may have staged the image
        if stamp_of(disk_path) == staged(resolved.digest, grow):
            log.info(
                f"image already staged at {disk_path} ({resolved.digest}); "
                "skipping pull"
            )
            origin.write_text(url)
            return 0
        return stage(cijoe, resolved, url, disk_path, grow)


def main(args, cijoe):
    """Build disk images for system-imaging entries with an oras source"""

    pattern = getattr(args, "pattern", None) or "*"

    # CI turns 'refresh' on here, not as the argument's default, so that the
    # script's --help, which the documentation is generated from, reads the same
    # everywhere
    refresh = getattr(args, "refresh", False) or as_bool(os.environ.get("CI", ""))

    if not (images := cijoe.getconf("system-imaging.images", {})):
        log.error("missing: 'system-imaging.images' in configuration file")
        return errno.EINVAL

    built = 0
    for image_name, image in images.items():
        if not fnmatch(image_name.lower(), pattern.lower()):
            continue
        if not image.get("oras"):
            continue

        log.info(f"building oras image: {image_name}")
        if err := diskimage_from_oras(cijoe, image, refresh):
            log.error(f"diskimage_from_oras({image_name}): err({err})")
            return err
        built += 1

    if not built:
        log.info(f"no oras-sourced images matched pattern({pattern})")

    return 0
