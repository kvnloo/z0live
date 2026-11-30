"""Publish a read-only rubric snapshot from origin/main; never touch rubric data."""
import argparse
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile

ENTRIES = (
    "INTEL-PROGRAM.md", "call_rubric.py", "complaint_rx.py",
    "judge_releases.py", "snapshot.py", "ttfw_anchor_probe.py",
)


def refresh(repo, root, install_links):
    git = ["git", "-C", str(repo)]
    source = root / "rubric-sources"
    source.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (source / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ref = "refs/z0live/rubric-main"
        subprocess.run([*git, "fetch", "--no-tags", "--no-write-fetch-head", "origin",
                        f"refs/heads/main:{ref}"], check=True)
        sha = subprocess.check_output([*git, "rev-parse", ref], text=True).strip()
        tree = subprocess.check_output([*git, "rev-parse", f"{sha}:rubric"], text=True).strip()
        snapshot = source / tree
        with tempfile.TemporaryDirectory(dir=source) as tmp:
            stage = Path(tmp)
            if not snapshot.exists():
                archive = stage / "source.tar"
                subprocess.run([*git, "archive", "--output", str(archive), sha, "rubric"], check=True)
                unpacked = stage / "unpacked"
                with tarfile.open(archive) as tar:
                    for member in tar:
                        relative = Path(member.name)
                        if relative.is_absolute() or ".." in relative.parts or relative.parts[:1] != ("rubric",):
                            raise ValueError(f"unexpected rubric archive path: {member.name}")
                        path = unpacked / relative
                        if member.isdir():
                            path.mkdir(parents=True, exist_ok=True)
                        elif member.isfile():
                            path.parent.mkdir(parents=True, exist_ok=True)
                            content = tar.extractfile(member)
                            assert content is not None
                            with content, path.open("xb") as out:
                                shutil.copyfileobj(content, out)
                        else:
                            raise ValueError(f"not a regular rubric file: {member.name}")
                for name in ENTRIES:
                    if not (unpacked / "rubric" / name).is_file():
                        raise ValueError(f"origin/main is missing rubric/{name}")
                unpacked.rename(snapshot)
            for path in snapshot.rglob("*"):
                path.chmod(0o555 if path.is_dir() else 0o444)
            snapshot.chmod(0o555)
            current = root / "src"
            if not current.is_symlink() and current.exists():
                raise ValueError(f"refusing to replace existing directory or file: {current}")
            (stage / "src").symlink_to(snapshot.relative_to(root), target_is_directory=True)
            os.replace(stage / "src", current)
        if install_links:
            link_entries(root / "rubric", current / "rubric")
        print(f"rubric source: origin/main {sha}, tree {tree}, {current} -> {snapshot}")


def link_entries(data, source):
    if not (data / "profile").read_text().strip():
        raise ValueError("configure the local rubric profile before cutover")
    backup = data / "pre-durable-source"
    backup.mkdir(mode=0o700, exist_ok=True)
    for name in ENTRIES:
        entry = data / name
        target = source / name
        if not target.is_file():
            raise ValueError(f"missing source: {target}")
        if entry.is_symlink() and entry.readlink() == target:
            continue
        if entry.is_symlink() or not entry.is_file():
            raise ValueError(f"expected a local original: {entry}")
        saved = backup / name
        if saved.exists() and saved.read_bytes() != entry.read_bytes():
            raise ValueError(f"backup does not match {entry}: {saved}")
    with tempfile.TemporaryDirectory(dir=data) as tmp:
        for name in ENTRIES:
            entry, target = data / name, source / name
            if entry.is_symlink():
                continue
            staged = Path(tmp) / name
            saved = backup / name
            if not saved.exists():
                shutil.copy2(entry, staged)
                os.replace(staged, saved)
            staged.symlink_to(target)
            os.replace(staged, entry)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path, help="z0live Git checkout with canonical origin")
    parser.add_argument("--root", type=Path, default=Path.home() / ".local/share/z0live")
    parser.add_argument("--install-links", action="store_true")
    args = parser.parse_args()
    refresh(args.repo, args.root.resolve(), args.install_links)
