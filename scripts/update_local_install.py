"""Merge upstream into the local branch and deploy tracked changes on Windows."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def git(repo, *args, capture=True):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], check=True,
        stdout=subprocess.PIPE if capture else None,
    )
    return result.stdout


def installed_path(root, name):
    path = root / name
    if not path.is_relative_to(root) or path.resolve() != path:
        raise RuntimeError(f"Unexpected installation path: {name}")
    return path


def same_contents(left, right):
    if left is None or right is None:
        return left is right
    if b"\0" in left or b"\0" in right:
        return left == right
    return left.replace(b"\r\n", b"\n") == right.replace(b"\r\n", b"\n")


def write_file(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.close()
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


def install_requirements(root, repo, previous, updated):
    original = git(repo, "show", f"{previous}:requirements.txt").decode("utf-8")
    old_lines = {line.strip() for line in original.splitlines()}
    lines = [line.strip() for line in updated.decode("utf-8").splitlines()]
    added = [line for line in lines if line and not line.startswith("#") and line not in old_lines]
    if not added:
        return
    # Keep existing Windows runtime pins when upstream adds an unrelated package.
    requirements = [line.split(" #", 1)[0].rstrip() for line in added]
    if any(line.startswith("-") or line.endswith("\\") for line in lines):
        requirements = ["-r", str(repo / "requirements.txt")]
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", *requirements], cwd=root, check=True)


def deploy(root, repo, previous, current):
    changes = git(repo, "diff", "--no-renames", "--name-status", "-z", previous, current)
    fields = changes.decode("utf-8").split("\0")[:-1]
    pending = []
    for action, name in zip(fields[::2], fields[1::2]):
        destination = installed_path(root, name)
        actual = destination.read_bytes() if destination.exists() else None
        target = git(repo, "cat-file", "--filters", f"{current}:{name}") if action != "D" else None
        needs_batch_line_endings = destination.suffix.lower() in {".bat", ".cmd"} and actual != target
        if same_contents(actual, target) and not needs_batch_line_endings:
            continue
        original = git(repo, "show", f"{previous}:{name}") if action != "A" else None
        if not same_contents(actual, original):
            raise RuntimeError(f"Local file was edited outside Git: {name}. Integrate the edit into fish-audio-source first.")
        pending.append((destination, target))

    for path, content in pending:
        if path == root / "requirements.txt" and content is not None:
            install_requirements(root, repo, previous, content)

    for path, content in pending:
        if content is None:
            path.unlink()
        else:
            write_file(path, content)
    write_file(root / ".local-source-revision", f"{current}\n".encode("ascii"))
    print(f"TTS-Story at {current[:7]}. Updated {len(pending)} files.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-revision", help="One-time bootstrap revision for an existing installation")
    parser.add_argument("--deploy-only", action="store_true", help="Deploy the current local commit without fetching")
    args = parser.parse_args()

    checkout = Path(__file__).resolve().parents[1]
    root = checkout.parent if checkout.name == "fish-audio-source" else checkout
    repo = root / "fish-audio-source"
    marker = root / ".local-source-revision"
    if git(repo, "branch", "--show-current").decode().strip() != "feature/fish-audio-tts":
        raise RuntimeError("Check out feature/fish-audio-tts in fish-audio-source before updating.")
    if git(repo, "status", "--porcelain"):
        raise RuntimeError("Commit or resolve local changes in fish-audio-source before updating.")
    if marker.is_file() and args.from_revision:
        raise RuntimeError("The installation already has a recorded revision.")
    baseline = args.from_revision or marker.read_text(encoding="ascii").strip()
    previous = git(repo, "rev-parse", "--verify", f"{baseline}^{{commit}}").decode().strip()

    if not args.deploy_only:
        git(repo, "fetch", "origin", "main", capture=False)
        git(repo, "merge", "--no-edit", "origin/main", capture=False)
    current = git(repo, "rev-parse", "HEAD").decode().strip()
    git(repo, "merge-base", "--is-ancestor", previous, current)
    deploy(root, repo, previous, current)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f"Update stopped. {error}")
