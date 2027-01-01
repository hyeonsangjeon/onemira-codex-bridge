"""Check prerequisites or manage per-user launch agents. Never modify app data."""

import argparse
import os
import plistlib
import sqlite3
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings
import summary as s
import worker as w

DOMAIN = f"gui/{os.getuid()}"
AGENTS = settings.HOME / "Library/LaunchAgents"
LABEL = "local.onemira-codex-bridge"
PYTHON = Path(sys.executable).absolute()


def specifications():
    common = dict(RunAtLoad=True, LimitLoadToSessionType="Aqua", Umask=0o077)
    return [
        dict(
            common,
            Label=LABEL + ".login",
            ProgramArguments=["/usr/bin/open", "-gj", "-a", "/Applications/OneMira.app"],
        ),
        dict(
            common,
            Label=LABEL + ".worker",
            ProgramArguments=[
                str(PYTHON),
                "-IB",
                str(settings.CHECKOUT / "automation/worker.py"),
                "run",
            ],
            StartInterval=20,
            ThrottleInterval=10,
            ProcessType="Background",
            LowPriorityIO=True,
            WorkingDirectory=str(settings.CHECKOUT / "automation"),
            EnvironmentVariables={
                "HOME": str(settings.HOME),
                "LANG": "en_US.UTF-8",
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
            },
        ),
    ]


def check():
    settings.validate()
    if sys.platform != "darwin" or not Path("/Applications/OneMira.app").is_dir():
        raise ValueError("Install OneMira Desktop in /Applications on macOS.")
    s.lookup()
    if len({r["device"] for r in w.rows() if r["device"] and w.ready(r)}) != 1:
        raise ValueError("One synchronized C1 with a completed transcript is required.")
    if (w.STATE / "config.json").exists():
        w.check_installation(w.load(w.STATE / "config.json"))
    if settings.MODE == "azure":
        import azure_stt as a

        a.validate_endpoint(a.HOST, a.MODEL)
        a.login(settings.AZURE)
        print("Azure CLI obtained an Entra token. No inference or audio upload was attempted.")
    print("Found the local Codex thread and C1 metadata. STT mode =", settings.MODE)


def loaded(label):
    return (
        subprocess.call(
            ["/bin/launchctl", "print", DOMAIN + "/" + label],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        == 0
    )


def manage(remove=False):
    agents = []
    for spec in specifications():
        path = AGENTS / (spec["Label"] + ".plist")
        if path.is_symlink() or (path.exists() and plistlib.loads(path.read_bytes()) != spec):
            raise ValueError("An unrelated or changed agent exists. Inspect " + str(path))
        if not path.exists() and loaded(spec["Label"]):
            raise ValueError("An unknown agent is already loaded: " + spec["Label"])
        agents.append((path, spec))
    if not remove:
        check()
        w.initialize()
        AGENTS.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path, spec in agents:
        if remove:
            if loaded(spec["Label"]):
                subprocess.run(
                    ["/bin/launchctl", "bootout", DOMAIN + "/" + spec["Label"]], check=True
                )
            path.unlink(missing_ok=True)
        else:
            if not path.exists():
                with path.open("xb") as f:
                    plistlib.dump(spec, f)
            if not loaded(spec["Label"]):
                subprocess.run(["/bin/launchctl", "bootstrap", DOMAIN, str(path)], check=True)
            if not loaded(spec["Label"]):
                raise ValueError("Could not verify " + spec["Label"])
        print("Removed" if remove else "Loaded", spec["Label"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "install", "uninstall"])
    args = parser.parse_args()
    try:
        if args.action == "check":
            check()
        else:
            manage(args.action == "uninstall")
    except (s.Delay, s.Review, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise SystemExit(
            f"{type(exc).__name__}: verify local files, app versions, and launchctl."
        ) from None


if __name__ == "__main__":
    main()
