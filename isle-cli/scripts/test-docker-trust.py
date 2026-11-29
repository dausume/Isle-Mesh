#!/usr/bin/env python3
"""Trust kept consistent for every kind of plan, without host trust or network changes:

  the isle names Docker must trust come from data (storage_kinds.TRUST + the App Store definitions);
  import_docker writes and rotates them, and removes certs.d entries left holding an earlier isle root;
  isle trust ensure brings each store to the consented root, writes only what differs, and takes no new decision;
  every operation that succeeds ends with ensure (operations.keep_trust), and records whether trust is consistent;
  uninstall archives the Docker entries trust wrote.
"""
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import operations  # noqa: E402
import storage_kinds  # noqa: E402
import trust_targets  # noqa: E402

source = (HERE / "trust.sh").read_text()


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module); return module


def ca(path, subject, key):
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(path),
        "-days", "1", "-subj", subject, "-addext", "basicConstraints=critical,CA:TRUE"], capture_output=True, check=True)
    return path.read_text()


def definition(folder, name, roles):
    (folder / name).mkdir(parents=True)
    (folder / name / "release.json").write_text(json.dumps(
        {"name": name, "storageSlots": [{"name": "s%d" % i, "role": r} for i, r in enumerate(roles)]}))


# ---- the names come from data
assert trust_targets.hosts("docker") == ["registry.isle"]          # the definitions shipped with the CLI
assert storage_kinds.TRUST["image-registry"] == ("docker",)
with tempfile.TemporaryDirectory() as d:
    releases = Path(d)
    definition(releases, "images-two", ["registry"])               # a new registry app: trusted with no edit
    definition(releases, "files", ["assets", "blob"])              # not a registry kind: no Docker trust
    definition(releases, "mixed", ["backup", "registry"])
    assert trust_targets.hosts("docker", releases) == ["images-two.isle", "mixed.isle"]
    definition(releases, "odd", ["no-such-role"])
    try:
        trust_targets.hosts("docker", releases); raise AssertionError("an unknown role must not be passed over")
    except ValueError:
        pass
print("PASS: the isle names Docker trusts come from the storage kinds and the App Store definitions")

with tempfile.TemporaryDirectory(prefix="isle-trust-") as directory:
    root = Path(directory)
    cert = root / "root.crt"
    current = ca(cert, "/O=Polari Root CA/CN=Polari Root CA current", root / "k")
    earlier = ca(root / "earlier.crt", "/O=Polari Root CA/CN=Polari Root CA Root CA", root / "k")
    foreign = ca(root / "foreign.crt", "/CN=Some other registry CA", root / "k")
    bare = root / "bare"; bare.mkdir()                             # a PATH with no docker on it
    for tool in ("install", "cmp", "bash", "ls", "openssl", "grep", "rm", "rmdir", "basename", "cp", "cut", "tr", "id",
                 "python3", "dirname", "cat"):
        os.symlink(shutil.which(tool), bare / tool)
    tools = root / "tools"; tools.mkdir()
    calls = root / "calls"
    for name in ("docker", "update-ca-certificates"):
        (tools / name).write_text("#!/bin/sh\necho %s >> %s\n" % (name, shlex.quote(str(calls))))
        (tools / name).chmod(0o755)
    certs = root / "certs.d"
    system, firefox = root / "system-root.crt", root / "firefox-root.crt"
    functions = source[source.index("valid_root(){"):source.index("install_trust() {")]
    setup = ("set -u\nsudo(){ \"$@\"; }; ok(){ echo \"OK $*\"; }; warn(){ echo \"WARN $*\"; }; fail(){ echo \"FAIL $*\"; };\n"
        "as_trust_user(){ \"$@\"; }; fp_of(){ openssl x509 -in \"$1\" -noout -fingerprint -sha256 | cut -d= -f2; }\n"
        f"docker_hosts(){{ echo registry.isle; }}\nCA={shlex.quote(str(cert))}\nDOCKER_CERTS={shlex.quote(str(certs))}\n"
        f"SYSTEM_CA={shlex.quote(str(system))}\nFIREFOX_CA={shlex.quote(str(firefox))}\n"
        f"TRUST_USER={shlex.quote(str(os.getuid()))}\nNICK='Isle Root CA'\n")

    def run(call, path):
        calls.write_text("")
        done = subprocess.run(["bash", "-c", setup + functions + "\n" + call], capture_output=True, text=True,
            env={"PATH": path, "HOME": directory})
        return done.returncode, done.stdout, calls.read_text().split()

    # ---- import_docker
    rc, _, _ = run("import_docker", str(bare))
    assert rc == 0 and not certs.exists()
    target = certs / "registry.isle" / "ca.crt"
    target.parent.mkdir(parents=True); target.write_text("an older root\n")
    def entry(host, files):
        (certs / host).mkdir()
        for name, text in files.items(): (certs / host / name).write_text(text)
    entry("192.0.2.10:5000", {"ca.crt": earlier})                 # an earlier isle root alone: removed
    entry("192.0.2.11:5000", {"ca.crt": earlier, "client.cert": "x"})   # more than a ca.crt: kept
    entry("other.example:5000", {"ca.crt": foreign})              # not an isle root: kept
    entry("192.0.2.12:5000", {"ca.crt": current})                 # the current root: kept
    rc, out, _ = run("import_docker", f"{tools}:{bare}")
    assert rc == 0 and "trusted for registry.isle" in out, out
    assert target.read_text() == current and target.stat().st_mode & 0o777 == 0o644
    assert sorted(d.name for d in certs.iterdir()) == ["192.0.2.11:5000", "192.0.2.12:5000", "other.example:5000", "registry.isle"]
    rc, out, _ = run("import_docker", f"{tools}:{bare}")
    assert rc == 0 and "trusted for" not in out                    # already current: nothing written, nothing said
    rc, out, _ = run("docker_hosts(){ return 1; }; import_docker", f"{tools}:{bare}")
    assert rc == 1                                                  # names not known: refused, not guessed
    print("PASS: Docker trust written, rotated, left alone when current; earlier isle roots removed, others kept")

    # ---- ensure
    rc, out, _ = run("ensure", f"{tools}:{bare}")
    assert rc == 0 and "not consented" in out and not system.exists()          # never a new trust decision
    system.write_text(current); firefox.write_text(current); target.write_text("stale\n")
    rc, out, called = run("ensure", f"{tools}:{bare}")
    assert rc == 0 and "trust consistent" in out, out
    assert target.read_text() == current and "update-ca-certificates" not in called   # only what differs is written
    system.write_text(earlier)                                     # the system store holds an older root
    rc, out, called = run("ensure", f"{tools}:{bare}")
    assert rc == 0 and system.read_text() == current and "update-ca-certificates" in called
    bad = root / "bad.crt"; bad.write_text("not a certificate\n")
    rc, out, _ = run(f"CA={shlex.quote(str(bad))}; ensure", f"{tools}:{bare}")
    assert rc == 1 and "refusing" in out
    print("PASS: ensure keeps every store on the consented root, writes only what differs, refuses bad material")

    # ---- the timer and every plan end in ensure
    update = source[source.index("update_trust() {"):source.index("case \"${1:-status}\"")]
    assert update.count("ensure") >= 2 and "ensure) ensure ;;" in source
    keep = root / "scripts"; keep.mkdir()
    status = root / "op"; status.mkdir()
    for rc_wanted, word in ((0, "consistent"), (1, "not consistent")):
        (keep / "trust.sh").write_text("[ \"$1\" = ensure ] && exit %d\nexit 9\n" % rc_wanted)
        operations.SCRIPTS = keep
        d = dict(state="succeeded")
        operations.atomic(status / "status.json", d)
        operations.keep_trust(status, d)
        assert json.loads((status / "status.json").read_text())["trust"] == word
    body = Path(operations.__file__).read_text()
    assert "if code==0: keep_trust(p,d)" in body
    print("PASS: every operation that succeeds ends with isle trust ensure and records whether trust is consistent")

    # ---- uninstall archives what trust wrote
    residue = load("residue", "uninstall-residue.py")
    found = residue.docker_trust(certs)
    assert found == [certs / "registry.isle"], found
    (certs / "registry.isle" / "extra").write_text("x")
    assert residue.docker_trust(certs) == []
    print("PASS: uninstall archives the Docker entries trust wrote, and only those")
