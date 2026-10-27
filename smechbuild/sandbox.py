"""Run a build in a locked-down rootless podman container.

The threat model assumes the source being built is hostile (see
docs/THREAT-MODEL.md): no network, no capabilities, a read-only root
filesystem, unprivileged uid, bounded memory/processes/log/output/time.
"""

import os
import subprocess
import threading

from .errors import SmechbuildError

# podman's own exit codes: 125 = podman failed, 126/127 = command not runnable.
# Those say nothing about the build, so they are retryable infrastructure faults.
_PODMAN_INFRA = (125, 126, 127)


class SandboxError(SmechbuildError):
    pass


def command(cfg, recipe, dirs, env, container_name):
    runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runner.sh")
    cmd = [
        "podman", "run", "--rm", "--name", container_name,
        "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        # label=disable: do not relabel host trees (toolchain, cache) for SELinux;
        # isolation comes from the namespaces, dropped caps, no network and the
        # read-only root, not from labels.
        "--security-opt=label=disable",
        "--read-only",
        "--tmpfs", "/tmp:rw,exec,size=4g", "--tmpfs", "/var/tmp:rw,exec,size=1g",
        "--userns=keep-id", "--user", f"{os.getuid()}:{os.getgid()}",
        "--hostname", "smechbuild",
        f"--cpus={cfg.jobs}", f"--memory={cfg.memory}", f"--memory-swap={cfg.memory}",
        f"--pids-limit={cfg.pids_limit}",
        "--ulimit", "core=0", "--ulimit", "nofile=65536:65536",
        f"--timeout={cfg.build_timeout}",
        "--entrypoint", "/bin/sh",
        "-e", "HOME=/tmp",
        "-v", f"{dirs['src']}:/build/src:rw",
        "-v", f"{dirs['obj']}:/build/obj:rw",
        "-v", f"{dirs['destdir']}:/destdir:rw",
        "-v", f"{dirs['sysroot']}:/sysroot:ro",
        "-v", f"{recipe.path}:/recipe:ro",
        "-v", f"{runner}:/runner.sh:ro",
    ]
    if "extra" in dirs:
        cmd += ["-v", f"{dirs['extra']}:/build/extra:ro"]
    if cfg.toolchain:
        cmd += ["-v", f"{cfg.toolchain}:/toolchain:ro"]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    return cmd + [cfg.image, "/runner.sh"]


def run(cfg, recipe, dirs, env, log_path, container_name):
    """Raises SandboxError on failure; the whole output goes to log_path,
    truncated at cfg.max_log so a chatty build cannot fill the disk."""
    cmd = command(cfg, recipe, dirs, env, container_name)
    written, truncated = 0, False
    with open(log_path, "wb") as log:
        log.write((" ".join(cmd) + "\n").encode())
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        # podman's --timeout covers the container; this covers a wedged podman
        watchdog = threading.Timer(cfg.build_timeout + 60, lambda: proc.kill())
        watchdog.start()
        try:
            for chunk in iter(lambda: proc.stdout.read(65536), b""):
                if written < cfg.max_log:
                    log.write(chunk[: cfg.max_log - written])
                    written += len(chunk)
                elif not truncated:
                    log.write(f"\n[smechbuild: log truncated at {cfg.max_log} bytes]\n".encode())
                    truncated = True
            rc = proc.wait()
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()
            proc.stdout.close()
    if rc != 0:
        infra = rc in _PODMAN_INFRA
        raise SandboxError(
            f"{'container runtime failed' if infra else 'build failed'} (exit {rc}; log {log_path})",
            transient=infra)


def tree_size(path):
    total = 0
    for root, _d, files in os.walk(path):
        for f in files:
            p = os.path.join(root, f)
            if not os.path.islink(p):
                total += os.path.getsize(p)
    return total
