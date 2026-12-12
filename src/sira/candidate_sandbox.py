"""Build offline candidate commands with an explicit filesystem allowlist."""
from pathlib import Path
import shutil
from typing import Mapping, Sequence

SYSTEM_PYTHON = "/usr/bin/python3"
WORKSPACE = "/work"
_TOOLCHAIN = (
    "/usr/bin", "/usr/lib", "/usr/lib32", "/usr/lib64", "/usr/libexec",
    "/usr/share", "/usr/include", "/bin", "/lib", "/lib32", "/lib64",
)


def find_sandbox() -> str | None:
    return shutil.which("bwrap", path="/usr/bin:/bin")


def sandbox_command(
    workspace: Path,
    argv: Sequence[str],
    *,
    bubblewrap: str,
    environment: Mapping[str, str],
    writable: bool = True,
) -> list[str]:
    """Expose system tools, private scratch space and one candidate workspace."""
    workspace = Path(workspace).resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("sandbox workspace must be a directory")
    command = [
        bubblewrap, "--unshare-all", "--die-with-parent", "--new-session",
        "--cap-drop", "ALL", "--clearenv",
    ]
    for directory in _TOOLCHAIN:
        if Path(directory).is_dir():
            command.extend(("--ro-bind", directory, directory))
    command.extend((
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--dir", "/tmp/home", "--dir", "/tmp/cache",
        "--bind" if writable else "--ro-bind", str(workspace), WORKSPACE,
        "--chdir", WORKSPACE,
    ))
    sandbox_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp/home",
        "XDG_CACHE_HOME": "/tmp/cache",
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        **environment,
    }
    for name, value in sorted(sandbox_env.items()):
        command.extend(("--setenv", name, value))
    return [*command, "--", *argv]
