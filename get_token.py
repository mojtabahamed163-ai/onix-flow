"""One-time Google OAuth console flow for obtaining GOOGLE_REFRESH_TOKEN.

Usage:
  python get_token.py --credentials /path/to/credentials.json

The script prints an authorization URL. Open it in a browser, grant access,
then paste the complete redirect URL (or the authorization code) back here.
"""
import argparse
import json
import os
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--credentials", default="credentials.json")
    args = parser.parse_args()
    path = Path(args.credentials)
    if not path.exists():
        raise SystemExit(f"Credentials file not found: {path}")

    data = json.loads(path.read_text())
    client = data.get("installed") or data.get("web")
    if not client:
        raise SystemExit("credentials.json must contain an installed or web client")
    print("Client ID:", client["client_id"])
    print("\nIMPORTANT: Add http://localhost to the OAuth client's authorized redirect URIs if Google asks for it.")

    flow = InstalledAppFlow.from_client_secrets_file(str(path), SCOPES)
    flow.redirect_uri = "http://localhost"
    auth_url, _ = flow.authorization_url(access_type="offline", prompt="consent", include_granted_scopes="true")
    print("\nOpen this URL in your phone or computer browser:\n")
    print(auth_url)
    print("\nAfter approval, the browser may show a localhost connection error.")
    print("Copy the COMPLETE address-bar URL and paste it below (or paste only the code if shown).")
    pasted = input("\nRedirect URL / code: ").strip()
    if pasted.startswith("http"):
        from urllib.parse import parse_qs, urlparse
        parsed = parse_qs(urlparse(pasted).query)
        if "error" in parsed:
            raise SystemExit("Google returned an error: " + parsed["error"][0])
        pasted = parsed.get("code", [""])[0]
    if not pasted:
        raise SystemExit("No authorization code was provided")
    flow.fetch_token(code=pasted)
    print("\nGOOGLE_REFRESH_TOKEN=" + flow.credentials.refresh_token)
    print("\nSave it securely as a Render environment variable. Do not commit it to Git.")


if __name__ == "__main__":
    main()
