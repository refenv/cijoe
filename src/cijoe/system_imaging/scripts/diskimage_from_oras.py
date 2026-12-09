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
kept next to the qcow2, named by that digest, until the image is staged, and
once decompressed, the decompressed blob is kept in its place. So a staging that
fails after the pull, say for lack of disk space, is retried from what is kept
instead of from the registry, and an interrupted pull is resumed.

The image is converted next to ``disk.path`` and renamed into place. The image
staged before it is unlinked, never written to, so a guest whose boot drive is
backed by it keeps a disk that does not change for as long as it runs.

The pull is skipped when the pinned image is already staged, keyed on the content
digest recorded in a stamp next to the qcow2; bumping the digest in the config
re-stages. A tag, ``oras://...:v1.2.3``, is keyed on the digest it resolves to,
so it is pulled once, and again only when the tag is moved. Without the
registry, a staged tag is used only if it was staged from that same reference,
which is kept next to the qcow2 too.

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
import gzip
import hashlib
import logging as log
import tempfile
import zlib
from argparse import ArgumentParser
from fnmatch import fnmatch
from pathlib import Path

from withcache import oras

from cijoe.qemu.wrapper import qemu_img


def add_args(parser: ArgumentParser):
    parser.add_argument("--pattern", type=str, help="Pattern for image names to build")


GROW = "8G"
BLOCK_SIZE = 1 << 20


def staged(digest: str, grow: str) -> str:
    """What the stamp of an image staged from 'digest', grown by 'grow', holds; the
    default growth is left out, so stamps written before it was configurable hold"""

    return digest if grow == GROW else f"{digest} +{grow}"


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

    # A pull may have completed without the rename below; curl has nothing to
    # resume then, and fails on asking the registry for it
    part = blob.with_name(f"{blob.name}.part")
    if not (part.exists() and sha256_of(part) == resolved.digest):
        hdrs = " ".join(f"-H '{key}: {val}'" for key, val in resolved.headers.items())
        err, _ = cijoe.run_local(
            f"curl -fL --retry 5 --retry-all-errors -C - {hdrs} -o {part} "
            f"'{resolved.blob_url}'"
        )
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


def diskimage_from_oras(cijoe, image: dict):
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

    # Skip when the pinned image is already staged; the content digest is kept in
    # a stamp next to the qcow2 and a digest bump in the config re-stages. A tag
    # is resolved to the digest it names now, so it is staged once, and again
    # only if the tag moves.
    try:
        ref = oras.parse_ref(url)
    except oras.OrasError as exc:
        log.error(f"invalid .oras.url: {exc}")
        return errno.EINVAL
    stamp = Path(f"{disk_path}.digest")
    origin = Path(f"{disk_path}.ref")
    resolved = None
    if ref.digest:
        digest = ref.digest
    else:
        try:
            resolved = oras.resolve_ref(ref)
        except oras.OrasError as exc:
            # A staged tag needs no registry, as a staged digest does not, as
            # long as it was staged from the reference the config names now
            if (
                disk_path.exists()
                and stamp.exists()
                and origin.exists()
                and origin.read_text().strip() == url
            ):
                log.warning(f"cannot resolve {url} ({exc}); using staged {disk_path}")
                return 0
            log.error(f"cannot resolve {url}: {exc}")
            return errno.EHOSTUNREACH
        digest = resolved.digest
    if (
        digest
        and disk_path.exists()
        and stamp.exists()
        and stamp.read_text().strip() == staged(digest, grow)
    ):
        log.info(f"image already staged at {disk_path} ({digest}); skipping pull")
        return 0

    if resolved is None:
        try:
            resolved = oras.resolve_ref(ref)
        except oras.OrasError as exc:
            log.error(f"cannot resolve {url}: {exc}")
            return errno.EHOSTUNREACH
    store = disk_path.parent
    store.mkdir(parents=True, exist_ok=True)

    # What is left of staging other images is of no use to this one, and large
    name = digest.replace(":", "-")
    blob, raw = store / f"{name}.blob", store / f"{name}.raw"
    for other in store.glob("sha256-*"):
        if not other.name.startswith(name):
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

    stamp.write_text(staged(digest, grow))
    origin.write_text(url)
    src.unlink()
    qemu_img(cijoe, f"info {disk_path}")
    return 0


def main(args, cijoe):
    """Build disk images for system-imaging entries with an oras source"""

    pattern = getattr(args, "pattern", None) or "*"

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
        if err := diskimage_from_oras(cijoe, image):
            log.error(f"diskimage_from_oras({image_name}): err({err})")
            return err
        built += 1

    if not built:
        log.info(f"no oras-sourced images matched pattern({pattern})")

    return 0
