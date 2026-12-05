"""Google OAuth helper shared by the Calendar and Gmail MCP servers."""

import os

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from src.config import CREDENTIALS_FILE, GOOGLE_SCOPES, TOKEN_FILE


def get_google_credentials() -> Credentials:
    """
    Return valid Google credentials.

    Reuses the cached token, refreshes it if expired, and otherwise runs the
    browser-based OAuth consent flow and caches the new token.
    """
    creds = None

    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, GOOGLE_SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, GOOGLE_SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())

    return creds
