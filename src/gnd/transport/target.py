"""One OpenSSH destination for discovery, execution and SCP."""
import subprocess

from gnd.config import SSHConfig


def options(cfg: SSHConfig):
    args = ["-F", "none"] if cfg.host else []
    if cfg.user:
        args.extend(["-o", f"User={cfg.user}"])
    if cfg.host or cfg.port:
        args.extend(["-o", f"Port={cfg.port or 22}"])
    return args


def effective_target(cfg: SSHConfig):
    if cfg.host:
        return {"mode": "direct", "host": cfg.host, "port": cfg.port or 22, "user": cfg.user}
    # -G prints the effective local OpenSSH configuration without opening a session.
    result = subprocess.run(["ssh", *options(cfg), "-o", "ProxyCommand=none", "-G", cfg.alias],
                            capture_output=True, text=True, timeout=2, check=True)
    values = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        values.setdefault(key.lower(), value.strip())
    if not values.get("hostname") or not values.get("port"):
        raise ValueError("OpenSSH did not resolve the configured alias")
    return {"mode": "alias", "host": values["hostname"], "port": int(values["port"]),
            "user": values.get("user")}
