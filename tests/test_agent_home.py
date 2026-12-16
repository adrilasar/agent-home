import io
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "agent_home.py"
spec = importlib.util.spec_from_file_location("agent_home", SCRIPT)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent home ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "user home"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.patch_repo = patch.object(app, "REPO", self.repo)
        self.patch_repo.start()
        self.addCleanup(self.patch_repo.stop)
        self.patch_env = patch.dict(os.environ)
        self.patch_env.start()
        self.addCleanup(self.patch_env.stop)
        schedule_patch = patch.object(app, "schedule")
        self.scheduler = schedule_patch.start()
        self.addCleanup(schedule_patch.stop)
        os.environ.pop("CODEX_HOME", None)
        self.put("common/FRAGMENT.md", "shared café")
        self.put("harnesses/codex/FRAGMENT.md", "codex-only")
        self.put("machines/desktop/FRAGMENT.md", "desktop-only")
        self.put("machines/desktop/harnesses/codex/FRAGMENT.md", "desktop-and-codex")
        self.put("machines/laptop/FRAGMENT.md", "laptop-only")
        self.skill("common", "global")
        self.skill("machines/desktop", "local")

    def put(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def skill(self, scope, name):
        return self.put(f"{scope}/skills/{name}/SKILL.md", f"---\nname: {name}\ndescription: Example\n---\n")

    def install(self):
        app.apply(self.home, "desktop", ["codex"])

    def test_scope_composition_and_harness_isolation(self):
        app.apply(self.home, "desktop", ["codex", "claude"])
        codex = (self.home / ".codex/AGENTS.md").read_text(encoding="utf-8")
        claude = (self.home / ".claude/CLAUDE.md").read_text(encoding="utf-8")
        for text in (codex, claude):
            self.assertIn("shared café", text)
            self.assertIn("desktop-only", text)
            self.assertNotIn("laptop-only", text)
        self.assertIn("codex-only", codex)
        self.assertIn("desktop-and-codex", codex)
        self.assertNotIn("codex-only", claude)
        self.assertNotIn("desktop-and-codex", claude)
        app.apply(self.home, "laptop", ["codex"])
        self.assertFalse((self.home / ".codex/skills/local/SKILL.md").exists())
        self.assertFalse((self.home / ".claude/CLAUDE.md").exists())
        self.assertTrue((self.home / ".codex/skills/global/SKILL.md").exists())

    def test_cli_install_antigravity_alongside_codex(self):
        self.put("harnesses/antigravity/FRAGMENT.md", "antigravity-only")
        self.put("machines/desktop/harnesses/antigravity/FRAGMENT.md", "desktop-and-antigravity")
        resource = self.put("harnesses/antigravity/skills/custom/references/example.md", "a resource")
        self.skill("harnesses/antigravity", "custom")

        self.cli_install("codex", "antigravity")

        config = self.home / ".gemini/config"
        instructions = (config / "GEMINI.md").read_text(encoding="utf-8")
        fragments = ("shared café", "antigravity-only", "desktop-only", "desktop-and-antigravity")
        offsets = [instructions.index(fragment) for fragment in fragments]
        self.assertEqual(offsets, sorted(offsets))
        self.assertNotIn("codex-only", instructions)
        self.assertTrue((config / "skills/global/SKILL.md").is_file())
        self.assertTrue((config / "skills/local/SKILL.md").is_file())
        self.assertTrue((config / "skills/custom/SKILL.md").is_file())
        self.assertEqual((config / "skills/custom/references/example.md").read_bytes(),
                         resource.read_bytes())
        codex = (self.home / ".codex/AGENTS.md").read_text(encoding="utf-8")
        self.assertNotIn("antigravity-only", codex)
        self.assertFalse((self.home / ".codex/skills/custom").exists())
        self.assertEqual(app.load_state(self.home)["harnesses"], ["codex", "antigravity"])

    def test_initial_backups_idempotence_and_non_destructive_uninstall(self):
        original = self.home / ".codex/AGENTS.md"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"original instructions\r\n")
        legacy_skill = self.home / ".codex/skills/global/SKILL.md"
        legacy_skill.parent.mkdir(parents=True)
        legacy_skill.write_bytes(b"original skill")
        unrelated = self.home / ".codex/skills/unmanaged/SKILL.md"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_bytes(b"leave unchanged")
        self.install()
        backups = self.home / ".agent-home/backups"
        self.assertEqual((backups / app.digest(str(original).encode())).read_bytes(), b"original instructions\r\n")
        self.assertEqual((backups / app.digest(str(legacy_skill).encode())).read_bytes(), b"original skill")
        backup_times = {p.name: p.stat().st_mtime_ns for p in backups.iterdir()}
        first_state = app.load_state(self.home)
        self.install()
        self.assertEqual(first_state, app.load_state(self.home))
        self.assertEqual(backup_times, {p.name: p.stat().st_mtime_ns for p in backups.iterdir()})
        original.write_bytes(b"keep this local edit")
        installed = {p: p.read_bytes() for p in (self.home / ".codex").rglob("*") if p.is_file()}
        app.uninstall(self.home)
        self.assertEqual(installed, {p: p.read_bytes() for p in (self.home / ".codex").rglob("*") if p.is_file()})
        self.assertFalse((self.home / ".agent-home").exists())
        self.scheduler.assert_called_once_with(remove=True)
        app.uninstall(self.home)

    def test_local_edit_blocks_all_updates(self):
        self.install()
        changed = self.home / ".codex/skills/global/SKILL.md"
        changed.write_bytes("my café edit".encode())
        original_instructions = (self.home / ".codex/AGENTS.md").read_bytes()
        self.put("common/FRAGMENT.md", "new instructions")
        with self.assertRaisesRegex(ValueError, "Local edit"):
            self.install()
        self.assertEqual((self.home / ".codex/AGENTS.md").read_bytes(), original_instructions)
        self.assertEqual(changed.read_bytes(), "my café edit".encode())

    def test_scheduler_failure_preserves_state_and_backups_on_uninstall(self):
        original = self.home / ".codex/AGENTS.md"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"original")
        self.install()
        state_root = self.home / ".agent-home"
        before = {p: p.read_bytes() for p in state_root.rglob("*") if p.is_file()}
        self.scheduler.side_effect = subprocess.CalledProcessError(1, "scheduler")
        with self.assertRaises(subprocess.CalledProcessError):
            app.uninstall(self.home)
        self.assertEqual(before, {p: p.read_bytes() for p in state_root.rglob("*") if p.is_file()})

    def test_new_and_removed_skills_and_unmanaged_files(self):
        original = self.home / ".codex/skills/global/SKILL.md"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"skill predating agent-home")
        self.install()
        extra = self.home / ".codex/skills/global/own.txt"
        extra.write_bytes(b"local")
        shutil.rmtree(self.repo / "common/skills/global")
        self.skill("common", "new")
        self.install()
        self.assertFalse((self.home / ".codex/skills/global/SKILL.md").exists())
        self.assertTrue((self.home / ".codex/skills/new/SKILL.md").exists())
        self.assertEqual(extra.read_bytes(), b"local")
        self.assertEqual((self.home / ".agent-home/backups" / app.digest(str(original).encode())).read_bytes(),
                         b"skill predating agent-home")

    def test_python_bytecode_caches_are_ignored_in_skills(self):
        script = self.put("common/skills/global/scripts/helper.py", "print('ok')\n")
        self.put("common/skills/global/scripts/__pycache__/helper.cpython-314.pyc", "bytecode")
        self.put("common/skills/global/scripts/__pycache__/cache.tmp", "temp")
        self.put("common/skills/global/stale.pyc", "bytecode")
        self.put("common/skills/global/stale.pyo", "bytecode")

        app.apply(self.home, "desktop", ["codex", "antigravity"])

        for root in (self.home / ".codex", self.home / ".gemini/config"):
            self.assertEqual((root / "skills/global/scripts/helper.py").read_bytes(), script.read_bytes())
            self.assertFalse((root / "skills/global/scripts/__pycache__").exists())
            self.assertFalse((root / "skills/global/stale.pyc").exists())
            self.assertFalse((root / "skills/global/stale.pyo").exists())
        managed = app.load_state(self.home)["files"]
        self.assertFalse(any("__pycache__" in path or path.endswith((".pyc", ".pyo")) for path in managed))

        # Previously managed .pyc entries are retired even if regenerated or already deleted.
        changed_pyc = self.home / ".codex/skills/global/scripts/__pycache__/helper.cpython-314.pyc"
        changed_pyc.parent.mkdir(parents=True, exist_ok=True)
        changed_pyc.write_bytes(b"regenerated-pyc")
        missing_pyc = self.home / ".gemini/config/skills/global/scripts/__pycache__/helper.cpython-314.pyc"
        state = app.load_state(self.home)
        state["files"][str(changed_pyc)] = {"sha256": app.digest(b"old-pyc")}
        state["files"][str(missing_pyc)] = {"sha256": app.digest(b"old-pyc")}
        (self.home / ".agent-home/state.json").write_text(json.dumps(state), encoding="utf-8")

        app.apply(self.home, "desktop", ["codex", "antigravity"])
        self.assertFalse(changed_pyc.exists())
        updated = app.load_state(self.home)["files"]
        self.assertNotIn(str(changed_pyc), updated)
        self.assertNotIn(str(missing_pyc), updated)

    def test_collision_is_rejected_before_writing(self):
        self.skill("machines/desktop", "global")
        with self.assertRaisesRegex(ValueError, "Duplicate skill"):
            self.install()
        self.assertFalse(self.home.exists())

    def test_backups_expire_after_seven_days_without_being_recreated(self):
        original = self.home / ".codex/AGENTS.md"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"original")
        self.install()
        backup = next((self.home / ".agent-home/backups").iterdir())
        created = backup.stat().st_mtime
        with patch.object(app.time, "time", return_value=created + 7 * 86400 - 1):
            self.install()
            self.assertTrue(backup.exists())
        with patch.object(app.time, "time", return_value=created + 7 * 86400):
            with patch.object(app, "git", side_effect=OSError("offline")):
                with self.assertRaisesRegex(OSError, "offline"):
                    app.sync(self.home)
            self.assertFalse(backup.exists())
        self.install()
        self.assertEqual(list((self.home / ".agent-home/backups").iterdir()), [])
        self.assertTrue(original.is_file())

    def test_cli_installs_and_removes_scheduling(self):
        with patch.object(Path, "home", return_value=self.home):
            with patch.object(sys, "argv", ["agent_home.py", "install", "desktop", "codex"]):
                app.main()
            self.scheduler.assert_called_once_with()
            self.assertTrue((self.home / ".codex/AGENTS.md").exists())
            with patch.object(sys, "argv", ["agent_home.py", "uninstall"]):
                app.main()
            self.scheduler.assert_called_with(remove=True)
        self.assertTrue((self.home / ".codex/AGENTS.md").exists())
        self.assertFalse((self.home / ".agent-home").exists())

    def cli_install(self, *harnesses):
        with patch.object(Path, "home", return_value=self.home), patch.object(
                sys, "argv", ["agent_home.py", "install", "desktop", *harnesses]):
            app.main()

    def test_first_cli_install_does_not_prompt(self):
        shutil.rmtree(self.repo)
        self.repo.mkdir()
        with patch("builtins.input", side_effect=AssertionError("Unexpected prompt")):
            self.cli_install("codex")
        self.assertTrue((self.home / ".codex/AGENTS.md").is_file())
        self.assertEqual(list((self.repo / "machines/desktop").iterdir()), [])
        self.assertFalse((self.repo / "common").exists())
        self.scheduler.assert_called_once_with()

    def test_invalid_machine_name_is_rejected(self):
        for machine in ("", "Desktop", "../outside", "/absolute"):
            with self.subTest(machine=machine), self.assertRaisesRegex(ValueError, "Invalid machine name"):
                app.apply(self.home, machine, ["codex"])
        self.assertFalse(self.home.exists())

    def test_declined_or_unavailable_confirmation_preserves_entire_installation(self):
        app.apply(self.home, "desktop", ["codex", "claude"])
        before = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        self.put("common/FRAGMENT.md", "pending update")
        for response in ("n", "", EOFError()):
            with self.subTest(response=response), patch("sys.stdout", new_callable=io.StringIO):
                options = {"side_effect": response} if isinstance(response, Exception) else {"return_value": response}
                with patch("builtins.input", **options):
                    self.cli_install("codex")
                self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()})
                self.scheduler.assert_not_called()

    def test_confirmed_reinstall_removes_only_managed_files_of_omitted_harness(self):
        app.apply(self.home, "desktop", ["codex", "claude"])
        unrelated = self.home / ".claude/skills/unmanaged/SKILL.md"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_text("personal unmanaged skill", encoding="utf-8")
        removed = self.home / ".claude/CLAUDE.md"
        with patch("builtins.input", return_value="YES") as prompt, patch(
                "sys.stdout", new_callable=io.StringIO) as output:
            self.cli_install("codex")
        prompt.assert_called_once()
        self.assertIn(str(removed), output.getvalue())
        self.assertFalse(removed.exists())
        self.assertTrue((self.home / ".codex/AGENTS.md").exists())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "personal unmanaged skill")
        self.assertEqual(app.load_state(self.home)["harnesses"], ["codex"])
        self.scheduler.assert_called_once_with()

    def test_identical_cli_reinstall_still_requires_confirmation(self):
        self.install()
        with patch("builtins.input", return_value="y") as prompt:
            self.cli_install("codex")
        prompt.assert_called_once()
        self.scheduler.assert_called_once_with()

    def test_invalid_reinstall_does_not_prompt_or_schedule(self):
        self.install()
        self.skill("machines/desktop", "global")
        with patch("builtins.input", side_effect=AssertionError("Unexpected prompt")):
            with self.assertRaisesRegex(ValueError, "Duplicate skill"):
                self.cli_install("codex")
        self.scheduler.assert_not_called()

    def test_backup_notice_identifies_original_and_recoverable_copy(self):
        original = self.home / ".codex/AGENTS.md"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"instructions before installation")
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            self.install()
        backup = self.home / ".agent-home/backups" / app.digest(str(original).encode())
        self.assertEqual(backup.read_bytes(), b"instructions before installation")
        self.assertIn(str(original), output.getvalue())
        self.assertIn(str(backup), output.getvalue())
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            self.install()
        self.assertNotIn(str(backup), output.getvalue())

    def test_custom_codex_home(self):
        custom = self.root / "codex custom"
        with patch.dict(os.environ, {"CODEX_HOME": str(custom)}):
            self.install()
        self.assertTrue((custom / "AGENTS.md").exists())
        app.uninstall(self.home)
        self.assertTrue((custom / "AGENTS.md").exists())

    def test_sync_preserves_codex_directory_with_changed_or_missing_environment(self):
        self.put("common/skills/global/AGENTS.md", "skill resource")
        for legacy in (False, True):
            for custom in (False, True):
                for changed in (False, True):
                    with self.subTest(legacy=legacy, custom=custom, changed=changed):
                        case = self.root / f"case-{legacy}-{custom}-{changed}"
                        home = case / "home"
                        destination = case / "custom" if custom else home / ".codex"
                        other = case / "other"
                        os.environ.pop("CODEX_HOME", None)
                        if custom:
                            os.environ["CODEX_HOME"] = str(destination)
                        app.apply(home, "desktop", ["codex", "claude"])
                        if legacy:
                            state = app.load_state(home)
                            del state["codex_home"]
                            (home / ".agent-home/state.json").write_text(json.dumps(state), encoding="utf-8")
                        os.environ.pop("CODEX_HOME", None)
                        if changed:
                            os.environ["CODEX_HOME"] = str(other)
                        self.put("common/FRAGMENT.md", f"updated {case.name}")
                        with patch.object(app, "git", side_effect=lambda *args: "main" if args[0] == "branch" else ""), patch.object(
                                app.runpy, "run_path", return_value={"apply": app.apply}):
                            app.sync(home)
                        self.assertIn(f"updated {case.name}", (destination / "AGENTS.md").read_text(encoding="utf-8"))
                        self.assertTrue((destination / "skills/global/SKILL.md").is_file())
                        self.assertTrue((destination / "skills/global/AGENTS.md").is_file())
                        self.assertTrue((home / ".claude/CLAUDE.md").is_file())
                        self.assertEqual(app.load_state(home)["codex_home"], str(destination))
                        self.assertFalse(other.exists())
                        if custom:
                            self.assertFalse((home / ".codex").exists())

    def test_reinstall_changes_codex_directory_only_after_confirmation(self):
        self.install()
        original = self.home / ".codex"
        unrelated = original / "skills/unmanaged/SKILL.md"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_bytes(b"personal skill")
        custom = self.root / "custom codex"
        before = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        with patch.dict(os.environ, {"CODEX_HOME": str(custom)}):
            with patch("builtins.input", return_value="n"):
                self.cli_install("codex")
            self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()})
            self.assertFalse(custom.exists())
            with patch("builtins.input", return_value="y"):
                self.cli_install("codex")
        self.assertFalse((original / "AGENTS.md").exists())
        self.assertFalse((original / "skills/global/SKILL.md").exists())
        self.assertTrue((custom / "AGENTS.md").is_file())
        self.assertTrue((custom / "skills/global/SKILL.md").is_file())
        self.assertEqual(app.load_state(self.home)["codex_home"], str(custom))
        self.assertEqual(unrelated.read_bytes(), b"personal skill")
        with patch("builtins.input", return_value="y"):
            self.cli_install("codex")
        self.assertFalse((custom / "AGENTS.md").exists())
        self.assertFalse((custom / "skills/global/SKILL.md").exists())
        self.assertTrue((original / "AGENTS.md").is_file())
        self.assertEqual(app.load_state(self.home)["codex_home"], str(original))

    def test_legacy_state_without_codex_directory_stops_without_changes(self):
        self.install()
        state = app.load_state(self.home)
        del state["codex_home"]
        del state["files"][str(self.home / ".codex/AGENTS.md")]
        (self.home / ".agent-home/state.json").write_text(json.dumps(state), encoding="utf-8")
        before = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        with self.assertRaisesRegex(ValueError, "Cannot determine the installed Codex directory"):
            self.install()
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()})


class ScheduleTests(unittest.TestCase):
    def test_platform_dispatch_for_install_and_remove(self):
        for name, platform, command, removal in (
                ("posix", "darwin", [sys.executable, str(app.REPO / "setup/macos.py")], "remove"),
                ("posix", "linux", ["bash", str(app.REPO / "setup/linux.sh")], "remove"),
                ("nt", "win32", ["powershell.exe", "-NoProfile", "-File",
                                  str(app.REPO / "setup/windows.ps1")], "-Remove")):
            for remove in (False, True):
                with self.subTest(platform=platform, remove=remove):
                    with patch.object(app.os, "name", name), patch.object(app.sys, "platform", platform):
                        with patch.object(app.subprocess, "run") as run:
                            app.schedule(remove=remove)
                    run.assert_called_once_with(command + ([removal] if remove else []), check=True)


class SyncTests(unittest.TestCase):
    def test_upstream_update_preserves_private_content(self):
        with tempfile.TemporaryDirectory(prefix="agent upstream ") as temporary:
            root = Path(temporary).resolve()
            upstream = root / "public"
            private = root / "private"
            home = root / "home"
            env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
            env.pop("CODEX_HOME", None)

            def git(cwd, *args):
                return subprocess.run(["git", "-C", str(cwd), *args], env=env,
                                      check=True, capture_output=True, text=True)

            git(root, "init", "--initial-branch=main", str(upstream))
            git(upstream, "config", "user.name", "Test")
            git(upstream, "config", "user.email", "test@example.invalid")
            shutil.copy2(SCRIPT, upstream / "agent_home.py")
            git(upstream, "add", ".")
            git(upstream, "commit", "-m", "Public base")
            git(root, "clone", str(upstream), str(private))
            git(private, "remote", "rename", "origin", "upstream")
            git(private, "config", "user.name", "Test")
            git(private, "config", "user.email", "test@example.invalid")
            personal = private / "machines/desktop/FRAGMENT.md"
            personal.parent.mkdir(parents=True)
            personal.write_text("Private instructions", encoding="utf-8")
            git(private, "add", ".")
            git(private, "commit", "-m", "Personal content")
            public_skill = upstream / "common/skills/shared/SKILL.md"
            public_skill.parent.mkdir(parents=True)
            public_skill.write_text("Public skill update", encoding="utf-8")
            git(upstream, "add", ".")
            git(upstream, "commit", "-m", "Add shared skill")
            git(private, "fetch", "upstream")
            git(private, "merge", "--no-edit", "upstream/main")

            with patch.object(app, "REPO", private), patch.dict(os.environ, env):
                app.apply(home, "desktop", ["codex"])
            self.assertIn("Private instructions", (home / ".codex/AGENTS.md").read_text())
            self.assertEqual((home / ".codex/skills/shared/SKILL.md").read_text(),
                             "Public skill update")
            self.assertFalse((upstream / "machines/desktop").exists())

    def test_real_git_update_dirty_tree_and_unpublished_commits(self):
        with tempfile.TemporaryDirectory(prefix="agent sync ") as temporary:
            root = Path(temporary).resolve()
            remote = root / "remote.git"
            author = root / "author"
            consumer = root / "consumer"
            home = root / "home"
            env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
            env.pop("CODEX_HOME", None)

            def git(cwd, *args):
                return subprocess.run(["git", "-C", str(cwd), *args], env=env,
                                      check=True, capture_output=True, text=True)

            git(root, "init", "--bare", "--initial-branch=main", str(remote))
            git(root, "clone", str(remote), str(author))
            git(author, "config", "user.name", "Test")
            git(author, "config", "user.email", "test@example.invalid")
            shutil.copy2(SCRIPT, author / "agent_home.py")
            (author / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
            (author / "machines/desktop").mkdir(parents=True)
            source = author / "machines/desktop/FRAGMENT.md"
            source.write_text("before", encoding="utf-8")
            git(author, "add", ".")
            git(author, "commit", "-m", "Initial")
            git(author, "push", "-u", "origin", "main")
            git(root, "clone", str(remote), str(consumer))
            with patch.object(app, "REPO", consumer), patch.dict(os.environ, env):
                custom = root / "custom codex"
                with patch.dict(os.environ, {"CODEX_HOME": str(custom)}):
                    app.apply(home, "desktop", ["codex", "antigravity"])
                # Simulate an installation made before destinations were persisted.
                state = app.load_state(home)
                del state["codex_home"]
                (home / ".agent-home/state.json").write_text(json.dumps(state), encoding="utf-8")
                source.write_text("after café", encoding="utf-8")
                git(author, "add", ".")
                git(author, "commit", "-m", "Update")
                git(author, "push")
                with patch("builtins.input", side_effect=AssertionError("Sync must not prompt")):
                    app.sync(home)
                installed = custom / "AGENTS.md"
                self.assertIn("after café", installed.read_text(encoding="utf-8"))
                antigravity = home / ".gemini/config/GEMINI.md"
                self.assertIn("after café", antigravity.read_text(encoding="utf-8"))
                self.assertEqual(app.load_state(home)["codex_home"], str(custom))
                self.assertFalse((home / ".codex").exists())
                current = installed.read_bytes()
                git(consumer, "switch", "-c", "older", "HEAD~1")
                git(consumer, "push", "-u", "origin", "older")
                with self.assertRaisesRegex(ValueError, "Sync requires main"):
                    app.sync(home)
                self.assertEqual(installed.read_bytes(), current)
                git(consumer, "switch", "main")
                (consumer / "local.txt").write_text("unpublished", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "local changes"):
                    app.sync(home)
                git(consumer, "config", "user.name", "Test")
                git(consumer, "config", "user.email", "test@example.invalid")
                git(consumer, "add", ".")
                git(consumer, "commit", "-m", "Local only")
                with self.assertRaisesRegex(ValueError, "unpublished commits"):
                    app.sync(home)
                self.assertEqual(installed.read_bytes(), current)


if __name__ == "__main__":
    unittest.main()
