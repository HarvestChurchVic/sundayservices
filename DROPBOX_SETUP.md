# Saving transcripts to Dropbox

After each sermon is transcribed, two files are saved to Dropbox:

- `YYYY-MM-DD-title.txt`: plain text transcript
- `YYYY-MM-DD-title.vtt`: timed caption file

The copy at hrvstpdcst.com/transcripts/ is kept too, because the podcast feed links to it.

## One-off setup

1. Go to https://www.dropbox.com/developers/apps, signed in to the church Dropbox, and click **Create app**.
2. Choose **Scoped access**, then **Full Dropbox** (needed to save into an existing folder),
   and name it `Harvest Sermon Transcripts` (pick a slightly different name if that one is taken).
3. On the **Permissions** tab, tick **files.content.write** (and **account_info.read** if it isn't already) and click **Submit**. Do this before step 5.
4. On the **Settings** tab, note the **App key** and **App secret**.
5. Open `get-dropbox-token.html` (kept outside this repository) and follow it to get the refresh token.
6. In GitHub, go to Settings > Secrets and variables > Actions and add:
   `DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET`, `DROPBOX_REFRESH_TOKEN`.
7. On the same GitHub page, open the **Variables** tab and add `DROPBOX_FOLDER`: the folder's
   path inside Dropbox (not the full path on your computer), for example
   `Andrew Cartledge – Sermon Library/01 – {year} Sermons`. `{year}` becomes the sermon's year.
   Copy folder names exactly: the dash in these is longer than a hyphen.
8. In GitHub, go to Actions > **Check Dropbox** > **Run workflow**. A test file should appear in
   that folder. If it doesn't, check the spelling: Dropbox creates a new folder for a path it can't find.

Until the secrets are added, sermons process as before and nothing is saved to Dropbox.
If saving ever fails, the sermon still publishes and a warning email is sent.
