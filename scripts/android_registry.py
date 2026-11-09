#!/usr/bin/env python3
"""Interactively classify GitHub ROM branches and regenerate the registry.

Run without flags to scan tracked repositories. Each unknown branch asks for
an explicit Android version or 'nc' (not configured). Answers persist in
configs/tracking.toml; --scan only lists unknowns, --generate and --check
operate offline. Use --manage to add/delete entries and branch mappings.
Deletion confirms any affected local-manifest edits before writing them.
This edits a source checkout, not a live shared config directory: stop readers
and deploy/restart the bot and builder after review. Incomplete writes retain
local backups and are recovered the next time the script runs.
"""

import argparse
import copy
import json
import os
import pathlib
import re
import stat
import struct
import sys
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFIGS = ROOT / "src/api/builtin_modules/builder/android/configs"
OUTPUTS = ("roms.json", "recoveries.json", "versions.json")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
VERSION = re.compile(r"[1-9][0-9]*(?:\.[0-9]+)?\Z")


class ScanError(Exception):
    """Unsafe or incomplete registry scan."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def version_number(text):
    if not isinstance(text, str) or not VERSION.fullmatch(text):
        raise ScanError(f"Invalid Android version: {text!r}")
    try:
        value = Decimal(text)
    except (InvalidOperation, TypeError) as exc:
        raise ScanError(f"Invalid Android version: {text!r}") from exc
    if not value.is_finite() or value <= 0:
        raise ScanError(f"Invalid Android version: {text!r}")
    number = int(value) if value == int(value) else float(value)
    if str(number) != text:
        raise ScanError(f"Non-canonical Android version: {text!r}")
    try:
        packed = struct.pack("f", number)
    except (OverflowError, struct.error) as exc:
        raise ScanError(f"Android version exceeds f32 range: {text!r}") from exc
    if not struct.unpack("f", packed)[0] < float("inf"):
        raise ScanError(f"Android version exceeds f32 range: {text!r}")
    return number


def f32_version(text):
    return struct.pack("f", version_number(text))


def manifest_f32(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScanError(f"Invalid numeric manifest version: {value!r}")
    try:
        packed = struct.pack("f", value)
    except (OverflowError, struct.error) as exc:
        raise ScanError(f"Manifest version exceeds f32 range: {value!r}") from exc
    if not struct.unpack("f", packed)[0] < float("inf"):
        raise ScanError(f"Manifest version exceeds f32 range: {value!r}")
    return packed


def load_tracking(path):
    with path.open("rb") as stream:
        return tomllib.load(stream)


def render_tracking(tracking):
    """Render the known TOML schema without an extra TOML dependency."""
    quoted = lambda value: json.dumps(value, ensure_ascii=False)
    lines = ["# Android ROM registry. Edit/review this file; branches are never inferred.",
             "# 'nc' decisions are kept in each repository's ignored list.", ""]
    for version, details in sorted(tracking["versions"].items(),
                                   key=lambda pair: Decimal(pair[0])):
        lines.extend([f"[versions.{quoted(version)}]",
                      f"codename_short = {quoted(details['codename_short'])}",
                      f"codename = {quoted(details['codename'])}", ""])
    for kind in ("roms", "recoveries"):
        for entry in tracking[kind]:
            artifact = entry["artifact"]
            lines.extend([f"[[{kind}]]", f"name = {quoted(entry['name'])}",
                          f"repo = {quoted(entry['repo'])}",
                          f"target = {quoted(entry['target'])}",
                          "artifact = { matcher = " + quoted(artifact["matcher"]) +
                          ", data = " + quoted(artifact["data"]) + " }", "branches = ["])
            lines.extend("    { version = " + quoted(branch["version"]) +
                         ", branch = " + quoted(branch["branch"]) + " },"
                         for branch in entry["branches"])
            lines.extend(["]", "ignored = ["])
            lines.extend(f"    {quoted(branch)}," for branch in entry["ignored"])
            lines.extend(["]", ""])
    return "\n".join(lines)


def save_tracking(path, tracking):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".android-tracking-", delete=False) as stream:
        temporary = pathlib.Path(stream.name)
        try:
            os.fchmod(stream.fileno(), stat.S_IMODE(path.stat().st_mode)
                      if path.exists() else 0o644)
            stream.write(render_tracking(tracking))
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _entries(entries, discovered, report, names):
    result = []
    for entry in entries:
        name, repo = entry["name"], entry["repo"]
        if name in names or not REPO.fullmatch(repo) or any(
                part in (".", "..") for part in repo.split("/")):
            raise ScanError(f"Duplicate name or invalid repository: {name!r} {repo!r}")
        names.add(name)
        live_set = None
        if discovered is not None:
            live = discovered.get(repo)
            if not isinstance(live, list) or not live or any(
                    not isinstance(branch, str) or not branch for branch in live):
                raise ScanError(f"Incomplete branch scan for {repo}")
            if len(live) != len(set(live)):
                raise ScanError(f"Duplicate branches from {repo}")
            live_set = set(live)
        selected = entry["branches"]
        ignored = entry["ignored"]
        selected_names = [choice["branch"] for choice in selected]
        versions = [choice["version"] for choice in selected]
        if (len(ignored) != len(set(ignored)) or
                len(selected_names) != len(set(selected_names)) or
                len(versions) != len(set(versions)) or
                set(selected_names) & set(ignored)):
            raise ScanError(f"Conflicting branch decisions for {repo}")
        if len({f32_version(version) for version in versions}) != len(versions):
            raise ScanError(f"Android versions alias in f32 for {repo}")
        branches = []
        for choice in selected:
            version, branch = choice["version"], choice["branch"]
            if not isinstance(branch, str) or not branch:
                raise ScanError(f"Invalid selected branch for {repo}")
            if live_set is not None and branch not in live_set:
                report.append(f"{repo}: configured branch {branch!r} is absent upstream")
            branches.append({"android_version": version_number(version), "branch": branch})
        if live_set is not None:
            for branch in sorted(live_set - set(selected_names) - set(ignored)):
                report.append(f"{repo}: unclassified branch {branch!r}")
        artifact = entry["artifact"]
        if artifact["matcher"] not in ("ZipFilePrefixer", "ExactMatcher"):
            raise ScanError(f"Unknown artifact matcher for {name}")
        result.append({
            "name": name, "link": f"https://github.com/{repo}",
            "target": entry["target"],
            "artifact": {"matcher": artifact["matcher"], "data": artifact["data"]},
            "branches": branches,
        })
    return result


def generate(tracking, discovered=None):
    """Return rendered JSON files and review-only branch diagnostics."""
    catalog = tracking["versions"]
    report, names = [], set()
    roms = _entries(tracking["roms"], discovered, report, names)
    recoveries = _entries(tracking["recoveries"], discovered, report, names)
    if not roms or not any(entry["branches"] for entry in roms):
        raise ScanError("At least one configured ROM must remain")
    used = {str(branch["android_version"])
            for entry in roms + recoveries for branch in entry["branches"]}
    if len({f32_version(number) for number in used}) != len(used):
        raise ScanError("Android versions alias in f32 across repositories")
    # JSON numeric versions normalize integer 16 to 16 rather than 16.0.
    versions = []
    for number in sorted(used, key=Decimal):
        details = catalog.get(number, {"codename_short": number,
                                       "codename": f"Android {number}"})
        versions.append({"version": version_number(number),
                         "codename_short": details["codename_short"],
                         "codename": details["codename"]})
    if not versions:
        raise ScanError("No Android versions were discovered")
    output = {
        name: json.dumps(value, ensure_ascii=False, indent=4) + "\n"
        for name, value in (("roms.json", roms), ("recoveries.json", recoveries),
                            ("versions.json", versions))
    }
    return output, sorted(report)


def review(tracking, discovered, input_fn=input, on_decision=None,
           only_repos=None):
    """Ask about every unclassified branch; nc means no configuration."""
    if only_repos is None:
        generate(tracking, discovered)
    else:
        generate(tracking)
    for kind in ("roms", "recoveries"):
        for index in range(len(tracking[kind])):
            entry = tracking[kind][index]
            repo = entry["repo"]
            if only_repos is not None and repo not in only_repos:
                continue
            if not discovered.get(repo):
                raise ScanError(f"Incomplete branch scan for {repo}")
            known = {choice["branch"] for choice in entry["branches"]} | set(entry["ignored"])
            for branch in sorted(set(discovered[repo]) - known):
                current = tracking[kind][index]
                mappings = ", ".join(f"{item['version']}={item['branch']}"
                                     for item in current["branches"])
                while True:
                    answer = input_fn(
                        f"{repo} {branch!r} ({mappings}): Android version or nc? ").strip()
                    if answer == "nc":
                        break
                    try:
                        version_number(answer)  # Never parse the branch name.
                        break
                    except ScanError:
                        print("Enter nc or an Android version number, e.g. 12.1.")
                proposed = copy.deepcopy(tracking)
                target = proposed[kind][index]
                if answer == "nc":
                    target["ignored"].append(branch)
                    target["ignored"].sort()
                else:
                    old = next((item for item in target["branches"]
                                if item["version"] == answer), None)
                    if old:
                        target["ignored"].append(old["branch"])
                        target["ignored"].sort()
                        old["branch"] = branch
                    else:
                        target["branches"].append({"version": answer, "branch": branch})
                generate(proposed)
                if on_decision:
                    on_decision(proposed)
                tracking.clear()
                tracking.update(proposed)
    return tracking


def add_repository(tracking, kind, repo, input_fn=input):
    if kind not in ("roms", "recoveries") or not REPO.fullmatch(repo) or any(
            part in (".", "..") for part in repo.split("/")):
        raise ScanError(f"Invalid new repository: {repo!r}")
    if any(item["repo"] == repo for group in ("roms", "recoveries")
           for item in tracking[group]):
        raise ScanError(f"Repository already tracked: {repo}")
    name = input_fn("ROM/recovery display name: ").strip()
    target = input_fn("Build target: ").strip()
    matcher = input_fn("Artifact matcher (ZipFilePrefixer/ExactMatcher): ").strip()
    data = input_fn("Artifact name/prefix: ").strip()
    if not name or not target or not data or matcher not in (
            "ZipFilePrefixer", "ExactMatcher") or any(
                item["name"] == name for group in ("roms", "recoveries")
                for item in tracking[group]):
        raise ScanError("Invalid or duplicate repository metadata")
    tracking[kind].append({"name": name, "repo": repo, "target": target,
                           "artifact": {"matcher": matcher, "data": data},
                           "branches": [], "ignored": []})


def plan_manifest_cleanup(configs_dir, kind, name, version=None):
    """Preview the local-manifest edits required to remove one ROM/recovery."""
    if kind == "roms":
        directory = configs_dir / "manifest"
    elif kind == "recoveries":
        directory = configs_dir / "manifest" / "recovery"
    else:
        raise ScanError(f"Invalid registry section: {kind}")
    if not directory.is_dir() or directory.is_symlink():
        raise ScanError(f"Missing or unsafe manifest directory: {directory}")
    changes = {}
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink():
            raise ScanError(f"Refusing symlinked manifest: {path}")
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
        if kind == "recoveries":
            if (data["target_recovery"] == name and
                    (version is None or
                     manifest_f32(data["android_version"]) == struct.pack("f", version))):
                changes[path] = None
        else:
            branches = data["branches"]
            retained = [branch for branch in branches
                        if branch["target_rom"] != name or
                        (version is not None and
                         manifest_f32(branch["android_version"]) != struct.pack("f", version))]
            if len(retained) != len(branches):
                data["branches"] = retained
                indent = re.search(r'(?m)^([ \t]+)"', text)
                changes[path] = json.dumps(data, ensure_ascii=False,
                                           indent=len(indent[1]) if indent else 2) + "\n"
    return changes


def validate_manifest_graph(configs_dir, tracking, changes, kind):
    """Check resolver references against the would-be registry before writing."""
    directory = configs_dir / "manifest"
    if kind == "recoveries":
        directory /= "recovery"
    if not directory.is_dir() or directory.is_symlink():
        raise ScanError(f"Missing or unsafe manifest directory: {directory}")
    available = {entry["name"]: {f32_version(branch["version"])
                                 for branch in entry["branches"]}
                 for entry in tracking[kind]}
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink():
            raise ScanError(f"Refusing symlinked manifest: {path}")
        content = changes.get(path, path.read_text(encoding="utf-8"))
        if content is None:
            continue
        data = json.loads(content)
        if kind == "roms":
            seen = set()
            for branch in data["branches"]:
                name = branch["target_rom"]
                version = manifest_f32(branch["android_version"])
                selector = (name, version, branch.get("device"),
                            branch.get("use_regex"))
                if selector in seen:
                    raise ScanError(f"Duplicate ROM selector in {path}: {name}")
                seen.add(selector)
                if version not in available.get(name, set()):
                    raise ScanError(f"Dangling ROM selector in {path}: {name}")
        else:
            name = data["target_recovery"]
            if manifest_f32(data["android_version"]) not in available.get(name, set()):
                raise ScanError(f"Dangling recovery selector in {path}: {name}")


def apply_registry_update(tracking_path, configs_dir, proposed, output, manifests):
    """Stage a local source-tree edit before changing any registry file."""
    updates = dict(manifests)
    updates[tracking_path] = render_tracking(proposed)
    updates.update({configs_dir / name: output[name] for name in OUTPUTS})
    apply_updates(updates, tracking_path=tracking_path, configs_dir=configs_dir)


def transaction_root(paths):
    return pathlib.Path(os.path.commonpath([str(path.parent.resolve()) for path in paths]))


def sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def cleanup_transaction(directory, root, root_fd=None, transaction_fd=None):
    """Remove journal and backups via pinned directory handles."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    owned = root_fd is None
    if owned:
        root_fd = os.open(root, flags)
        try:
            transaction_fd = os.open(directory.name, flags, dir_fd=root_fd)
        except BaseException:
            os.close(root_fd)
            raise
    assert root_fd is not None and transaction_fd is not None
    try:
        markers = {"journal.json", "committed", "rolledback", "owner.marker"}
        os.lseek(transaction_fd, 0, os.SEEK_SET)
        for name in os.listdir(transaction_fd):
            if name in markers:
                continue
            mode = os.stat(name, dir_fd=transaction_fd, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                raise ScanError(f"Unexpected registry transaction entry: {name}")
            os.unlink(name, dir_fd=transaction_fd)
        for name in ("journal.json", "committed", "rolledback", "owner.marker"):
            try:
                os.unlink(name, dir_fd=transaction_fd)
            except FileNotFoundError:
                pass
        current = os.stat(directory.name, dir_fd=root_fd, follow_symlinks=False)
        pinned = os.fstat(transaction_fd)
        if (not stat.S_ISDIR(current.st_mode) or
                (current.st_dev, current.st_ino) != (pinned.st_dev, pinned.st_ino)):
            raise ScanError(f"Registry transaction directory moved: {directory}")
        os.rmdir(directory.name, dir_fd=root_fd)
        os.fsync(root_fd)
    finally:
        if owned:
            os.close(transaction_fd)
            os.close(root_fd)


def restore_transaction(directory, root, tracking_path=None, configs_dir=None):
    """Roll back an incomplete edit without following swapped directory names."""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise ScanError("Safe registry recovery requires POSIX directory handles")
    if directory.parent != root:
        raise ScanError(f"Unsafe registry transaction directory: {directory}")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, flags)
    try:
        transaction_fd = os.open(directory.name, flags, dir_fd=root_fd)
        try:
            if not os.listdir(transaction_fd):
                cleanup_transaction(directory, root, root_fd, transaction_fd)
                return
            details = os.fstat(transaction_fd)
            if details.st_uid != os.getuid() or stat.S_IMODE(details.st_mode) != 0o700:
                raise ScanError(f"Unowned registry transaction directory: {directory}")
            marker_fd = os.open("owner.marker", os.O_RDONLY | os.O_NOFOLLOW,
                                dir_fd=transaction_fd)
            with os.fdopen(marker_fd, "r", encoding="utf-8") as stream:
                if stream.read() != "android-registry-v1\n":
                    raise ScanError(f"Unrecognized registry transaction directory: {directory}")
            for name in ("committed", "rolledback"):
                try:
                    mode = os.stat(name, dir_fd=transaction_fd,
                                   follow_symlinks=False).st_mode
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(mode):
                    raise ScanError(f"Unsafe registry completion marker: {directory / name}")
                cleanup_transaction(directory, root, root_fd, transaction_fd)
                return
            try:
                journal_fd = os.open("journal.json", os.O_RDONLY | os.O_NOFOLLOW,
                                     dir_fd=transaction_fd)
            except FileNotFoundError:
                cleanup_transaction(directory, root, root_fd, transaction_fd)
                return
            with os.fdopen(journal_fd, "r", encoding="utf-8") as stream:
                entries = json.load(stream)
            configs = (configs_dir or root).absolute()
            tracking = (tracking_path or configs / "tracking.toml").absolute()
            allowed_files = {tracking} | {configs / name for name in OUTPUTS}
            manifest_dirs = {configs / "manifest", configs / "manifest" / "recovery"}
            if not isinstance(entries, list):
                raise ScanError(f"Invalid registry transaction journal: {directory}")
            seen_paths = set()
            for index, item in enumerate(entries):
                if (not isinstance(item, dict) or not isinstance(item.get("path"), str) or
                        not isinstance(item.get("existed"), bool)):
                    raise ScanError(f"Invalid registry transaction entry: {directory}")
                path = pathlib.Path(item["path"])
                if (not path.is_absolute() or not path.is_relative_to(root) or
                        path.resolve(strict=False) != path or path in seen_paths or
                        not (path in allowed_files or
                             (path.parent in manifest_dirs and path.suffix == ".json"))):
                    raise ScanError(f"Unsafe registry recovery target: {path}")
                seen_paths.add(path)
                if item["existed"]:
                    name = f"old-{index}"
                    mode = os.stat(name, dir_fd=transaction_fd,
                                   follow_symlinks=False).st_mode
                    if not stat.S_ISREG(mode):
                        raise ScanError(f"Missing registry recovery backup: {name}")
            for index, item in reversed(list(enumerate(entries))):
                path = pathlib.Path(item["path"])
                parent_fd = os.dup(root_fd)
                try:
                    for component in path.parent.relative_to(root).parts:
                        child_fd = os.open(component, flags, dir_fd=parent_fd)
                        os.close(parent_fd)
                        parent_fd = child_fd
                    if item["existed"]:
                        replacement = f"restore-{index}"
                        try:
                            os.unlink(replacement, dir_fd=transaction_fd)
                        except FileNotFoundError:
                            pass
                        os.link(f"old-{index}", replacement,
                                src_dir_fd=transaction_fd,
                                dst_dir_fd=transaction_fd, follow_symlinks=False)
                        os.replace(replacement, path.name,
                                   src_dir_fd=transaction_fd, dst_dir_fd=parent_fd)
                    else:
                        try:
                            os.unlink(path.name, dir_fd=parent_fd)
                        except FileNotFoundError:
                            pass
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
            marker_fd = os.open("rolledback", os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                                os.O_NOFOLLOW, 0o600, dir_fd=transaction_fd)
            with os.fdopen(marker_fd, "w", encoding="utf-8") as stream:
                stream.write("complete\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(transaction_fd)
            cleanup_transaction(directory, root, root_fd, transaction_fd)
        finally:
            os.close(transaction_fd)
    finally:
        os.close(root_fd)


def recover_pending(root, tracking_path=None, configs_dir=None):
    for directory in sorted(root.glob(".android-registry-txn-*")):
        restore_transaction(directory, root, tracking_path, configs_dir)


def apply_updates(updates, tracking_path=None, configs_dir=None):
    """Stage source edits with durable backups for later crash recovery."""
    root = transaction_root(updates)
    recover_pending(root, tracking_path, configs_dir)
    directory = pathlib.Path(tempfile.mkdtemp(prefix=".android-registry-txn-",
                                               dir=root))
    try:
        (directory / "owner.marker").write_text("android-registry-v1\n", encoding="utf-8")
        entries = []
        for index, (path, content) in enumerate(updates.items()):
            if path.is_symlink() or path.absolute() != path.resolve(strict=False):
                raise ScanError(f"Refusing symlinked registry file: {path}")
            existed = path.exists()
            entries.append({"path": str(path.absolute()), "existed": existed})
            mode = stat.S_IMODE(path.stat().st_mode) if existed else 0o644
            if existed:
                os.link(path, directory / f"old-{index}")
            if content is not None:
                with (directory / f"new-{index}").open("wb") as stream:
                    os.fchmod(stream.fileno(), mode)
                    stream.write(content.encode("utf-8"))
                    stream.flush()
                    os.fsync(stream.fileno())
        journal_part = directory / "journal.part"
        with journal_part.open("w", encoding="utf-8") as stream:
            stream.write(json.dumps(entries))
            stream.flush()
            os.fsync(stream.fileno())
        os.rename(journal_part, directory / "journal.json")
        sync_directory(directory)
        for index, (path, content) in enumerate(updates.items()):
            if content is None:
                path.unlink()
            else:
                os.replace(directory / f"new-{index}", path)
            sync_directory(path.parent)
        with (directory / "committed").open("w", encoding="utf-8") as stream:
            stream.write("complete\n")
            stream.flush()
            os.fsync(stream.fileno())
        sync_directory(directory)
    except BaseException:
        try:
            restore_transaction(directory, root, tracking_path, configs_dir)
        except Exception as error:
            raise ScanError(f"Registry rollback incomplete at {directory}: {error}") from error
        raise
    cleanup_transaction(directory, root)


def manage(tracking, tracking_path, configs_dir, input_fn=input,
           fetch_fn=None):
    """Interactive entry management; only confirmed deletes touch manifests."""
    while True:
        action = input_fn("Action (add-rom, add-recovery, delete-rom, "
                          "delete-recovery, delete-branch, done): ").strip()
        if action == "done":
            return
        if action in ("add-rom", "add-recovery"):
            kind = "roms" if action == "add-rom" else "recoveries"
            repo = input_fn("GitHub OWNER/REPO: ").strip()
            proposed = copy.deepcopy(tracking)
            add_repository(proposed, kind, repo, input_fn)
            live = (fetch_fn or fetch_branches)(repo, token=os.getenv("GITHUB_TOKEN"))
            generate(proposed)
            apply_registry_update(tracking_path, configs_dir, proposed,
                                  generate(proposed)[0], {})
            tracking.clear()
            tracking.update(proposed)
            try:
                review(tracking, {repo: live}, input_fn,
                       on_decision=lambda data: apply_registry_update(
                           tracking_path, configs_dir, data, generate(data)[0], {}),
                       only_repos={repo})
            finally:
                committed = load_tracking(tracking_path)
                write_registry(configs_dir, generate(committed)[0])
            continue
        if action not in ("delete-rom", "delete-recovery", "delete-branch"):
            print("Unknown action; no changes made.")
            continue
        if action == "delete-branch":
            choice = input_fn("Branch belongs to rom or recovery? ").strip()
            if choice not in ("rom", "recovery"):
                print("Deletion cancelled.")
                continue
            kind = "roms" if choice == "rom" else "recoveries"
        else:
            kind = "roms" if action == "delete-rom" else "recoveries"
        for index, entry in enumerate(tracking[kind], 1):
            print(f"{index}: {entry['name']} ({entry['repo']})")
        choice = input_fn("Entry number to delete (or blank to cancel): ").strip()
        if not choice.isdecimal() or not 1 <= int(choice) <= len(tracking[kind]):
            print("Deletion cancelled.")
            continue
        index = int(choice) - 1
        name = tracking[kind][index]["name"]
        branch_index = None
        if action == "delete-branch":
            branches = tracking[kind][index]["branches"]
            for number, branch in enumerate(branches, 1):
                print(f"{number}: Android {branch['version']} ({branch['branch']})")
            choice = input_fn("Branch mapping number to delete: ").strip()
            if not choice.isdecimal() or not 1 <= int(choice) <= len(branches):
                print("Deletion cancelled.")
                continue
            branch_index = int(choice) - 1
        removed = (tracking[kind][index]["branches"][branch_index]
                   if branch_index is not None else None)
        label = removed["branch"] if removed else name
        version = version_number(removed["version"]) if removed else None
        changes = plan_manifest_cleanup(configs_dir, kind, name, version)
        for path in changes:
            print(f"Dependent local manifest: {path}")
        confirmation = input_fn(f"Remove {label} and those manifest references? "
                                f"Type DELETE {label}: ").strip()
        if confirmation != f"DELETE {label}":
            print("Deletion cancelled.")
            continue
        proposed = copy.deepcopy(tracking)
        if branch_index is None:
            del proposed[kind][index]
        else:
            del proposed[kind][index]["branches"][branch_index]
            proposed[kind][index]["ignored"].append(label)
            proposed[kind][index]["ignored"].sort()
        output, _ = generate(proposed)
        validate_manifest_graph(configs_dir, proposed, changes, kind)
        apply_registry_update(tracking_path, configs_dir, proposed, output, changes)
        tracking.clear()
        tracking.update(proposed)


def fetch_branches(repo, api_base="https://api.github.com", token=None):
    """Read all pages from the GitHub REST branch endpoint; fail closed."""
    if not REPO.fullmatch(repo) or any(part in (".", "..") for part in repo.split("/")):
        raise ScanError(f"Invalid GitHub repository: {repo!r}")
    base = api_base.rstrip("/")
    url = f"{base}/repos/{repo}/branches?per_page=100&page=1"
    visited, branches = set(), []
    while url:
        parsed = urllib.parse.urlsplit(url)
        expected = urllib.parse.urlsplit(base)
        if (url in visited or parsed.scheme != expected.scheme or
                parsed.netloc != expected.netloc or
                parsed.path != f"{expected.path}/repos/{repo}/branches"):
            raise ScanError(f"Invalid pagination URL for {repo}")
        visited.add(url)
        headers = {"Accept": "application/vnd.github+json",
                   "User-Agent": "glider-android-registry-scan"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            with OPENER.open(
                    urllib.request.Request(url, headers=headers), timeout=20) as response:
                payload = json.load(response)
                links = response.headers.get("Link", "")
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            raise ScanError(f"Branch scan failed for {repo}: {type(exc).__name__}") from exc
        if not isinstance(payload, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("name"), str)
                for item in payload):
            raise ScanError(f"Unexpected branch response for {repo}")
        branches.extend(item["name"] for item in payload)
        next_urls = []
        for part in links.split(","):
            segments = part.split(";")
            if any(re.fullmatch(r'rel\s*=\s*(?:"next"|next)', field.strip(),
                                re.IGNORECASE) for field in segments[1:]):
                next_urls.append(segments[0].strip().strip("<>"))
        if len(next_urls) > 1:
            raise ScanError(f"Ambiguous pagination for {repo}")
        url = next_urls[0] if next_urls else None
    if not branches:
        raise ScanError(f"No branches returned for {repo}")
    return branches


def check_registry(directory, output):
    return all((directory / name).is_file() and
               (directory / name).read_text(encoding="utf-8") == output[name]
               for name in OUTPUTS)


def write_registry(directory, output):
    apply_updates({directory / name: output[name] for name in OUTPUTS},
                  tracking_path=directory / "tracking.toml", configs_dir=directory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tracking", type=pathlib.Path,
                        default=CONFIGS / "tracking.toml")
    parser.add_argument("--configs-dir", type=pathlib.Path, default=CONFIGS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true",
                      help="Check JSON against TOML without contacting GitHub")
    mode.add_argument("--generate", action="store_true",
                      help="Regenerate JSON from TOML without contacting GitHub")
    mode.add_argument("--scan", action="store_true",
                      help="List unclassified/missing branches without prompting")
    mode.add_argument("--manage", action="store_true",
                      help="Interactively add or delete ROM/recovery entries")
    mode.add_argument("--add-rom", metavar="OWNER/REPO")
    mode.add_argument("--add-recovery", metavar="OWNER/REPO")
    args = parser.parse_args(argv)
    try:
        recover_pending(transaction_root((args.tracking, args.configs_dir / OUTPUTS[0])),
                        tracking_path=args.tracking, configs_dir=args.configs_dir)
        tracking = load_tracking(args.tracking)
        if args.manage:
            manage(tracking, args.tracking, args.configs_dir,
                   input_fn=input, fetch_fn=fetch_branches)
            return 0
        if args.add_rom or args.add_recovery:
            add_repository(tracking, "roms" if args.add_rom else "recoveries",
                           args.add_rom or args.add_recovery, input_fn=input)
        if args.check or args.generate:
            output, _ = generate(tracking)
            if args.check:
                if not check_registry(args.configs_dir, output):
                    raise ScanError("Generated registry differs from committed JSON")
            else:
                write_registry(args.configs_dir, output)
            print("Registry checked" if args.check else "Registry generated")
            return 0
        repos = {entry["repo"] for kind in ("roms", "recoveries")
                 for entry in tracking[kind]}
        discovered = {repo: fetch_branches(repo, token=os.getenv("GITHUB_TOKEN"))
                      for repo in sorted(repos)}
        generate(tracking, discovered)  # Validate before any write or prompt.
        if args.scan:
            for message in generate(tracking, discovered)[1]:
                print(message)
            return 0
        if args.add_rom or args.add_recovery:
            save_tracking(args.tracking, tracking)
        try:
            review(tracking, discovered, input_fn=input,
                   on_decision=lambda data: apply_registry_update(
                       args.tracking, args.configs_dir, data, generate(data)[0], {}))
        except (KeyboardInterrupt, EOFError):
            committed = load_tracking(args.tracking)
            write_registry(args.configs_dir, generate(committed)[0])
            print("Review interrupted; regenerated JSON from saved TOML", file=sys.stderr)
            return 130
        output, report = generate(tracking, discovered)
        write_registry(args.configs_dir, output)
        print("Registry updated")
        for message in report:
            print(message)
        return 0
    except (ScanError, OSError, KeyError, TypeError, ValueError) as exc:
        print(f"Android registry scan failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
