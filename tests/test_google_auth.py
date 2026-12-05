"""Google OAuth helper, with google-auth and the consent flow faked (no network, no browser)."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from google.auth.exceptions import RefreshError

from src.integrations import google_auth


def fake_credentials(valid: bool, expired: bool = False, refresh_token: str | None = "refresh") -> MagicMock:
    creds = MagicMock(valid=valid, expired=expired, refresh_token=refresh_token)
    creds.to_json.return_value = '{"token": "new"}'

    def refresh(_request):  # like google-auth: a successful refresh makes the credentials valid
        creds.valid, creds.expired = True, False

    creds.refresh.side_effect = refresh
    return creds


class GetGoogleCredentialsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.token_path = Path(tmp.name) / "token.json"
        self.token_path.write_text('{"token": "old"}')

        self.consent_creds = fake_credentials(valid=True)
        self.flow = MagicMock()
        self.flow.run_local_server.return_value = self.consent_creds
        for target, value in [
            ("TOKEN_FILE", str(self.token_path)),
            ("InstalledAppFlow", MagicMock(from_client_secrets_file=MagicMock(return_value=self.flow))),
        ]:
            patcher = patch.object(google_auth, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def stored(self, creds: MagicMock):
        return patch.object(google_auth.Credentials, "from_authorized_user_file", return_value=creds)

    def test_valid_token_is_reused_without_consent(self):
        creds = fake_credentials(valid=True)
        with self.stored(creds):
            self.assertIs(google_auth.get_google_credentials(), creds)
        self.flow.run_local_server.assert_not_called()
        self.assertEqual(self.token_path.read_text(), '{"token": "old"}')

    def test_expired_token_is_refreshed_and_saved(self):
        creds = fake_credentials(valid=False, expired=True)
        with self.stored(creds):
            self.assertIs(google_auth.get_google_credentials(), creds)
        creds.refresh.assert_called_once()
        self.flow.run_local_server.assert_not_called()
        self.assertEqual(self.token_path.read_text(), '{"token": "new"}')

    def test_regression_rejected_refresh_token_falls_back_to_consent(self):
        """Regression: a revoked/expired refresh token raised RefreshError ('invalid_grant')
        and every calendar/email call failed until token.json was deleted by hand."""
        creds = fake_credentials(valid=False, expired=True)
        creds.refresh.side_effect = RefreshError("invalid_grant: Bad Request")
        with self.stored(creds):
            self.assertIs(google_auth.get_google_credentials(), self.consent_creds)
        self.flow.run_local_server.assert_called_once()
        self.assertEqual(self.token_path.read_text(), '{"token": "new"}')

    def test_missing_token_runs_consent(self):
        self.token_path.unlink()
        self.assertIs(google_auth.get_google_credentials(), self.consent_creds)
        self.assertTrue(self.token_path.exists())


if __name__ == "__main__":
    unittest.main()
