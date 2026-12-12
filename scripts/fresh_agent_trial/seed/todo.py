"""小さなTODO管理CLI。tasks.json にタスクを保存する。"""
import argparse
import json
from pathlib import Path

DATA = Path(__file__).with_name("tasks.json")


def load():
    if not DATA.exists():
        return []
    return json.loads(DATA.read_text())


def save(tasks):
    DATA.write_text(json.dumps(tasks, ensure_ascii=False, indent=2))


def cmd_add(args):
    tasks = load()
    tasks.append({"id": len(tasks) + 1, "title": args.title, "done": False})
    save(tasks)
    print(f"added #{len(tasks)}")


def cmd_list(args):
    for t in load():
        mark = "x" if t["done"] else " "
        print(f"[{mark}] #{t['id']} {t['title']}")


def cmd_done(args):
    tasks = load()
    for t in tasks:
        if t["id"] == args.id:
            t["done"] = True
    save(tasks)


def main():
    p = argparse.ArgumentParser(description="todo")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("title")
    a.set_defaults(func=cmd_add)
    sub.add_parser("list").set_defaults(func=cmd_list)
    d = sub.add_parser("done")
    d.add_argument("id", type=int)
    d.set_defaults(func=cmd_done)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
