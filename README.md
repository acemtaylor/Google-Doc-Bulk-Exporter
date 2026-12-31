# Drive to DOCX

Exports every Google Doc in a Google Drive folder, including its subfolders, as Word (`.docx`) files. The subfolder layout is kept.

The script asks for read-only access, so it can't change or delete anything in your Drive.

## Requirements

- Python 3.8 or later
- A Google account
- Your own Google OAuth client (free, set up below)

## Setup

### 1. Install

Download or clone this repository, open a terminal in its folder and run:

```
pip install -r requirements.txt
```

### 2. Create a Google OAuth client

1. In [Google Cloud Console](https://console.cloud.google.com), create a project.
2. Enable the **Google Drive API** for that project.
3. Set up the OAuth consent screen. If its audience is **External** and it is in testing, add your own email address as a test user.
4. Create an OAuth client with the application type **Desktop app**.
5. Copy the client ID and client secret.

### 3. Add your settings

Copy `.env.example` to a new file named `.env`:

```
# Mac or Linux
cp .env.example .env

# Windows PowerShell
Copy-Item .env.example .env
```

Then fill in `.env`:

| Setting | Value |
|---|---|
| `GOOGLE_OAUTH_CLIENT_ID` | The client ID from step 2 |
| `GOOGLE_OAUTH_CLIENT_SECRET` | The client secret from step 2 |
| `DRIVE_FOLDER_LINK` | The link to your Drive folder, copied from the browser |

`.env` holds your private settings. Git ignores it, so don't force it into a commit or share it.

## Use

```
python drive_to_docx.py
```

Your browser opens so you can sign in to Google. The files are saved in `docx_export`. To save them somewhere else:

```
python drive_to_docx.py --out my_folder
```

Running it again overwrites files with the same names.

## What gets exported

- Google Docs, and shortcuts that point to Google Docs.
- Sheets, Slides, PDFs, uploaded Word files and all other file types are ignored.
- Shortcuts to folders are not followed.
- If two items in a folder have the same name, the second gets its Drive ID added to its name.

## Troubleshooting

| Problem | What to try |
|---|---|
| "Fill these in in your .env file first" | Check that `.env` is next to the script and has a value for each setting listed |
| "Access blocked" or `access_denied` when signing in | Add your email address as a test user on the OAuth consent screen |
| `redirect_uri_mismatch` | Create a new OAuth client with the type **Desktop app** |
| `invalid_client` | Check the client ID and secret in `.env` |
| "Address already in use" | Close whatever is using port 8765, or change `CALLBACK_PORT` in the script |
| "File not found" | Check the folder link, and that you signed in with an account that can open the folder |
