#!/usr/bin/env python
"""创建账号 / 重置密码的命令行工具（生产首次部署建管理员用）。

生产档（USER_STORE_BACKEND=pg）不预置任何默认口令，部署后执行：

    python scripts/create_user.py --username admin --role admin --tenant default

不传 --password 时用 getpass 交互输入（不回显、不进 shell history）。
已存在同名账号时默认拒绝；加 --reset-password 可改密（同时让该账号旧 token 失效）。

本地 prototype 档（memory 存储）下创建的账号不会持久化，仅当前进程有效，
脚本会提示；本地演示直接使用 admin / admin123 即可。
"""
import argparse
import getpass
import sys
from pathlib import Path

# 允许 `python scripts/create_user.py` 直接运行（工作目录是仓库根）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.security.passwords import PasswordPolicyError  # noqa: E402
from app.security.users import (  # noqa: E402
    UserExistsError,
    build_user_service,
)
from app.tenancy.registry import TenantNotFoundError  # noqa: E402


def prompt_password(username: str) -> str:
    first = getpass.getpass("密码（至少 8 位，不包含用户名）：")
    second = getpass.getpass("再次输入密码：")
    if first != second:
        raise SystemExit("两次输入的密码不一致")
    return first


def main() -> int:
    parser = argparse.ArgumentParser(description="创建 enterprise-kb 账号或重置密码")
    parser.add_argument("--username", required=True, help="用户名（3-32 位，小写字母/数字/_.-）")
    parser.add_argument("--password", help="密码；不传则交互输入（推荐）")
    parser.add_argument("--tenant", default="default", help="所属租户，默认 default")
    parser.add_argument("--role", default="user", choices=("user", "admin"), help="角色")
    parser.add_argument("--email", default="", help="邮箱（可选，用于找回密码与邮箱验证）")
    parser.add_argument("--reset-password", action="store_true", help="账号已存在时重置密码")
    args = parser.parse_args()

    service = build_user_service()
    password = args.password or prompt_password(args.username)

    if service.get(args.username) is not None:
        if not args.reset_password:
            print(f"账号已存在: {args.username}；如需改密请加 --reset-password", file=sys.stderr)
            return 1
        user = service.reset_password(args.username, password)
        print(f"已重置密码: {user.username}（tenant={user.tenant_id}, role={user.role}）")
    else:
        try:
            user = service.create_user(args.username, password,
                                       tenant_id=args.tenant, role=args.role,
                                       email=args.email)
        except (PasswordPolicyError, ValueError, UserExistsError) as exc:
            print(f"创建失败: {exc}", file=sys.stderr)
            return 1
        except TenantNotFoundError as exc:
            print(f"创建失败: {exc}", file=sys.stderr)
            return 1
        print(f"已创建账号: {user.username}（tenant={user.tenant_id}, role={user.role}, "
              f"email={user.email or '未设置'}）")

    if (settings.USER_STORE_BACKEND or "memory").lower() == "memory":
        print("注意：当前 USER_STORE_BACKEND=memory，账号只存在于本进程，脚本退出即丢失；"
              "生产请设置 USER_STORE_BACKEND=pg 后再执行。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
