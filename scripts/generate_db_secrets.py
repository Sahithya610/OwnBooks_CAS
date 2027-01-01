"""Generate private local Compose passwords without printing or replacing any file."""

import os
from pathlib import Path
import secrets


def main():
    folder = Path(os.environ.get("OWNBOOKS_SECRETS_DIR", ".secrets"))
    folder.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt" and folder.stat().st_mode & 0o077:
        raise SystemExit("Restrict the secrets directory to its owner first")
    for prefix in ("cas", "nav"):
        roles = ["admin", "migrate", "runtime", "monitor"]
        if prefix == "nav":
            roles.append("registry")
        for suffix in roles:
            path = folder / f"{prefix}_{suffix}"
            try:
                with path.open("x", encoding="ascii") as stream:
                    stream.write(secrets.token_urlsafe(32))
            except FileExistsError:
                continue
            # Local Compose bind mounts require read access for container UID 999.
            # The containing directory remains private on the host.
            if os.name != "nt":
                path.chmod(0o444)


if __name__ == "__main__":
    main()
