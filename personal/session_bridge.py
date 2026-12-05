#!/usr/bin/env python3
"""Claude + Agy + Codex extension entrypoint; delegates Codex behavior to the existing bridge."""
import fcntl
import json
import shlex
import sys
import time
from pathlib import Path
import session_bridge_codex as base
from claude_catalog import catalog as claude_catalog, session_id
from agy_catalog import catalog as agy_catalog
import session_titles


def bindings(agents):
    result = {}
    for agent in sorted(agents, key=lambda item: item["pane_id"]):
        ref = agent.get("agent_session") or {}
        kind = ref.get("agent")
        if kind not in ("claude", "agy"):
            continue
        value = ref.get("value")
        if ref.get("kind") == "path" and isinstance(value, str):
            path_obj = Path(value)
            if kind == "claude":
                value = path_obj.stem
            else:
                # .../brain/<uuid>/.system_generated/logs/transcript.jsonl
                for part in reversed(path_obj.parts):
                    if session_id(part):
                        value = part
                        break
        elif ref.get("kind") != "id":
            continue
        ident = session_id(value)
        if ident:
            result.setdefault(f"{kind}:{ident}", agent["pane_id"])
    return result


def sync_pane_titles(machine, agents, items):
    """Ensure bound Herdr panes have a descriptive Agent · Title label."""
    by_pane = {item["pane"]: item for item in items if item.get("pane")}
    for agent in agents:
        pane_id = agent.get("pane_id")
        item = by_pane.get(pane_id)
        if not item:
            continue
        desired = item.get("title") or ""
        current_title = agent.get("title") or ""
        stripped = agent.get("terminal_title_stripped") or ""
        if desired and current_title != desired and (
            not stripped
            or "@" in stripped
            or not stripped.startswith(("Agy · ", "Claude · ", "Codex · "))
        ):
            try:
                base.api(machine, "pane", "rename", pane_id, desired)
            except Exception:
                pass


def fetch_catalog_for_machine(machine, prefix, local_fn, script_name):
    endpoint = "local" if machine["id"] == "local" else "ssh:" + machine["id"]
    cache = base.CACHE / f"{prefix}-{machine['id']}.json"
    try:
        if endpoint == "local":
            items = local_fn()
        else:
            args = base.ssh_args(machine)
            base.ensure_connection(machine, args)
            source = (Path(__file__).parent / script_name).read_text()
            items = json.loads(
                base.command(args + ["python -c " + shlex.quote(source)], timeout=12)
            )
        for item in items:
            item.update(endpoint=endpoint, machine=machine["label"], reachable=True)
        base.atomic(cache, items)
    except Exception:
        try:
            items = json.loads(cache.read_text())
        except (OSError, ValueError):
            items = []
        for item in items:
            item["reachable"] = False
    return items


def collect():
    result = base.collect()
    for item in result:
        title = item.get("title") or "Untitled"
        if not title.startswith(("Codex · ", "Claude · ", "Agy · ")):
            item["title"] = "Codex · " + title

    machines = [dict(id="local", label="Local", ssh_target=None)] + base.profiles()
    for machine in machines:
        endpoint = "local" if machine["id"] == "local" else "ssh:" + machine["id"]
        claude_items = fetch_catalog_for_machine(
            machine, "claude", claude_catalog, "claude_catalog.py"
        )
        agy_items = fetch_catalog_for_machine(
            machine, "agy", agy_catalog, "agy_catalog.py"
        )
        combined = claude_items + agy_items
        try:
            agents = base.api(
                None if endpoint == "local" else machine["label"], "agent", "list"
            )["agents"]
        except Exception:
            agents = []
        current = bindings(agents)
        for item in combined:
            item.pop("pane", None)
            if item["id"] in current:
                item["pane"] = current[item["id"]]
                item["loaded"] = True
        machine_arg = None if endpoint == "local" else machine["label"]
        newest = sorted(combined, key=lambda item: -item["updated"])[:30]
        wanted = {x["id"] for x in combined if x.get("pane") or x.get("loaded")}
        session_titles.apply(combined, wanted | {x["id"] for x in newest})
        host_codex = [x for x in result if x.get("endpoint") == endpoint]
        sync_pane_titles(machine_arg, agents, host_codex + combined)
        result.extend(combined)
    return sorted(
        result, key=lambda item: (-item["updated"], item["endpoint"], item["id"])
    )


def resume(endpoint, ident):
    if not ident.startswith(("claude:", "agy:")):
        return base.resume(endpoint, ident)
    is_agy = ident.startswith("agy:")
    prefix = "agy:" if is_agy else "claude:"
    binary = "agy" if is_agy else "claude"
    flag = "--conversation" if is_agy else "--resume"
    native = session_id(ident.removeprefix(prefix))
    if not native:
        raise ValueError(f"Invalid {binary} session ID")
    with (base.CACHE / "resume.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entry = next(
            item
            for item in collect()
            if item["endpoint"] == endpoint and item["id"] == ident
        )
        if not entry["reachable"]:
            raise RuntimeError(entry["machine"] + " is offline")
        machine = None if endpoint == "local" else entry["machine"]
        agents = base.api(machine, "agent", "list")["agents"]
        pane = bindings(agents).get(ident) or entry.get("pane")
        mapping = base.CACHE / f"{binary}-panes.json"
        try:
            known = json.loads(mapping.read_text())
        except (OSError, ValueError):
            known = {}
        key = endpoint + "/" + ident
        live = {agent["pane_id"] for agent in agents}
        if pane is None and known.get(key) in live and not is_agy:
            raise RuntimeError(
                f"Existing view has no verified current {binary} session ID"
            )
        if pane not in live and entry.get("loaded"):
            # A live process already has this conversation open outside any
            # verified Herdr pane; a second resume would fork the transcript.
            raise RuntimeError(
                f"{entry['title']} is already open in another process"
            )
        if pane not in live:
            check = (
                f"command -v {binary} >/dev/null && test -d "
                + shlex.quote(entry["cwd"])
            )
            if machine is None:
                base.command(["sh", "-lc", check])
            else:
                profile = next(
                    m for m in base.profiles() if "ssh:" + m["id"] == endpoint
                )
                base.command(base.ssh_args(profile) + [check])
            created = base.api(
                machine,
                "workspace",
                "create",
                "--label",
                entry["title"],
                "--cwd",
                entry["cwd"],
                "--no-focus",
            )
            pane = created["root_pane"]["pane_id"]
            known[key] = pane
            base.atomic(mapping, known)
            base.api(
                machine,
                "pane",
                "run",
                pane,
                f"{binary} {flag} " + shlex.quote(native),
            )
        base.api(machine, "workspace", "focus", pane.split(":")[0])
        return dict(endpoint=endpoint, pane=pane)


def main():
    action = sys.argv[1:2]
    if action == ["links"]:
        result = base.links(*sys.argv[2:])
    elif action == ["resume"]:
        result = resume(*sys.argv[2:])
    elif action == ["watch"]:
        while True:
            print(json.dumps(collect(), ensure_ascii=False), flush=True)
            time.sleep(20)
    else:
        result = collect()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
