import argparse
import os
import re
import sys
import time

from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.files import ApiRequestError


FOLDER_LINK = "PASTE_YOUR_FOLDER_LINK_HERE"

FOLDER = "application/vnd.google-apps.folder"
SHORTCUT = "application/vnd.google-apps.shortcut"
GDOC = "application/vnd.google-apps.document"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
RETRIES = 5


def with_retry(call):
    for attempt in range(RETRIES):
        try:
            return call()
        except ApiRequestError as err:
            code = err.error.get("code")
            reason = (err.GetField("reason") or "").lower()

            busy = code in (429, 500, 502, 503, 504) or (
                code == 403 and "ratelimit" in reason
            )
            if not busy or attempt == RETRIES - 1:
                raise

            time.sleep(2 ** attempt)


def safe_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name[:120].strip(" .") or "untitled"


def folder_id_from(text):
    match = re.search(r"/folders/([\w-]+)", text)
    if not match:
        match = re.search(r"[?&]id=([\w-]+)", text)
    return match.group(1) if match else text.strip()


class Exporter:
    def __init__(self, drive, out):
        self.drive = drive
        self.out = out
        self.used = set()

    def children(self, folder_id):
        """List subfolders, Google Docs, and shortcuts directly in a folder."""
        query = {
            "q": (
                f"'{folder_id}' in parents and trashed = false and "
                f"(mimeType = '{FOLDER}' or mimeType = '{GDOC}' "
                f"or mimeType = '{SHORTCUT}')"
            ),
            "orderBy": "folder,title",
        }
        return with_retry(lambda: self.drive.ListFile(query).GetList())

    def docs(self, folder_id, path=""):
        """Yield (document ID, relative save path) for the folder tree."""
        for item in self.children(folder_id):
            name = safe_name(item["title"])
            mime = item["mimeType"]

            if mime == FOLDER:
                relative_folder = self.unique(path, name, "", item["id"])
                yield from self.docs(item["id"], relative_folder)

            elif mime == GDOC:
                relative_path = self.unique(path, name, ".docx", item["id"])
                yield item["id"], relative_path

            elif mime == SHORTCUT:
                details = item.get("shortcutDetails", {})
                if details.get("targetMimeType") == GDOC:
                    relative_path = self.unique(path, name, ".docx", item["id"])
                    yield details["targetId"], relative_path

    def unique(self, folder, name, ext, file_id):
        """Avoid collisions when Drive contains duplicate names."""
        path = os.path.join(folder, f"{name}{ext}")
        if path.lower() in self.used:
            path = os.path.join(folder, f"{name} ({file_id}){ext}")

        self.used.add(path.lower())
        return path

    def export_to(self, file_id, target):
        """Export one Google Doc to a DOCX file."""
        doc = self.drive.CreateFile({"id": file_id})
        with_retry(doc.FetchMetadata)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with_retry(lambda: doc.GetContentFile(target, mimetype=DOCX))

    def run(self, folder_id):
        exported = 0
        failed = []

        for file_id, relative_path in self.docs(folder_id):
            target = os.path.join(self.out, relative_path)
            try:
                self.export_to(file_id, target)
                exported += 1
                print(f"[exported] {relative_path}")
            except Exception as err:
                failed.append(relative_path)
                print(f"[failed] {relative_path} - {err}")

        return exported, failed


def main():
    parser = argparse.ArgumentParser(
        description="Export a Drive folder's Google Docs as .docx"
    )
    parser.add_argument(
        "folder",
        nargs="?",
        default=FOLDER_LINK,
        help="Drive folder link or ID (default: FOLDER_LINK in this script)",
    )
    parser.add_argument("--out", default="docx_export")
    args = parser.parse_args()

    if args.folder == "PASTE_YOUR_FOLDER_LINK_HERE":
        sys.exit(
            "Provide a Drive folder link or ID, either as an argument "
            "or by setting FOLDER_LINK in the script."
        )

    # Authenticate through the local browser sign-in flow.
    gauth = GoogleAuth()
    gauth.LocalWebserverAuth()
    drive = GoogleDrive(gauth)

    folder = drive.CreateFile({"id": folder_id_from(args.folder)})

    try:
        with_retry(folder.FetchMetadata)
    except ApiRequestError as err:
        sys.exit(f"Can't open that folder: {err}")

    if folder["mimeType"] != FOLDER:
        sys.exit(f"'{folder['title']}' is a file, not a folder.")

    print(
        f"Exporting Google Docs in '{folder['title']}' "
        f"to {os.path.abspath(args.out)}"
    )

    exported, failed = Exporter(drive, args.out).run(folder["id"])
    print(f"\nDone: {exported} exported, {len(failed)} failed.")

    for relative_path in failed:
        print(f"  failed: {relative_path}")

    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
