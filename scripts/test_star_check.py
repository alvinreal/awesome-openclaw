import unittest
from unittest import mock

import scripts.star_check as sc


class StarCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        sc.repo_meta.cache_clear()
        sc.small_repo_stargazers.cache_clear()
        sc.has_starred.cache_clear()

    def test_has_starred_uses_stargazers_for_small_repo(self) -> None:
        def fake_api(method: str, path: str, payload=None, *, allow_404: bool = False):
            if path == f"repos/{sc.REPO}":
                return {"id": 999, "stargazers_count": 2}, None
            if path.startswith(f"repos/{sc.REPO}/stargazers?"):
                return [{"login": "Alice"}, {"login": "bob"}], None
            return [], None

        with mock.patch.object(sc, "api", side_effect=fake_api):
            self.assertTrue(sc.has_starred("alice"))
            self.assertFalse(sc.has_starred("charlie"))

    def test_has_starred_matches_by_repo_id(self) -> None:
        def fake_api(method: str, path: str, payload=None, *, allow_404: bool = False):
            if path == f"repos/{sc.REPO}":
                return {"id": 999, "stargazers_count": 5000}, None
            if path.startswith("users/alice/starred?"):
                return [{"id": 123, "full_name": "other/repo"}, {"id": 999, "full_name": sc.REPO}], None
            return [], None

        with mock.patch.object(sc, "api", side_effect=fake_api):
            self.assertTrue(sc.has_starred("alice"))

    def test_has_starred_returns_false_when_not_present(self) -> None:
        def fake_api(method: str, path: str, payload=None, *, allow_404: bool = False):
            if path == f"repos/{sc.REPO}":
                return {"id": 999, "stargazers_count": 5000}, None
            return [{"id": 123, "full_name": "other/repo"}], None

        with mock.patch.object(sc, "api", side_effect=fake_api):
            self.assertFalse(sc.has_starred("alice"))

    def test_has_starred_returns_none_on_api_error(self) -> None:
        def fake_api(method: str, path: str, payload=None, *, allow_404: bool = False):
            if path == f"repos/{sc.REPO}":
                return {"id": 999, "stargazers_count": 5000}, None
            return None, "HTTP 502"

        with mock.patch.object(sc, "api", side_effect=fake_api):
            self.assertIsNone(sc.has_starred("alice"))

    def test_has_starred_rejects_invalid_login(self) -> None:
        with mock.patch.object(sc, "api") as mock_api:
            self.assertIsNone(sc.has_starred("../evil"))
            mock_api.assert_not_called()

    def test_check_pr_skips_draft_exempt_and_rejected(self) -> None:
        with mock.patch.object(sc, "has_starred") as mock_star:
            sc.check_pr({"number": 1, "state": "open", "draft": True, "user": {"login": "alice"}}, dry_run=True)
            sc.check_pr({"number": 2, "state": "open", "draft": False, "user": {"login": "alvinreal"}}, dry_run=True)
            sc.check_pr(
                {
                    "number": 3,
                    "state": "open",
                    "draft": False,
                    "user": {"login": "alice"},
                    "labels": [{"name": "agent:rejected"}],
                },
                dry_run=True,
            )
            mock_star.assert_not_called()

    def test_check_pr_flags_approved_unstarred_pr(self) -> None:
        pr = {
            "number": 8,
            "state": "open",
            "draft": False,
            "user": {"login": "alice"},
            "labels": [{"name": "agent:reviewed"}, {"name": "agent:approved"}],
        }
        with mock.patch.object(sc, "touches_required_file", return_value=True), mock.patch.object(
            sc, "has_starred", return_value=False
        ), mock.patch.object(sc, "flag_pr") as mock_flag:
            sc.check_pr(pr, dry_run=False)
            mock_flag.assert_called_once_with(pr, dry_run=False)
        self.assertIn("ready to merge", sc.ask_body("alice", approved=True))
        self.assertIn("ready to merge", sc.thanks_body("alice", approved=True))

    def test_check_pr_flags_unstarred_readme_pr(self) -> None:
        pr = {"number": 5, "state": "open", "draft": False, "user": {"login": "alice"}, "labels": []}
        with mock.patch.object(sc, "touches_required_file", return_value=True), mock.patch.object(
            sc, "has_starred", return_value=False
        ), mock.patch.object(sc, "flag_pr") as mock_flag:
            sc.check_pr(pr, dry_run=False)
            mock_flag.assert_called_once_with(pr, dry_run=False)

    def test_on_star_clears_matching_open_pr(self) -> None:
        pr = {
            "number": 7,
            "state": "open",
            "draft": False,
            "user": {"login": "Alice"},
            "labels": [{"name": sc.LABEL}],
        }
        with mock.patch.object(sc, "open_prs", return_value=[pr]), mock.patch.object(
            sc, "clear_pr"
        ) as mock_clear:
            sc.on_star("alice", dry_run=False)
            mock_clear.assert_called_once_with(pr, dry_run=False)


if __name__ == "__main__":
    unittest.main()
