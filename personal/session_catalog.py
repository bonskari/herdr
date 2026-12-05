#!/usr/bin/env python3
"""Read-only Codex catalog; no tokens or transcript contents leave the host."""

import json, os, re, sqlite3
from pathlib import Path


def catalog(home=None, proc="/proc"):
    home = Path(home or Path.home())
    databases = sorted((home / ".codex").glob("state_*.sqlite"), reverse=True)
    if not databases:
        return []
    db = sqlite3.connect(f"file:{databases[0]}?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    columns = {x[1] for x in db.execute("pragma table_info(threads)")}
    name = "name" if "name" in columns else "NULL"
    rows = db.execute(f"""select id,title,{name} as name,cwd,updated_at from threads
      where archived=0 and source in ('cli','vscode','app-server','exec')
      and coalesce(agent_role,'')='' order by updated_at desc""").fetchall()
    db.close()
    names = {}
    try:
        for line in (home / ".codex/session_index.jsonl").read_text().splitlines():
            try:
                x = json.loads(line)
                names[x["id"]] = x.get("thread_name") or x.get("name")
            except (ValueError, KeyError):
                pass
    except OSError:
        pass
    loaded = set()
    # Actual open writer locks distinguish running conversations from stale lock files.
    for process in Path(proc).iterdir():
        if not process.name.isdigit():
            continue
        try:
            command = (process / "cmdline").read_bytes()
            # Both the shared app-server and standalone `codex` CLIs hold the
            # writer lock of every conversation they have open.
            if b"codex" not in command:
                continue
            for fd in (process / "fd").iterdir():
                try:
                    target = os.readlink(fd)
                    if "thread-writer-lock" in target:
                        loaded.update(
                            re.findall(
                                r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", target
                            )
                        )
                except OSError:
                    pass
        except (OSError, PermissionError):
            pass
    return [
        dict(
            id=r["id"],
            title=(
                names.get(r["id"]) or r["name"] or r["title"] or "Untitled"
            ).splitlines()[0][:160],
            cwd=r["cwd"],
            updated=r["updated_at"],
            loaded=r["id"] in loaded,
        )
        for r in rows
    ]


if __name__ == "__main__":
    print(json.dumps(catalog(), ensure_ascii=False))
