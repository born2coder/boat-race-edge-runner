import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.edge_publication import DataPublisher


class PublicationBootstrapTests(unittest.TestCase):
    def test_existing_data_branch_uses_extended_timeout_only_for_bootstrap_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            folder = Path(tmp) / "data"
            root.mkdir()
            calls = []

            def fake_git(cwd, *args, check=True, timeout=90):
                calls.append((args, check, timeout))
                if args[0] == "ls-remote":
                    return subprocess.CompletedProcess(args, 0, "abc refs/heads/edge-data\n", "")
                if args[:2] == ("worktree", "add"):
                    folder.mkdir(parents=True)
                if args[:2] == ("rev-parse", "HEAD"):
                    return subprocess.CompletedProcess(args, 0, "abc\n", "")
                return subprocess.CompletedProcess(args, 0, "", "")

            with patch.object(DataPublisher, "git", side_effect=fake_git):
                DataPublisher(root, folder)

            fetch = next(call for call in calls if call[0][0] == "fetch")
            self.assertEqual(fetch[2], 300)
            self.assertIn("--filter=blob:none", fetch[0])
            worktree = next(call for call in calls if call[0][:2] == ("worktree", "add"))
            self.assertIn("--no-checkout", worktree[0])
            sparse = next(call for call in calls if call[0][:2] == ("sparse-checkout", "set"))
            self.assertIn("/state/edge_v2/calibration/", sparse[0])
            self.assertEqual(len([path for path in sparse[0] if path.startswith("/state/edge_v2/days/")]), 2)
            ordinary = [call for call in calls if call[0][0] not in {"fetch", "reset"}]
            self.assertTrue(all(call[2] == 90 for call in ordinary))


    def test_sparse_bootstrap_loads_current_day_and_keeps_older_days_on_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, remote, folder = (Path(tmp) / name for name in ("repo", "remote.git", "data"))
            repo.mkdir()
            git = DataPublisher.git
            git(repo, "init", "--bare", str(remote))
            git(repo, "init", "-b", "main")
            git(repo, "config", "user.name", "test")
            git(repo, "config", "user.email", "test@example.invalid")
            days = repo / "state/edge_v2/days"
            days.mkdir(parents=True)
            DataPublisher.bootstrap_state_paths()
            today = max(DataPublisher.bootstrap_day_names)
            (days / today).write_text("current")
            (days / "2000-01-01.json").write_text("historical")
            stop = repo / "state/edge_v2/forward-paused.json"
            stop.write_text("stop")
            git(repo, "add", ".")
            git(repo, "commit", "-m", "archive")
            git(repo, "remote", "add", "origin", str(remote))
            git(repo, "push", "origin", "HEAD:refs/heads/edge-data")
            # Start without project data in the main worktree.
            git(repo, "rm", "-r", "state")
            git(repo, "commit", "-m", "clean main")
            publisher = DataPublisher(repo, folder)
            self.assertEqual((days / today).read_text(), "current")
            self.assertEqual(stop.read_text(), "stop")
            self.assertFalse((folder / "state/edge_v2/days/2000-01-01.json").exists())
            (days / today).write_text("updated")
            publisher.ready = True
            publisher.persist()
            self.assertEqual(git(repo, "show", "refs/remotes/origin/edge-data:state/edge_v2/days/2000-01-01.json").stdout.strip(), "historical")
            self.assertEqual(git(repo, "show", f"refs/remotes/origin/edge-data:state/edge_v2/days/{today}").stdout.strip(), "updated")


if __name__ == "__main__":
    unittest.main()
