import argparse
import base64
import hashlib
import os
import re
import secrets
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from dotenv import load_dotenv

# Settings come from the .env file next to this script (see .env.example).
load_dotenv()
CLIENT_ID = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
FOLDER_LINK = os.environ.get("DRIVE_FOLDER_LINK", "").strip()
OUTPUT_FOLDER = "docx_export"

# Read-only access to Drive. The narrower drive.file permission can't see the
# files inside a folder, so it would always export 0 docs.
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
TOKEN_URL = "https://oauth2.googleapis.com/token"

CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORT = 8765
CALLBACK_PATH = "/"

FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
DOCX_MIME = (
    "application/vnd.openxmlformats-officedocument."
    "wordprocessingml.document"
)

RETRIES = 5


class OAuthCallbackHandler(BaseHTTPRequestHandler):
    result = {}

    def do_GET(self):
        result = {
            key: values[0]
            for key, values in parse_qs(urlparse(self.path).query).items()
        }
        if "code" not in result and "error" not in result:
            # Not Google's reply (browsers also ask for /favicon.ico): ignore it.
            self.send_error(404)
            return
        OAuthCallbackHandler.result = result

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()

        if "error" in OAuthCallbackHandler.result:
            message = "Google authorization was cancelled or failed."
        else:
            message = "Signed in. You can close this browser tab."

        self.wfile.write(
            f"<html><body>{message}</body></html>".encode("utf-8")
        )

    def log_message(self, *_):
        # Suppress HTTP server logging in the console.
        pass


def base64url_no_padding(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def folder_id_from(text):
    match = re.search(r"/folders/([\w-]+)", text) or re.search(
        r"[?&]id=([\w-]+)", text
    )
    return match.group(1) if match else text.strip()


def request_token(data):
    response = requests.post(
        TOKEN_URL,
        data={
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            **data,
        },
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def sign_in():
    redirect_uri = (
        f"http://{CALLBACK_HOST}:{CALLBACK_PORT}{CALLBACK_PATH}"
    )
    state = secrets.token_urlsafe(32)

    # PKCE: the verifier stays in this program; only its hash goes to Google.
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = base64url_no_padding(
        hashlib.sha256(code_verifier.encode("ascii")).digest()
    )

    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
    }
    auth_url = (
        "https://accounts.google.com/o/oauth2/v2/auth?"
        + urlencode(params)
    )

    OAuthCallbackHandler.result = {}
    server = HTTPServer((CALLBACK_HOST, CALLBACK_PORT), OAuthCallbackHandler)
    server.timeout = 5
    deadline = time.monotonic() + 300

    print("Opening Google sign-in in your browser...")
    print(f"If it doesn't open, go to:\n{auth_url}\n")
    webbrowser.open(auth_url)

    try:
        while not OAuthCallbackHandler.result and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    result = OAuthCallbackHandler.result
    if not result:
        raise RuntimeError(
            "No response received from Google. The sign-in may have timed out."
        )
    if "error" in result:
        raise RuntimeError(f"Google authorization failed: {result['error']}")
    if result.get("state") != state:
        raise RuntimeError("OAuth state did not match; stopping for safety.")

    auth_code = result.get("code")
    if not auth_code:
        raise RuntimeError("Google did not return an authorization code.")

    return request_token({
        "code": auth_code,
        "code_verifier": code_verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    })


def is_temporary(response):
    if response.status_code == 403:
        return "ratelimitexceeded" in response.text.lower()
    return response.status_code in (429, 500, 502, 503, 504)


def api_request(method, url, token, **kwargs):
    refreshed = False
    attempt = 0

    while True:
        attempt += 1
        try:
            response = requests.request(
                method,
                url,
                headers={"Authorization": f"Bearer {token['access_token']}"},
                timeout=60,
                **kwargs,
            )
        except (requests.ConnectionError, requests.Timeout):
            if attempt >= RETRIES:
                raise
        else:
            # Access tokens last about an hour, so long exports need a new one.
            if (
                response.status_code == 401
                and not refreshed
                and token.get("refresh_token")
            ):
                token.update(request_token({
                    "grant_type": "refresh_token",
                    "refresh_token": token["refresh_token"],
                }))
                refreshed = True
                continue

            if not is_temporary(response) or attempt >= RETRIES:
                response.raise_for_status()
                return response

        time.sleep(2 ** (attempt - 1))


def get_metadata(file_id, token, fields="id,name,mimeType"):
    response = api_request(
        "GET",
        f"https://www.googleapis.com/drive/v3/files/{file_id}",
        token,
        params={"fields": fields, "supportsAllDrives": "true"},
    )
    return response.json()


def list_children(folder_id, token):
    query = (
        f"'{folder_id}' in parents and trashed = false and "
        f"(mimeType = '{FOLDER_MIME}' or "
        f"mimeType = '{GOOGLE_DOC_MIME}' or "
        f"mimeType = '{SHORTCUT_MIME}')"
    )

    files = []
    page_token = None

    while True:
        params = {
            "q": query,
            "pageSize": 1000,
            "fields": (
                "nextPageToken,files(id,name,mimeType,shortcutDetails)"
            ),
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token

        response = api_request(
            "GET",
            "https://www.googleapis.com/drive/v3/files",
            token,
            params=params,
        ).json()

        files.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            return files


def safe_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name[:120].strip(" .") or "untitled"


def make_unique_path(folder, name, extension, file_id, used):
    path = os.path.join(folder, f"{name}{extension}")
    if path.lower() in used:
        path = os.path.join(folder, f"{name} ({file_id}){extension}")
    used.add(path.lower())
    return path


def export_doc(file_id, target, token):
    try:
        response = api_request(
            "GET",
            f"https://www.googleapis.com/drive/v3/files/{file_id}/export",
            token,
            params={"mimeType": DOCX_MIME},
        )
    except requests.HTTPError as err:
        if "exportSizeLimitExceeded" not in err.response.text:
            raise
        # The export API stops at 10 MB; the doc's own export link doesn't.
        links = get_metadata(file_id, token, "exportLinks")
        response = api_request(
            "GET", links["exportLinks"][DOCX_MIME], token
        )

    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as output:
        output.write(response.content)


def export_folder(folder_id, token, output_root):
    used_paths = set()
    exported = 0
    failed = []

    def walk(current_folder_id, relative_folder=""):
        nonlocal exported

        for item in list_children(current_folder_id, token):
            name = safe_name(item.get("name", "untitled"))
            mime = item.get("mimeType")
            file_id = item["id"]

            if mime == FOLDER_MIME:
                child_folder = make_unique_path(
                    relative_folder, name, "", file_id, used_paths
                )
                walk(file_id, child_folder)

            elif mime == GOOGLE_DOC_MIME:
                relative_path = make_unique_path(
                    relative_folder, name, ".docx", file_id, used_paths
                )
                target = os.path.join(output_root, relative_path)
                try:
                    export_doc(file_id, target, token)
                    exported += 1
                    print(f"[exported] {relative_path}")
                except Exception as err:
                    failed.append(relative_path)
                    print(f"[failed] {relative_path} - {err}")

            elif mime == SHORTCUT_MIME:
                details = item.get("shortcutDetails", {})
                if details.get("targetMimeType") == GOOGLE_DOC_MIME:
                    target_id = details.get("targetId")
                    if not target_id:
                        continue

                    relative_path = make_unique_path(
                        relative_folder, name, ".docx", file_id, used_paths
                    )
                    target = os.path.join(output_root, relative_path)
                    try:
                        export_doc(target_id, target, token)
                        exported += 1
                        print(f"[exported] {relative_path}")
                    except Exception as err:
                        failed.append(relative_path)
                        print(f"[failed] {relative_path} - {err}")

    walk(folder_id)
    return exported, failed


def main():
    parser = argparse.ArgumentParser(
        description="Export the Google Docs in a Drive folder as DOCX."
    )
    parser.add_argument(
        "--out",
        default=OUTPUT_FOLDER,
        help="Output directory (default: docx_export)",
    )
    args = parser.parse_args()

    settings = {
        "GOOGLE_OAUTH_CLIENT_ID": CLIENT_ID,
        "GOOGLE_OAUTH_CLIENT_SECRET": CLIENT_SECRET,
        "DRIVE_FOLDER_LINK": FOLDER_LINK,
    }
    missing = [name for name, value in settings.items() if not value]
    if missing:
        sys.exit("Fill these in in your .env file first: " + ", ".join(missing))

    try:
        folder_id = folder_id_from(FOLDER_LINK)
        token = sign_in()
        folder = get_metadata(folder_id, token)

        if folder.get("mimeType") != FOLDER_MIME:
            sys.exit("FOLDER_LINK does not point to a folder.")

        print(
            f"Exporting Docs from '{folder.get('name', 'selected folder')}' "
            f"to {os.path.abspath(args.out)}"
        )

        exported, failed = export_folder(
            folder_id, token, args.out
        )
        print(f"\nDone: {exported} exported, {len(failed)} failed.")

        for path in failed:
            print(f"  failed: {path}")

        sys.exit(1 if failed else 0)

    except requests.HTTPError as err:
        response = err.response
        message = response.text if response is not None else str(err)
        sys.exit(f"Google API request failed: {message}")
    except Exception as err:
        sys.exit(f"Error: {err}")


if __name__ == "__main__":
    main()
