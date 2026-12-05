# Personal session view

This client customization is based on upstream Herdr v0.9.5 (Apache-2.0).
It keeps the installed stable server, saved machines, agent terminals and wire protocol.
It does not replace Codex's inner transcript renderer.

## Controls

- Ctrl+Tab / Ctrl+Shift+Tab: cycle online agent panes across machines.
- Ctrl+G: expand/collapse saved Codex conversations (first 10).
- Up/Down and Enter: select a conversation or “Näytä lisää…”.
- `/`: search the catalog, including older conversations beyond the initial ten.
- Escape: return to terminal input.
- Ctrl+L: collect web links from the current pane and select with Up/Down/Enter.

The single sidebar lists active agents and keeps saved conversations at its bottom.
Saved sessions resume on their original host using its existing native shared Codex
app-server, or focus a pane whose current native `agent_session` reference identifies
that exact Codex UUID. Titles, workspace labels, command-line arguments and old pane
maps are never used as identity evidence. This is not a cross-host
transcript or project-file migration system.

## Local launch

Set `HERDR_SESSION_BRIDGE` to the absolute path of `session_bridge.py` when
launching the custom release binary. Without that variable, upstream UI behavior
is preserved. Use the normal stable Herdr config/socket to attach to existing work.

### Optional patched Codex CLI (not enabled)

`HERDR_CODEX_BIN` can opt newly opened views into a tested CLI executable, for
example `/home/b1s/.local/opt/codex-images/codex` once that binary is validated.
When unset or empty, the existing daemon-package CLI path is unchanged.
The override must be an absolute executable path on the **destination host**;
it is quoted literally, and the bridge does not install or transfer the binary.
Both choices retain `--remote unix://$HOME/.codex/app-server-control/app-server-control.sock`.
They never start, stop or replace the app-server or existing CLI views.
No launcher/config environment has been changed to enable this option.

The bridge needs Python 3, the installed stable Herdr CLI, and OpenSSH. Metadata
is queried in read-only mode from each host's Codex SQLite index and session names.
Subagent sources and archived chats are excluded. Cached metadata under
`~/.local/state/herdr-personal/` remains visible if a machine goes offline.
No prompt is sent into a conversation by catalog discovery or resume.

Every 20 seconds the bridge refreshes the catalog without starting or replacing
any conversation. Only explicitly selecting a saved conversation can create a view.
Existing clients that do not report a current native `agent_session` reference stay
unbound; a matching title or historical `codex resume` argument is insufficient.
Legacy maps are not trusted. If a previously mapped pane is still live but its
identity cannot be verified, resume refuses to focus or reuse it rather than risk
selecting another conversation. A Codex client integration must report identity
again whenever the displayed conversation changes (including `/resume` and `/new`).

For Johannes's existing CachyOS profile only, the bridge can recover its approved
SSH master through the existing `bw-ready` runtime unlock. No password is stored
in this repository, its config, or the catalog. If Bitwarden is locked or the
network is down, cached sessions remain unavailable until access returns.

The history catalog is a personal adapter for the installed Codex index, not a
promised stable Codex storage API. Further Codex schema changes may require an
adapter update. Native labeled hyperlink recovery depends on what Herdr's pane
read API exposes; plain visible HTTP(S) addresses are also detected.

## Validation

`python -m unittest discover -s personal -p 'test_*.py'`

Focused Rust tests: `cargo test --locked --bin herdr session_center`.
Scaling sample: `cargo test --locked --bin herdr personal_session_center_render_scaling -- --ignored --nocapture`.
Use upstream `just` recipes when that runner and nextest are available.
