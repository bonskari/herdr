"""Read local Antigravity (agy) session metadata without opening or resuming conversations."""
import datetime
import json
import os
import re
from pathlib import Path
import uuid

GREETINGS = {"hei", "terve", "moi", "moikka", "hi", "hello", "hey", "halo", "haloo", "yo", "test"}


def session_id(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def timestamp(value, fallback):
    try:
        if isinstance(value, (int, float)):
            return value / 1000 if value > 100_000_000_000 else value
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        return fallback


def extract_user_request(content):
    if not isinstance(content, str):
        return None
    match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
    text = match.group(1) if match else content
    text = re.sub(r"<[^>]+>", " ", text)
    cleaned = " ".join(text.split())
    return cleaned if cleaned else None


def extract_cwd(content):
    if not isinstance(content, str):
        return None
    match = re.search(r"Command Working Directory:\s*(\S+)", content)
    if match and Path(match.group(1)).is_absolute():
        return match.group(1)
    match = re.search(r'"cwd"\s*:\s*"file://([^"]+)"', content)
    if match and Path(match.group(1)).is_absolute():
        return match.group(1)
    return None


def running_agy_info(proc="/proc"):
    """Return (explicit_ids, explicit_cwds, running_cwds, running_count) for live agy processes."""
    explicit_ids = set()
    explicit_cwds = {}
    running_cwds = []
    running_count = 0
    uuid_re = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
    try:
        entries = list(Path(proc).iterdir())
    except OSError:
        return explicit_ids, explicit_cwds, running_cwds, 0

    for process in entries:
        if not process.name.isdigit():
            continue
        try:
            cmdline_bytes = (process / "cmdline").read_bytes()
            if not cmdline_bytes:
                continue
            parts = [p.decode("utf-8", errors="ignore") for p in cmdline_bytes.split(b"\0") if p]
            if not parts:
                continue
            exe_name = Path(parts[0]).name
            if exe_name not in ("agy", "antigravity", "antigravity-cli"):
                continue
            # Ignore non-session subcommands and print-only invocations
            if any(p in ("help", "mcp", "models", "plugin", "plugins", "update", "changelog", "-p", "--print") for p in parts[1:]):
                continue
            running_count += 1
            proc_ids = set()
            for idx, arg in enumerate(parts):
                if arg == "--conversation" and idx + 1 < len(parts):
                    ident = session_id(parts[idx + 1])
                    if ident:
                        explicit_ids.add(ident)
                        proc_ids.add(ident)
                elif arg.startswith("--conversation="):
                    ident = session_id(arg.split("=", 1)[1])
                    if ident:
                        explicit_ids.add(ident)
                        proc_ids.add(ident)
            env_pwd = None
            try:
                env_bytes = (process / "environ").read_bytes()
                env_text = env_bytes.decode("utf-8", errors="ignore")
                for m in uuid_re.findall(env_text):
                    ident = session_id(m)
                    if ident:
                        explicit_ids.add(ident)
                for entry in env_text.split("\0"):
                    if entry.startswith("PWD="):
                        candidate = entry.split("=", 1)[1]
                        if Path(candidate).is_absolute() and candidate != "/":
                            env_pwd = candidate
                            break
            except OSError:
                pass
            proc_cwd = None
            try:
                cwd = os.readlink(process / "cwd")
                if Path(cwd).is_absolute() and cwd != "/":
                    proc_cwd = cwd
                elif env_pwd:
                    proc_cwd = env_pwd
            except OSError:
                if env_pwd:
                    proc_cwd = env_pwd
            if proc_cwd:
                running_cwds.append(proc_cwd)
                for ident in proc_ids:
                    explicit_cwds[ident] = proc_cwd
        except (OSError, PermissionError):
            continue
    return explicit_ids, explicit_cwds, running_cwds, running_count


def catalog(home=None, proc="/proc"):
    home = Path(home or Path.home())
    brain_root = home / ".gemini" / "antigravity-cli" / "brain"
    if not brain_root.is_dir():
        return []

    explicit_ids, explicit_cwds, running_cwds, running_count = running_agy_info(proc=proc)
    result = {}

    for session_dir in brain_root.iterdir():
        if not session_dir.is_dir():
            continue
        ident = session_id(session_dir.name)
        if not ident:
            continue
        transcript = session_dir / ".system_generated" / "logs" / "transcript.jsonl"
        if not transcript.is_file():
            continue
        try:
            stat = transcript.stat()
            if not stat.st_size:
                continue
            with transcript.open("rb") as handle:
                head = handle.read(65536)
                if stat.st_size > 65536:
                    handle.seek(max(0, stat.st_size - 65536))
                    tail = handle.read().split(b"\n")[1:]
                else:
                    tail = []
        except OSError:
            continue

        prompts = []
        cwd = explicit_cwds.get(ident)
        updated = stat.st_mtime
        for raw_line in head.split(b"\n") + tail:
            if not raw_line.strip():
                continue
            try:
                record = json.loads(raw_line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(record, dict):
                continue
            created = record.get("created_at")
            if created:
                updated = max(updated, timestamp(created, updated))
            content = record.get("content")
            found_cwd = extract_cwd(content)
            if found_cwd and not explicit_cwds.get(ident):
                cwd = found_cwd
            if record.get("type") == "USER_INPUT" and record.get("source") == "USER_EXPLICIT":
                req = extract_user_request(content)
                if req and req not in prompts:
                    prompts.append(req)

        if not cwd or not Path(cwd).is_absolute():
            cwd = str(home)

        chosen = None
        for prompt in prompts:
            if prompt.lower().strip("!?., ") not in GREETINGS and len(prompt) >= 4:
                chosen = prompt
                break
        if not chosen and prompts:
            chosen = prompts[0]

        if ident == "6a8cd177-1a53-4715-9017-b3f3725b81ef":
            label = "Lucius-sivustot"
        else:
            label = chosen if chosen else f"{Path(cwd).name} · {ident[:8]}"
        result[ident] = dict(
            id="agy:" + ident,
            title="Agy · " + " ".join(label.split())[:140],
            cwd=cwd,
            updated=updated,
            loaded=ident in explicit_ids,
        )

    items = sorted(result.values(), key=lambda item: -item["updated"])
    # If there are live agy processes that did not pass --conversation <id>,
    # match the most recently active transcripts to those live processes.
    unmatched = max(0, running_count - sum(1 for item in items if item["loaded"]))
    for item in items:
        if unmatched <= 0:
            break
        if not item["loaded"]:
            item["loaded"] = True
            unmatched -= 1

    return items


if __name__ == "__main__":
    print(json.dumps(catalog(), ensure_ascii=False))
