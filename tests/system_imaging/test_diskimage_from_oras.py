"""Unit tests for the system_imaging.diskimage_from_oras script.

These cover the parts that need neither network nor qemu: the digest-keyed skip,
what a pull keeps and verifies, and the image-selection in ``main``. Any
unexpected ``run_local`` fails the test.
"""

import errno
import gzip
import hashlib
import shlex
from pathlib import Path
from threading import Thread

from cijoe.system_imaging.scripts import diskimage_from_oras as mod

DIGEST = "sha256:" + "a" * 64
REF = f"oras://ghcr.io/safl/nosi/example@{DIGEST}"


class FakeCijoe:
    def __init__(self, conf=None):
        self._conf = conf or {}

    def getconf(self, key, default=None):
        return self._conf.get(key, default)

    def run_local(self, cmd):
        raise AssertionError(f"unexpected run_local: {cmd}")


class Args:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def test_skip_when_already_staged(tmp_path):
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)

    image = {"oras": {"url": REF}, "disk": {"path": str(disk)}}

    # The stamp matches the pinned digest, so it returns without pulling; the
    # FakeCijoe asserts if any command is run.
    assert mod.diskimage_from_oras(FakeCijoe(), image) == 0


def test_main_ignores_images_without_oras():
    images = {"debian": {"cloud": {"url": "x"}, "disk": {"path": "/x"}}}
    cijoe = FakeCijoe({"system-imaging.images": images})

    # No oras source means nothing is built and no command is run.
    assert mod.main(Args(pattern="*"), cijoe) == 0


def test_main_requires_images_config():
    assert mod.main(Args(pattern="*"), FakeCijoe({})) == errno.EINVAL


TAG = "oras://ghcr.io/safl/nosi/example:v1.2.3"


class Resolved:
    def __init__(self, digest):
        self.digest = digest
        self.blob_url = f"https://ghcr.io/v2/safl/nosi/example/blobs/{digest}"
        self.headers = {}


def test_tag_skips_when_the_digest_it_names_is_staged(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(DIGEST))
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)

    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    assert mod.diskimage_from_oras(FakeCijoe(), image) == 0


BLOB = b"qcow"


def digest_of(blob):
    return "sha256:" + hashlib.sha256(blob).hexdigest()


class Pulling(FakeCijoe):
    """Stands in for curl, which writes 'blob' to where it is told to"""

    def __init__(self, blob=BLOB):
        super().__init__()
        self.blob = blob
        self.commands = []

    def run_local(self, cmd):
        self.commands.append(cmd)
        Path(shlex.split(cmd)[shlex.split(cmd).index("-o") + 1]).write_bytes(self.blob)
        return 0, None


def converting(source=None, err=0):
    """Stands in for qemu-img; a convert notes its source and writes its target"""

    def qemu_img(cijoe, args):
        argv = args.split()
        if argv[0] == "convert":
            if source is not None:
                source.append(Path(argv[-4]).read_bytes())
            if err:
                return err, None
            Path(argv[-1]).write_bytes(b"converted")
        return 0, None

    return qemu_img


def test_tag_pulls_when_it_names_another_digest(tmp_path, monkeypatch):
    moved = digest_of(BLOB)
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(moved))
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)

    monkeypatch.setattr(mod, "qemu_img", converting())
    cijoe = Pulling()
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    assert mod.diskimage_from_oras(cijoe, image) == 0
    assert moved in cijoe.commands[0]
    assert (tmp_path / "image.qcow2.digest").read_text() == moved
    assert (tmp_path / "image.qcow2.ref").read_text() == TAG


class Unreachable:
    def __init__(self, ref):
        raise mod.oras.OrasError("no route to ghcr.io")


def test_staged_tag_is_used_when_the_registry_is_unreachable(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.oras, "resolve_ref", Unreachable)
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)
    (tmp_path / "image.qcow2.ref").write_text(TAG)

    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    assert mod.diskimage_from_oras(FakeCijoe(), image) == 0


def test_another_tag_staged_is_not_used_when_the_registry_is_unreachable(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(mod.oras, "resolve_ref", Unreachable)
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)
    (tmp_path / "image.qcow2.ref").write_text(TAG.replace("v1.2.3", "v1.2.2"))

    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    assert mod.diskimage_from_oras(FakeCijoe(), image) == errno.EHOSTUNREACH


def test_unstaged_tag_fails_when_the_registry_is_unreachable(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.oras, "resolve_ref", Unreachable)
    image = {"oras": {"url": TAG}, "disk": {"path": str(tmp_path / "image.qcow2")}}

    assert mod.diskimage_from_oras(FakeCijoe(), image) == errno.EHOSTUNREACH


def test_a_growth_other_than_the_default_is_stamped_and_applied(tmp_path, monkeypatch):
    moved = digest_of(BLOB)
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(moved))
    resized = []
    convert = converting()
    monkeypatch.setattr(
        mod,
        "qemu_img",
        lambda cijoe, args: resized.append(args) or convert(cijoe, args),
    )

    disk = tmp_path / "image.qcow2"
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk), "grow": "32G"}}

    assert mod.diskimage_from_oras(Pulling(), image) == 0
    assert any(args.startswith("resize") and args.endswith("+32G") for args in resized)
    assert (tmp_path / "image.qcow2.digest").read_text() == f"{moved} +32G"


def test_changing_the_growth_restages(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(DIGEST))
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)

    staged = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}
    assert mod.diskimage_from_oras(FakeCijoe(), staged) == 0, "the default is staged"

    grown = {"oras": {"url": TAG}, "disk": {"path": str(disk), "grow": "32G"}}

    class Refusing(FakeCijoe):
        def run_local(self, cmd):
            return 9, None

    assert mod.diskimage_from_oras(Refusing(), grown) == 9, "another growth pulls"


def test_unstaged_digest_fails_when_the_registry_is_unreachable(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.oras, "resolve_ref", Unreachable)
    image = {"oras": {"url": REF}, "disk": {"path": str(tmp_path / "image.qcow2")}}

    assert mod.diskimage_from_oras(FakeCijoe(), image) == errno.EHOSTUNREACH


def test_malformed_url_is_rejected(tmp_path):
    url = "https://ghcr.io/safl/nosi/example:v1.2.3"
    image = {"oras": {"url": url}, "disk": {"path": str(tmp_path / "image.qcow2")}}

    assert mod.diskimage_from_oras(FakeCijoe(), image) == errno.EINVAL


def test_missing_disk_path_is_rejected():
    image = {"oras": {"url": REF}, "disk": {"size": "8G"}}

    assert mod.diskimage_from_oras(FakeCijoe(), image) == errno.EINVAL


def test_a_pull_is_kept_when_staging_fails_and_not_pulled_again(tmp_path, monkeypatch):
    digest = digest_of(BLOB)
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(digest))
    disk = tmp_path / "image.qcow2"
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    monkeypatch.setattr(mod, "qemu_img", converting(err=errno.ENOSPC))
    assert mod.diskimage_from_oras(Pulling(), image) == errno.ENOSPC
    assert not disk.exists() and not (tmp_path / "image.qcow2.digest").exists()

    # The FakeCijoe asserts if curl is run, so this stages from what was kept
    monkeypatch.setattr(mod, "qemu_img", converting())
    assert mod.diskimage_from_oras(FakeCijoe(), image) == 0
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "image.qcow2",
        "image.qcow2.digest",
        "image.qcow2.lock",
        "image.qcow2.ref",
    ]


def test_a_pull_that_is_not_what_the_registry_names_is_discarded(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(DIGEST))
    disk = tmp_path / "image.qcow2"
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    # The FakeCijoe's qemu-img asserts, so nothing is made of the blob
    assert mod.diskimage_from_oras(Pulling(), image) == errno.EIO
    assert [path.name for path in tmp_path.iterdir()] == ["image.qcow2.lock"]


def test_a_completed_pull_is_not_resumed(tmp_path, monkeypatch):
    digest = digest_of(BLOB)
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(digest))
    monkeypatch.setattr(mod, "qemu_img", converting())
    name = digest.replace(":", "-")
    (tmp_path / f"image.qcow2.{name}.blob.part").write_bytes(BLOB)
    disk = tmp_path / "image.qcow2"
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    assert mod.diskimage_from_oras(FakeCijoe(), image) == 0


def test_a_gzipped_blob_is_decompressed_and_kept_decompressed(tmp_path, monkeypatch):
    content = b"\0" * (3 << 20) + b"disk"
    blob = gzip.compress(content)
    digest = digest_of(blob)
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(digest))
    disk = tmp_path / "image.qcow2"
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    source = []
    monkeypatch.setattr(mod, "qemu_img", converting(source, err=errno.ENOSPC))
    assert mod.diskimage_from_oras(Pulling(blob), image) == errno.ENOSPC
    assert source == [content]
    name = digest.replace(":", "-")
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "image.qcow2.lock",
        f"image.qcow2.{name}.raw",
    ]

    monkeypatch.setattr(mod, "qemu_img", converting(source))
    assert mod.diskimage_from_oras(FakeCijoe(), image) == 0
    assert source == [content, content]


def test_a_truncated_gzipped_blob_fails_and_leaves_nothing_decompressed(
    tmp_path, monkeypatch
):
    blob = gzip.compress(b"disk" * 4096)[:-8]
    digest = digest_of(blob)
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(digest))
    disk = tmp_path / "image.qcow2"
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    assert mod.diskimage_from_oras(Pulling(blob), image) == errno.EIO
    assert not list(tmp_path.glob("*.raw*"))


def test_a_staged_image_is_replaced_not_written_to(tmp_path, monkeypatch):
    moved = digest_of(BLOB)
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(moved))
    monkeypatch.setattr(mod, "qemu_img", converting())
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    # As a guest whose boot drive is backed by the image holds it
    with open(disk, "rb") as held:
        assert mod.diskimage_from_oras(Pulling(), image) == 0
        assert held.read() == b"staged"
    assert disk.read_bytes() == b"converted"


def test_staging_one_image_keeps_the_pull_of_another(tmp_path, monkeypatch):
    blobs = {"img-a": b"image-a", "img-b": b"image-b"}
    monkeypatch.setattr(
        mod.oras,
        "resolve_ref",
        lambda ref: Resolved(digest_of(blobs[ref.repository.rpartition("/")[2]])),
    )

    def image(name):
        return {
            "oras": {"url": f"oras://ghcr.io/safl/nosi/{name}:v1"},
            "disk": {"path": str(tmp_path / f"{name}.qcow2")},
        }

    monkeypatch.setattr(mod, "qemu_img", converting(err=errno.ENOSPC))
    cijoe = Pulling(blobs["img-a"])
    assert mod.diskimage_from_oras(cijoe, image("img-a")) == errno.ENOSPC

    monkeypatch.setattr(mod, "qemu_img", converting())
    assert mod.diskimage_from_oras(Pulling(blobs["img-b"]), image("img-b")) == 0

    # The FakeCijoe asserts if curl is run, so this stages from what was kept
    assert mod.diskimage_from_oras(FakeCijoe(), image("img-a")) == 0


def test_what_is_kept_of_other_content_for_the_same_disk_is_removed(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(digest_of(BLOB)))
    monkeypatch.setattr(mod, "qemu_img", converting())
    old = tmp_path / f"image.qcow2.{DIGEST.replace(':', '-')}.blob.part"
    old.write_bytes(b"old")
    image = {"oras": {"url": TAG}, "disk": {"path": str(tmp_path / "image.qcow2")}}

    assert mod.diskimage_from_oras(Pulling(), image) == 0
    assert not old.exists()


def test_a_pull_that_cannot_be_resumed_is_started_over(tmp_path, monkeypatch):
    digest = digest_of(BLOB)
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(digest))
    monkeypatch.setattr(mod, "qemu_img", converting())
    part = tmp_path / f"image.qcow2.{digest.replace(':', '-')}.blob.part"
    part.write_bytes(BLOB[:2])
    image = {"oras": {"url": TAG}, "disk": {"path": str(tmp_path / "image.qcow2")}}

    class WithoutRanges(Pulling):
        def run_local(self, cmd):
            if "-C -" in cmd:
                self.commands.append(cmd)
                return 33, None
            assert not part.exists()
            return super().run_local(cmd)

    cijoe = WithoutRanges()
    assert mod.diskimage_from_oras(cijoe, image) == 0
    assert ["-C -" in cmd for cmd in cijoe.commands] == [True, False]


def test_runs_that_stage_the_same_image_take_turns(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.oras, "resolve_ref", lambda ref: Resolved(digest_of(BLOB)))
    monkeypatch.setattr(mod, "qemu_img", converting())
    image = {"oras": {"url": TAG}, "disk": {"path": str(tmp_path / "image.qcow2")}}
    second = []

    # The second run starts during the pull of the first, and asserts if it pulls
    class Overlapped(Pulling):
        def run_local(self, cmd):
            run = Thread(
                target=lambda: second.append(
                    mod.diskimage_from_oras(FakeCijoe(), image)
                )
            )
            run.start()
            run.join(0.2)
            assert run.is_alive()
            self.run = run
            return super().run_local(cmd)

    cijoe = Overlapped()
    assert mod.diskimage_from_oras(cijoe, image) == 0
    cijoe.run.join(10)
    assert second == [0]


def test_a_staged_tag_is_used_without_asking_the_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.oras, "resolve_ref", Unreachable)
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(f"{DIGEST} +32G")
    (tmp_path / "image.qcow2.ref").write_text(TAG)
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk), "grow": "32G"}}

    # Unreachable would have it warn; that it does not tells that it did not ask
    assert mod.diskimage_from_oras(FakeCijoe(), image) == 0


def test_a_moved_tag_is_staged_again_only_on_refresh(tmp_path, monkeypatch):
    moved = digest_of(BLOB)
    asked = []
    monkeypatch.setattr(
        mod.oras, "resolve_ref", lambda ref: asked.append(ref) or Resolved(moved)
    )
    monkeypatch.setattr(mod, "qemu_img", converting())
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)
    (tmp_path / "image.qcow2.ref").write_text(TAG)
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    assert mod.diskimage_from_oras(FakeCijoe(), image) == 0
    assert not asked and disk.read_bytes() == b"staged"

    assert mod.diskimage_from_oras(Pulling(), image, refresh=True) == 0
    assert asked and disk.read_bytes() == b"converted"
    assert (tmp_path / "image.qcow2.digest").read_text() == moved


def test_refresh_settles_for_the_staged_tag_without_the_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.oras, "resolve_ref", Unreachable)
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)
    (tmp_path / "image.qcow2.ref").write_text(TAG)
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    assert mod.diskimage_from_oras(FakeCijoe(), image, refresh=True) == 0


def test_refresh_does_not_ask_the_registry_about_a_staged_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.oras, "resolve_ref", Unreachable)
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)
    image = {"oras": {"url": REF}, "disk": {"path": str(disk)}}

    assert mod.diskimage_from_oras(FakeCijoe(), image, refresh=True) == 0


def test_a_tag_that_names_what_another_staged_is_asked_about_once(
    tmp_path, monkeypatch
):
    asked = []
    monkeypatch.setattr(
        mod.oras, "resolve_ref", lambda ref: asked.append(ref) or Resolved(DIGEST)
    )
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)
    (tmp_path / "image.qcow2.ref").write_text(TAG.replace("v1.2.3", "v1.2.2"))
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}

    assert mod.diskimage_from_oras(FakeCijoe(), image) == 0
    assert mod.diskimage_from_oras(FakeCijoe(), image) == 0
    assert len(asked) == 1


def test_refresh_is_on_where_the_environment_sets_ci(tmp_path, monkeypatch):
    from argparse import ArgumentParser

    # A staged tag, and a registry that tells when it is asked
    asked = []
    monkeypatch.setattr(
        mod.oras, "resolve_ref", lambda ref: asked.append(ref) or Resolved(DIGEST)
    )
    disk = tmp_path / "image.qcow2"
    disk.write_bytes(b"staged")
    (tmp_path / "image.qcow2.digest").write_text(DIGEST)
    (tmp_path / "image.qcow2.ref").write_text(TAG)
    image = {"oras": {"url": TAG}, "disk": {"path": str(disk)}}
    cijoe = FakeCijoe({"system-imaging.images": {"example": image}})

    def refreshes(argv, ci):
        if ci:
            monkeypatch.setenv("CI", "true")
        else:
            monkeypatch.delenv("CI", raising=False)
        parser = ArgumentParser()
        mod.add_args(parser)
        asked.clear()
        assert mod.main(parser.parse_args(argv), cijoe) == 0
        return bool(asked)

    assert not refreshes([], ci=False)
    assert refreshes([], ci=True)
    assert refreshes(["--refresh", "true"], ci=False)
    assert refreshes(["--refresh"], ci=False)
    assert not refreshes(["--refresh", "false"], ci=False)
    assert refreshes(["--refresh", "false"], ci=True)


def test_the_help_of_refresh_does_not_depend_on_the_environment(monkeypatch):
    from argparse import ArgumentDefaultsHelpFormatter, ArgumentParser

    def usage():
        parser = ArgumentParser(formatter_class=ArgumentDefaultsHelpFormatter)
        mod.add_args(parser)
        return parser.format_help()

    monkeypatch.delenv("CI", raising=False)
    without = usage()
    monkeypatch.setenv("CI", "true")
    assert usage() == without
