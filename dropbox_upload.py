"""
Saves a copy of each sermon transcript to Dropbox.

Two files per sermon: a plain text transcript for reading, and the timed
caption file (.vtt). Needs three secrets: DROPBOX_APP_KEY,
DROPBOX_APP_SECRET and DROPBOX_REFRESH_TOKEN (see DROPBOX_SETUP.md).

Check the connection without processing a sermon:
    python dropbox_upload.py
"""

import json
import os
import re
import sys
from datetime import date

import requests

SECRET_NAMES = ("DROPBOX_APP_KEY", "DROPBOX_APP_SECRET", "DROPBOX_REFRESH_TOKEN")


def is_configured() -> bool:
    return all(os.environ.get(name) for name in SECRET_NAMES)


def _access_token() -> str:
    """Swaps the long-lived refresh token for a short-lived access token."""
    resp = requests.post(
        "https://api.dropboxapi.com/oauth2/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": os.environ["DROPBOX_REFRESH_TOKEN"].strip(),
            "client_id": os.environ["DROPBOX_APP_KEY"].strip(),
            "client_secret": os.environ["DROPBOX_APP_SECRET"].strip(),
        },
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"Dropbox sign-in failed ({resp.status_code}): {resp.text[:300]}")
    return resp.json()["access_token"]


def _path_root_header(token: str) -> dict:
    """On Dropbox team accounts, shared team folders sit above the member's
    own folder. This points the upload at the top level so they can be
    reached. On a personal account it changes nothing."""
    resp = requests.post(
        "https://api.dropboxapi.com/2/users/get_current_account",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    if not resp.ok:
        print(f"Warning: couldn't check the Dropbox account type ({resp.status_code}).")
        return {}
    root = resp.json()["root_info"]["root_namespace_id"]
    return {"Dropbox-API-Path-Root": json.dumps({".tag": "root", "root": root})}


def upload_files(files: dict, year: str) -> None:
    """files is {file name: text}. An existing file with the same name is
    replaced, so re-running a sermon never makes duplicates.

    "{year}" in DROPBOX_FOLDER is replaced with the sermon's year."""
    token = _access_token()
    folder = os.environ.get("DROPBOX_FOLDER", "").strip().strip("/").replace("{year}", year)
    path_root = _path_root_header(token) if folder else {}
    for name, text in files.items():
        path = f"/{folder}/{name}" if folder else f"/{name}"
        resp = requests.post(
            "https://content.dropboxapi.com/2/files/upload",
            headers={
                **path_root,
                "Authorization": f"Bearer {token}",
                "Dropbox-API-Arg": json.dumps({"path": path, "mode": "overwrite", "mute": True}),
                "Content-Type": "application/octet-stream",
            },
            data=text.encode("utf-8"),
            timeout=120,
        )
        if not resp.ok:
            raise RuntimeError(f"Dropbox upload of {name} failed ({resp.status_code}): {resp.text[:300]}")
        print(f"Saved to Dropbox: {path}")


def readable_transcript(transcript: str, title: str, speaker: str, sermon_date: str) -> str:
    """Adds a heading and breaks the one long Whisper line into paragraphs."""
    sentences = re.split(r"(?<=[.?!])\s+", transcript.strip())
    paragraphs = [" ".join(sentences[i:i + 5]) for i in range(0, len(sentences), 5)]
    return f"{title}\n{speaker}\n{sermon_date}\n\n" + "\n\n".join(paragraphs) + "\n"


if __name__ == "__main__":
    if not is_configured():
        sys.exit("Missing Dropbox secrets: " + ", ".join(n for n in SECRET_NAMES if not os.environ.get(n)))
    upload_files({"dropbox-connection-test.txt": "Dropbox is connected. You can delete this file.\n"},
                 str(date.today().year))
