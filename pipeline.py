#!/usr/bin/env python3
"""
Harvest Church sermon repurposing pipeline.

Takes the URL of a finished, edited YouTube clip (intro/outro already added
by hand) and does everything from there automatically:

  1. Download the MP4
  2. Extract MP3 audio
  3. Transcribe with Whisper (replaces manual tactiq.io step), also saving
     a time-coded caption file (WebVTT) for podcast apps
  4. Generate a YouTube blurb with the Claude API (replaces manual copy/paste
     into Claude chat)
  5. Upload MP4 + MP3 to Cloudflare R2
  6. Add a new <item> to the podcast RSS feed, linking the caption file
     with a <podcast:transcript> tag, and re-upload it
  7. Create the Planning Center Publishing episode
  8. Queue the episode in pending_social.json. social_publisher.py (run
     every 10 minutes by the "Publish Social" workflow) then waits for it
     to appear on Spotify, posts to Facebook and Instagram, and emails you
     the blurb and every link

Usage:
    python pipeline.py "https://youtu.be/XXXXXXXXX" \
        --title "The Reality of Grace" \
        --speaker "Andrew Cartledge" \
        --sermon-date 2026-07-19

Requires config.env in the same folder (copy config.example.env and fill it in).
"""

import argparse
import mimetypes
import os
import random
import re
import smtplib
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import boto3
from botocore.client import Config as BotoConfig
from dotenv import load_dotenv
from feedgen.feed import FeedGenerator

import dropbox_upload

WORKDIR = Path(__file__).parent
DOWNLOADS = WORKDIR / "downloads"
FEED_STATE_FILE = WORKDIR / "feed_items.json"  # local record of published episodes
RUN_HISTORY_FILE = WORKDIR / "run_history.json"  # record of every run attempt, for the status page

load_dotenv(WORKDIR / "config.env")


def env(key, required=True, default=None):
    val = os.environ.get(key, default)
    if required and not val:
        sys.exit(f"Missing required config value: {key} (check config.env)")
    return val


# ---------------------------------------------------------------------------
# Step 1-2: download video, extract audio
# ---------------------------------------------------------------------------

def download_and_extract(youtube_url: str, slug: str, source_key: str = None) -> Path:
    """Gets the MP4 either from a manually-uploaded R2 object (source_key) or,
    if not provided, by downloading it from YouTube with yt-dlp. Either way,
    extracts the audio to MP3, deletes the local MP4, and returns the MP3 path.

    An uploaded video (source_key) is left in R2: social_publisher.py
    uploads it to the Facebook Page and deletes it from R2 once Facebook
    has finished processing it. YouTube stays the permanent home for it."""
    DOWNLOADS.mkdir(exist_ok=True)
    mp4_path = DOWNLOADS / f"{slug}.mp4"
    mp3_path = DOWNLOADS / f"{slug}.mp3"

    if source_key:
        print(f"Downloading raw video from R2 ({source_key}) instead of YouTube...")
        client = get_r2_client()
        client.download_file(env("R2_BUCKET_NAME"), source_key, str(mp4_path))
    else:
        print("Downloading MP4 from YouTube...")
        yt_dlp_cmd = ["yt-dlp", "-f", "mp4", "-o", str(mp4_path), "--remote-components", "ejs:github"]
        cookies_path = WORKDIR / "youtube_cookies.txt"
        if cookies_path.exists():
            yt_dlp_cmd += ["--cookies", str(cookies_path)]
        yt_dlp_cmd.append(youtube_url)
        subprocess.run(yt_dlp_cmd, check=True)

    print("Extracting MP3 audio...")
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(mp4_path),
            "-vn", "-acodec", "libmp3lame", "-q:a", "2",
            str(mp3_path),
        ],
        check=True,
        capture_output=True,
    )

    print("Deleting the local MP4...")
    mp4_path.unlink()

    return mp3_path


# ---------------------------------------------------------------------------
# Step 3: transcription (local Whisper — replaces tactiq.io)
# ---------------------------------------------------------------------------

def transcribe(mp3_path: Path, vtt_path: Path = None) -> str:
    """Returns the transcript as plain text. If vtt_path is given, also
    writes a time-coded caption file (WebVTT) there for podcast apps."""
    from faster_whisper import WhisperModel

    print("Transcribing (this can take a few minutes)...")
    model_size = env("WHISPER_MODEL_SIZE", default="small")
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(mp3_path), word_timestamps=vtt_path is not None)
    segments = list(segments)
    transcript = " ".join(segment.text.strip() for segment in segments)
    if vtt_path is not None:
        vtt_path.write_text(segments_to_vtt(segments), encoding="utf-8")
        print(f"Caption file written: {vtt_path.name}")
    return transcript


# Caption cues: short enough to read at a glance as the audio plays
CUE_MAX_WORDS = 12
CUE_MAX_SECONDS = 6.0


def _vtt_time(seconds: float) -> str:
    ms = int(round(max(seconds, 0) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def segments_to_vtt(segments) -> str:
    """Turns Whisper segments into WebVTT. Uses word timings when available
    to split long segments into short cues, ending a cue early at the end of
    a sentence."""
    cues = []   # (start, end, text)
    for seg in segments:
        words = [w for w in (getattr(seg, "words", None) or []) if w.word.strip()]
        if not words:
            if seg.text.strip():
                cues.append((seg.start, seg.end, seg.text.strip()))
            continue
        current = []
        for w in words:
            current.append(w)
            text = w.word.strip()
            if (len(current) >= CUE_MAX_WORDS
                    or current[-1].end - current[0].start >= CUE_MAX_SECONDS
                    or (text.endswith((".", "?", "!")) and len(current) >= 3)):
                cues.append((current[0].start, current[-1].end,
                             "".join(x.word for x in current).strip()))
                current = []
        if current:
            cues.append((current[0].start, current[-1].end,
                         "".join(x.word for x in current).strip()))

    lines = ["WEBVTT", ""]
    for i, (start, end, text) in enumerate(cues, 1):
        if end <= start:
            end = start + 0.5
        lines += [str(i), f"{_vtt_time(start)} --> {_vtt_time(end)}", text, ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Step 4: blurb generation via Claude API (replaces manual paste-into-chat)
# ---------------------------------------------------------------------------

# The blurb writer's instructions live in two plain-text files next to this
# script, so they can be edited without touching the code:
#   blurb_prompt.txt  - the weekly instructions. Words in {curly brackets}
#                       are filled in each week (see generate_blurb below).
#   harvest_style.md  - the Harvest Church style memory: the voice guide and
#                       exemplar descriptions, inserted where the prompt
#                       says {style_memory}.
BLURB_PROMPT_FILE = WORKDIR / "blurb_prompt.txt"
HARVEST_STYLE_FILE = WORKDIR / "harvest_style.md"

# Suggested (not required) opening and closing approaches, taken from the
# OPENINGS and ENDING STYLE sections of the Harvest style memory. One of each
# is offered per sermon, never the same as last time; the prompt tells the
# writer to ignore the suggestion if it doesn't suit the sermon.
OPENING_STYLES = [
    "a question",
    "a blunt statement",
    "a scene",
    "a story",
    "a biblical line",
    "an everyday observation",
    "a confession",
    "an unusual detail",
    "a paradox",
    "a tension",
    "a short sentence fragment",
    "something the preacher actually said",
]

CLOSING_STYLES = [
    "leave a question open",
    "return to the opening image",
    "repeat a memorable idea",
    "offer a quiet invitation",
    "name who the sermon may particularly speak to",
    "leave a challenge",
    "use a short statement",
    "point toward something unresolved",
]


def _pick_style(style_list, last_used):
    """Picks a random style, avoiding whichever one was used last time (if
    known), so two consecutive episodes can't accidentally get the same
    style even by chance."""
    pool = [s for s in style_list if s != last_used] or style_list
    return random.choice(pool)


def _recent_section(recent_episodes: list) -> str:
    """Opening and closing lines of the last 10 descriptions, so the writer
    can avoid echoing them."""
    if not recent_episodes:
        return "(No recent descriptions available.)"
    lines = []
    for ep in recent_episodes[-10:]:
        paras = [p.strip() for p in ep.get("blurb", "").strip().split("\n") if p.strip()]
        if paras:
            lines.append(f"- Opening: {paras[0]}")
            if len(paras) > 1:
                lines.append(f"  Closing: {paras[-1]}")
    return "\n".join(lines) or "(No recent descriptions available.)"


def generate_blurb(transcript: str, title: str, speaker: str, recent_episodes: list = None) -> dict:
    """Returns {"blurb": ..., "hashtags": ..., "full": ..., "opening_style": ...,
    "closing_style": ...}. "blurb" has no hashtags (podcast feed, Church
    Center, Facebook), "full" has them (YouTube). opening_style and
    closing_style record which suggestions were offered, so the next run
    offers different ones.

    recent_episodes: the episode log (most recent last)."""
    import anthropic

    print("Generating blurb via Claude API...")
    client = anthropic.Anthropic(api_key=env("ANTHROPIC_API_KEY"))

    last_ep = recent_episodes[-1] if recent_episodes else {}
    hook_style = _pick_style(OPENING_STYLES, last_ep.get("opening_style"))
    closing_style = _pick_style(CLOSING_STYLES, last_ep.get("closing_style"))

    # Plain replacement rather than str.format, so curly brackets inside the
    # style memory or transcript can never break the prompt.
    prompt = BLURB_PROMPT_FILE.read_text(encoding="utf-8")
    style_memory = HARVEST_STYLE_FILE.read_text(encoding="utf-8").strip()
    for key, value in {
        "{title}": title,
        "{speaker}": speaker,
        "{hook_style}": hook_style,
        "{closing_style}": closing_style,
        "{recent_section}": _recent_section(recent_episodes),
        "{style_memory}": style_memory,
    }.items():
        prompt = prompt.replace(key, value)
    prompt = prompt.replace("{transcript}", transcript)  # last, so nothing inside it gets replaced

    message = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=2000,
        messages=[{"role": "user", "content": prompt}],
    )
    # Read only the text blocks (some models put "thinking" blocks first)
    full_text = "".join(b.text for b in message.content if getattr(b, "type", "") == "text").strip()

    marker = "===HASHTAGS==="
    if marker in full_text:
        blurb_text, hashtags_text = full_text.split(marker, 1)
        blurb_text = blurb_text.strip()
        hashtags_text = hashtags_text.strip()
        full_clean = f"{blurb_text}\n\n{hashtags_text}"
    else:
        # Fallback if the model ever omits the marker: use the whole thing
        # as the blurb and leave hashtags empty rather than guessing.
        blurb_text = full_text
        hashtags_text = ""
        full_clean = full_text

    return {
        "blurb": blurb_text,
        "hashtags": hashtags_text,
        "full": full_clean,
        "opening_style": hook_style,
        "closing_style": closing_style,
    }


# ---------------------------------------------------------------------------
# Step 5: upload to Cloudflare R2
# ---------------------------------------------------------------------------

def get_r2_client():
    account_id = env("R2_ACCOUNT_ID")
    return boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=env("R2_ACCESS_KEY_ID"),
        aws_secret_access_key=env("R2_SECRET_ACCESS_KEY"),
        config=BotoConfig(signature_version="s3v4"),
        region_name="auto",
    )


mimetypes.add_type("text/vtt", ".vtt")


def upload_to_r2(local_path: Path, key: str) -> str:
    client = get_r2_client()
    bucket = env("R2_BUCKET_NAME")
    content_type = mimetypes.guess_type(str(local_path))[0] or "application/octet-stream"
    print(f"Uploading {local_path.name} to R2...")
    client.upload_file(
        str(local_path), bucket, key,
        ExtraArgs={"ContentType": content_type, "ACL": "public-read"},
    )
    base_url = env("R2_PUBLIC_BASE_URL").rstrip("/")
    return f"{base_url}/{key}"


def find_episode_image_url(source_key: str) -> str | None:
    """Looks for a thumbnail PNG uploaded alongside the raw video: same
    filename (minus extension) as source_key, inside an images/ folder in
    the bucket. Returns its public URL if found, or None if there isn't one
    (the feed will fall back to the podcast's default cover art)."""
    if not source_key:
        return None
    base_name = Path(source_key).stem
    image_key = f"images/{base_name}.png"
    client = get_r2_client()
    bucket = env("R2_BUCKET_NAME")
    try:
        client.head_object(Bucket=bucket, Key=image_key)
    except Exception:
        print(f"No episode thumbnail found at {image_key} — using default podcast artwork.")
        return None
    base_url = env("R2_PUBLIC_BASE_URL").rstrip("/")
    print(f"Found episode thumbnail: {image_key}")
    return f"{base_url}/{image_key}"


# ---------------------------------------------------------------------------
# Step 6: RSS feed — build from scratch each run using the local episode log
# ---------------------------------------------------------------------------

import json


def load_episode_log() -> list[dict]:
    if FEED_STATE_FILE.exists():
        return json.loads(FEED_STATE_FILE.read_text())
    return []


def save_episode_log(episodes: list[dict]) -> None:
    FEED_STATE_FILE.write_text(json.dumps(episodes, indent=2))


def load_run_history() -> list[dict]:
    if RUN_HISTORY_FILE.exists():
        return json.loads(RUN_HISTORY_FILE.read_text())
    return []


def record_run(status: str, title: str, sermon_date: str, speaker: str = None,
                detail: str = None, run_url: str = None) -> None:
    """Appends one entry to the run history, used by the status page.
    status is one of: "success", "duplicate_skipped". (Failures are recorded
    separately at the workflow level, since a failure can happen before this
    script even starts, e.g. if pip install itself fails.)"""
    history = load_run_history()
    history.append({
        "status": status,
        "title": title,
        "sermon_date": sermon_date,
        "speaker": speaker,
        "detail": detail,
        "run_url": run_url,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })
    RUN_HISTORY_FILE.write_text(json.dumps(history, indent=2))


def find_duplicate_episode(episodes: list[dict], title: str, sermon_date: str) -> dict | None:
    """Checks whether an episode with the same title and date has already
    been processed, so the same sermon never gets published twice even if
    the form is accidentally submitted more than once."""
    normalized_title = title.strip().lower()
    for ep in episodes:
        if ep.get("title", "").strip().lower() == normalized_title and \
                ep.get("pub_date", "").startswith(sermon_date):
            return ep
    return None


def send_duplicate_notice_email(title: str, speaker: str, sermon_date: str, existing_mp3_url: str) -> None:
    print("Duplicate detected — sending notice email instead of processing.")
    body = f"""This sermon looks like it may already have been processed, so nothing new was uploaded or added to the feed.

Title: {title}
Speaker: {speaker}
Sermon date: {sermon_date}

An episode with this same title and date is already in the feed:
{existing_mp3_url}

If this really is a new, different sermon, try submitting again with a
slightly different title (e.g. include the campus or series name), since
the duplicate check matches on title and date together.
"""
    msg = MIMEText(body)
    msg["Subject"] = f"Skipped (looks like a duplicate): {title}"
    msg["From"] = env("EMAIL_FROM")
    msg["To"] = env("EMAIL_TO")
    with smtplib.SMTP(env("SMTP_HOST"), int(env("SMTP_PORT", default="587"))) as server:
        server.starttls()
        server.login(env("SMTP_USERNAME"), env("SMTP_PASSWORD"))
        server.send_message(msg)


def send_dropbox_failure_email(title: str, sermon_date: str, slug: str, error: str) -> None:
    body = f"""The sermon is still being published as normal, but its transcript could not be saved to Dropbox.

Title: {title}
Sermon date: {sermon_date}

A copy of the timed caption file should be at:
{env("R2_PUBLIC_BASE_URL").rstrip("/")}/transcripts/{slug}.vtt

Error: {error}
"""
    msg = MIMEText(body)
    msg["Subject"] = f"Transcript not saved to Dropbox: {title}"
    msg["From"] = env("EMAIL_FROM")
    msg["To"] = env("EMAIL_TO")
    with smtplib.SMTP(env("SMTP_HOST"), int(env("SMTP_PORT", default="587"))) as server:
        server.starttls()
        server.login(env("SMTP_USERNAME"), env("SMTP_PASSWORD"))
        server.send_message(msg)


PODCAST_NS = "https://podcastindex.org/namespace/1.0"


def add_transcript_tags(feed_path: Path, episodes: list[dict]) -> None:
    """Adds a <podcast:transcript> tag to each episode that has a caption
    file, so Apple Podcasts and other apps can show the transcript.
    feedgen doesn't support this tag, so it's added to the finished XML."""
    from lxml import etree

    # Keyed by the cleaned-up link, since that's what's in <enclosure>
    with_transcripts = {safe_url(ep["mp3_url"]): ep["transcript_url"]
                        for ep in episodes if ep.get("transcript_url")}
    if not with_transcripts:
        return
    tree = etree.parse(str(feed_path))
    old_root = tree.getroot()
    # Declare the podcast namespace on <rss> (lxml can't add one to an
    # existing element, so copy it onto a new root)
    nsmap = dict(old_root.nsmap)
    nsmap["podcast"] = PODCAST_NS
    root = etree.Element(old_root.tag, nsmap=nsmap, attrib=dict(old_root.attrib))
    root.extend(list(old_root))
    for item in root.iter("item"):
        enclosure = item.find("enclosure")
        url = with_transcripts.get(enclosure.get("url")) if enclosure is not None else None
        if url:
            tag = etree.Element(f"{{{PODCAST_NS}}}transcript", url=url, type="text/vtt",
                                language="en", rel="captions")
            enclosure.addnext(tag)
    etree.ElementTree(root).write(str(feed_path), xml_declaration=True,
                                  encoding="UTF-8")


def safe_url(url: str) -> str:
    """Percent-encodes characters like & and ' in a URL's path, which some
    podcast apps can't play. Already-encoded characters are left alone."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=quote(parts.path, safe="/%-._~")))


# Fixed namespace from the Podcasting 2.0 spec for <podcast:guid>
PODCAST_GUID_NAMESPACE = uuid.UUID("ead4c236-bf58-58c6-a2c6-a6b28d128cb6")


def add_podcast_guid(feed_path: Path, feed_url: str) -> None:
    """Adds <podcast:guid>, the show's permanent ID in the Podcast Index.
    Per the spec it's a UUIDv5 of the feed URL without the https://, so it
    stays the same every time the feed is rebuilt."""
    from lxml import etree

    tree = etree.parse(str(feed_path))
    root = tree.getroot()
    if "podcast" not in (root.nsmap or {}):
        nsmap = dict(root.nsmap)
        nsmap["podcast"] = PODCAST_NS
        new_root = etree.Element(root.tag, nsmap=nsmap, attrib=dict(root.attrib))
        new_root.extend(list(root))
        root = new_root
    channel = root.find("channel")
    bare_url = re.sub(r"^[a-z]+://", "", feed_url).rstrip("/")
    guid = etree.Element(f"{{{PODCAST_NS}}}guid")
    guid.text = str(uuid.uuid5(PODCAST_GUID_NAMESPACE, bare_url))
    first_item = channel.find("item")
    if first_item is not None:
        first_item.addprevious(guid)
    else:
        channel.append(guid)
    etree.ElementTree(root).write(str(feed_path), xml_declaration=True,
                                  encoding="UTF-8")


def build_and_upload_feed(episodes: list[dict]) -> str:
    feed_url = f"{env('R2_PUBLIC_BASE_URL').rstrip('/')}/feed.xml"
    podcast_author = env("PODCAST_AUTHOR")

    fg = FeedGenerator()
    fg.load_extension("podcast")
    fg.title(env("PODCAST_TITLE"))
    fg.author({"name": podcast_author})
    fg.podcast.itunes_author(podcast_author)
    fg.description(env("PODCAST_DESCRIPTION"))
    # The feed's own address (some apps use it to find the feed). It must
    # come before the website link, or feedgen uses it as the show's <link>.
    fg.link(href=feed_url, rel="self", type="application/rss+xml")
    fg.link(href=env("PODCAST_WEBSITE"), rel="alternate")
    fg.language(env("PODCAST_LANGUAGE", default="en-au"))
    fg.copyright(f"© {datetime.now(timezone.utc).year} {podcast_author}")
    fg.podcast.itunes_image(env("PODCAST_IMAGE_URL"))
    fg.podcast.itunes_category(
        env("PODCAST_CATEGORY", default="Religion & Spirituality"),
        env("PODCAST_SUBCATEGORY", required=False, default="Christianity") or None,
    )
    fg.podcast.itunes_explicit(
        "yes" if env("PODCAST_EXPLICIT", default="false").lower() == "true" else "no"
    )
    fg.podcast.itunes_type("episodic")
    # Owner email: Amazon Music, iHeart and others send a verification code
    # here to confirm the show is ours. It's public in the feed.
    owner_email = env("PODCAST_OWNER_EMAIL", required=False)
    if owner_email:
        fg.podcast.itunes_owner(name=podcast_author, email=owner_email.strip())
    else:
        print("Warning: PODCAST_OWNER_EMAIL isn't set, so the feed has no owner email.")

    for ep in sorted(episodes, key=lambda e: e["pub_date"]):
        fe = fg.add_entry()
        # The ID must never change, or apps treat the episode as new and
        # list it twice. So it stays the original URL, even where the
        # playable link below gets cleaned up.
        fe.id(ep["mp3_url"])
        fe.title(ep["title"])
        fe.description(ep["blurb"])
        fe.enclosure(safe_url(ep["mp3_url"]), str(ep["filesize"]), "audio/mpeg")
        fe.pubDate(ep["pub_date"])
        fe.podcast.itunes_author(ep.get("speaker") or podcast_author)
        if ep.get("image_url"):
            fe.podcast.itunes_image(safe_url(ep["image_url"]))

    feed_path = WORKDIR / "feed.xml"
    fg.rss_file(str(feed_path))
    add_transcript_tags(feed_path, episodes)
    add_podcast_guid(feed_path, feed_url)

    feed_url = upload_to_r2(feed_path, "feed.xml")
    return feed_url


# ---------------------------------------------------------------------------
# Step 7: email notification
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Bible App (YouVersion Connect) Post, drafted for the completion email
# ---------------------------------------------------------------------------
# YouVersion has no API for church Posts (checked Nov 2026: the developer API
# only reads Bible text), so the pipeline drafts the Post and a person pastes
# it into connect.youversion.com. Connect's limits: title 60 characters,
# body 2000 characters. Only one Post shows at a time, for up to 7 days, and
# every Post notifies everyone who has set Harvest as their church.

BIBLE_APP_TITLE_MAX = 60
BIBLE_APP_BODY_MAX = 2000
BIBLE_APP_LINK_LABELS = ("Watch on Church Center", "Listen on Spotify", "Watch on YouTube")


def _fit_title(title: str, limit: int = BIBLE_APP_TITLE_MAX) -> str:
    title = title.strip()
    if len(title) <= limit:
        return title
    cut = title[: limit - 3].rsplit(" ", 1)[0].rstrip(" ,:;-")
    return cut + "..."


def bible_app_post(context: dict) -> tuple[str, str]:
    """Returns (title, body) for the Bible App Post, within Connect's limits.
    Hashtags are left out. Links only appear if they actually exist."""
    blurb = "\n".join(line for line in context["blurb"].splitlines()
                      if not line.strip().startswith("#")).strip()
    links = [context.get("pco_episode_url"), context.get("spotify_url"), context.get("youtube_url")]
    link_lines = [f"{label}: {url}" for label, url in zip(BIBLE_APP_LINK_LABELS, links)
                  if url and str(url).startswith("http")]
    tail = ("\n\n" + "\n".join(link_lines)) if link_lines else ""

    # Drop whole blurb paragraphs from the end if it's ever too long
    paragraphs = [p for p in blurb.split("\n\n") if p.strip()]
    body = "\n\n".join(paragraphs) + tail
    while len(body) > BIBLE_APP_BODY_MAX and len(paragraphs) > 1:
        paragraphs.pop()
        body = "\n\n".join(paragraphs) + tail
    if len(body) > BIBLE_APP_BODY_MAX:
        body = body[: BIBLE_APP_BODY_MAX - len(tail) - 3].rsplit(" ", 1)[0] + "..." + tail
    return _fit_title(context["title"]), body


def send_notification_email(context: dict) -> None:
    print("Sending notification email...")

    youtube_edit_line = context.get("youtube_edit_url") or context.get("youtube_url") or "(not yet published)"
    pco_edit_line = context.get("pco_edit_url") or "(Planning Center episode was NOT created automatically, so add this one manually)"
    pco_public_line = context.get("pco_episode_url") or "(not available yet)"
    # The speaker to pick in Planning Center, e.g. "Guest Speaker (Wayne Alcorn)"
    pco_speaker_line = context.get("pco_speaker") or context["speaker"]
    if pco_speaker_line != context["speaker"]:
        pco_speaker_line += f" ({context['speaker']})"

    spotify_line = context.get("spotify_url") or "(not available yet)"
    if context.get("spotify_fallback"):
        spotify_line = ("(The episode hadn't appeared on Spotify after 24 hours, so the social "
                        "posts went out without a Spotify link.)")

    social_lines = []
    if "facebook_result" in context:
        social_lines.append(f"Facebook Page post: {context['facebook_result']}")
    if "instagram_result" in context:
        social_lines.append(f"Instagram post: {context['instagram_result']}")
    social_block = "\n".join(social_lines) + "\n\n" if social_lines else ""
    facebook_line = context.get("facebook_result") or "(the Facebook post wasn't created, so share the sermon into the Group by hand)"
    bible_title, bible_body = bible_app_post(context)

    body = f"""CONGRATULATIONS!!!

Your recent upload has succeeded

Title: {context['title']}
Speaker: {context['speaker']}
Sermon date: {context['sermon_date']}

Church Center (Planning Center) episode: {pco_public_line}

Spotify episode: {spotify_line}

YouTube clip: {context['youtube_url']}

Hosted MP3: {context['mp3_url']}

Podcast RSS feed: {context['feed_url']}

Episode thumbnail: {context['image_url'] if context.get('image_url') else '(none found — using default podcast artwork)'}

{social_block}BUT THERE IS STILL WORK TO DO!

1. First grab this blurb and copy it


--- Blurb ---
{context['blurb']}

2. Then go to the YouTube link below and paste it in the description (while you are there, please make sure the video is in all the right playlists)


YOUTUBE EDIT URL
{youtube_edit_line}

3. Then go to the Planning Center link below and enter the speaker name (we will automate this one day but for now it's on you!)


PLANNING CENTER EPISODE EDIT URL
{pco_edit_line}

(And just in case you forgot) - {pco_speaker_line}

4. Then go to the Facebook post below, hit Share and share it into the Harvest Church Group (Facebook doesn't let us automate this one)


FACEBOOK POST URL
{facebook_line}

5. Then post it to the Bible App (YouVersion). Go to the link below, click Create Post, and copy in the title and the post text. Then make the links clickable: highlight each web address in the post and click the link button (the chain icon) in the toolbar. Press Preview to check it, then Post now.

Heads up: only one Post shows in the Bible App at a time, so this replaces whatever is up there now, and everyone who has set Harvest as their church gets a notification. If there's an event notice up that needs to stay, use "Start date and time" to schedule this one for later instead.


BIBLE APP POST URL
https://connect.youversion.com/posts/create

--- Bible App Post title ---
{bible_title}

--- Bible App Post text ---
{bible_body}


WELL DONE!!

Now go and grab yourself a sweet treat as a reward and pat Ps Andrew on the back for making your life easier.

Yours Truly,


Claude
"""
    msg = MIMEText(body)
    msg["Subject"] = f"{context.get('subject_prefix', '')}Sermon processed: {context['title']}"
    msg["From"] = env("EMAIL_FROM")
    msg["To"] = env("EMAIL_TO")

    with smtplib.SMTP(env("SMTP_HOST"), int(env("SMTP_PORT", default="587"))) as server:
        server.starttls()
        server.login(env("SMTP_USERNAME"), env("SMTP_PASSWORD"))
        server.send_message(msg)


# ---------------------------------------------------------------------------
# Step: create the Planning Center Publishing episode
# ---------------------------------------------------------------------------

PCO_BASE = "https://api.planningcenteronline.com/publishing/v2"
PCO_UPLOAD_URL = "https://upload.planningcenteronline.com/v2/files"
PCO_CHANNEL_ID = "28229"  # Sunday Sermons

SPEAKER_IDS = {
    "Ps Andrew Cartledge": "180515070",
    "Ps Rachel Cartledge": "180594564",
    "Ps Keith Ainge": "185233127",
    "Ps Caleb McLaughlin": "180595325",
    "Ps Ruth Emmerson": "185233241",
    "Ps Ron Spence": "185233554",
    "Ps Greg McKinnon": "180592588",
    "Guest Speaker": "190362143",
}


def pco_auth():
    return (env("PCO_CLIENT_ID"), env("PCO_SECRET"))


def upload_file_to_pco(file_url: str) -> str | None:
    """Downloads a file from a public URL (e.g. the thumbnail sitting on R2)
    and re-uploads it to Planning Center's Uploads API, returning the file
    UUID needed to attach it as episode art. Returns None on any failure —
    a missing thumbnail shouldn't block the whole episode from being
    created."""
    import requests

    try:
        img_resp = requests.get(file_url, timeout=30)
        img_resp.raise_for_status()
        upload_resp = requests.post(
            PCO_UPLOAD_URL,
            auth=pco_auth(),
            files={"file": ("thumbnail.png", img_resp.content, "image/png")},
            timeout=30,
        )
        upload_resp.raise_for_status()
        return upload_resp.json()["data"][0]["id"]
    except Exception as e:
        print(f"Warning: failed to upload thumbnail to Planning Center ({e}). Continuing without it.")
        return None


def create_planning_center_episode(title: str, speaker: str, sermon_date: str,
                                    blurb: str, video_url: str, audio_url: str,
                                    image_url: str = None, series_id: str = None) -> dict:
    """Creates the episode in Planning Center Publishing (Sunday Sermons
    channel), matching every field verified in testing: title, description,
    series, video/audio links, and correct prerecorded availability at 12pm
    on the sermon date. The channel's auto-assigned default live time is
    deleted (not replaced — replacing it was found to silently reset
    stream_type and never actually carried the real video anyway).

    Speaker assignment is NOT done here — Planning Center's API does not
    support creating that link (confirmed: no POST endpoint exists for it),
    so it stays a one-click manual step, called out in the notification
    email instead.

    Returns {"episode_url": ..., "speaker_name": ...} on success. Raises on
    failure — the caller decides whether that should be fatal to the whole
    run (it shouldn't be, since the podcast side already succeeded by this
    point)."""
    import requests

    print("Creating Planning Center Publishing episode...")

    art_uuid = upload_file_to_pco(image_url) if image_url else None

    published_at = f"{sermon_date}T12:00:00+10:00"

    attributes = {
        "title": title,
        "description": blurb,
        "library_audio_url": audio_url,
        "published_to_library_at": published_at,
        "stream_type": "prerecorded",
    }
    # Only send a video link when there is a real one. Planning Center
    # refuses the whole episode (422) if it's anything else.
    if video_url:
        attributes["video_url"] = video_url
        attributes["library_video_url"] = video_url
    if series_id:
        attributes["series_id"] = series_id
    if art_uuid:
        attributes["art"] = art_uuid

    payload = {
        "data": {
            "type": "Episode",
            "attributes": attributes,
            "relationships": {
                "channel": {"data": {"type": "Channel", "id": PCO_CHANNEL_ID}}
            },
        }
    }

    resp = requests.post(
        f"{PCO_BASE}/episodes",
        auth=pco_auth(),
        headers={"Content-Type": "application/json"},
        json=payload,
        timeout=30,
    )
    if not resp.ok:
        # Planning Center explains what it didn't like in the response body,
        # so include it rather than just the status code.
        try:
            errors = resp.json().get("errors", [])
            reason = "; ".join(
                " ".join(str(x) for x in (e.get("title"), e.get("detail"),
                         (e.get("source") or {}).get("pointer")) if x)
                for e in errors) or resp.text[:500]
        except ValueError:
            reason = resp.text[:500]
        raise RuntimeError(f"{resp.status_code} from Planning Center: {reason}")
    episode = resp.json()["data"]
    episode_id = episode["id"]

    # New episodes get an auto-assigned live time pointing at the channel's
    # generic livestream. Testing confirmed creating a replacement here does
    # two bad things: it silently resets stream_type back to
    # "channel_default_livestream" as a side effect, and it never actually
    # carries our specific video_url anyway (it always inherits the
    # channel's generic livestream embed regardless of what's submitted).
    # So: delete the auto-assigned one and stop there — don't create a
    # replacement — then re-assert stream_type defensively, since that's
    # the only thing that reliably keeps it correct.
    existing_times = requests.get(f"{PCO_BASE}/episodes/{episode_id}/episode_times", auth=pco_auth(), timeout=30)
    if existing_times.ok:
        for item in existing_times.json().get("data", []):
            requests.delete(f"{PCO_BASE}/episodes/{episode_id}/episode_times/{item['id']}", auth=pco_auth(), timeout=30)

    requests.patch(
        f"{PCO_BASE}/episodes/{episode_id}",
        auth=pco_auth(),
        headers={"Content-Type": "application/json"},
        json={"data": {"type": "Episode", "id": episode_id, "attributes": {"stream_type": "prerecorded"}}},
        timeout=30,
    )

    # The public Church Center link. It isn't always filled in on the
    # create response, so ask Planning Center for it again if it's missing.
    # (If it's still missing, social_publisher.py tries again later.)
    public_url = episode["attributes"].get("church_center_url")
    if not public_url:
        public_url = get_pco_public_url(episode_id)

    return {
        "episode_id": episode_id,
        "episode_url": public_url,
        "edit_url": f"https://publishing.planningcenteronline.com/sermons/episodes/{episode_id}/edit",
        "speaker_name": speaker,
    }


def get_pco_public_url(episode_id: str) -> str | None:
    """Fetches the public Church Center URL for a Planning Center episode.
    Returns None if Planning Center hasn't assigned one (or the call fails)."""
    import requests

    try:
        resp = requests.get(f"{PCO_BASE}/episodes/{episode_id}", auth=pco_auth(), timeout=30)
        resp.raise_for_status()
        return resp.json()["data"]["attributes"].get("church_center_url")
    except Exception as e:
        print(f"Warning: couldn't fetch the Church Center URL for episode {episode_id} ({e}).")
        return None


# ---------------------------------------------------------------------------
# Step: queue the episode for the Spotify check, social posts and email
# ---------------------------------------------------------------------------

PENDING_SOCIAL_FILE = WORKDIR / "pending_social.json"


def queue_for_social(context: dict) -> None:
    pending = json.loads(PENDING_SOCIAL_FILE.read_text()) if PENDING_SOCIAL_FILE.exists() else []
    context = dict(context)
    context["queued_at"] = datetime.now(timezone.utc).isoformat()
    context["done"] = {}
    context["failures"] = 0
    pending.append(context)
    PENDING_SOCIAL_FILE.write_text(json.dumps(pending, indent=2))
    print("Queued for Spotify check, social posts and completion email (pending_social.json).")


def save_transcripts_to_dropbox(transcript: str, vtt_path: Path, slug: str,
                                title: str, speaker: str, sermon_date: str) -> None:
    """Keeps a copy of the transcript in Dropbox. Not essential, so a failure
    never stops the sermon going out, but it does send an email so it
    doesn't go unnoticed."""
    if not dropbox_upload.is_configured():
        print("Dropbox isn't set up yet, so no transcript copy was saved there (see DROPBOX_SETUP.md).")
        return
    try:
        dropbox_upload.upload_files({
            f"{slug}.txt": dropbox_upload.readable_transcript(transcript, title, speaker, sermon_date),
            f"{slug}.vtt": vtt_path.read_text(encoding="utf-8"),
        }, year=sermon_date[:4])
    except Exception as e:
        print(f"::warning::Transcript not saved to Dropbox ({e})")
        try:
            send_dropbox_failure_email(title, sermon_date, slug, str(e))
        except (Exception, SystemExit) as mail_error:
            print(f"Warning: couldn't send the Dropbox warning email either ({mail_error}).")


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def extract_youtube_video_id(url: str) -> str | None:
    """Handles the common YouTube URL formats: youtu.be/ID, youtube.com/watch?v=ID,
    youtube.com/shorts/ID, m.youtube.com/watch?v=ID. Returns None if it can't
    confidently extract an ID, rather than guessing."""
    if not url:
        return None
    patterns = [
        r"youtu\.be/([A-Za-z0-9_-]{11})",
        r"[?&]v=([A-Za-z0-9_-]{11})",
        r"youtube\.com/shorts/([A-Za-z0-9_-]{11})",
        r"youtube\.com/embed/([A-Za-z0-9_-]{11})",
        r"youtube\.com/live/([A-Za-z0-9_-]{11})",
    ]
    for pattern in patterns:
        m = re.search(pattern, url)
        if m:
            return m.group(1)
    return None


def slugify(text: str) -> str:
    """Turns a title into a safe file name: letters, numbers and dashes only.
    (Characters like & and ' in file names broke playback in some apps.)"""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60].rstrip("-")


def main():
    parser = argparse.ArgumentParser(description="Sermon repurposing pipeline")
    parser.add_argument("youtube_url", help="URL of the finished, edited YouTube clip (for reference/notification)")
    parser.add_argument("--title", required=True, help="Sermon title")
    parser.add_argument("--speaker", required=True, help="Speaker name")
    parser.add_argument("--guest-name", default=None,
                        help="The guest's name as it should appear, when --speaker is 'Guest Speaker'.")
    parser.add_argument("--sermon-date", required=True, help="Sunday date, YYYY-MM-DD")
    parser.add_argument("--source-file", default=None,
                         help="R2 object key of a manually-uploaded raw video "
                              "(e.g. raw-uploads/sermon.mp4). If given, this is "
                              "used instead of downloading via yt-dlp.")
    parser.add_argument("--series-id", default=None,
                         help="Planning Center Publishing series ID, or blank for no series.")
    args = parser.parse_args()

    slug = f"{args.sermon_date}-{slugify(args.title)}"

    # The YouTube link box is optional and easy to fill with the wrong thing
    # (on 18 Oct 2026 it held the upload form's own address). Planning Center
    # rejects an episode whose video link isn't a real video, so anything
    # that isn't a recognisable YouTube link is dropped here and treated as
    # "not yet published". It then stays out of Planning Center, the
    # Facebook links comment and the email.
    args.youtube_url = (args.youtube_url or "").strip()
    if args.youtube_url and not extract_youtube_video_id(args.youtube_url):
        print(f"Warning: '{args.youtube_url}' isn't a YouTube video link, so it "
              f"has been ignored. Add the YouTube link by hand once it's published.")
        args.youtube_url = ""

    # For a guest, the name typed into the form is what appears everywhere
    # (blurb, podcast feed, email, status page). Planning Center still uses
    # its "Guest Speaker" speaker, so args.speaker is kept for that.
    speaker_name = args.speaker
    if args.speaker == "Guest Speaker" and (args.guest_name or "").strip():
        speaker_name = args.guest_name.strip()

    episodes = load_episode_log()
    existing = find_duplicate_episode(episodes, args.title, args.sermon_date)
    if existing:
        send_duplicate_notice_email(args.title, speaker_name, args.sermon_date, existing.get("mp3_url", "unknown"))
        record_run("duplicate_skipped", args.title, args.sermon_date, speaker_name,
                   detail="Matching title and date already in feed_items.json")
        print("Duplicate detected. Nothing was processed. Exiting cleanly.")
        return

    mp3_path = download_and_extract(args.youtube_url, slug, source_key=args.source_file)
    vtt_path = mp3_path.with_suffix(".vtt")
    transcript = transcribe(mp3_path, vtt_path=vtt_path)
    save_transcripts_to_dropbox(transcript, vtt_path, slug, args.title, speaker_name, args.sermon_date)
    blurb_parts = generate_blurb(transcript, args.title, speaker_name, recent_episodes=episodes)

    mp3_url = upload_to_r2(mp3_path, f"audio/{slug}.mp3")
    image_url = find_episode_image_url(args.source_file)
    # Caption file for podcast apps (linked from the feed). Not essential,
    # so a failure here never stops the episode going out.
    transcript_url = None
    try:
        transcript_url = upload_to_r2(vtt_path, f"transcripts/{slug}.vtt")
    except Exception as e:
        print(f"Warning: couldn't upload the caption file ({e}). Carrying on without it.")

    episodes.append({
        "title": args.title,
        "speaker": speaker_name,
        "blurb": blurb_parts["blurb"],  # no hashtags — this is what podcast apps show
        "mp3_url": mp3_url,
        "filesize": mp3_path.stat().st_size,
        "pub_date": datetime.strptime(args.sermon_date, "%Y-%m-%d")
            .replace(tzinfo=timezone.utc).isoformat(),
        "image_url": image_url,
        "transcript_url": transcript_url,
        "opening_style": blurb_parts["opening_style"],
        "closing_style": blurb_parts["closing_style"],
    })
    save_episode_log(episodes)
    feed_url = build_and_upload_feed(episodes)

    pco_result = None
    try:
        pco_result = create_planning_center_episode(
            title=args.title,
            speaker=args.speaker,
            sermon_date=args.sermon_date,
            blurb=blurb_parts["blurb"],
            video_url=args.youtube_url,
            audio_url=mp3_url,
            image_url=image_url,
            series_id=args.series_id,
        )
        print(f"Planning Center episode created: {pco_result['episode_url']}")
    except Exception as e:
        print(f"Warning: Planning Center episode creation failed ({e}). "
              f"The podcast episode is still live — this just needs to be added "
              f"to Planning Center manually.")

    youtube_video_id = extract_youtube_video_id(args.youtube_url)
    youtube_edit_url = f"https://studio.youtube.com/video/{youtube_video_id}/edit" if youtube_video_id else None

    # The completion email is NOT sent here any more. Spotify takes a while
    # to pick up a new episode from the RSS feed, so the episode is queued in
    # pending_social.json instead. The "Publish Social" workflow checks the
    # queue every 10 minutes, and once the episode shows up on Spotify it
    # posts to Facebook and Instagram and sends the completion email with
    # every link included (see social_publisher.py).
    queue_for_social({
        "title": args.title,
        "speaker": speaker_name,
        "pco_speaker": args.speaker,
        "sermon_date": args.sermon_date,
        "slug": slug,
        "youtube_url": args.youtube_url,
        "youtube_edit_url": youtube_edit_url,
        "mp3_url": mp3_url,
        "feed_url": feed_url,
        "blurb": blurb_parts["blurb"],        # no hashtags: Facebook / Instagram
        "blurb_full": blurb_parts["full"],    # with hashtags: YouTube (goes in the email)
        "image_url": image_url,
        "video_key": args.source_file or None,   # R2 video for Facebook; deleted after posting
        "pco_episode_id": pco_result["episode_id"] if pco_result else None,
        "pco_episode_url": pco_result["episode_url"] if pco_result else None,
        "pco_edit_url": pco_result["edit_url"] if pco_result else None,
    })

    print("\nDone.")
    print(f"Feed URL (submit this once to Apple Podcasts Connect / Spotify for Podcasters): {feed_url}")

    record_run("success", args.title, args.sermon_date, speaker_name, detail=mp3_url)


if __name__ == "__main__":
    main()
