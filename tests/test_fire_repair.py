"""Tests for `fire repair`, hardened `fire update`, and atomic `install.sh` behavior."""

import os
import subprocess

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FIRE_CLI = os.path.join(REPO_ROOT, "app", "fire")
INSTALL_SH = os.path.join(REPO_ROOT, "install.sh")


class TestFireRepairAndUpdateHardening:
    """Verify fire repair CLI wiring, atomic helpers, and git lock cleanup."""

    def test_bash_syntax_and_help_wiring(self):
        for script in (FIRE_CLI, INSTALL_SH):
            res = subprocess.run(["bash", "-n", script], capture_output=True, text=True)
            assert res.returncode == 0, f"Syntax error in {script}: {res.stderr}"

        with open(FIRE_CLI, encoding="utf-8") as f:
            src = f.read()

        assert "repair|fix)    action_repair ;;" in src
        assert "repair [--force] [--with-web]" in src
        assert "|repair|fix|" in src
        assert "action_repair()" in src
        assert "_clean_git_locks()" in src
        assert "_atomic_install_file()" in src
        assert '--no-web' in src

        with open(INSTALL_SH, encoding="utf-8") as f:
            inst = f.read()
        assert "fire_tui.py.tmp.$$" in inst
        assert "/etc/bash_completion.d/fire.tmp.$$" in inst

    def test_clean_git_locks_and_atomic_install_in_sandbox(self, tmp_path):
        repo = tmp_path / "fake-repo"
        git_dir = repo / ".git"
        refs_dir = git_dir / "refs" / "remotes" / "origin"
        refs_dir.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)

        (git_dir / "index.lock").write_text("locked")
        (git_dir / "HEAD.lock").write_text("locked")
        (refs_dir / "main.lock").write_text("locked")
        (git_dir / "rebase-merge").mkdir()
        (git_dir / "rebase-merge" / "msgnum").write_text("1")
        (git_dir / "MERGE_HEAD").write_text("0000000")

        src_bin = tmp_path / "src_script.sh"
        src_bin.write_text("#!/usr/bin/env bash\necho ok\n")
        dst_bin = tmp_path / "dst_script.sh"
        dst_bin.write_text("corrupted")

        # Extract the pure bash helper functions without running the CLI router
        with open(FIRE_CLI, encoding="utf-8") as f:
            lines = f.readlines()
        start_idx = next(i for i, l in enumerate(lines) if l.startswith("_clean_git_locks()"))
        end_idx = next(i for i, l in enumerate(lines) if l.startswith("action_update()"))
        helpers_sh = "".join(lines[start_idx:end_idx])

        script = (
            helpers_sh
            + f'\n_clean_git_locks "{repo}"\n'
            + f'_atomic_install_file "{src_bin}" "{dst_bin}" 0755\n'
        )
        res = subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr

        assert not (git_dir / "index.lock").exists()
        assert not (git_dir / "HEAD.lock").exists()
        assert not (refs_dir / "main.lock").exists()
        assert not (git_dir / "rebase-merge").exists()
        assert not (git_dir / "MERGE_HEAD").exists()
        assert dst_bin.read_text() == "#!/usr/bin/env bash\necho ok\n"
        assert os.access(dst_bin, os.X_OK)
        assert not list(tmp_path.glob("dst_script.sh.tmp.*"))

    def test_completions_include_repair(self):
        for sh in ("bash", "zsh", "fish"):
            res = subprocess.run([FIRE_CLI, "completion", sh], capture_output=True, text=True)
            assert res.returncode == 0, res.stderr
            assert "repair" in res.stdout

    def test_version_file_and_cli_flags(self):
        version_file = os.path.join(REPO_ROOT, "VERSION")
        assert os.path.isfile(version_file)
        expected = open(version_file, encoding="utf-8").read().strip()
        assert expected

        for flag in ("version", "--version", "-v"):
            res = subprocess.run([FIRE_CLI, flag], capture_output=True, text=True)
            assert res.returncode == 0, res.stderr
            assert f"Fire PM v{expected}" in res.stdout

        res_json = subprocess.run([FIRE_CLI, "version", "--json"], capture_output=True, text=True)
        assert res_json.returncode == 0, res_json.stderr
        assert f'"version":"{expected}"' in res_json.stdout

    def test_legacy_origin_auto_migration(self, tmp_path):
        with open(FIRE_CLI, encoding="utf-8") as f:
            lines = f.readlines()
        start_idx = next(i for i, l in enumerate(lines) if l.startswith("_migrate_origin_if_legacy()"))
        end_idx = next(i for i, l in enumerate(lines) if l.startswith("action_update()"))
        helper_sh = "".join(lines[start_idx:end_idx])

        legacy_repo = tmp_path / "legacy"
        legacy_repo.mkdir()
        subprocess.run(["git", "init", "-q", str(legacy_repo)], check=True)
        subprocess.run(["git", "-C", str(legacy_repo), "remote", "add", "origin", "https://github.com/Fire-Package/fire-pm.git"], check=True)

        custom_repo = tmp_path / "custom"
        custom_repo.mkdir()
        subprocess.run(["git", "init", "-q", str(custom_repo)], check=True)
        subprocess.run(["git", "-C", str(custom_repo), "remote", "add", "origin", "https://github.com/example/fork.git"], check=True)

        script = (
            helper_sh
            + f'\n_migrate_origin_if_legacy "{legacy_repo}"\n'
            + f'! _migrate_origin_if_legacy "{custom_repo}"\n'
        )
        res = subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr

        new_legacy = subprocess.run(["git", "-C", str(legacy_repo), "remote", "get-url", "origin"], capture_output=True, text=True, check=True).stdout.strip()
        new_custom = subprocess.run(["git", "-C", str(custom_repo), "remote", "get-url", "origin"], capture_output=True, text=True, check=True).stdout.strip()
        assert new_legacy == "https://github.com/OgonLabs/fire-pm.git"
        assert new_custom == "https://github.com/example/fork.git"
