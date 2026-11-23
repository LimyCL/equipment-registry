"""Command-line user management for the internal equipment registry."""

import argparse
import getpass
import sqlite3

import app


def prompt_password(confirm: bool = False) -> str:
    value = getpass.getpass("密码: ")
    if confirm and value != getpass.getpass("再次输入密码: "):
        raise ValueError("两次输入的密码不一致")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description="设备档案台账账号管理")
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create", help="创建账号")
    create.add_argument("username")
    create.add_argument("role", choices=sorted(app.USER_ROLES))

    commands.add_parser("list", help="列出账号")

    disable = commands.add_parser("disable", help="停用账号")
    disable.add_argument("username")

    delete = commands.add_parser("delete", help="永久删除账号")
    delete.add_argument("username")

    enable = commands.add_parser("enable", help="启用账号")
    enable.add_argument("username")

    password = commands.add_parser("set-password", help="重置密码")
    password.add_argument("username")

    role = commands.add_parser("set-role", help="调整角色")
    role.add_argument("username")
    role.add_argument("role", choices=sorted(app.USER_ROLES))

    args = parser.parse_args()
    with app.db() as conn:
        app.ensure_schema(conn)
        if args.command == "create":
            app.create_user(conn, args.username, prompt_password(confirm=True), args.role)
            print(f"已创建 {args.role} 账号：{args.username}")
        elif args.command == "list":
            rows = conn.execute("SELECT username, role, active, created_at FROM users ORDER BY username COLLATE NOCASE").fetchall()
            for row in rows:
                print(f"{row['username']:<24} {row['role']:<9} {'启用' if row['active'] else '停用'}  {row['created_at']}")
        elif args.command == "set-password":
            salt, digest = app.password_hash(prompt_password(confirm=True))
            cursor = conn.execute(
                "UPDATE users SET password_salt = ?, password_hash = ?, updated_at = ? WHERE username = ?",
                (salt, digest, app.utc_now(), args.username),
            )
            if not cursor.rowcount:
                raise ValueError("账号不存在")
            print("密码已更新")
        elif args.command == "set-role":
            current = conn.execute("SELECT role, active FROM users WHERE username = ?", (args.username,)).fetchone()
            if not current:
                raise ValueError("账号不存在")
            active_admins = conn.execute("SELECT COUNT(*) AS total FROM users WHERE role = 'admin' AND active = 1").fetchone()["total"]
            if current["role"] == "admin" and current["active"] and args.role != "admin" and active_admins <= 1:
                raise ValueError("不能降级最后一个启用的管理员")
            cursor = conn.execute(
                "UPDATE users SET role = ?, updated_at = ? WHERE username = ?",
                (args.role, app.utc_now(), args.username),
            )
            if not cursor.rowcount:
                raise ValueError("账号不存在")
            print("角色已更新")
        elif args.command == "delete":
            current = conn.execute("SELECT role, active FROM users WHERE username = ?", (args.username,)).fetchone()
            if not current:
                raise ValueError("账号不存在")
            active_admins = conn.execute("SELECT COUNT(*) AS total FROM users WHERE role = 'admin' AND active = 1").fetchone()["total"]
            if current["role"] == "admin" and current["active"] and active_admins <= 1:
                raise ValueError("不能删除最后一个启用的管理员")
            conn.execute("DELETE FROM users WHERE username = ?", (args.username,))
            print("账号已永久删除")
        else:
            active = 1 if args.command == "enable" else 0
            current = conn.execute("SELECT role, active FROM users WHERE username = ?", (args.username,)).fetchone()
            if not current:
                raise ValueError("账号不存在")
            active_admins = conn.execute("SELECT COUNT(*) AS total FROM users WHERE role = 'admin' AND active = 1").fetchone()["total"]
            if args.command == "disable" and current["role"] == "admin" and current["active"] and active_admins <= 1:
                raise ValueError("不能停用最后一个启用的管理员")
            cursor = conn.execute(
                "UPDATE users SET active = ?, updated_at = ? WHERE username = ?",
                (active, app.utc_now(), args.username),
            )
            print("账号已启用" if active else "账号已停用")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise SystemExit(f"操作失败：{exc}")
