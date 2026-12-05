"""Read local Claude session metadata without opening or resuming conversations."""
import datetime
import json
import os
import re
from pathlib import Path
import uuid

GREETINGS = {"hei", "terve", "moi", "moikka", "hi", "hello", "hey", "halo", "haloo", "yo", "test", "hrllo"}


def session_id(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def recent_prompts(path, size, span=2 << 20):
    """User requests from the last `span` bytes, for sessions whose start is only a greeting."""
    found = []
    try:
        with path.open("rb") as f:
            f.seek(max(0, size - span))
            lines = f.read().split(b"\n")[1:]
    except OSError:
        return found
    for line in lines:
        if b'"type":"user"' not in line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(record, dict) and not record.get("isMeta"):
            prompt = clean_user_prompt(record.get("message"))
            if prompt and prompt not in found:
                found.append(prompt)
    return found


def title_context(prompts, summaries=()):
    """First non-greeting requests (stable, so titles do not churn); when the
    readable part holds only greetings, Claude's own summaries describe it."""
    useful = [p for p in prompts if p.lower().strip("!?., ") not in GREETINGS]
    if not useful:
        useful = list(summaries)[:3] or prompts
    return " / ".join(useful[:3])[:800]


def timestamp(value, fallback):
    try:
        if isinstance(value, (int, float)):
            return value / 1000 if value > 100_000_000_000 else value
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        return fallback


def clean_user_prompt(message):
    if isinstance(message, dict):
        content = message.get("content")
    else:
        content = message
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        content = " ".join(parts)
    if not isinstance(content, str):
        return None
    if "<command-name>" in content or "<local-command-" in content:
        return None
    text = re.sub(r"<[^>]+>", " ", content)
    cleaned = " ".join(text.split())
    return cleaned if cleaned else None


def running_claude_info(proc="/proc"):
    """Return (explicit_ids, running_cwds) for live claude CLI processes."""
    explicit_ids = set()
    running_cwds = []
    uuid_re = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
    try:
        entries = list(Path(proc).iterdir())
    except OSError:
        return explicit_ids, running_cwds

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
            if exe_name != "claude" and not (
                exe_name in ("node", "bun")
                and any(Path(p).name == "claude" for p in parts[1:3])
            ):
                continue
            if any(p in ("-p", "--print", "mcp", "doctor", "update", "auth") for p in parts[1:]):
                continue
            matched_id = False
            for arg in parts[1:]:
                for m in uuid_re.findall(arg):
                    ident = session_id(m)
                    if ident:
                        explicit_ids.add(ident)
                        matched_id = True
            try:
                for fd in (process / "fd").iterdir():
                    try:
                        target = os.readlink(fd)
                        if ".claude" in target:
                            for m in uuid_re.findall(target):
                                ident = session_id(m)
                                if ident:
                                    explicit_ids.add(ident)
                                    matched_id = True
                    except OSError:
                        pass
            except (OSError, PermissionError):
                pass
            if not matched_id:
                try:
                    cwd = os.readlink(process / "cwd")
                    if Path(cwd).is_absolute():
                        running_cwds.append(cwd)
                except OSError:
                    pass
        except (OSError, PermissionError):
            continue
    return explicit_ids, running_cwds


def live_sessions(root, proc="/proc"):
    """session id -> Herdr pane ("" outside Herdr) for every running Claude.

    Claude Code keeps ~/.claude/sessions/<pid>.json with the session that
    process currently shows; it is trusted only while that pid still runs the
    same process (procStart equals the kernel start time).
    """
    result = {}
    for path in (root / "sessions").glob("*.json"):
        try:
            data = json.loads(path.read_text())
            pid = int(data["pid"])
            stat = Path(proc, str(pid), "stat").read_text()
            if stat.rsplit(")", 1)[1].split()[19] != str(data.get("procStart")):
                continue
            ident = session_id(data.get("sessionId"))
            env = Path(proc, str(pid), "environ").read_bytes().split(b"\0")
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue
        pane = next(
            (e[len(b"HERDR_PANE_ID="):].decode() for e in env if e.startswith(b"HERDR_PANE_ID=")),
            "",
        )
        if ident:
            result[ident] = pane
    return result


def catalog(home=None, proc="/proc"):
    home = Path(home or Path.home())
    root = (
        Path(os.environ.get("CLAUDE_CONFIG_DIR", str(home / ".claude")))
        if home == Path.home()
        else home / ".claude"
    )
    explicit_ids, running_cwds = running_claude_info(proc=proc)
    live = live_sessions(root, proc=proc)
    explicit_ids |= set(live)
    result = {}
    for project in (root / "projects").glob("*"):
        if not project.is_dir():
            continue
        indexed = {}
        try:
            data = json.loads((project / "sessions-index.json").read_text())
            indexed = {
                entry.get("sessionId"): entry
                for entry in data.get("entries", [])
                if isinstance(entry, dict)
            }
        except (OSError, ValueError, AttributeError):
            pass
        # Only root transcripts: subagent transcripts live in subdirectories.
        for path in project.glob("*.jsonl"):
            ident = session_id(path.stem)
            if not ident:
                continue
            entry = indexed.get(ident, {})
            if entry.get("isSidechain"):
                continue
            try:
                stat = path.stat()
                if not stat.st_size:
                    continue
                with path.open("rb") as f:
                    head = f.read(65536)
                    if stat.st_size > 65536:
                        f.seek(max(0, stat.st_size - 65536))
                        tail = f.read().split(b"\n")[1:]
                    else:
                        tail = []
            except OSError:
                continue
            cwd = entry.get("projectPath")
            title = entry.get("customTitle") or entry.get("summary")
            prompts = []
            summaries = []
            sidechain = False
            for line in head.split(b"\n") + tail:
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("isSidechain"):
                    sidechain = True
                cwd = record.get("cwd") or cwd
                if record.get("type") == "custom-title":
                    title = record.get("customTitle") or title
                elif record.get("type") == "summary":
                    if isinstance(record.get("summary"), str):
                        summaries.append(record["summary"])
                    if not title:
                        title = record.get("summary")
                elif record.get("type") == "user" and not record.get("isMeta"):
                    prompt = clean_user_prompt(record.get("message"))
                    if prompt and prompt not in prompts:
                        prompts.append(prompt)
            if sidechain or not isinstance(cwd, str) or not Path(cwd).is_absolute():
                continue
            if not any(
                p.lower().strip("!?., ") not in GREETINGS for p in prompts
            ) and stat.st_size > 65536:
                prompts += recent_prompts(path, stat.st_size)
            named = (
                isinstance(title, str)
                and bool(title.strip())
                and title.lower().strip("!?., ") not in GREETINGS
            )
            if not named and prompts:
                chosen = None
                for prompt in prompts:
                    if prompt.lower().strip("!?., ") not in GREETINGS and len(prompt) >= 4:
                        chosen = prompt
                        break
                title = chosen or prompts[0]
            label = (
                title
                if isinstance(title, str) and title.strip()
                else Path(cwd).name + " · " + ident[:8]
            )
            item = dict(
                id="claude:" + ident,
                title="Claude · " + " ".join(label.split())[:140],
                cwd=cwd,
                updated=timestamp(entry.get("modified"), stat.st_mtime),
                loaded=ident in explicit_ids,
                herdr_pane=live.get(ident) or None,
                # Only unnamed sessions get a generated short title (session_titles.py).
                context=None if named or not prompts else title_context(prompts, summaries),
            )
            if ident not in result or item["updated"] > result[ident]["updated"]:
                result[ident] = item

    items = sorted(result.values(), key=lambda item: -item["updated"])
    # Only an explicit session ID in a live process marks a session loaded;
    # guessing by working directory bound panes to the wrong conversation.
    return items


if __name__ == "__main__":
    print(json.dumps(catalog(), ensure_ascii=False))
