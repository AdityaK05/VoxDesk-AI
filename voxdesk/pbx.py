"""Prepare a private native PBX profile without installing or starting anything."""

import argparse
import json
import os
import re
import secrets
from collections.abc import Mapping
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "telephony"
PASSWORD_ENV = {"1001": "VOXDESK_SIP_1001_PASSWORD", "1002": "VOXDESK_SIP_1002_PASSWORD", "ari": "VOXDESK_ARI_PASSWORD"}


def _write_private(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
        output.write(text)


def prepare(directory: Path, environment: Mapping[str, str]) -> Path:
    directory = directory.expanduser().resolve()
    if any(char in str(directory) for char in ";\r\n"):
        raise ValueError("PBX path must not contain semicolons or line breaks.")
    if os.name == "posix" and len(os.fsencode(directory / "run" / "asterisk.ctl")) > 103:
        raise ValueError("The local control socket path is too long. Set VOXDESK_PBX_DIR to a shorter private path.")
    passwords = {}
    for key, variable in PASSWORD_ENV.items():
        value = environment[variable] if variable in environment else secrets.token_urlsafe(32)
        if not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", value):
            raise ValueError(f"{variable} must be 24 to 128 URL-safe letters, digits, hyphens or underscores.")
        passwords[key] = value
    if len(set(passwords.values())) != len(passwords):
        raise ValueError("Each SIP and ARI identity needs a different password.")

    configs = {path.name: path.read_text(encoding="utf-8") for path in (TEMPLATES / "asterisk").glob("*.conf")}
    master = configs.pop("asterisk.conf").replace("@PBX@", directory.as_posix())
    phone_template = (TEMPLATES / "linphone" / "linphonerc.in").read_text(encoding="utf-8")
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    except FileExistsError as error:
        raise ValueError("PBX profile already exists; reuse it or choose a new VOXDESK_PBX_DIR. Nothing overwritten.") from error
    for name in ("etc", "db", "log", "run", "spool", "cache", "phones"):
        (directory / name).mkdir(mode=0o700)
    _write_private(directory / "credentials.json", json.dumps(passwords, indent=2) + "\n")
    configs["sip-auth.conf"] = "\n".join(
        f"[auth-{number}]\ntype=auth\nauth_type=digest\nusername={number}\nrealm=voxdesk-local\npassword={passwords[number]}\n"
        for number in ("1001", "1002")
    )
    configs["ari-user.conf"] = f"[voxdesk]\ntype=user\nread_only=no\npassword_format=plain\npassword={passwords['ari']}\n"
    for name, text in configs.items():
        _write_private(directory / "etc" / name, text)
    for number, sip_port, audio_port in (("1001", 5062, 12000), ("1002", 5064, 12004)):
        home = directory / "phones" / number
        home.mkdir(mode=0o700)
        profile = (phone_template.replace("@EXTENSION@", number).replace("@SIP_PORT@", str(sip_port))
                   .replace("@AUDIO_PORT@", str(audio_port)).replace("@PASSWORD@", passwords[number]))
        _write_private(home / "linphonerc", profile)
    _write_private(directory / "etc" / "asterisk.conf", master)
    return directory


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=os.environ.get("VOXDESK_PBX_DIR") or ROOT / "var" / "telephony")
    args = parser.parse_args()
    try:
        directory = prepare(args.runtime, os.environ)
    except (OSError, ValueError) as error:
        parser.exit(1, f"PBX setup: {error}\n")
    print(f"Private profile prepared: {directory}\nNo services started. Use the Part 2 runbook.")


if __name__ == "__main__":
    main()