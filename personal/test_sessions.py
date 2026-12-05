import json, os, sqlite3, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import session_bridge_codex as bridge

FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"


def native_agent(pane, ident, title="Same name"):
    return dict(
        pane_id=pane,
        terminal_title_stripped=title,
        agent_session=dict(source="herdr:codex", agent="codex", kind="id", value=ident),
    )


from session_catalog import catalog


class Sessions(unittest.TestCase):
    def test_catalog_ignores_archived_and_background_agents_and_uses_display_names(
        self,
    ):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / ".codex").mkdir()
            (home / "proc").mkdir()
            db = sqlite3.connect(home / ".codex/state_5.sqlite")
            db.execute(
                "create table threads(id,title,name,cwd,updated_at,archived,source,agent_role)"
            )
            db.executemany(
                "insert into threads values(?,?,?,?,?,?,?,?)",
                [
                    ("recent", "prompt", None, "/project", 20, 0, "cli", None),
                    ("old", "old", None, "/project", 10, 0, "vscode", None),
                    ("hidden", "hidden", None, "/project", 50, 1, "cli", None),
                    (
                        "child",
                        "child",
                        None,
                        "/project",
                        60,
                        0,
                        '{"subagent":{}}',
                        None,
                    ),
                ],
            )
            db.commit()
            db.close()
            (home / ".codex/session_index.jsonl").write_text(
                json.dumps({"id": "recent", "thread_name": "Friendly name"}) + "\n"
            )
            entries = catalog(home, home / "proc")
            self.assertEqual([x["id"] for x in entries], ["recent", "old"])
            self.assertEqual(entries[0]["title"], "Friendly name")

    def test_unreachable_machine_keeps_cached_history(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(bridge, "CACHE", Path(folder)),
            patch.object(
                bridge,
                "profiles",
                return_value=[dict(id="remote", label="Remote", ssh_target="host")],
            ),
            patch.object(
                bridge, "ensure_connection", side_effect=RuntimeError("offline")
            ),
            patch.object(bridge, "api", side_effect=RuntimeError("offline")),
            patch("session_catalog.catalog", return_value=[]),
        ):
            (Path(folder) / "remote.json").write_text(
                json.dumps(
                    [
                        dict(
                            id="one",
                            title="Keep me",
                            cwd="/work",
                            updated=10,
                            loaded=False,
                            endpoint="ssh:remote",
                            machine="Remote",
                            reachable=True,
                        )
                    ]
                )
            )
            entries = bridge.collect()
            self.assertEqual(entries[0]["title"], "Keep me")
            self.assertFalse(entries[0]["reachable"])

    def test_resume_reuses_live_pane_instead_of_creating_another_workspace(self):
        calls = []

        def api(machine, *args):
            calls.append(args)
            if args == ("agent", "list"):
                return {"agents": [native_agent("w3:p1", FIRST)]}
            return {}

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(bridge, "CACHE", Path(folder)),
            patch.object(
                bridge,
                "collect",
                return_value=[
                    dict(
                        id=FIRST,
                        endpoint="local",
                        machine="Local",
                        reachable=True,
                        pane="w3:p1",
                        title="One",
                        cwd="/work",
                    )
                ],
            ),
            patch.object(bridge, "api", side_effect=api),
        ):
            result = bridge.resume("local", FIRST)
            self.assertEqual(result["pane"], "w3:p1")
            self.assertFalse(any("create" in x for x in calls))
            self.assertIn(("workspace", "focus", "w3"), calls)

    def test_same_named_conversations_bind_by_exact_native_id(self):
        agents = [native_agent("w1:p1", FIRST), native_agent("w2:p1", SECOND)]
        self.assertEqual(
            bridge.session_bindings(agents), {FIRST: "w1:p1", SECOND: "w2:p1"}
        )
        agents[0]["terminal_title_stripped"] = "Renamed conversation"
        self.assertEqual(bridge.session_bindings(agents)[FIRST], "w1:p1")

    def test_titles_launch_args_and_tokens_are_not_session_identity(self):
        agent = dict(
            pane_id="w1:p1",
            terminal_title_stripped="Same name",
            argv=["codex", "resume", FIRST],
            tokens={"session_id": FIRST},
        )
        self.assertEqual(bridge.session_bindings([agent]), {})
        agent["agent_session"] = dict(agent="claude", kind="id", value=FIRST)
        self.assertEqual(bridge.session_bindings([agent]), {})

    def test_native_path_reference_uses_rollout_uuid(self):
        agent = native_agent("w1:p1", FIRST)
        agent["agent_session"].update(
            kind="path", value=f"/sessions/rollout-2026-10-28T10-00-00-{SECOND}.jsonl"
        )
        self.assertEqual(bridge.session_bindings([agent]), {SECOND: "w1:p1"})

    def test_stale_legacy_mapping_cannot_focus_a_switched_conversation(self):
        calls = []

        def api(machine, *args):
            calls.append(args)
            if args == ("agent", "list"):
                return {"agents": [native_agent("w1:p1", SECOND)]}
            raise AssertionError("Must not mutate existing panes")

        entry = dict(
            id=FIRST,
            endpoint="local",
            machine="Local",
            reachable=True,
            title="Same name",
            cwd="/work",
            pane="w1:p1",
        )
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(bridge, "CACHE", Path(folder)),
            patch.object(bridge, "collect", return_value=[entry]),
            patch.object(bridge, "api", side_effect=api),
        ):
            (Path(folder) / "panes.json").write_text(
                json.dumps({"local/" + FIRST: "w1:p1"})
            )
            with self.assertRaisesRegex(RuntimeError, "no current Codex session ID"):
                bridge.resume("local", FIRST)
            self.assertEqual(calls, [("agent", "list")])

    def test_discovery_never_resumes_or_replaces_sessions(self):
        entries = [dict(id=FIRST, loaded=True, reachable=True)]
        with (
            patch.object(bridge, "collect", return_value=entries),
            patch.object(bridge, "resume") as resume,
        ):
            self.assertEqual(bridge.synchronize(), entries)
            resume.assert_not_called()

    def test_collect_ignores_legacy_pane_map_and_equal_titles(self):
        entries = [
            dict(id=FIRST, title="Same name", updated=20, loaded=True),
            dict(id=SECOND, title="Same name", updated=10, loaded=True),
        ]
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(bridge, "CACHE", Path(folder)),
            patch.object(bridge, "profiles", return_value=[]),
            patch("session_catalog.catalog", return_value=entries),
            patch.object(
                bridge, "api", return_value={"agents": [native_agent("w2:p1", SECOND)]}
            ),
        ):
            (Path(folder) / "panes.json").write_text(
                json.dumps({"local/" + FIRST: "w2:p1"})
            )
            result = bridge.collect()
            self.assertNotIn("pane", result[0])
            self.assertEqual(result[1]["pane"], "w2:p1")

    def test_cli_override_preserves_remote_socket_and_quotes_literal_path(self):
        with tempfile.TemporaryDirectory() as folder:
            executable = Path(folder) / "CLI with spaces ' $NAME"
            executable.write_text(
                f"#!{sys.executable}\nimport json,sys; print(json.dumps(sys.argv[1:]))\n"
            )
            executable.chmod(0o700)
            with patch.dict(os.environ, {"HERDR_CODEX_BIN": str(executable)}):
                cmd = bridge.codex_resume_command(FIRST)
            env = os.environ.copy()
            env["HOME"] = folder
            result = subprocess.run(
                ["sh", "-c", cmd], env=env, capture_output=True, text=True, check=True
            )
            self.assertEqual(
                json.loads(result.stdout),
                [
                    "--remote",
                    f"unix://{folder}/.codex/app-server-control/app-server-control.sock",
                    "resume",
                    FIRST,
                ],
            )

    def test_default_cli_path_is_unchanged_without_override(self):
        with patch.dict(os.environ, {"HERDR_CODEX_BIN": ""}):
            self.assertEqual(
                bridge.codex_resume_command(FIRST),
                '"$HOME/.codex/packages/app-server-daemon/current/bin/codex" --remote "unix://$HOME/.codex/app-server-control/app-server-control.sock" resume '
                + FIRST,
            )

    def test_invalid_cli_override_does_not_create_a_workspace(self):
        entry = dict(
            id=FIRST,
            endpoint="local",
            machine="Local",
            reachable=True,
            title="One",
            cwd="/work",
        )
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(bridge, "CACHE", Path(folder)),
            patch.object(bridge, "collect", return_value=[entry]),
            patch.object(bridge, "api", return_value={"agents": []}) as api,
            patch.dict(os.environ, {"HERDR_CODEX_BIN": "relative/codex"}),
        ):
            with self.assertRaisesRegex(ValueError, "absolute executable path"):
                bridge.resume("local", FIRST)
            api.assert_called_once_with(None, "agent", "list")

    def test_links_include_labeled_hyperlinks_and_deduplicate_plain_urls(self):
        text = "\x1b]8;;https://example.com/docs\x1b\\Read docs\x1b]8;;\x1b\\\nhttps://example.com/docs\nhttps://example.com/help"
        self.assertEqual(
            bridge.extract_links(text),
            ["https://example.com/docs", "https://example.com/help"],
        )


if __name__ == "__main__":
    unittest.main()
