from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "publisher"))

import youtube_upload as yt  # noqa: E402


class TestYouTubeUpload(unittest.TestCase):
    def test_pkce_and_auth_url(self) -> None:
        verifier, challenge = yt.make_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertNotIn("=", challenge)
        client = {
            "client_id": "test-client-id.apps.googleusercontent.com",
            "client_secret": "test-secret",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
        url = yt.build_auth_url(client, "http://127.0.0.1:4242/oauth2callback", "state123", challenge)
        self.assertIn("access_type=offline", url)
        self.assertIn("prompt=consent", url)
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("youtube.upload", url)
        self.assertIn("youtube.force-ssl", url)

    def test_build_edition_metadata_with_chapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            edition = root / "2026-12-05.md"
            edition.write_text(
                "---\n"
                'date: "2026-12-05"\n'
                'title: "Qwen4 Open Weights and Azure Security"\n'
                'summary: "Alibaba opened Qwen4 weights."\n'
                'takeaways: ["First takeaway.", "Second takeaway."]\n'
                'tags: ["Frontier Models", "Security & CVEs"]\n'
                "---\n\nBody text.\n",
                encoding="utf-8",
            )
            chapters = root / "chapters.txt"
            chapters.write_text("0:00 Hook\n0:22 Qwen4 Open Weights\n2:10 Azure Security\n", encoding="utf-8")

            title, desc, tags = yt.build_edition_metadata(
                edition,
                chapters_path=chapters,
                site_base_url="https://example.com/",
            )
            self.assertEqual(title, "Qwen4 Open Weights and Azure Security | Daily Brief · Dec 5, 2026")
            self.assertIn("Alibaba opened Qwen4 weights.", desc)
            self.assertIn("0:00 Hook", desc)
            self.assertIn("https://example.com/issues/2026-12-05/", desc)
            self.assertIn("Copy and paste: example.com/issues/2026-12-05/", desc)
            self.assertIn("Frontier Models", tags)
            self.assertIn("Daily AI Brief", tags)

    def test_token_refresh_persists_new_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cs = root / "client_secret.json"
            tok = root / "token.json"
            cs.write_text(
                json.dumps(
                    {
                        "installed": {
                            "client_id": "cid",
                            "client_secret": "csec",
                            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                            "token_uri": "https://oauth2.googleapis.com/token",
                        }
                    }
                ),
                encoding="utf-8",
            )
            tok.write_text(
                json.dumps(
                    {
                        "access_token": "expired-token",
                        "refresh_token": "ref-123",
                        "expires_at": 1,
                        "token_uri": "https://oauth2.googleapis.com/token",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(
                yt,
                "_http_json",
                return_value=(200, {}, {"access_token": "fresh-token", "expires_in": 3600}),
            ) as mocked:
                access = yt.get_valid_access_token(cs, tok)
                self.assertEqual(access, "fresh-token")
                mocked.assert_called_once()
            saved = json.loads(tok.read_text(encoding="utf-8"))
            self.assertEqual(saved["access_token"], "fresh-token")
            self.assertEqual(saved["refresh_token"], "ref-123")
            self.assertGreater(saved["expires_at"], 1000)

    def test_embed_youtube_in_notion_inserts_after_summary_and_dedupes(self) -> None:
        initial_blocks = [
            {"id": "h1", "type": "heading_2", "heading_2": {"rich_text": [{"plain_text": "Today in 90 seconds"}]}},
            {"id": "b1", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": [{"plain_text": "Point 1"}]}},
            {"id": "b2", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": [{"plain_text": "Point 2"}]}},
            {"id": "h2", "type": "heading_2", "heading_2": {"rich_text": [{"plain_text": "Tech & AI"}]}},
        ]
        after_blocks = list(initial_blocks)
        after_blocks.insert(
            3,
            {"id": "hv", "type": "heading_2", "heading_2": {"rich_text": [{"plain_text": "Video walkthrough"}]}},
        )
        after_blocks.insert(
            4,
            {
                "id": "vid1",
                "type": "video",
                "video": {"type": "external", "external": {"url": "https://www.youtube.com/watch?v=abc123"}},
            },
        )

        patch_calls: list[dict] = []

        def fake_req(token: str, method: str, path: str, body: dict | None = None) -> dict:
            if method == "GET":
                return {"results": after_blocks if patch_calls else initial_blocks, "has_more": False}
            if method == "PATCH":
                patch_calls.append({"path": path, "body": body})
                return {"results": []}
            raise AssertionError(method)

        with mock.patch.object(yt, "_load_notion_token", return_value="fake-tok"), mock.patch.object(
            yt, "_notion_request", side_effect=fake_req
        ):
            res = yt.embed_youtube_in_notion(
                notion_page_id="page-1",
                youtube_url="https://www.youtube.com/watch?v=abc123",
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["already_present"])
            self.assertEqual(res["inserted_after"], "b2")
            self.assertEqual(res["video_block_id"], "vid1")
            self.assertEqual(len(patch_calls), 1)
            self.assertEqual(patch_calls[0]["body"]["after"], "b2")

            # Second call should be a no-op duplicate guard
            res2 = yt.embed_youtube_in_notion(
                notion_page_id="page-1",
                youtube_url="https://www.youtube.com/watch?v=abc123",
            )
            self.assertTrue(res2["already_present"])
            self.assertEqual(len(patch_calls), 1)


if __name__ == "__main__":
    unittest.main()
