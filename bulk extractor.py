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


# Paste the OAuth client ID for your Google Cloud Desktop app here.
# This is not a client secret.
CLIENT_ID = "506499428548-upi0af6ifhpci65g70u8vp3po7f8g63o.apps.googleusercontent.com"

FOLDER_LINK = "PASTE_YOUR_FOLDER_LINK_HERE"
OUTPUT_FOLDER = "docx_export"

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
        OAuthCallbackHandler.result = {
            key: values[0]
            for key, values in parse_qs(urlparse(self.path).query).items()
            if values
        }

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()

        if "error" in OAuthCallbackHandler.result:
            message = "Google authorization was cancelled or failed."
        else:
            message = "Folder selected. You can close this browser tab."

        self.wfile.write(
            f"<html><body>{message}</body></html>".encode("utf-8")
        )

    def log_message(self, *_):
        # Suppress HTTP server logging in the console.
        pass


def base64url_no_padding(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def pick_folder_and_get_token():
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
        "scope": "https://www.googleapis.com/auth/drive.file",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "prompt": "consent",
        "trigger_onepick": "true",
        "allow_folder_selection": "true",
        "mimetypes": FOLDER_MIME,
    }
    auth_url = (
        "https://accounts.google.com/o/oauth2/v2/auth?"
        + urlencode(params)
    )

    OAuthCallbackHandler.result = {}
    server = HTTPServer((CALLBACK_HOST, CALLBACK_PORT), OAuthCallbackHandler)
    server.timeout = 300

    print("Opening Google sign-in and folder picker in your browser...")
    webbrowser.open(auth_url)

    try:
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
    picked_ids = result.get("picked_file_ids", "")
    if not auth_code:
        raise RuntimeError("Google did not return an authorization code.")
    if not picked_ids:
        raise RuntimeError("No folder was selected.")

    folder_id = picked_ids.split(",")[0]

    token_response = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": CLIENT_ID,
            "code": auth_code,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
        timeout=30,
    )
    token_response.raise_for_status()

    access_token = token_response.json().get("access_token")
    if not access_token:
        raise RuntimeError("Google did not return an access token.")

    return folder_id, access_token


def api_request(method, url, access_token, **kwargs):
    headers = kwargs.pop("headers", {})
    headers["Authorization"] = f"Bearer {access_token}"

    for attempt in range(RETRIES):
        response = requests.request(
            method,
            url,
            headers=headers,
            timeout=60,
            **kwargs,
        )

        if response.status_code not in (429, 500, 502, 503, 504):
            response.raise_for_status()
            return response

        if attempt == RETRIES - 1:
            response.raise_for_status()

        time.sleep(2 ** attempt)

    raise RuntimeError("Request failed after retries.")


def get_metadata(file_id, access_token):
    response = api_request(
        "GET",
        f"https://www.googleapis.com/drive/v3/files/{file_id}",
        access_token,
        params={"fields": "id,name,mimeType"},
    )
    return response.json()


def list_children(folder_id, access_token):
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
            access_token,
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


def export_doc(file_id, target, access_token):
    response = api_request(
        "GET",
        f"https://www.googleapis.com/drive/v3/files/{file_id}/export",
        access_token,
        params={"mimeType": DOCX_MIME},
    )

    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as output:
        output.write(response.content)


def export_folder(folder_id, access_token, output_root):
    used_paths = set()
    exported = 0
    failed = []

    def walk(current_folder_id, relative_folder=""):
        nonlocal exported

        for item in list_children(current_folder_id, access_token):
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
                    export_doc(file_id, target, access_token)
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
                        export_doc(target_id, target, access_token)
                        exported += 1
                        print(f"[exported] {relative_path}")
                    except Exception as err:
                        failed.append(relative_path)
                        print(f"[failed] {relative_path} - {err}")

    walk(folder_id)
    return exported, failed


def main():
    parser = argparse.ArgumentParser(
        description="Choose a Drive folder and export its Google Docs as DOCX."
    )
    parser.add_argument(
        "--out",
        default=OUTPUT_FOLDER,
        help="Output directory (default: docx_export)",
    )
    args = parser.parse_args()

    if CLIENT_ID == "PASTE_YOUR_DESKTOP_APP_CLIENT_ID_HERE":
        sys.exit("Set CLIENT_ID near the top of the script.")

    try:
        folder_id, access_token = pick_folder_and_get_token()
        folder = get_metadata(folder_id, access_token)

        if folder.get("mimeType") != FOLDER_MIME:
            sys.exit("The selected item is not a folder.")

        print(
            f"Exporting Docs from '{folder.get('name', 'selected folder')}' "
            f"to {os.path.abspath(args.out)}"
        )

        exported, failed = export_folder(
            folder_id, access_token, args.out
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
