//! Personal client-only session catalog. No server protocol or pane identity changes.
use super::*;
use crossterm::event::{KeyEventKind, KeyModifiers, MouseButton, MouseEventKind};
use serde::Deserialize;
use std::collections::HashSet;
use std::sync::mpsc;
use std::time::Duration;

#[derive(Clone, Debug, Deserialize)]
pub(super) struct SavedSession {
    pub endpoint: String,
    pub machine: String,
    pub id: String,
    pub title: String,
    pub reachable: bool,
    pub loaded: bool,
    pub pane: Option<String>,
    /// Every pane showing this session (the bridge lists them all).
    #[serde(default)]
    pub panes: Vec<String>,
    /// Pinned sessions are listed first (toggle: right-click the row).
    #[serde(default)]
    pub pinned: bool,
}

#[derive(Deserialize)]
struct Resumed {
    endpoint: String,
    pane: String,
}
enum Update {
    Catalog(Vec<SavedSession>),
    Resumed(Resumed),
    Links(Vec<String>),
    Error(String),
}
#[derive(Default)]
pub(super) struct SessionCenter {
    pub enabled: bool,
    pub entries: Vec<SavedSession>,
    filtered: Vec<SavedSession>,
    pub open: bool,
    pub limit: usize,
    pub selected: usize,
    pub query: String,
    pub searching: bool,
    pub message: String,
    pub links: Option<Vec<String>>,
    worker: Option<mpsc::Sender<(String, String, String)>>,
    updates: Option<mpsc::Receiver<Update>>,
}

impl SessionCenter {
    pub fn start() -> Self {
        let Some(script) = std::env::var_os("HERDR_SESSION_BRIDGE") else {
            return Self::default();
        };
        let (tasks, jobs) = mpsc::channel::<(String, String, String)>();
        let (send, updates) = mpsc::channel();
        std::thread::spawn(move || loop {
            let catalog = std::process::Command::new("python3")
                .arg(&script)
                .arg("sync")
                .output();
            match catalog {
                Ok(output) if output.status.success() => {
                    if let Ok(entries) = serde_json::from_slice(&output.stdout) {
                        if send.send(Update::Catalog(entries)).is_err() {
                            break;
                        }
                    }
                }
                Ok(output) => {
                    let _ = send.send(Update::Error(
                        String::from_utf8_lossy(&output.stderr).trim().to_owned(),
                    ));
                }
                Err(error) => {
                    let _ = send.send(Update::Error(error.to_string()));
                }
            }
            match jobs.recv_timeout(Duration::from_secs(20)) {
                Ok((action, endpoint, id)) => {
                    let result = std::process::Command::new("python3")
                        .arg(&script)
                        .arg(&action)
                        .arg(endpoint)
                        .arg(id)
                        .output();
                    if action == "pin" {
                        // The next catalog sync (right below) carries the new pin state.
                        if let Ok(output) = result.as_ref() {
                            if !output.status.success() {
                                let _ = send.send(Update::Error(
                                    String::from_utf8_lossy(&output.stderr).trim().to_owned(),
                                ));
                            }
                        }
                        continue;
                    }
                    if action == "links" {
                        let update = match result {
                            Ok(output) if output.status.success() => {
                                match serde_json::from_slice(&output.stdout) {
                                    Ok(links) => Update::Links(links),
                                    Err(error) => Update::Error(error.to_string()),
                                }
                            }
                            Ok(output) => Update::Error(
                                String::from_utf8_lossy(&output.stderr).trim().to_owned(),
                            ),
                            Err(error) => Update::Error(error.to_string()),
                        };
                        if send.send(update).is_err() {
                            break;
                        }
                        continue;
                    }
                    let update = match result {
                        Ok(output) if output.status.success() => {
                            match serde_json::from_slice(&output.stdout) {
                                Ok(target) => Update::Resumed(target),
                                Err(error) => Update::Error(error.to_string()),
                            }
                        }
                        Ok(output) => {
                            Update::Error(String::from_utf8_lossy(&output.stderr).trim().to_owned())
                        }
                        Err(error) => Update::Error(error.to_string()),
                    };
                    if send.send(update).is_err() {
                        break;
                    }
                }
                Err(mpsc::RecvTimeoutError::Disconnected) => break,
                Err(mpsc::RecvTimeoutError::Timeout) => {}
            }
        });
        Self {
            enabled: true,
            limit: 10,
            worker: Some(tasks),
            updates: Some(updates),
            message: "Loading sessions…".into(),
            ..Self::default()
        }
    }
    fn rebuild_saved(&mut self) {
        let query = self.query.to_lowercase();
        self.filtered = self
            .entries
            .iter()
            .filter(|entry| entry.pane.is_none() && !entry.loaded)
            .filter(|entry| {
                query.is_empty()
                    || format!("{} {}", entry.machine, entry.title)
                        .to_lowercase()
                        .contains(&query)
            })
            .cloned()
            .collect();
        self.selected = self.selected.min(self.filtered.len().min(self.limit));
    }
    pub fn saved(&self) -> &[SavedSession] {
        &self.filtered
    }
    /// Flip a session's pin now (instant feedback) and persist it via the bridge.
    pub fn toggle_pin(&mut self, endpoint: String, id: String) {
        for entry in &mut self.entries {
            if entry.endpoint == endpoint && entry.id == id {
                entry.pinned = !entry.pinned;
            }
        }
        if let Some(worker) = &self.worker {
            let _ = worker.send(("pin".into(), endpoint, id));
        }
    }
    pub fn resume_unbound(&mut self, endpoint: String, id: String, title: &str) {
        if let Some(worker) = &self.worker {
            if worker.send(("resume".into(), endpoint, id)).is_ok() {
                self.message = format!("Opening {title}…");
            }
        }
    }
}

/// Compact row label: the agent logo (AgentLogos font, see personal/fonts)
/// carries the status badge and, for SSH machines, a remote dot; it replaces
/// the "Local · Claude · " text and the separate status dot.
fn compact_label(
    machine: &str,
    local: bool,
    title: &str,
    status: crate::api::schema::AgentStatus,
) -> String {
    use crate::api::schema::AgentStatus;
    let (agent, rest) = match title.split_once(" · ") {
        Some(("Claude", rest)) => (Some(1), rest),
        Some(("Codex", rest)) => (Some(2), rest),
        Some(("Agy" | "Gemini", rest)) => (Some(3), rest),
        Some((_, rest)) => (None, rest),
        None => (None, title),
    };
    let state = match status {
        AgentStatus::Idle | AgentStatus::Unknown => 0,
        AgentStatus::Working => 1,
        AgentStatus::Blocked => 2,
        AgentStatus::Done => 3,
    };
    // A logo overflows into the following space, so it is always followed by one.
    let remote = if local { 0 } else { 8 };
    match agent.and_then(|agent| char::from_u32(0x10_0000 + 16 * agent + remote + state)) {
        Some(logo) => format!("{logo} {rest}"),
        None if local => format!(
            "{} {rest}",
            status_icon(status, crate::config::StatusIndicatorStyle::Dots)
        ),
        None => format!(
            "{} {machine} · {rest}",
            status_icon(status, crate::config::StatusIndicatorStyle::Dots)
        ),
    }
}

fn endpoint_id(key: &str) -> Option<ClientEndpointId> {
    if key == "local" {
        Some(ClientEndpointId::Local)
    } else {
        Some(ClientEndpointId::Ssh(
            crate::client::endpoint::ProfileId::parse(key.strip_prefix("ssh:")?.to_owned()).ok()?,
        ))
    }
}

fn agent_prefix(agent: &crate::protocol::ClientShellAgent) -> &'static str {
    let raw = agent
        .display_agent
        .as_deref()
        .or(agent.agent.as_deref())
        .unwrap_or("codex");
    match raw.to_ascii_lowercase().as_str() {
        "agy" | "antigravity" | "antigravity-cli" => "Agy",
        "claude" => "Claude",
        "codex" => "Codex",
        "gemini" => "Gemini",
        "opencode" => "OpenCode",
        _ => "Codex",
    }
}

fn is_shell_prompt_title(title: &str) -> bool {
    let trimmed = title.trim();
    if trimmed.is_empty() {
        return true;
    }
    if let Some((left, right)) = trimmed.split_once(':') {
        if left.contains('@') && (right.starts_with('~') || right.starts_with('/')) {
            return true;
        }
    }
    matches!(
        trimmed.to_ascii_lowercase().as_str(),
        "codex" | "claude" | "agy" | "antigravity" | "bash" | "zsh" | "fish" | "sh"
    )
}

fn format_active_agent_title(
    endpoint_key: &str,
    snapshot: &ClientShellSnapshot,
    agent: &crate::protocol::ClientShellAgent,
    entries: &[SavedSession],
) -> (String, Option<String>) {
    let prefix = agent_prefix(agent);
    if let Some(entry) = entries.iter().find(|entry| {
        entry.endpoint == endpoint_key
            && (entry.pane.as_deref() == Some(agent.pane_id.as_str())
                || entry.panes.contains(&agent.pane_id))
    }) {
        return (entry.title.clone(), Some(entry.id.clone()));
    }
    let pane_label = snapshot
        .panes
        .iter()
        .find(|p| p.pane_id == agent.pane_id)
        .and_then(|p| p.label.as_deref())
        .filter(|t| !is_shell_prompt_title(t));
    let workspace_label = snapshot
        .workspaces
        .iter()
        .find(|w| w.workspace_id == agent.workspace_id)
        .map(|w| w.label.as_str())
        .filter(|t| !is_shell_prompt_title(t));
    let raw_title = agent
        .title
        .as_deref()
        .filter(|t| !is_shell_prompt_title(t))
        .or(pane_label)
        .or_else(|| {
            agent
                .terminal_title_stripped
                .as_deref()
                .filter(|t| !is_shell_prompt_title(t))
        })
        .or(workspace_label)
        .unwrap_or(&agent.workspace_id)
        .split(" | ")
        .next()
        .unwrap_or(prefix)
        .trim();
    let formatted = if raw_title.starts_with("Agy · ")
        || raw_title.starts_with("Claude · ")
        || raw_title.starts_with("Codex · ")
    {
        raw_title.to_owned()
    } else {
        format!("{prefix} · {raw_title}")
    };
    (formatted, None)
}

impl ClientShellState {
    pub(crate) fn tick_session_center(&mut self, outcome: &mut ClientShellInput) {
        while let Some(update) = self
            .session_center
            .updates
            .as_ref()
            .and_then(|rx| rx.try_recv().ok())
        {
            outcome.repaint = true;
            match update {
                Update::Catalog(entries) => {
                    self.session_center.entries = entries;
                    self.session_center.rebuild_saved();
                    self.session_center.message.clear();
                }
                Update::Error(error) => self.session_center.message = error,
                Update::Links(links) => {
                    self.session_center.message.clear();
                    self.session_center.links = Some(links);
                }
                Update::Resumed(target) => {
                    self.session_center.open = false;
                    self.session_center.message.clear();
                    if let Some(endpoint) = endpoint_id(&target.endpoint) {
                        self.focus_or_activate(
                            endpoint,
                            ClientEndpointFocusTarget::Pane(target.pane),
                            outcome,
                        );
                    }
                }
            }
        }
    }

    fn open_saved_session(&mut self, index: usize, outcome: &mut ClientShellInput) {
        let selected = self.session_center.saved().get(index).cloned();
        if index >= self.session_center.limit
            && self.session_center.saved().len() > self.session_center.limit
        {
            self.session_center.limit += 10;
        } else if let Some(entry) = selected {
            if !entry.reachable {
                self.session_center.message =
                    format!("{} offline — reconnect to continue", entry.machine);
            } else if let Some(worker) = &self.session_center.worker {
                if worker
                    .send(("resume".into(), entry.endpoint, entry.id))
                    .is_ok()
                {
                    self.session_center.message = format!("Opening {}…", entry.title);
                }
            }
        } else if self.session_center.saved().len() > self.session_center.limit {
            self.session_center.limit += 10;
        } else {
            self.session_center.searching = true;
        }
        outcome.repaint = true;
    }

    pub(super) fn session_center_key(
        &mut self,
        key: &crate::input::TerminalKey,
        outcome: &mut ClientShellInput,
    ) -> bool {
        if !self.session_center.enabled || self.overlay.is_some() || key.kind != KeyEventKind::Press
        {
            return false;
        }
        if key.modifiers == KeyModifiers::CONTROL && key.code == KeyCode::Char('n') {
            self.record_binding(
                crate::input::KeybindMatch::Action(crate::input::KeybindAction::NewWorkspace),
                outcome,
            );
            outcome.repaint = true;
            return true;
        }
        if key.modifiers == KeyModifiers::CONTROL | KeyModifiers::ALT
            && matches!(key.code, KeyCode::Char('p' | 'P'))
        {
            // Pin or unpin the session in the focused pane.
            let endpoint = self.active_endpoint_id.storage_key();
            let focused = self
                .snapshot
                .as_deref()
                .and_then(|s| s.focused_pane_id.clone());
            let target = focused.and_then(|pane| {
                self.session_center
                    .entries
                    .iter()
                    .find(|entry| {
                        entry.endpoint == endpoint
                            && (entry.pane.as_ref() == Some(&pane) || entry.panes.contains(&pane))
                    })
                    .map(|entry| entry.id.clone())
            });
            match target {
                Some(id) => self.session_center.toggle_pin(endpoint, id),
                None => self.session_center.message = "Tällä panella ei ole tunnistettua sessiota".into(),
            }
            outcome.repaint = true;
            return true;
        }
        if key.modifiers == KeyModifiers::CONTROL && key.code == KeyCode::Char('l') {
            self.session_center.open = true;
            self.session_center.selected = 0;
            self.session_center.links = Some(Vec::new());
            self.session_center.message = "Loading links…".into();
            if let (Some(worker), Some(pane)) = (
                &self.session_center.worker,
                self.snapshot
                    .as_deref()
                    .and_then(|s| s.focused_pane_id.as_ref()),
            ) {
                let _ = worker.send((
                    "links".into(),
                    self.active_endpoint_id.storage_key(),
                    pane.clone(),
                ));
            }
            outcome.repaint = true;
            return true;
        }
        if key.modifiers == KeyModifiers::CONTROL && key.code == KeyCode::Char('g') {
            self.session_center.links = None;
            self.session_center.open = !self.session_center.open;
            self.session_center.selected = 0;
            self.session_center.searching = false;
            outcome.repaint = true;
            return true;
        }
        if !self.session_center.open {
            return false;
        }
        if let Some(links) = &self.session_center.links {
            match key.code {
                KeyCode::Esc => {
                    self.session_center.open = false;
                    self.session_center.links = None;
                }
                KeyCode::Up => {
                    self.session_center.selected = self.session_center.selected.saturating_sub(1)
                }
                KeyCode::Down => {
                    self.session_center.selected =
                        (self.session_center.selected + 1).min(links.len().saturating_sub(1))
                }
                KeyCode::Enter => {
                    if let Some(url) = links.get(self.session_center.selected) {
                        outcome
                            .actions
                            .push(ClientShellAction::OpenSafeWebUrl(url.clone()));
                    }
                    self.session_center.open = false;
                    self.session_center.links = None;
                }
                _ => {}
            }
            outcome.repaint = true;
            return true;
        }
        let count = self
            .session_center
            .saved()
            .len()
            .min(self.session_center.limit);
        match key.code {
            KeyCode::Esc => {
                self.session_center.open = false;
                self.session_center.searching = false;
            }
            KeyCode::Up => {
                self.session_center.selected = self.session_center.selected.saturating_sub(1)
            }
            KeyCode::Down => {
                self.session_center.selected = (self.session_center.selected + 1).min(count)
            }
            KeyCode::Enter => {
                self.open_saved_session(self.session_center.selected, outcome);
            }
            KeyCode::Char('/') if !self.session_center.searching => {
                self.session_center.searching = true;
                self.session_center.query.clear();
                self.session_center.selected = 0;
            }
            KeyCode::Backspace if self.session_center.searching => {
                self.session_center.query.pop();
                self.session_center.selected = 0;
            }
            KeyCode::Char(c)
                if self.session_center.searching
                    && !key.modifiers.contains(KeyModifiers::CONTROL) =>
            {
                self.session_center.query.push(c);
                self.session_center.selected = 0;
            }
            _ => {
                // Preserve the configured active-session cycling shortcuts.
                if key.code == KeyCode::Tab || key.code == KeyCode::BackTab {
                    self.session_center.open = false;
                    return false;
                }
            }
        }
        self.session_center.rebuild_saved();
        outcome.repaint = true;
        true
    }

    pub(super) fn session_center_mouse(
        &mut self,
        mouse: crossterm::event::MouseEvent,
        outcome: &mut ClientShellInput,
    ) -> bool {
        if !self.session_center.enabled || self.overlay.is_some() {
            return false;
        }
        let point = (mouse.column, mouse.row);
        if mouse.kind == MouseEventKind::Down(MouseButton::Right) {
            if let Some((_, endpoint, id)) = self
                .hits
                .session_rows
                .iter()
                .find(|(rect, _, _)| contains(*rect, point))
                .cloned()
            {
                self.session_center.toggle_pin(endpoint, id);
                outcome.repaint = true;
                return true;
            }
        }
        if mouse.kind == MouseEventKind::Down(MouseButton::Left) {
            if let Some((_, endpoint, id, title)) = self
                .hits
                .active_saved_rows
                .iter()
                .find(|(rect, _, _, _)| contains(*rect, point))
                .cloned()
            {
                if let Some(worker) = &self.session_center.worker {
                    if worker.send(("resume".into(), endpoint, id)).is_ok() {
                        self.session_center.message = format!("Opening {title}…");
                    }
                }
                outcome.repaint = true;
                return true;
            }
            if contains(self.hits.saved_toggle, point) {
                self.session_center.open = !self.session_center.open;
                outcome.repaint = true;
                return true;
            }
            if let Some(index) = self
                .hits
                .saved_rows
                .iter()
                .find(|(rect, _)| contains(*rect, point))
                .map(|(_, i)| *i)
            {
                self.open_saved_session(index, outcome);
                return true;
            }
        }
        false
    }
}

enum ActiveDisplayRow {
    Pane {
        endpoint_id: ClientEndpointId,
        pane_id: String,
        active: bool,
        text: String,
        /// (endpoint key, session id) when the pane's session is known.
        session: Option<(String, String)>,
        pinned: bool,
    },
    UnboundLoaded {
        endpoint: String,
        id: String,
        title: String,
        text: String,
        pinned: bool,
    },
    /// Line between pinned sessions and the rest.
    Separator,
}

impl ActiveDisplayRow {
    fn pinned(&self) -> bool {
        match self {
            Self::Pane { pinned, .. } | Self::UnboundLoaded { pinned, .. } => *pinned,
            Self::Separator => false,
        }
    }
}

fn is_pinned(entries: &[SavedSession], endpoint: &str, id: &str) -> bool {
    entries
        .iter()
        .any(|entry| entry.pinned && entry.endpoint == endpoint && entry.id == id)
}

pub(super) fn render(
    buffer: &mut Buffer,
    area: Rect,
    config: &ClientShellConfig,
    state: &mut render::ShellRenderState<'_>,
    hits: &mut ShellHitMap,
) {
    let palette = &config.palette;
    super::render::render_sidebar_background(buffer, area, palette);
    hits.sidebar_divider = Rect::new(area.right().saturating_sub(1), area.y, 1, area.height);
    let width = area.width.saturating_sub(1);
    let center = state.session_center;
    let saved = center.saved();
    let footer = if center.open {
        (center
            .links
            .as_ref()
            .map_or(saved.len().min(center.limit), Vec::len)
            .min(10) as u16
            + 4)
        .min(area.height.saturating_sub(4))
    } else {
        2
    };
    let active_height = area.height.saturating_sub(footer + 2);
    super::render::put_text(
        buffer,
        area.x,
        area.y,
        width,
        " Aktiiviset sessiot",
        Style::default()
            .fg(palette.accent)
            .add_modifier(Modifier::BOLD),
    );
    hits.new_workspace = Rect::new(area.x, area.y + 1, width, 1);
    super::render::put_text(
        buffer,
        area.x,
        area.y + 1,
        width,
        " + Uusi työtila · Ctrl+N",
        Style::default().fg(palette.overlay0),
    );
    let mut display_rows = Vec::new();
    let mut rendered_ids = HashSet::new();
    for endpoint in state.endpoints {
        if endpoint.status != ClientEndpointStatus::Online {
            continue;
        }
        let endpoint_key = endpoint.endpoint_id.storage_key();
        if let Some(snapshot) = endpoint.snapshot.as_deref() {
            for agent in &snapshot.agents {
                let (title, matched_id) =
                    format_active_agent_title(&endpoint_key, snapshot, agent, &center.entries);
                // One row per session: a second pane on the same conversation is
                // not listed again (clicking the row focuses the bound pane).
                if let Some(id) = &matched_id {
                    if !rendered_ids.insert((endpoint_key.clone(), id.clone())) {
                        continue;
                    }
                }
                let pinned = matched_id
                    .as_deref()
                    .is_some_and(|id| is_pinned(&center.entries, &endpoint_key, id));
                let active = &endpoint.endpoint_id == state.active_endpoint_id && agent.focused;
                let text = format!(
                    " {}",
                    compact_label(
                        &endpoint.label,
                        endpoint_key == "local",
                        &title,
                        agent.agent_status
                    )
                );
                display_rows.push(ActiveDisplayRow::Pane {
                    endpoint_id: endpoint.endpoint_id.clone(),
                    pane_id: agent.pane_id.clone(),
                    active,
                    text,
                    session: matched_id.map(|id| (endpoint_key.clone(), id)),
                    pinned,
                });
            }
        }
    }
    for entry in &center.entries {
        if entry.loaded
            && entry.pane.is_none()
            && entry.reachable
            && !rendered_ids.contains(&(entry.endpoint.clone(), entry.id.clone()))
        {
            // Running outside a Herdr pane: its live status is not known here.
            let text = format!(
                " {}",
                compact_label(
                    &entry.machine,
                    entry.endpoint == "local",
                    &entry.title,
                    crate::api::schema::AgentStatus::Working
                )
            );
            display_rows.push(ActiveDisplayRow::UnboundLoaded {
                endpoint: entry.endpoint.clone(),
                id: entry.id.clone(),
                title: entry.title.clone(),
                text,
                pinned: entry.pinned,
            });
        }
    }
    // Pinned sessions first (stable: the rest keep their order), then a line.
    display_rows.sort_by_key(|row| !row.pinned());
    let pinned_count = display_rows.iter().filter(|row| row.pinned()).count();
    if pinned_count > 0 && pinned_count < display_rows.len() {
        display_rows.insert(pinned_count, ActiveDisplayRow::Separator);
    }
    let focused = display_rows
        .iter()
        .position(|row| matches!(row, ActiveDisplayRow::Pane { active: true, .. }))
        .unwrap_or(0);
    let visible = active_height.saturating_sub(1) as usize;
    *state.agent_scroll = (*state.agent_scroll).min(display_rows.len().saturating_sub(visible));
    if focused < *state.agent_scroll {
        *state.agent_scroll = focused;
    }
    if visible > 0 && focused >= *state.agent_scroll + visible {
        *state.agent_scroll = focused + 1 - visible;
    }
    for (i, row) in display_rows
        .into_iter()
        .skip(*state.agent_scroll)
        .take(visible)
        .enumerate()
    {
        let rect = Rect::new(area.x, area.y + 2 + i as u16, width, 1);
        match row {
            ActiveDisplayRow::Separator => {
                super::render::put_text(
                    buffer,
                    rect.x,
                    rect.y,
                    rect.width,
                    &"─".repeat(rect.width as usize),
                    Style::default().fg(palette.surface0),
                );
            }
            ActiveDisplayRow::Pane {
                endpoint_id,
                pane_id,
                active,
                text,
                session,
                pinned,
            } => {
                let text = if pinned { format!("{text} 📌") } else { text };
                if active {
                    buffer.set_style(rect, Style::default().bg(palette.active_row_bg));
                }
                super::render::put_text(
                    buffer,
                    rect.x,
                    rect.y,
                    rect.width,
                    &text,
                    Style::default().fg(if active {
                        palette.text
                    } else {
                        palette.overlay0
                    }),
                );
                hits.endpoint_agents.push((rect, endpoint_id, pane_id));
                if let Some((endpoint, id)) = session {
                    hits.session_rows.push((rect, endpoint, id));
                }
            }
            ActiveDisplayRow::UnboundLoaded {
                endpoint,
                id,
                title,
                text,
                pinned,
            } => {
                let text = if pinned { format!("{text} 📌") } else { text };
                super::render::put_text(
                    buffer,
                    rect.x,
                    rect.y,
                    rect.width,
                    &text,
                    Style::default().fg(palette.overlay0),
                );
                hits.session_rows.push((rect, endpoint.clone(), id.clone()));
                hits.active_saved_rows.push((rect, endpoint, id, title));
            }
        }
    }
    let y = area.y + active_height;
    hits.saved_toggle = Rect::new(area.x, y, width, 1);
    super::render::put_text(
        buffer,
        area.x,
        y,
        width,
        &format!(
            " {} Tallennetut · Ctrl+G",
            if center.open { "▾" } else { "▸" }
        ),
        Style::default().fg(palette.accent),
    );
    if center.open && center.links.is_some() {
        let links = center.links.as_ref().unwrap();
        super::render::put_text(
            buffer,
            area.x,
            y,
            width,
            " Linkit · Enter avaa · Esc",
            Style::default().fg(palette.accent),
        );
        let height = footer.saturating_sub(2) as usize;
        let start = center.selected.saturating_sub(height.saturating_sub(1));
        for (row, url) in links.iter().skip(start).take(height).enumerate() {
            let rect = Rect::new(area.x, y + 1 + row as u16, width, 1);
            if start + row == center.selected {
                buffer.set_style(rect, Style::default().bg(palette.active_row_bg));
            }
            super::render::put_text(
                buffer,
                rect.x,
                rect.y,
                rect.width,
                url,
                Style::default().fg(palette.text),
            );
        }
    } else if center.open {
        let count = saved.len().min(center.limit);
        let height = footer.saturating_sub(3) as usize;
        let start = center.selected.saturating_sub(height.saturating_sub(1));
        for (row, index) in (start..=count).take(height).enumerate() {
            let rect = Rect::new(area.x, y + 1 + row as u16, width, 1);
            let text = if let Some(entry) = saved.get(index).filter(|_| index < count) {
                format!(
                    "{}{}",
                    if entry.reachable { " " } else { "×" },
                    compact_label(
                        &entry.machine,
                        entry.endpoint == "local",
                        &entry.title,
                        crate::api::schema::AgentStatus::Idle
                    )
                )
            } else if saved.len() > count {
                " Näytä lisää…".into()
            } else {
                " / Hae vanhempia".into()
            };
            if center.selected == index {
                buffer.set_style(rect, Style::default().bg(palette.active_row_bg));
            }
            super::render::put_text(
                buffer,
                rect.x,
                rect.y,
                rect.width,
                &text,
                Style::default().fg(palette.text),
            );
            hits.saved_rows.push((rect, index));
        }
        super::render::put_text(
            buffer,
            area.x,
            area.bottom().saturating_sub(2),
            width,
            &format!(" /{}", center.query),
            Style::default().fg(palette.overlay0),
        );
    }
    let message = if center.message.is_empty() {
        " Ctrl+N uusi · Ctrl+G tallennetut · Ctrl+L linkit · Ctrl+Alt+P kiinnitä"
    } else {
        &center.message
    };
    super::render::put_text(
        buffer,
        area.x,
        area.bottom().saturating_sub(1),
        width,
        message,
        Style::default().fg(palette.overlay0),
    );
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn saved_filter_excludes_live_even_without_bound_pane_and_searches_history() {
        let entry = |id: &str, pane: Option<&str>| SavedSession {
            endpoint: "local".into(),
            machine: "Local".into(),
            id: id.into(),
            title: id.into(),
            reachable: true,
            loaded: false,
            pane: pane.map(str::to_owned),
            panes: Vec::new(),
            pinned: false,
        };
        let mut center = SessionCenter {
            entries: vec![
                entry("active", Some("w1:p1")),
                SavedSession {
                    loaded: true,
                    ..entry("running-unbound", None)
                },
                entry("older", None),
                entry("newer", None),
                SavedSession {
                    endpoint: "ssh:remote".into(),
                    machine: "CachyOS".into(),
                    reachable: false,
                    ..entry("offline-remote", None)
                },
            ],
            limit: 10,
            ..Default::default()
        };
        center.rebuild_saved();
        assert_eq!(center.saved().len(), 3);
        assert!(center
            .saved()
            .iter()
            .all(|entry| !entry.loaded && entry.pane.is_none()));
        let remote = center
            .saved()
            .iter()
            .find(|entry| entry.id == "offline-remote")
            .unwrap();
        assert_eq!(remote.endpoint, "ssh:remote");
        assert_eq!(remote.machine, "CachyOS");
        center.query = "OLDER".into();
        center.rebuild_saved();
        assert_eq!(center.saved()[0].id, "older");
    }
    #[test]
    fn compact_label_replaces_machine_and_agent_text_with_icons() {
        use crate::api::schema::AgentStatus;
        assert_eq!(
            compact_label("Local", true, "Claude · Otsikko", AgentStatus::Working),
            "\u{100011} Otsikko"
        );
        assert_eq!(
            compact_label("Asus", false, "Agy · X", AgentStatus::Idle),
            "\u{100038} X"
        );
        assert_eq!(
            compact_label("Local", true, "Ilman etuliitettä", AgentStatus::Blocked),
            "● Ilman etuliitettä"
        );
    }
    #[test]
    fn endpoints_keep_machine_identity_and_reject_invalid_keys() {
        assert!(endpoint_id("local").unwrap().is_local());
        assert!(endpoint_id("other").is_none());
    }
    #[test]
    fn shell_prompt_titles_are_detected_and_replaced_with_agent_prefix() {
        assert!(is_shell_prompt_title("b1s@asus-omarchy:~"));
        assert!(is_shell_prompt_title("b1s@cachyos:~/Work"));
        assert!(!is_shell_prompt_title("Agy · Tutki Codex-sessioita"));
    }
}
