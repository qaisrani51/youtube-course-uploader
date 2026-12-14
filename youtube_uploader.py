
import argparse
import json
import random
import re
import sqlite3
import subprocess
import time
import uuid

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload


SCOPES = ["https://www.googleapis.com/auth/youtube"]
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi"}


# ==================================================
# CUSTOM EXCEPTION
# ==================================================

class DailyUploadQuotaExceeded(Exception):
    """Raised when YouTube's daily video upload quota is exhausted."""
    pass


# ==================================================
# 1. CONFIGURATION
# ==================================================

def load_config():

    config_path = Path(__file__).with_name("config.json")

    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    base = Path(__file__).resolve().parent

    for key in (
        "database_path",
        "credentials_file",
        "token_file"
    ):
        path = Path(config[key])

        if not path.is_absolute():
            config[key] = str(base / path)

    # True  = source_folder itself is one course.
    # False = source_folder contains category/course folders.
    source_is_course = config.get("source_is_course", False)

    if not isinstance(source_is_course, bool):
        raise ValueError(
            "'source_is_course' must be true or false in config.json."
        )

    config["source_is_course"] = source_is_course

    if "source_folder" not in config:
        raise ValueError(
            "'source_folder' is missing from config.json."
        )

    temp_dir = base / "temp"
    temp_dir.mkdir(parents=True, exist_ok=True)

    config["temp_folder"] = str(temp_dir)

    return config


def local_today(config):

    timezone = ZoneInfo(config["timezone"])

    return datetime.now(timezone).date().isoformat()


# ==================================================
# 2. NATURAL SORTING AND METADATA CLEANUP
# ==================================================

def natural_key(value):

    return [
        int(part) if part.isdigit() else part.casefold()
        for part in re.split(r"(\d+)", str(value))
    ]


def clean_text(value):

    if value is None:
        return None

    value = str(value).strip()

    if not value:
        return value

    value = re.sub(
        r"-git\.ir$",
        "",
        value,
        flags=re.IGNORECASE
    )

    value = re.sub(
        r"-[A-Za-z0-9]{4}$",
        "",
        value
    )

    return value.strip()


def clean_video_title(title):

    return clean_text(title)


# ==================================================
# 3. DESCRIPTION BUILDER
# ==================================================

def build_video_description(video):

    course = clean_text(video.get("course"))
    category = clean_text(video.get("category"))
    section = clean_text(video.get("section"))

    lines = [
        f"Course: {course}",
        f"Category: {category}"
    ]

    if section and section.casefold() != "n/a":
        lines.append(f"Section: {section}")

    return "\n".join(lines)


def build_playlist_description(course_title):

    return f"Course: {clean_text(course_title)}"


# ==================================================
# 4. FOLDER SCANNER
# ==================================================

def scan_library(root_folder, source_is_course=False):

    root = Path(root_folder).resolve()

    if not root.is_dir():
        raise FileNotFoundError(
            f"Source folder does not exist: {root}"
        )

    if not isinstance(source_is_course, bool):
        raise ValueError(
            "source_is_course must be true or false."
        )

    courses = []
    ignored_files = []
    unsupported_folders = []
    unsupported_videos = []

    # --------------------------------------------------
    # Helper: Get supported video files from a folder.
    # --------------------------------------------------

    def get_video_files(folder):

        videos = []

        for item in folder.iterdir():

            if not item.is_file():
                continue

            if item.suffix.lower() in VIDEO_EXTENSIONS:
                videos.append(item)
            else:
                ignored_files.append(str(item.resolve()))

        return sorted(
            videos,
            key=lambda p: natural_key(p.name)
        )

    # --------------------------------------------------
    # Helper: Scan one course folder.
    #
    # Supported structure:
    #
    # Course/
    #   video1.mp4
    #   video2.mp4
    #
    #   Section 1/
    #       video3.mp4
    #       video4.mp4
    #
    #   Section 2/
    #       video5.mp4
    #
    # Folders deeper than the section level are not
    # scanned for uploading.
    # --------------------------------------------------

    def scan_course_folder(course_folder, category_name):

        course_videos = []
        sections = []

        cleaned_category = clean_text(category_name)
        course_name = clean_text(course_folder.name)

        # Videos directly inside the course folder.
        for file in get_video_files(course_folder):

            course_videos.append({
                "path": str(file.resolve()),
                "category": cleaned_category,
                "course": course_name,
                "section": None,
                "title": clean_video_title(file.stem)
            })

        # Optional section folders.
        section_folders = sorted(
            [
                p for p in course_folder.iterdir()
                if p.is_dir()
            ],
            key=lambda p: natural_key(p.name)
        )

        for section_folder in section_folders:

            section_files = get_video_files(section_folder)

            cleaned_section = clean_text(section_folder.name)

            if section_files:
                sections.append(cleaned_section)

            for file in section_files:

                course_videos.append({
                    "path": str(file.resolve()),
                    "category": cleaned_category,
                    "course": course_name,
                    "section": cleaned_section,
                    "title": clean_video_title(file.stem)
                })

            # Do not upload files from deeper folders.
            # Report them so the user knows they were skipped.
            for deeper in section_folder.iterdir():

                if not deeper.is_dir():
                    continue

                unsupported_folders.append(
                    str(deeper.resolve())
                )

                for nested in deeper.rglob("*"):

                    if not nested.is_file():
                        continue

                    if nested.suffix.lower() in VIDEO_EXTENSIONS:

                        unsupported_videos.append(
                            str(nested.resolve())
                        )

                    else:

                        ignored_files.append(
                            str(nested.resolve())
                        )

        # Keep direct course videos first, followed by
        # section videos in natural sorting order.
        course_videos.sort(
            key=lambda v: (
                0 if v["section"] is None else 1,
                natural_key(v["section"] or ""),
                natural_key(Path(v["path"]).name)
            )
        )

        if not course_videos:
            return None

        return {
            "category": cleaned_category,
            "course": course_name,
            "course_path": str(course_folder.resolve()),
            "sections": sections,
            "videos": course_videos
        }

    # --------------------------------------------------
    # MODE 1: source_folder IS ONE COURSE.
    #
    # Example:
    #
    # master-claude-code-course/
    #   01-introduction.mp4
    #   02-setup.mp4
    #
    #   Section 1/
    #       lesson1.mp4
    #
    # Category is taken from the parent folder name.
    # --------------------------------------------------

    if source_is_course:

        category_name = clean_text(root.parent.name)

        course = scan_course_folder(
            root,
            category_name
        )

        if course:
            courses.append(course)

    # --------------------------------------------------
    # MODE 2: source_folder CONTAINS CATEGORIES.
    #
    # Example:
    #
    # Videos/
    #   AI/
    #       Course 1/
    #           video1.mp4
    #
    #       Course 2/
    #           video2.mp4
    #
    #   Programming/
    #       Course 3/
    #           video3.mp4
    # --------------------------------------------------

    else:

        categories = sorted(
            [
                p for p in root.iterdir()
                if p.is_dir()
            ],
            key=lambda p: natural_key(p.name)
        )

        for category in categories:

            course_folders = sorted(
                [
                    p for p in category.iterdir()
                    if p.is_dir()
                ],
                key=lambda p: natural_key(p.name)
            )

            category_name = clean_text(category.name)

            for course_folder in course_folders:

                course = scan_course_folder(
                    course_folder,
                    category_name
                )

                if course:
                    courses.append(course)

            # Report non-video files directly inside
            # the category folder.
            for item in category.iterdir():

                if (
                    item.is_file()
                    and item.suffix.lower() not in VIDEO_EXTENSIONS
                ):
                    ignored_files.append(
                        str(item.resolve())
                    )

        # Report non-video files directly inside root.
        for item in root.iterdir():

            if (
                item.is_file()
                and item.suffix.lower() not in VIDEO_EXTENSIONS
            ):
                ignored_files.append(
                    str(item.resolve())
                )

    return {
        "root": str(root),
        "courses": courses,
        "ignored_files": sorted(set(ignored_files)),
        "unsupported_folders": sorted(set(unsupported_folders)),
        "unsupported_videos": sorted(set(unsupported_videos))
    }


# ==================================================
# 5. SCAN REPORT
# ==================================================

def print_report(result):

    courses = result["courses"]

    videos = [
        video
        for course in courses
        for video in course["videos"]
    ]

    print("\n" + "=" * 55)
    print("YOUTUBE COURSE UPLOADER - SCAN REPORT")
    print("=" * 55)

    print(f"Source folder: {result['root']}")
    print(f"Courses found: {len(courses)}")
    print(f"Videos found:  {len(videos)}")

    for extension in sorted(VIDEO_EXTENSIONS):

        count = sum(
            1 for v in videos
            if Path(v["path"]).suffix.lower() == extension
        )

        print(f"{extension.upper():10} {count}")

    print(f"Ignored files: {len(result['ignored_files'])}")

    print(
        f"Unsupported nested videos: "
        f"{len(result['unsupported_videos'])}"
    )

    print("\nCOURSE DETAILS")
    print("-" * 55)

    for course in courses:

        print(
            f"\nCategory: {course['category']}"
            f"\nCourse:   {course['course']}"
            f"\nSections: {len(course['sections'])}"
            f"\nVideos:   {len(course['videos'])}"
        )

    if result["unsupported_folders"]:

        print("\nDEEPER FOLDERS IGNORED")

        for folder in result["unsupported_folders"]:
            print(f"  {folder}")

    print("\nNo YouTube uploads were performed.")

    if result["unsupported_videos"]:

        print("\nFIRST 30 UNSUPPORTED VIDEO FILES")
        print("-" * 55)

    for video in result["unsupported_videos"][:30]:
        print(video)


# ==================================================
# 6. SQLITE DATABASE
# ==================================================

def initialize_database(db_path):

    Path(db_path).parent.mkdir(
        parents=True,
        exist_ok=True
    )

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS courses (
            course_path TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            course_title TEXT NOT NULL,
            playlist_id TEXT
        );

        CREATE TABLE IF NOT EXISTS videos (
            file_path TEXT PRIMARY KEY,
            course_path TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            modified_ns INTEGER NOT NULL,
            video_title TEXT NOT NULL,
            youtube_video_id TEXT,
            upload_status TEXT NOT NULL DEFAULT 'pending',
            playlist_added INTEGER NOT NULL DEFAULT 0,
            error_message TEXT
        );

        CREATE TABLE IF NOT EXISTS daily_uploads (
            upload_date TEXT PRIMARY KEY,
            successful_uploads INTEGER NOT NULL DEFAULT 0
        );
    """)

    conn.commit()

    return conn


def register_scan(conn, result):

    for course in result["courses"]:

        course_path = course["course_path"]

        conn.execute("""
            INSERT INTO courses (
                course_path,
                category,
                course_title
            )
            VALUES (?, ?, ?)

            ON CONFLICT(course_path) DO UPDATE SET
                category = excluded.category,
                course_title = excluded.course_title
        """, (
            course_path,
            clean_text(course["category"]),
            clean_text(course["course"])
        ))

        for video in course["videos"]:

            path = Path(video["path"])
            stat = path.stat()

            title = clean_video_title(video["title"])

            section = clean_text(video.get("section"))

            if section and section.casefold() != "n/a":
                title = f"{section} - {title}"

            conn.execute("""
                INSERT INTO videos (
                    file_path,
                    course_path,
                    file_size,
                    modified_ns,
                    video_title
                )
                VALUES (?, ?, ?, ?, ?)

                ON CONFLICT(file_path) DO UPDATE SET
                    course_path = excluded.course_path,
                    file_size = excluded.file_size,
                    modified_ns = excluded.modified_ns,
                    video_title = excluded.video_title,

                    youtube_video_id =
                        CASE
                            WHEN videos.file_size != excluded.file_size
                              OR videos.modified_ns != excluded.modified_ns
                            THEN NULL
                            ELSE videos.youtube_video_id
                        END,

                    upload_status =
                        CASE
                            WHEN videos.file_size != excluded.file_size
                              OR videos.modified_ns != excluded.modified_ns
                            THEN 'pending'
                            ELSE videos.upload_status
                        END,

                    playlist_added =
                        CASE
                            WHEN videos.file_size != excluded.file_size
                              OR videos.modified_ns != excluded.modified_ns
                            THEN 0
                            ELSE videos.playlist_added
                        END,

                    error_message =
                        CASE
                            WHEN videos.file_size != excluded.file_size
                              OR videos.modified_ns != excluded.modified_ns
                            THEN NULL
                            ELSE videos.error_message
                        END
            """, (
                video["path"],
                course_path,
                stat.st_size,
                stat.st_mtime_ns,
                title
            ))

    conn.commit()


# ==================================================
# 7. DAILY UPLOAD COUNTER
# ==================================================

def get_daily_upload_count(conn, config):

    today = local_today(config)

    row = conn.execute("""
        SELECT successful_uploads
        FROM daily_uploads
        WHERE upload_date = ?
    """, (today,)).fetchone()

    return row["successful_uploads"] if row else 0


def record_successful_upload(conn, file_path, video_id, config):

    today = local_today(config)

    with conn:

        conn.execute("""
            UPDATE videos
            SET youtube_video_id = ?,
                upload_status = 'uploaded',
                error_message = NULL
            WHERE file_path = ?
        """, (video_id, file_path))

        conn.execute("""
            INSERT INTO daily_uploads (
                upload_date,
                successful_uploads
            )
            VALUES (?, 1)

            ON CONFLICT(upload_date)
            DO UPDATE SET successful_uploads =
                successful_uploads + 1
        """, (today,))


# ==================================================
# 8. GOOGLE OAUTH
# ==================================================

def get_youtube_client(config):

    token_path = Path(config["token_file"])
    credentials_path = Path(config["credentials_file"])

    token_path.parent.mkdir(parents=True, exist_ok=True)

    credentials = None

    if token_path.exists() and token_path.stat().st_size > 0:

        try:
            credentials = Credentials.from_authorized_user_file(
                str(token_path),
                SCOPES
            )

        except (ValueError, KeyError, TypeError, OSError):

            print("Existing token is invalid or corrupted.")
            print("A new Google authorization is required.")

            credentials = None

    if credentials and credentials.expired and credentials.refresh_token:

        try:
            print("Refreshing Google OAuth token...")
            credentials.refresh(Request())

        except Exception as error:

            print(f"Token refresh failed: {error}")
            print("Starting a new Google authorization flow.")

            credentials = None

    if not credentials or not credentials.valid:

        if not credentials_path.exists():

            raise FileNotFoundError(
                f"Google credentials file not found: {credentials_path}"
            )

        print("\nOpening Google authorization in your browser...")

        flow = InstalledAppFlow.from_client_secrets_file(
            str(credentials_path),
            SCOPES
        )

        credentials = flow.run_local_server(port=0)

    token_path.write_text(
        credentials.to_json(),
        encoding="utf-8"
    )

    print("\nGoogle OAuth token saved successfully.")
    print(f"Token location: {token_path}")

    youtube = build(
        "youtube",
        "v3",
        credentials=credentials
    )

    return youtube


# ==================================================
# 9. PLAYLIST MANAGEMENT
# ==================================================

def create_playlist(youtube, course_title, config):

    cleaned_course = clean_text(course_title)

    body = {
        "snippet": {
            "title": cleaned_course,
            "description": build_playlist_description(
                cleaned_course
            )
        },
        "status": {
            "privacyStatus": config["playlist_privacy"]
        }
    }

    response = youtube.playlists().insert(
        part="snippet,status",
        body=body
    ).execute()

    return response["id"]


def playlist_contains_video(youtube, playlist_id, video_id):

    page_token = None

    while True:

        response = youtube.playlistItems().list(
            part="snippet",
            playlistId=playlist_id,
            maxResults=50,
            pageToken=page_token
        ).execute()

        for item in response.get("items", []):

            existing_id = (
                item.get("snippet", {})
                .get("resourceId", {})
                .get("videoId")
            )

            if existing_id == video_id:
                return True

        page_token = response.get("nextPageToken")

        if not page_token:
            return False


def add_to_playlist(youtube, playlist_id, video_id):

    if playlist_contains_video(youtube, playlist_id, video_id):

        print("  Already present in playlist.")
        return

    body = {
        "snippet": {
            "playlistId": playlist_id,
            "resourceId": {
                "kind": "youtube#video",
                "videoId": video_id
            }
        }
    }

    youtube.playlistItems().insert(
        part="snippet",
        body=body
    ).execute()


# ==================================================
# 10. VIDEO CONVERSION
# ==================================================

def convert_video(source, config):

    source = Path(source)

    temp_dir = Path(config["temp_folder"])
    temp_dir.mkdir(parents=True, exist_ok=True)

    target = temp_dir / f"{uuid.uuid4().hex}.mp4"

    ffmpeg = config["conversion"]["ffmpeg_path"]

    command = [
        ffmpeg,
        "-y",
        "-i", str(source),
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "22",
        "-c:a", "aac",
        "-b:a", "192k",
        "-movflags", "+faststart",
        str(target)
    ]

    subprocess.run(command, check=True)

    return str(target)


# ==================================================
# 11. API ERROR DETECTION
# ==================================================

def get_http_error_content(error):

    if not isinstance(error, HttpError):
        return ""

    try:
        return error.content.decode(
            "utf-8",
            errors="ignore"
        ).lower()

    except Exception:
        return ""


def is_daily_upload_quota_exceeded(error):
    """
    Specifically identifies YouTube's daily video upload quota error.

    It does not classify ordinary temporary HTTP 429 errors as
    daily quota exhaustion.
    """

    content = get_http_error_content(error)

    if not content:
        return False

    daily_quota_indicators = (
        "video uploads per day",
        "quota metric 'video uploads'",
        "quota metric \"video uploads\"",
        "uploadlimitexceeded"
    )

    if any(indicator in content for indicator in daily_quota_indicators):
        return True

    # Handle quotaExceeded responses when the response also identifies
    # the affected resource as a video upload.
    if (
        "quotaexceeded" in content
        and ("video" in content or "upload" in content)
    ):
        return True

    return False


def is_retryable_error(error):

    if isinstance(error, HttpError):

        status = error.resp.status
        content = get_http_error_content(error)

        # Never retry a known daily upload quota error.
        if is_daily_upload_quota_exceeded(error):
            return False

        if status in (429, 500, 502, 503, 504):
            return True

        if status == 403:

            return any(reason in content for reason in (
                "ratelimitexceeded",
                "userratelimitexceeded",
                "backenderror"
            ))

        return False

    return isinstance(error, OSError)


# ==================================================
# 12. UPLOAD ONE VIDEO
# ==================================================

def upload_video(youtube, video, config):

    original = Path(video["path"])
    extension = original.suffix.lower()

    conversion = config["conversion"]

    should_convert = (
        (extension == ".mkv" and conversion["convert_mkv"])
        or
        (extension == ".avi" and conversion["convert_avi"])
    )

    upload_path = str(original)
    temporary_file = None

    try:

        if should_convert:

            print("  Converting video to MP4...")

            temporary_file = convert_video(original, config)
            upload_path = temporary_file

        media = MediaFileUpload(
            upload_path,
            chunksize=(
                config["upload"]["chunk_size_mb"]
                * 1024 * 1024
            ),
            resumable=True
        )

        body = {
            "snippet": {
                "title": clean_video_title(video["title"]),
                "description": build_video_description(video),
                "categoryId": config["upload"]["category_id"]
            },
            "status": {
                "privacyStatus": config["privacy_status"]
            }
        }

        request = youtube.videos().insert(
            part="snippet,status",
            body=body,
            media_body=media
        )

        response = None
        attempts = 0

        while response is None:

            try:

                status, response = request.next_chunk()

                if status:

                    percentage = int(status.progress() * 100)

                    print(f"  Progress: {percentage}%")

            except Exception as error:

                # Check daily quota before generic retry handling.
                if is_daily_upload_quota_exceeded(error):

                    raise DailyUploadQuotaExceeded(
                        str(error)
                    ) from error

                if not is_retryable_error(error):
                    raise

                attempts += 1

                if attempts >= config["upload"]["retry_attempts"]:
                    raise

                delay = min(60, 2 ** attempts) + random.random()

                print(
                    f"  Temporary error. "
                    f"Retrying in {delay:.1f} seconds..."
                )

                time.sleep(delay)

        return response["id"]

    finally:

        if temporary_file and Path(temporary_file).exists():
            Path(temporary_file).unlink()


# ==================================================
# 13. UPLOAD PROCESS
# ==================================================

def run_upload(config, result, conn, test_limit=None):

    pending = []

    for course in result["courses"]:

        for video in course["videos"]:

            row = conn.execute("""
                SELECT *
                FROM videos
                WHERE file_path = ?
            """, (video["path"],)).fetchone()

            if not row:
                continue

            if (
                row["upload_status"] != "uploaded"
                or row["playlist_added"] == 0
            ):
                pending.append((course, video))

    if test_limit is not None:
        pending = pending[:test_limit]

    if not pending:

        print("\nNo pending videos.")
        return

    daily_limit = config["daily_upload_limit"]

    uploaded_today = get_daily_upload_count(conn, config)

    remaining = max(0, daily_limit - uploaded_today)

    print("\nDAILY UPLOAD STATUS")
    print("-" * 45)
    print(f"Date:             {local_today(config)}")
    print(f"Local daily limit: {daily_limit}")
    print(f"Uploaded today:   {uploaded_today}")
    print(f"Remaining local:  {remaining}")
    print(f"Pending videos:   {len(pending)}")

    if remaining == 0:

        print("\nLocal daily upload limit reached.")
        print("Run this application again tomorrow.")

        return

    print(f"\nVideo privacy: {config['privacy_status'].upper()}")
    print(f"Playlist privacy: {config['playlist_privacy'].upper()}")

    print(
        "\nNote: The local daily limit tracks successful uploads "
        "recorded by this script. YouTube enforces its own "
        "separate API quota."
    )

    answer = input(
        "\nType YES to start uploading: "
    ).strip()

    if answer != "YES":

        print("Upload cancelled.")
        return

    youtube = get_youtube_client(config)

    new_uploads = 0
    failures = 0
    quota_exhausted = False

    for course, video in pending:

        uploaded_today = get_daily_upload_count(conn, config)

        remaining = max(0, daily_limit - uploaded_today)

        file_path = video["path"]
        course_path = course["course_path"]

        row = conn.execute("""
            SELECT *
            FROM videos
            WHERE file_path = ?
        """, (file_path,)).fetchone()

        video_id = row["youtube_video_id"]

        if not video_id and remaining <= 0:

            print("\nLocal daily upload limit reached.")
            print("Remaining videos will be processed later.")

            break

        try:

            course_row = conn.execute("""
                SELECT playlist_id
                FROM courses
                WHERE course_path = ?
            """, (course_path,)).fetchone()

            playlist_id = course_row["playlist_id"]

            if not playlist_id:

                cleaned_course = clean_text(course["course"])

                print(
                    f"\nCreating playlist: {cleaned_course}"
                )

                playlist_id = create_playlist(
                    youtube,
                    cleaned_course,
                    config
                )

                conn.execute("""
                    UPDATE courses
                    SET playlist_id = ?
                    WHERE course_path = ?
                """, (playlist_id, course_path))

                conn.commit()

            # Upload only if this video has no YouTube ID.
            if not video_id:

                video_to_upload = dict(video)

                video_to_upload["title"] = clean_video_title(
                    row["video_title"]
                )

                print(
                    f"\nUploading: {video_to_upload['title']}"
                )

                video_id = upload_video(
                    youtube,
                    video_to_upload,
                    config
                )

                record_successful_upload(
                    conn,
                    file_path,
                    video_id,
                    config
                )

                new_uploads += 1

                uploaded_today = get_daily_upload_count(
                    conn,
                    config
                )

                print(
                    f"  Uploaded successfully: {video_id}"
                )

                print(
                    f"  Daily progress: "
                    f"{uploaded_today}/{daily_limit} "
                    "(local counter)"
                )

            # Recover playlist insertion for already-uploaded videos.
            row = conn.execute("""
                SELECT playlist_added
                FROM videos
                WHERE file_path = ?
            """, (file_path,)).fetchone()

            if not row["playlist_added"]:

                add_to_playlist(
                    youtube,
                    playlist_id,
                    video_id
                )

                conn.execute("""
                    UPDATE videos
                    SET playlist_added = 1,
                        error_message = NULL
                    WHERE file_path = ?
                """, (file_path,))

                conn.commit()

                print("  Added to course playlist.")

        except DailyUploadQuotaExceeded as error:

            quota_exhausted = True

            print("\n" + "=" * 55)
            print("YOUTUBE DAILY VIDEO UPLOAD QUOTA EXHAUSTED")
            print("=" * 55)

            print(
                "\nYouTube has rejected this upload because "
                "the daily video upload quota is exhausted."
            )

            print(
                "\nThe uploader will stop immediately. "
                "No more videos will be attempted in this session."
            )

            print(
                "\nThis video has NOT been marked as failed. "
                "It remains pending for a later run."
            )

            print(f"\nYouTube response: {error}")

            break

        except Exception as error:

            failures += 1

            conn.execute("""
                UPDATE videos
                SET error_message = ?
                WHERE file_path = ?
            """, (str(error)[:2000], file_path))

            conn.commit()

            print(f"  FAILED: {error}")

    # Final summary.
    print("\n" + "=" * 50)
    print("UPLOAD SESSION SUMMARY")
    print("=" * 50)

    print(f"New successful uploads: {new_uploads}")
    print(f"Other failures:         {failures}")

    print(
        f"Daily successful total: "
        f"{get_daily_upload_count(conn, config)}"
    )

    print(f"Local daily limit:      {daily_limit}")

    if quota_exhausted:

        print("\nStatus: STOPPED - YouTube daily quota exhausted")

        print(
            "Quota-blocked videos remain pending. "
            "Run the uploader again after the quota resets."
        )

    else:

        print("\nStatus: Upload session completed.")


# ==================================================
# 14. UPLOAD HISTORY REPORT
# ==================================================

def print_history(conn, config):

    today = local_today(config)

    count = get_daily_upload_count(conn, config)

    total_uploaded = conn.execute("""
        SELECT COUNT(*)
        FROM videos
        WHERE upload_status = 'uploaded'
    """).fetchone()[0]

    pending = conn.execute("""
        SELECT COUNT(*)
        FROM videos
        WHERE upload_status != 'uploaded'
           OR playlist_added = 0
    """).fetchone()[0]

    failed = conn.execute("""
        SELECT COUNT(*)
        FROM videos
        WHERE error_message IS NOT NULL
          AND error_message != ''
    """).fetchone()[0]

    print("\nUPLOAD HISTORY")
    print("-" * 45)

    print(f"Date:               {today}")
    print(f"Uploaded today:     {count}")
    print(f"Daily local limit:  {config['daily_upload_limit']}")
    print(f"Total uploaded:     {total_uploaded}")
    print(f"Pending/recovery:   {pending}")
    print(f"Failed uploads:     {failed}")


# ==================================================
# 15. MAIN
# ==================================================

def main():

    parser = argparse.ArgumentParser(
        description="YouTube Course Uploader"
    )

    parser.add_argument(
        "command",
        choices=["scan", "report", "preview", "upload", "history"]
    )

    parser.add_argument(
        "--limit",
        type=int,
        help="Maximum number of videos to process in this run"
    )

    parser.add_argument(
        "--course",
        type=str,
        help=(
            "Preview only the course with this exact "
            "folder name (case-insensitive)"
        )
    )

    args = parser.parse_args()

    if args.course and args.command != "preview":

        parser.error(
            "--course can only be used with the preview command"
        )

    if args.limit is not None and args.limit < 1:

        parser.error("--limit must be greater than zero")

    config = load_config()

    conn = initialize_database(
        config["database_path"]
    )

    try:

        if args.command == "history":

            print_history(conn, config)
            return

        result = scan_library(
            config["source_folder"],
            source_is_course=config["source_is_course"]
        )

        register_scan(conn, result)

        if args.command in ("scan", "report"):

            print_report(result)

            print("\nScan completed. Nothing uploaded.")

        elif args.command == "preview":

            courses_to_preview = result["courses"]

            if args.course:

                requested_course = args.course.casefold()

                courses_to_preview = [
                    course
                    for course in result["courses"]
                    if course["course"].casefold() == requested_course
                    or Path(course["course_path"]).name.casefold()
                    == requested_course
                ]

                if not courses_to_preview:

                    available_courses = sorted(
                        {
                            course["course"]
                            for course in result["courses"]
                        },
                        key=natural_key
                    )

                    print(f"\nCourse not found: {args.course}")

                    print(
                        f"Courses available: {len(available_courses)}"
                    )

                    print(
                        "Use the exact course folder name "
                        "(case-insensitive)."
                    )

                    return

            preview_result = dict(result)

            preview_result["courses"] = courses_to_preview

            print_report(preview_result)

            print("\nUPLOAD PREVIEW")
            print("=" * 55)

            for course in courses_to_preview:

                playlist_title = clean_text(course["course"])

                print(
                    f"\nPLAYLIST: {playlist_title} "
                    f"[{config['playlist_privacy'].upper()}]"
                )

                print("Playlist description:")

                print(
                    "  " + build_playlist_description(
                        playlist_title
                    )
                )

                for video in course["videos"]:

                    title = clean_video_title(video["title"])

                    if video["section"]:
                        title = (
                            f"{clean_text(video['section'])} - {title}"
                        )

                    print(f"\n  VIDEO: {title}")

                    print("  DESCRIPTION:")

                    description = build_video_description(video)

                    for line in description.splitlines():
                        print(f"    {line}")

            print("\nPreview completed. Nothing uploaded.")

        elif args.command == "upload":

            print_report(result)

            run_upload(
                config,
                result,
                conn,
                test_limit=args.limit
            )

    finally:

        conn.close()


if __name__ == "__main__":
    main()
