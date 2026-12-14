"""Initialize a private backend environment or add missing ONLYOFFICE settings."""

import argparse
import os
from pathlib import Path
from secrets import token_hex

from dotenv import dotenv_values, set_key

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = {"local": ".env.example", "server": ".env.server.example"}


def initialize(root: Path, profile: str) -> None:
    template = root / TEMPLATES[profile]
    target = root / ".env.local"
    if target.is_symlink():
        raise SystemExit("请直接配置 .env.local 指向的文件")

    fresh = not target.exists()
    current = {} if fresh else dotenv_values(target)
    legacy = root / ".runtime" / "onlyoffice.env"
    previous = dotenv_values(legacy) if legacy.is_file() else {}
    defaults = dotenv_values(template)
    updates = {
        name: previous.get(name) or default
        for name, default in defaults.items()
        if name.startswith("ONLYOFFICE_") and not current.get(name)
    }
    if fresh:
        updates["JWT_SECRET_KEY"] = token_hex(32)

    docs_key = "ONLYOFFICE_JWT_SECRET"
    secret = current.get(docs_key) or updates.get(docs_key)
    if not secret:
        updates[docs_key] = secret = token_hex(32)
    if len(secret) < 32 or secret == (current | updates).get("JWT_SECRET_KEY"):
        raise SystemExit("请设置至少 32 个字符的独立 Docs 密钥")

    if fresh:
        with target.open("x", encoding="utf-8") as file:
            file.write(template.read_text(encoding="utf-8"))
    target.chmod(0o600)
    for name, value in updates.items():
        if fresh and value == defaults.get(name):
            continue
        set_key(target, name, value, quote_mode="auto")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=TEMPLATES)
    os.umask(0o077)
    initialize(ROOT, parser.parse_args().profile)
    print("请核对 knowledge_back/.env.local 的数据库、MinIO 和 Docs 配置，按 install.md 部署。")
