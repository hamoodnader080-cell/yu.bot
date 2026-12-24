"""Preserve old configuration defaults before deploying the secured version.

This reads Python as data (AST); it never imports/executes the old configuration.
"""
import argparse
import ast
import json
import os
from pathlib import Path

from cryptography.fernet import Fernet
from dotenv import dotenv_values

PRESERVE = {
    "BOT_TOKEN", "STUDENT_ID", "STUDENT_PASSWORD", "EMAIL_USER", "EMAIL_PASSWORD",
    "EMAIL_HOST", "EMAIL_PORT", "SIS_SESSION_ID", "SIS_SESSION_COOKIE",
    "OWNER_ID", "ADMIN_ID", "ADMIN_USERNAME", "ADMIN_PHONE", "LOG_CHANNEL_ID",
    "DATABASE_URL", "MAX_COURSES_PER_USER", "REQUIRE_ACTIVATION", "CHECK_INTERVAL_SECONDS", "DEMO_MODE",
}


def prepare_upgrade(legacy_config: Path, env_file: Path) -> None:
    tree = ast.parse(legacy_config.read_text(encoding="utf-8-sig"))
    defaults = {}
    declares_encryption = False
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "os"
                and node.func.attr == "getenv" and node.args and isinstance(node.args[0], ast.Constant)):
            continue
        name = node.args[0].value
        if name == "CREDENTIAL_ENCRYPTION_KEY":
            declares_encryption = True
        if name in PRESERVE and len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
            defaults[name] = str(node.args[1].value)
    existing = dotenv_values(env_file) if env_file.exists() else {}
    key = os.environ.get("CREDENTIAL_ENCRYPTION_KEY") or existing.get("CREDENTIAL_ENCRYPTION_KEY")
    if not key:
        if declares_encryption:
            raise RuntimeError("Restore the existing CREDENTIAL_ENCRYPTION_KEY; refusing to generate a replacement for an upgraded installation.")
        key = Fernet.generate_key().decode("ascii")
    Fernet(key.encode("ascii"))
    additions = {name: value for name, value in defaults.items() if name not in existing and name not in os.environ}
    if not existing.get("CREDENTIAL_ENCRYPTION_KEY") and not os.environ.get("CREDENTIAL_ENCRYPTION_KEY"):
        additions["CREDENTIAL_ENCRYPTION_KEY"] = key
    if not additions:
        return
    fd = os.open(env_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as stream:
        stream.write("\n# Preserved configuration for the secured upgrade. Back up this file privately.\n")
        for name, value in additions.items():
            stream.write(name + "=" + json.dumps(value, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(env_file, 0o600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-config", type=Path, required=True)
    parser.add_argument("--env", type=Path, default=Path(".env"))
    args = parser.parse_args()
    prepare_upgrade(args.legacy_config, args.env)
    print("Configuration preserved. No database was opened and no credentials were printed.")
