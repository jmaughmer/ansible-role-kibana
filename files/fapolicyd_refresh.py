#!/usr/bin/python3
"""Build a Kibana fapolicyd trust drop-in without exposing a partial file.

Usage: fapolicyd_refresh.py TRUST_FILE HOME PATTERNS_JSON EXTRA_PATHS_JSON
The trust file is replaced atomically.  Entries outside HOME and the explicit
extra paths are retained, including comments and malformed administrator lines.
"""

import fnmatch
import hashlib
import json
import os
import stat
import sys
import tempfile


def is_under(path, root):
    path = os.path.abspath(path)
    root = os.path.abspath(root)
    return path == root or path.startswith(root + os.sep)


def is_skipped(path, roots):
    return any(is_under(path, root) for root in roots)


def files_under(home, patterns, skip):
    found = set()
    for root, dirs, files in os.walk(home):
        dirs[:] = sorted(
            directory for directory in dirs
            if not is_skipped(os.path.join(root, directory), skip)
        )
        for filename in sorted(files):
            path = os.path.join(root, filename)
            if (
                not os.path.islink(path)
                and not is_skipped(path, skip)
                and any(fnmatch.fnmatchcase(filename, pattern) for pattern in patterns)
            ):
                found.add(os.path.abspath(path))
    return found


def desired_files(home, patterns, extra_paths):
    found = files_under(home, patterns, extra_paths)
    for extra in extra_paths:
        if os.path.islink(extra):
            continue
        if os.path.isfile(extra):
            found.add(os.path.abspath(extra))
        elif os.path.isdir(extra):
            found.update(files_under(extra, ["*"], []))
    return sorted(found)


def entry(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return "%s %d %s" % (path, os.stat(path).st_size, digest.hexdigest())


def retained_entries(path, home, extra_paths):
    if not os.path.exists(path):
        return []
    retained = []
    with open(path, encoding="utf-8") as stream:
        for line in stream:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                retained.append(line.rstrip("\n"))
                continue
            fields = stripped.split()
            managed = len(fields) >= 3 and (
                is_under(fields[0], home)
                or any(is_under(fields[0], extra) for extra in extra_paths)
            )
            if not managed:
                retained.append(line.rstrip("\n"))
    return retained


def atomic_write(path, content):
    """Write beside path and rename; an error leaves the old file untouched."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, temporary = tempfile.mkstemp(prefix=".ansible-kibana-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if os.path.exists(path):
            metadata = os.stat(path)
            os.chmod(temporary, stat.S_IMODE(metadata.st_mode))
            try:
                os.chown(temporary, metadata.st_uid, metadata.st_gid)
            except PermissionError:
                pass
        else:
            os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def main(argv):
    if len(argv) != 5:
        raise SystemExit("usage: fapolicyd_refresh.py TRUST_FILE HOME PATTERNS EXTRA")
    path, home = os.path.abspath(argv[1]), os.path.abspath(argv[2])
    patterns = json.loads(argv[3])
    extra_paths = [os.path.abspath(item) for item in json.loads(argv[4])]
    retained = retained_entries(path, home, extra_paths)
    desired = [entry(item) for item in desired_files(home, patterns, extra_paths)]
    lines = retained + desired
    content = "\n".join(lines) + ("\n" if lines else "")
    try:
        with open(path, encoding="utf-8") as stream:
            unchanged = stream.read() == content
    except FileNotFoundError:
        unchanged = False
    if unchanged:
        print("unchanged")
        return
    atomic_write(path, content)
    print("changed")


if __name__ == "__main__":
    main(sys.argv)
