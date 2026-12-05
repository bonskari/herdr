#!/usr/bin/env python3
"""Personal Herdr catalog/resume bridge. SSH uses the existing approved master."""

import concurrent.futures, fcntl, hashlib, json, os, re, shlex, subprocess, sys, tempfile, time, uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
HERDR = "/home/b1s/.local/bin/herdr"
CACHE = Path.home() / ".local/state/herdr-personal"
CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)


def command(args, timeout=15):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[:250] or "Command failed")
    return r.stdout


def api(machine, *args):
    prefix = [HERDR] + (["--machine", machine] if machine else [])
    output = command(prefix + list(args))
    if not output.strip():
        return {}
    result = json.loads(output)
    return result.get("result", result)


def profiles():
    return [
        dict(x, ssh_target=x["target"])
        for x in json.loads(command([HERDR, "machine", "list", "--json"]))
        if x.get("enabled")
    ]


def collect():
    from session_catalog import catalog

    result = []
    machines = [dict(id="local", label="Local", ssh_target=None)] + profiles()

    def fetch(m):
        key = "local" if m["id"] == "local" else "ssh:" + m["id"]
        file = CACHE / (m["id"] + ".json")
        try:
            if key == "local":
                items = catalog()
            else:
                # Use Herdr's own managed config and ControlPath, obtained from the saved profile.
                args = ssh_args(m)
                ensure_connection(m, args)
                items = json.loads(
                    command(
                        args
                        + [
                            "python -c "
                            + shlex.quote((HERE / "session_catalog.py").read_text())
                        ],
                        timeout=12,
                    )
                )
            for x in items:
                x.update(endpoint=key, machine=m["label"], reachable=True)
            atomic(file, items)
        except Exception:
            try:
                items = json.loads(file.read_text())
            except (OSError, ValueError):
                items = []
            for x in items:
                x["reachable"] = False
        try:
            machine = None if key == "local" else m["label"]
            agents = api(machine, "agent", "list")["agents"]
        except Exception:
            agents = []
        bindings = session_bindings(agents)
        for item in items:
            # Cached/legacy pane maps and labels are not evidence of current identity.
            item.pop("pane", None)
            if item["id"] in bindings:
                item["pane"] = bindings[item["id"]]
        return items

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for items in pool.map(fetch, machines):
            result.extend(items)
    result.sort(key=lambda x: (-x["updated"], x["endpoint"], x["id"]))
    return result


def codex_session_id(agent):
    """Use only the runtime's current native session reference, never argv or title."""
    ref = agent.get("agent_session") or {}
    if ref.get("agent") != "codex":
        return None
    value = ref.get("value")
    if not isinstance(value, str):
        return None
    if ref.get("kind") == "path":
        match = re.fullmatch(
            r"rollout-.+-([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\.jsonl",
            Path(value).name,
        )
        if not match:
            return None
        value = match[1]
    elif ref.get("kind") != "id":
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def session_bindings(agents):
    bindings = {}
    for agent in sorted(agents, key=lambda x: x["pane_id"]):
        ident = codex_session_id(agent)
        if ident:
            # Multiple views of the same thread are fine; one stable target is enough.
            bindings.setdefault(ident, agent["pane_id"])
    return bindings


def synchronize():
    # Discovery must not start, resume, interrupt or replace a live conversation.
    # Opening a saved item is the only path allowed to create a new view.
    return collect()


def atomic(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(data, f, ensure_ascii=False)
        tmp = Path(f.name)
    tmp.chmod(0o600)
    tmp.replace(path)


def ssh_args(profile):
    config = Path(
        os.environ.get(
            "HERDR_CONFIG_PATH", str(Path.home() / ".config/herdr/config.toml")
        )
    )
    namespace = str(config.absolute()).encode() + b"\0" + profile["ssh_target"].encode()
    prefix = hashlib.sha256(namespace).hexdigest()[:24]
    control = f"/tmp/hssh-{os.getuid()}/{prefix}-%C"
    return [
        "ssh",
        "-C",
        "-S",
        control,
        "-o",
        "ControlMaster=auto",
        "-o",
        "ControlPersist=600",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=4",
        profile["ssh_target"],
    ]


def ensure_connection(profile, args):
    # Reuse Herdr's master. Only this explicitly configured host uses our Bitwarden item.
    check = subprocess.run(
        args[:-1] + ["-O", "check", args[-1]], capture_output=True, timeout=7
    )
    if check.returncode == 0:
        return
    if profile["ssh_target"] != "b1s@192.168.50.5":
        return
    with tempfile.TemporaryDirectory(prefix="herdr-personal-auth-") as folder:
        askpass = Path(folder) / "askpass"
        askpass.write_text(
            '#!/bin/sh\ncase "$1" in\n *assword*) exec /home/b1s/.local/bin/bw-ready get password 24f2150c-c988-4267-87ef-b462009e2ddc ;;\n *) exit 1 ;;\nesac\n'
        )
        askpass.chmod(0o700)
        env = os.environ.copy()
        env.update(
            SSH_ASKPASS=str(askpass),
            SSH_ASKPASS_REQUIRE="force",
            DISPLAY=env.get("DISPLAY") or ":0",
        )
        subprocess.run(
            ["ssh", "-o", "BatchMode=no", "-N", "-f"] + args[1:],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            start_new_session=True,
            timeout=20,
        )


def links(endpoint, pane):
    machine = (
        None
        if endpoint == "local"
        else next(x["label"] for x in profiles() if "ssh:" + x["id"] == endpoint)
    )
    text = command(
        [HERDR]
        + (["--machine", machine] if machine else [])
        + [
            "pane",
            "read",
            pane,
            "--source",
            "recent-unwrapped",
            "--lines",
            "250",
            "--raw",
        ]
    )
    # pane read returns a JSON response; decode text without losing OSC8 metadata.
    try:
        data = json.loads(text)
        result = data.get("result", data)
        text = (
            result.get("text") or result.get("content") or result.get("output") or text
        )
    except ValueError:
        pass
    return extract_links(text)


def extract_links(text):
    found = []
    for url in re.findall(r"\x1b\]8;[^;]*;([^\x1b\x07]+)", text):
        if url.startswith(("https://", "http://")):
            found.append(url)
    plain = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
    plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", plain)
    found.extend(
        x.rstrip(".,;)]}") for x in re.findall(r'https?://[^\s<>"\x1b\x07]+', plain)
    )
    return list(dict.fromkeys(found))


def codex_resume_command(ident):
    """Select a destination-host CLI without changing its shared app-server."""
    override = os.environ.get("HERDR_CODEX_BIN")
    if override:
        if not Path(override).is_absolute() or any(ord(c) < 32 for c in override):
            raise ValueError("HERDR_CODEX_BIN must be an absolute executable path")
        executable = shlex.quote(override)
    else:
        executable = '"$HOME/.codex/packages/app-server-daemon/current/bin/codex"'
    return (
        executable
        + ' --remote "unix://$HOME/.codex/app-server-control/app-server-control.sock" resume '
        + shlex.quote(ident)
    )


def resume(endpoint, ident, focus=True):
    with (CACHE / "resume.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        items = collect()
        entry = next(x for x in items if x["endpoint"] == endpoint and x["id"] == ident)
        if not entry.get("reachable"):
            raise RuntimeError(entry["machine"] + " is offline")
        machine = None if endpoint == "local" else entry["machine"]
        mapping = CACHE / "panes.json"
        try:
            known = json.loads(mapping.read_text())
        except (OSError, ValueError):
            known = {}
        key = endpoint + "/" + ident
        agents = api(machine, "agent", "list")["agents"]
        pane = session_bindings(agents).get(ident)
        live = {agent["pane_id"] for agent in agents}
        previous = known.get(key)
        previous_pane = (
            previous.get("pane_id") if isinstance(previous, dict) else previous
        )
        if pane is None and previous_pane in live:
            raise RuntimeError(
                "Existing view has no current Codex session ID; refusing to select it by title or launch command"
            )
        if pane not in live:
            # Validate the opt-in before creating a workspace. Paths resolve on its host.
            cmd = codex_resume_command(ident)
            created = api(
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
            api(machine, "pane", "run", pane, cmd)
            known[key] = {"pane_id": pane, "thread_id": ident, "version": 2}
            atomic(mapping, known)
        if focus:
            api(machine, "workspace", "focus", pane.split(":")[0])
        return dict(endpoint=endpoint, pane=pane)


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["watch"]:
            while True:
                print(json.dumps(collect(), ensure_ascii=False), flush=True)
                time.sleep(20)
        elif sys.argv[1:2] == ["sync"]:
            print(json.dumps(synchronize(), ensure_ascii=False))
        elif sys.argv[1:2] == ["links"]:
            print(json.dumps(links(*sys.argv[2:]), ensure_ascii=False))
        elif sys.argv[1:2] == ["resume"]:
            print(json.dumps(resume(*sys.argv[2:])))
        else:
            print(json.dumps(collect(), ensure_ascii=False))
    except Exception as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)
