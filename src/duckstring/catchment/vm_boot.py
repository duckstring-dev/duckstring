"""What the VM backends without a baked image share (Azure VMs, Compute Engine): the boot script that installs
Duckstring with uv and runs a Duck or Pool agent, unique VM names, and the watcher that deletes a VM once its
Duck has exited (a clean exit powers the OS off, which on Azure still bills the VM and on Compute Engine still
bills its disk)."""

from __future__ import annotations

import logging
import re
import secrets
import shlex
import time

log = logging.getLogger("duckstring.vm")

REMOTE_ROOT = "/var/lib/duckstring"
WATCH_POLL_S = 20.0
WATCH_FOR_S = 6 * 3600.0  # how long a released VM is watched for its Duck to exit
INSTALL_ATTEMPTS = 5
INSTALL_WAIT_S = 30
FAILED_BOOT_OFF_S = 900  # a machine whose boot failed powers off this long after, its console readable meanwhile


def vm_name(stem: str) -> str:
    """A unique VM name from a pond key or pool (lower-case letters, digits and hyphens, starting with a letter,
    at most 50 characters: inside every cloud's limit)."""
    stem = re.sub(r"[^a-z0-9-]+", "-", stem.lower()).strip("-")[:36]
    return f"duck-{stem}-{secrets.token_hex(3)}"


def spot_requested(dc: dict | None, default) -> bool:
    """Whether a spawn asked for Spot capacity (lean-catchment part 6): the deploy config's ``spot`` over the
    launcher's env default. Spot machines cost a fraction of on-demand ones and the provider may take one back;
    the Catchment then runs the Duck's Runs again elsewhere, without spending a retry."""
    value = (dc or {}).get("spot")
    if value in (None, ""):
        value = default
    return str(value or "").strip().lower() in ("true", "1", "yes", "on", "enabled")


def on_failure() -> str:
    """The boot script's line that powers the machine off a while after any boot step fails. The Catchment
    usually deletes such a machine first (a Pool machine whose agent never dials back, a Duck that never does), so
    this is for a machine left with no Catchment to delete it: before, it ran on with nothing on it, billing."""
    return f"trap 'sleep {FAILED_BOOT_OFF_S}; shutdown -h now' ERR"


def retrying(command: str, refresh: str = "") -> list[str]:
    """Boot script lines running ``command`` up to :data:`INSTALL_ATTEMPTS` times, :data:`INSTALL_WAIT_S` apart.
    ``$refresh`` in the command is empty on the first attempt and ``refresh`` after a failure (a flag that skips
    the installer's index cache): a version published minutes ago can be missing from the package index for a
    while, which failed the 0.10.0rc2 smoke test's first Pool machine. The last failure fails the boot."""
    return [
        "refresh=",
        f"for attempt in $(seq {INSTALL_ATTEMPTS}); do",
        f"  {command} && break",
        f'  if [ "$attempt" = {INSTALL_ATTEMPTS} ]; then false; fi',
        f"  refresh={refresh}; sleep {INSTALL_WAIT_S}",
        "done",
    ]


def default_pip_spec(extra: str) -> str:
    from .. import __version__

    return f"duckstring[{extra}]=={__version__}"


def boot_script(args: list[str], pip_spec: str) -> str:
    """The startup script: install Duckstring into its own environment with uv (Ubuntu's system Python refuses
    ``pip install``), run the module, and power off when it exits cleanly. Installs are retried, and a failed
    boot powers off later (:func:`retrying`, :func:`on_failure`). Output goes to the serial console, which each
    cloud keeps for ``diagnose``."""
    run = " ".join(shlex.quote(a) for a in ["/opt/duckstring/bin/python", "-m", *args])
    lines = [
        "#!/bin/bash",
        "set -euxo pipefail",
        "exec > >(tee -a /dev/console /var/log/duckstring-boot.log) 2>&1",
        on_failure(),
        f"mkdir -p {REMOTE_ROOT}",
        f"export HOME=/root UV_CACHE_DIR={REMOTE_ROOT}/uv-cache",
        *retrying("curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh"),
        "uv venv --allow-existing /opt/duckstring --python 3.12",
        # Several specs, space-separated, install together (a wheel and a pre-release dependency's wheel).
        *retrying("uv pip install $refresh --python /opt/duckstring/bin/python "
                  + " ".join(shlex.quote(p) for p in pip_spec.split()), refresh="--refresh"),
        f"{run} && shutdown -h now",
    ]
    return "\n".join(lines) + "\n"


def delete_when_stopped(launcher, address, *, poll_s: float = WATCH_POLL_S) -> None:
    """Watch a released VM until its Duck has exited (``launcher.vm_live`` turns false), then delete it; a VM
    still up after ``WATCH_FOR_S`` is deleted anyway."""
    deadline = time.monotonic() + WATCH_FOR_S
    while time.monotonic() < deadline:
        try:
            state = launcher.vm_state(address)
            if state == "gone":
                return
            if not launcher.vm_live(address):
                launcher.delete_vm(address)
                return
        except Exception:
            log.debug("%s: state check failed for %s", launcher.name, address[-1], exc_info=True)
        time.sleep(poll_s)
    log.warning("%s: %s still running %d h after its Duck was released; deleting it",
                launcher.name, address[-1], WATCH_FOR_S // 3600)
    launcher.delete_vm(address)
