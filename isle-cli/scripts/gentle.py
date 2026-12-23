#!/usr/bin/env python3
"""Release work that never starves the device it runs on.

An update or a deployment may take as long as it needs; it must never take a device down with it, whatever else is
running there (release 107, 2026-12-22: publishing and loading a 3.4 GB image on isle-core, a single spinning disk,
drove the load to 18 with 65 % of the time waiting on the disk; services timed out, SSH stopped answering for a while
and the store install failed on timeouts).  So every heavy read, copy, hash and image load of a release goes through
here:

* the process runs at a low CPU and I/O priority (children inherit both);
* bytes move at a capped rate, and every few chunks the device is asked how it is doing (Linux pressure stall
  information, /proc/pressure, and the load per CPU); while it is under pressure the work pauses;
* what was read or written is dropped from the page cache again (a 3 GB file passing through would otherwise push
  the memory of the running services out to swap), and writes are flushed in small steps instead of one burst.

`calm()` is the same question before a step: it waits while the device is busy, up to a limit, and then lets the
step go on slowly.  Nothing here ever fails a step: a device that stays busy only makes the work slower.

ISLE_GENTLE=0 turns the pacing off (tests); ISLE_GENTLE_RATE_MIB sets the byte rate (default 40 MiB/s).
"""
import os, subprocess, sys, time

CHUNK = 4 * 1024 * 1024
CHECK_EVERY = 16 * CHUNK          # ask the device how it is doing every 64 MiB
FLUSH_EVERY = 16 * CHUNK          # write back at most 64 MiB at a time
IO_SOME = 30.0                    # % of the last 10 s some task waited on I/O
MEMORY_SOME = 10.0                # % of the last 10 s some task waited on memory
LOAD_PER_CPU = 2.0                # 1-minute load over the CPUs
PAUSE = 5                         # seconds between looks while the device is busy
CHUNK_HOLD = 120                  # the longest one pause inside a copy lasts before a chunk moves anyway
CALM_HOLD = 1800                  # the longest calm() waits before a step goes on (slowly)

def enabled(): return os.environ.get('ISLE_GENTLE', '1') != '0'

def rate():
    try: return max(1, int(os.environ.get('ISLE_GENTLE_RATE_MIB', '40'))) * 1024 * 1024
    except ValueError: return 40 * 1024 * 1024

def lower_priority():
    """This process and everything it starts: nice 10, I/O best-effort at the lowest level.  Never raises."""
    if not enabled(): return
    try:
        now = os.nice(0)
        if now < 10: os.nice(10 - now)
    except OSError: pass
    try:   # ioprio_set(IOPRIO_WHO_PROCESS, 0, class BE << 13 | level 7); x86_64 syscall 251, aarch64 30
        import ctypes, platform
        number = {'x86_64': 251, 'aarch64': 30}.get(platform.machine())
        if number: ctypes.CDLL(None, use_errno=True).syscall(number, 1, 0, (2 << 13) | 7)
    except (OSError, AttributeError): pass

def _avg10(path):
    try:
        with open(path) as f:
            for line in f:
                if line.startswith('some '):
                    for part in line.split():
                        if part.startswith('avg10='): return float(part[6:])
    except (OSError, ValueError): pass
    return None

def busy():
    """Why the device is too busy for heavy release work right now, or None."""
    if not enabled(): return None
    io = _avg10('/proc/pressure/io')
    if io is not None and io > IO_SOME: return 'the disk is busy (%.0f %% of the last 10 s waiting on I/O)' % io
    memory = _avg10('/proc/pressure/memory')
    if memory is not None and memory > MEMORY_SOME: return 'memory is short (%.0f %% of the last 10 s waiting on memory)' % memory
    try:
        load = os.getloadavg()[0] / (os.cpu_count() or 1)
        if load > LOAD_PER_CPU: return 'the CPUs are busy (load %.1f a CPU)' % load
    except OSError: pass
    return None

def calm(say=None, limit=CALM_HOLD, sleep=time.sleep, clock=time.monotonic):
    """Wait while the device is busy, at most `limit` seconds; returns the seconds waited.  Never fails: past the
    limit the caller goes on, and its own work is paced."""
    start, said = clock(), False
    while True:
        why = busy()
        if not why: return int(clock() - start)
        waited = clock() - start
        if waited >= limit:
            if say: say('the device is still busy after %d s (%s); going on slowly' % (waited, why))
            return int(waited)
        if say and not said: say('waiting for the device to calm down: %s' % why); said = True
        sleep(PAUSE)

class Pacer:
    """Caps the byte rate and pauses while the device is busy."""
    def __init__(self, sleep=time.sleep, clock=time.monotonic):
        self.sleep, self.clock, self.on = sleep, clock, enabled()
        self.start, self.moved, self.since_check = clock(), 0, 0

    def tick(self, n):
        if not self.on: return
        self.moved += n; self.since_check += n
        ahead = self.moved / rate() - (self.clock() - self.start)
        if ahead > 0: self.sleep(ahead)
        if self.since_check >= CHECK_EVERY:
            self.since_check, held = 0, 0
            while busy() and held < CHUNK_HOLD:
                self.sleep(PAUSE); held += PAUSE
            if held: self.start, self.moved = self.clock(), 0   # the rate counts again from here, no burst to catch up

def _drop(fd, offset, length):
    try: os.posix_fadvise(fd, offset, length, os.POSIX_FADV_DONTNEED)
    except (OSError, AttributeError): pass

def blocks(path, pacer=None):
    """The bytes of a file, chunk by chunk, paced, each read range dropped from the page cache afterwards."""
    pacer = pacer or Pacer()
    with open(path, 'rb') as f:
        fd, offset = f.fileno(), 0
        while True:
            b = f.read(CHUNK)
            if not b: break
            yield b
            _drop(fd, offset, len(b)); offset += len(b)
            pacer.tick(len(b))

def stream_blocks(stream, pacer=None):
    """The same for an open stream (a member of a tar file): paced; the cache of the whole file is dropped by the caller."""
    pacer = pacer or Pacer()
    while True:
        b = stream.read(CHUNK)
        if not b: break
        yield b
        pacer.tick(len(b))

def sha256_file(path):
    import hashlib
    h = hashlib.sha256()
    for b in blocks(path): h.update(b)
    return h.hexdigest()

def copy(source, target):
    """copyfile, paced: written back in small steps and dropped from the cache on both sides; fsynced at the end."""
    pacer = Pacer()
    with open(target, 'wb') as out:
        fd, written, flushed = out.fileno(), 0, 0
        for b in blocks(source, pacer):
            out.write(b); written += len(b)
            if written - flushed >= FLUSH_EVERY:
                out.flush(); os.fdatasync(fd); _drop(fd, flushed, written - flushed); flushed = written
        out.flush(); os.fsync(fd); _drop(fd, 0, 0)

def docker_load(path, stdout=None):
    """docker load of an image archive, fed at the paced rate (the daemon writes the layers as fast as it is fed).
    Returns the exit code.  With pacing off it is the plain `docker load --input`."""
    if not enabled(): return subprocess.run(['docker', 'load', '--input', str(path)], stdout=stdout).returncode
    proc = subprocess.Popen(['docker', 'load'], stdin=subprocess.PIPE, stdout=stdout)
    try:
        for b in blocks(path): proc.stdin.write(b)
    except BrokenPipeError: pass
    finally:
        try: proc.stdin.close()
        except BrokenPipeError: pass
    return proc.wait()

if __name__ == '__main__':
    # isle-cli shell scripts ask the same question: `python3 gentle.py busy` exits 0 (and says why) while the device is busy.
    if sys.argv[1:] == ['busy']:
        why = busy()
        if why: print(why)
        sys.exit(0 if why else 1)
    print('usage: gentle.py busy', file=sys.stderr); sys.exit(2)
