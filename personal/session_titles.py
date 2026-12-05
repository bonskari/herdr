"""Short generated titles for sessions whose only name is their first prompt.

Titles come from the local `claude` CLI (no API key), are cached per session,
and are produced by one background worker so catalog syncs never wait.
"""
import fcntl
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

STATE = Path.home() / ".local/state/herdr-personal"
CACHE = STATE / "titles.json"
PENDING = STATE / "titles-pending.json"
LOCK = STATE / "titles.lock"
PROMPT = (
    "Anna tälle keskustelulle 2-5 sanan otsikko samalla kielellä kuin viestit. "
    "Vastaa pelkällä otsikolla ilman lainausmerkkejä. Keskustelun alku:\n\n"
)


def digest(context):
    return hashlib.sha1(context.encode()).hexdigest()[:16]


def load(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def save(path, data):
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(path)


def apply(items, wanted):
    """Replace titles from cache; queue uncached ones whose ids are in `wanted`."""
    cache = load(CACHE, {})
    pending = {}
    for item in items:
        context = item.pop("context", None)
        if not context:
            continue
        key = digest(context)
        cached = cache.get(item["id"])
        if cached and cached.get("h") == key:
            if cached.get("t"):  # None marks a failed attempt; keep the prompt title
                prefix = item["title"].split(" · ", 1)[0]
                item["title"] = f"{prefix} · {cached['t']}"
        elif item["id"] in wanted:
            pending[item["id"]] = context
    if pending:
        save(PENDING, {**load(PENDING, {}), **pending})
        subprocess.Popen(
            [sys.executable, __file__],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def generate(context):
    result = subprocess.run(
        ["claude", "-p", "--model", "haiku", "--no-session-persistence",
         "--tools", "", "--setting-sources", ""],
        input=PROMPT + context,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=STATE,
    )
    title = " ".join(result.stdout.split()).strip("\"'“”. ")
    if result.returncode != 0 or not title or len(title) > 60:
        return None
    return title


def worker():
    STATE.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # another worker is already running
        while True:
            pending = load(PENDING, {})
            cache = load(CACHE, {})
            todo = [(i, c) for i, c in pending.items()
                    if cache.get(i, {}).get("h") != digest(c)]
            if not todo:
                return
            for ident, context in todo:
                title = generate(context)
                cache = load(CACHE, {})
                cache[ident] = {"h": digest(context), "t": title}
                save(CACHE, cache)
                pending = load(PENDING, {})
                pending.pop(ident, None)
                save(PENDING, pending)


if __name__ == "__main__":
    worker()
