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
        # Every pane per session, so the sidebar lists a conversation once even
        # when it is open in several panes.
        all_panes = {}
        opened = opened_views(endpoint)
        live_claude = {
            item["herdr_pane"]: item["id"] for item in claude_items if item.get("herdr_pane")
        }
        for agent in agents:
            ident = (
                next(iter(bindings([agent])), None)
                or base.codex_session_id(agent)
                # Not reported yet: a pane this bridge itself opened with
                # "<agent> resume <id>" still shows that session.
                or opened.get(agent["pane_id"])
                # Claude's own pid file names the session running in this pane.
                or live_claude.get(agent["pane_id"])
            )
            if ident:
                all_panes.setdefault(ident, []).append(agent["pane_id"])
        for item in result:
            if item.get("endpoint") == endpoint:
                item["panes"] = all_panes.get(item["id"], [])
                if item["panes"] and not item.get("pane"):
                    item.update(pane=item["panes"][0], loaded=True)
        for item in combined:
            item["panes"] = all_panes.get(item["id"], [])
            item.pop("pane", None)
            if item["id"] in current:
                item["pane"] = current[item["id"]]
            elif item["panes"]:
                item["pane"] = item["panes"][0]
                item["loaded"] = True
        machine_arg = None if endpoint == "local" else machine["label"]
        newest = sorted(combined, key=lambda item: -item["updated"])[:30]
        wanted = {x["id"] for x in combined if x.get("pane") or x.get("loaded")}
        session_titles.apply(combined, wanted | {x["id"] for x in newest})
        host_codex = [x for x in result if x.get("endpoint") == endpoint]
        sync_pane_titles(machine_arg, agents, host_codex + combined)
        result.extend(combined)
    pins = pinned_keys()
    for item in result:
        item["pinned"] = item["endpoint"] + "/" + item["id"] in pins
    return sorted(
        result, key=lambda item: (-item["updated"], item["endpoint"], item["id"])
    )


PINS = base.CACHE / "pins.json"  # ["<endpoint>/<id>", ...] shown first in the sidebar


def pinned_keys():
    try:
        return set(json.loads(PINS.read_text()))
    except (OSError, ValueError):
        return set()


def toggle_pin(endpoint, ident):
    pins = pinned_keys() ^ {endpoint + "/" + ident}
    base.atomic(PINS, sorted(pins))
    return dict(endpoint=endpoint, id=ident, pinned=endpoint + "/" + ident in pins)


VIEWS = base.CACHE / "views.json"  # "<endpoint>/<id>" -> pane this bridge opened


def opened_views(endpoint):
    """pane -> session id for panes this bridge opened (current and older records)."""
    result = {}
    for name in ("panes.json", "claude-panes.json", "agy-panes.json", "views.json"):
        try:
            records = json.loads((base.CACHE / name).read_text())
        except (OSError, ValueError):
            continue
        for key, value in records.items():
            pane = value.get("pane_id") if isinstance(value, dict) else value
            prefix, _, ident = key.partition("/")
            if prefix == endpoint and isinstance(pane, str):
                result[pane] = ident
    return result


def resume_command(ident):
    """Shell command that opens the conversation in a new pane."""
    if ident.startswith("claude:"):
        return "claude --resume " + shlex.quote(session_id(ident.removeprefix("claude:")))
    if ident.startswith("agy:"):
        return "agy --conversation " + shlex.quote(session_id(ident.removeprefix("agy:")))
    return base.codex_resume_command(ident)


def resume(endpoint, ident):
    """Show a conversation. One click must never open it twice, so in order:

    1. a pane that reports this session ID -> focus it
    2. a pane this bridge opened for it earlier and that still exists
       (its agent may not have reported the ID yet) -> focus it
    3. a Claude/Agy session already running outside Herdr -> refuse; a second
       process would write to the same transcript (Codex threads live in the
       shared app-server, so another view of them is safe)
    4. otherwise open a new workspace running the resume command
    The lock makes rapid repeated clicks wait for, then reuse, the first view.
    """
    if (ident.startswith(("claude:", "agy:"))
            and not session_id(ident.split(":", 1)[1])):
        raise ValueError("Invalid session ID")
    with (base.CACHE / "resume.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entry = next(
            item for item in collect()
            if item["endpoint"] == endpoint and item["id"] == ident
        )
        if not entry["reachable"]:
            raise RuntimeError(entry["machine"] + " is offline")
        machine = None if endpoint == "local" else entry["machine"]
        agents = base.api(machine, "agent", "list")["agents"]
        panes = {p["pane_id"] for p in base.api(machine, "pane", "list")["panes"]}
        try:
            views = json.loads(VIEWS.read_text())
        except (OSError, ValueError):
            views = {}
        key = endpoint + "/" + ident

        pane = {**base.session_bindings(agents), **bindings(agents)}.get(ident)
        if pane is None and entry.get("pane") in panes:
            pane = entry["pane"]  # a pane this bridge opened, not reported yet
        if pane is None and views.get(key) in panes:
            pane = views[key]
        if pane is None:
            if entry.get("loaded") and ident.startswith(("claude:", "agy:")):
                raise RuntimeError(f"{entry['title']} is already open in another process")
            created = base.api(
                machine, "workspace", "create",
                "--label", entry["title"], "--cwd", entry["cwd"], "--no-focus",
            )
            pane = created["root_pane"]["pane_id"]
            base.api(machine, "pane", "run", pane, resume_command(ident))
            views[key] = pane
            base.atomic(VIEWS, views)
        base.api(machine, "workspace", "focus", pane.split(":")[0])
        return dict(endpoint=endpoint, pane=pane)


def main():
    action = sys.argv[1:2]
    if action == ["links"]:
        result = base.links(*sys.argv[2:])
    elif action == ["resume"]:
        result = resume(*sys.argv[2:])
    elif action == ["pin"]:
        result = toggle_pin(*sys.argv[2:])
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
