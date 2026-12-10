import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import requests

DEFAULT_CHANNEL_ID = "UCL2YKuCaQ-VjM4Okqrz70Eg"  # @tianyeteeye
FB_GRAPH_VERSION = "v25.0"
MAX_POSTED_IDS = 300

GEMINI_MODELS = [
    "gemini-flash-lite-latest",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-latest",
]

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def redact(text: str, secrets: list[str]) -> str:
    res = text
    for s in secrets:
        if s and len(s) >= 6:
            res = res.replace(s, "[REDACTED]")
    return res


def fetch_rss_entries(channel_id: str) -> list[dict[str, Any]]:
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=20)
            r.raise_for_status()
            root = ET.fromstring(r.text)
            ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
            entries: list[dict[str, Any]] = []
            for entry in root.findall("atom:entry", ns):
                vid = (entry.findtext("yt:videoId", default="", namespaces=ns) or "").strip()
                title = (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
                published = (entry.findtext("atom:published", default="", namespaces=ns) or "").strip()
                link_el = entry.find("atom:link", ns)
                href = link_el.attrib.get("href") if link_el is not None else f"https://www.youtube.com/watch?v={vid}"
                if vid:
                    entries.append({
                        "id": vid,
                        "title": title,
                        "url": href,
                        "published": published,
                    })
            # Sort oldest -> newest chronologically
            entries.sort(key=lambda e: e["published"])
            return entries
        except Exception as exc:
            last_err = exc
            if attempt < 4:
                time.sleep(min(15.0, 2.0 * (attempt + 1)))

    # Fallback: YouTube uploads playlist via yt-dlp when RSS returns transient 503
    print(f"[warn] YouTube RSS unavailable ({last_err}); trying uploads playlist fallback...", file=sys.stderr)
    uploads_playlist = f"UU{channel_id[2:]}" if channel_id.startswith("UC") else ""
    if uploads_playlist:
        try:
            proc = subprocess.run(
                [
                    sys.executable, "-m", "yt_dlp",
                    "--flat-playlist", "--dump-single-json",
                    "--playlist-end", "15",
                    f"https://www.youtube.com/playlist?list={uploads_playlist}",
                ],
                capture_output=True, text=True, timeout=60,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                raw_entries = [x for x in (data.get("entries") or []) if isinstance(x, dict) and x.get("id")]
                # Playlist returns newest first -> reverse to oldest -> newest
                raw_entries.reverse()
                return [
                    {
                        "id": str(x["id"]),
                        "title": str(x.get("title") or ""),
                        "url": str(x.get("url") or f"https://www.youtube.com/watch?v={x['id']}"),
                        "published": str(x.get("upload_date") or ""),
                    }
                    for x in raw_entries
                ]
        except Exception as fb_exc:
            print(f"[warn] Uploads playlist fallback failed: {fb_exc}", file=sys.stderr)

    raise RuntimeError(f"Failed to fetch YouTube RSS feed: {last_err}")


def download_youtube_video(item: dict[str, Any], work_dir: Path, cookies_path: Path | None) -> Path:
    out_tmpl = str(work_dir / "raw.%(ext)s")
    fmt = "bv*[height>=1080]+ba/bv*[width>=720]+ba/bv*[height>=720]+ba/bv*+ba/b"
    urls = [item["url"], f"https://www.youtube.com/watch?v={item['id']}"]

    has_cookies = bool(cookies_path and cookies_path.exists())
    attempts: list[tuple[bool, str | None]] = (
        [
            (True, None),
            (True, "web,mweb"),
            (True, "tv,web_safari"),
            (True, "tv_simply"),
            (False, "mweb"),
            (False, "android_vr"),
            (False, "tv"),
            (False, "web"),
        ]
        if has_cookies
        else [(False, None), (False, "mweb"), (False, "android_vr"), (False, "tv"), (False, "tv_simply"), (False, "tv,web_safari")]
    )
    last_err = ""
    for url in dict.fromkeys(urls):
        for use_cookies, profile in attempts:
            for f in work_dir.glob("raw.*"):
                f.unlink(missing_ok=True)
            cmd = [
                sys.executable, "-m", "yt_dlp",
                "--no-playlist",
                "--no-write-subs",
                "--no-write-auto-subs",
                "--remote-components", "ejs:github",
                "--merge-output-format", "mp4",
                "-S", "res:1080,fps,vcodec:h264,acodec:m4a",
                "-f", fmt,
                "--retries", "3",
                "--socket-timeout", "20",
                "-o", out_tmpl,
            ]
            if use_cookies and cookies_path:
                cmd.extend(["--cookies", str(cookies_path)])
            if profile:
                cmd.extend(["--extractor-args", f"youtube:player_client={profile}"])
            cmd.append(url)

            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if proc.returncode == 0:
                files = sorted(work_dir.glob("raw.*"), key=lambda p: p.stat().st_size, reverse=True)
                for f in files:
                    if f.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov") and f.stat().st_size > 0:
                        return f
            last_err = (proc.stderr or proc.stdout or "yt-dlp failed")[-500:]
            err_lower = last_err.lower()
            if "not a bot" in err_lower or "sign in to confirm" in err_lower:
                print(f"[warn] yt-dlp bot check (cookies={use_cookies}, profile={profile}): trying next...", file=sys.stderr)
                continue
            print(f"[warn] yt-dlp failed (cookies={use_cookies}, profile={profile}): {last_err[-240:]}", file=sys.stderr)
            time.sleep(1.5)

    err_lower = last_err.lower()
    if "not a bot" in err_lower or "sign in to confirm" in err_lower:
        label = "YOUTUBE_COOKIES_EXPIRED" if has_cookies else "YOUTUBE_BOT_CHECK"
        raise RuntimeError(f"{label}: YouTube blocked download: {last_err}")
    raise RuntimeError(f"Failed to download YouTube video {item['id']}: {last_err}")


def probe_media(path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "stream=codec_type,width,height:stream_tags:format=duration:format_tags",
        "-of", "json", str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    info: dict[str, Any] = {"duration": 0.0, "width": 0, "height": 0, "has_audio": False, "format_tags": {}, "stream_tags": []}
    if proc.returncode != 0:
        return info
    try:
        data = json.loads(proc.stdout)
        fmt = data.get("format") or {}
        info["duration"] = float(fmt.get("duration") or 0.0)
        info["format_tags"] = fmt.get("tags") or {}
        for st in data.get("streams") or []:
            if st.get("tags"):
                info["stream_tags"].append({st.get("codec_type"): st.get("tags")})
            if st.get("codec_type") == "video" and not info["width"]:
                info["width"] = int(st.get("width") or 0)
                info["height"] = int(st.get("height") or 0)
            elif st.get("codec_type") == "audio":
                info["has_audio"] = True
    except Exception:
        pass
    return info


def polish_and_strip_metadata(raw_path: Path, work_dir: Path) -> tuple[Path, dict[str, Any]]:
    meta = probe_media(raw_path)
    out_path = work_dir / "final_reel.mp4"
    w, h = meta["width"], meta["height"]

    # Guarantee exact >=720p on the shortest side, even after the 4% subtle zoom/crop
    if w > 0 and h > 0:
        if min(w, h) < 720:
            up = 720.0 / float(min(w, h))
            target_w = max(720, int(round(w * up / 2.0)) * 2)
            target_h = max(720, int(round(h * up / 2.0)) * 2)
        else:
            target_w = (w // 2) * 2
            target_h = (h // 2) * 2
        zoom_w = int(round(target_w * 1.04 / 2.0)) * 2
        zoom_h = int(round(target_h * 1.04 / 2.0)) * 2
        vf = (
            f"scale={zoom_w}:{zoom_h}:flags=lanczos,"
            f"crop={target_w}:{target_h},"
            "eq=contrast=1.05:saturation=1.08:brightness=0.01,"
            "unsharp=3:3:0.4"
        )
        fallback_vf = f"scale={target_w}:{target_h}:flags=lanczos"
    else:
        vf = (
            "scale=trunc(iw*1.04/2)*2:trunc(ih*1.04/2)*2:flags=lanczos,"
            "crop=trunc(iw/2)*2:trunc(ih/2)*2,"
            "eq=contrast=1.05:saturation=1.08:brightness=0.01,"
            "unsharp=3:3:0.4"
        )
        fallback_vf = "scale=trunc(iw/2)*2:trunc(ih/2)*2:flags=lanczos"
    bitexact_strip = [
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-dn", "-sn",
        "-map_metadata", "-1",
        "-map_metadata:s:v", "-1",
        "-map_metadata:s:a", "-1",
        "-map_chapters", "-1",
        "-fflags", "+bitexact",
        "-flags:v", "+bitexact",
        "-flags:a", "+bitexact",
    ]
    cmd = [
        "ffmpeg", "-y", "-i", str(raw_path),
        *bitexact_strip,
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
    ]
    if meta["has_audio"]:
        cmd.extend(["-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "192k"])
    else:
        cmd.append("-an")
    cmd.extend(["-movflags", "+faststart", str(out_path)])

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=420)
    if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        fallback_cmd = [
            "ffmpeg", "-y", "-i", str(raw_path),
            *bitexact_strip,
            "-vf", fallback_vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
            *(["-c:a", "aac", "-b:a", "192k"] if meta["has_audio"] else ["-an"]),
            "-movflags", "+faststart", str(out_path),
        ]
        fb = subprocess.run(fallback_cmd, capture_output=True, text=True, timeout=420)
        if fb.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
            raise RuntimeError(f"FFmpeg encode failed: {(fb.stderr or proc.stderr or '')[-300:]}")

    final_meta = probe_media(out_path)
    print(
        f"[info] Output quality={final_meta['width']}x{final_meta['height']} "
        f"format_tags={final_meta['format_tags']} stream_tags={final_meta['stream_tags']}"
    )
    return out_path, final_meta


def strip_cjk(text: str) -> str:
    cleaned = re.sub(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]+", "", text or "")
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def extract_video_keyframes(video_path: Path, work_dir: Path, duration: float, count: int = 6) -> list[str]:
    dur = max(duration or 0.0, 2.0)
    frames_b64: list[str] = []
    for idx in range(count):
        ts = max(0.2, min(dur - 0.2, dur * (0.08 + 0.84 * (idx / max(count - 1, 1)))))
        out_jpg = work_dir / f"keyframe_{idx:02d}.jpg"
        proc = subprocess.run(
            ["ffmpeg", "-y", "-ss", f"{ts:.2f}", "-i", str(video_path), "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "6", str(out_jpg)],
            capture_output=True, text=True, timeout=20,
        )
        if proc.returncode == 0 and out_jpg.exists() and out_jpg.stat().st_size > 0:
            frames_b64.append(base64.b64encode(out_jpg.read_bytes()).decode("ascii"))
    return frames_b64


def format_caption_and_hashtags(raw_text: str) -> str:
    cleaned = strip_cjk(raw_text)
    raw_tags = re.findall(r"#[A-Za-z0-9_]+", cleaned)
    body = re.sub(r"#[A-Za-z0-9_]+", "", cleaned)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in body.splitlines() if ln.strip()]
    body_text = "\n".join(lines[:3]).strip() or "Wait until the very last second—nobody saw that coming!\nWould you have kept your cool right there or walked away?"

    seen_tags: set[str] = set()
    tags: list[str] = []
    for tag in raw_tags:
        low = tag.lower()
        if low not in seen_tags:
            seen_tags.add(low)
            tags.append(tag)
        if len(tags) == 5:
            break

    for default_tag in ("#comedy", "#unexpected", "#funnyvideos", "#reels"):
        if len(tags) >= 4:
            break
        if default_tag.lower() not in seen_tags:
            seen_tags.add(default_tag.lower())
            tags.append(default_tag)

    return f"{body_text}\n\n{' '.join(tags[:5])}"[:1900]


def generate_usa_caption(
    chinese_title: str,
    video_path: Path,
    work_dir: Path,
    duration: float,
    gemini_key: str | None,
    secrets: list[str],
) -> str:
    prompt = (
        "Watch these chronological frames from the video AND read the Chinese title, then write a HIGH-ACTION, high-performing 100% USA English Facebook Reels caption.\n"
        "Requirements:\n"
        "- Describe the real action/twist visible in the video frames—do NOT guess unseen details.\n"
        "- Line 1: Short, punchy scroll-stopping hook highlighting the funniest/wildest moment.\n"
        "- Line 2: High-action conversational question or relatable scenario that sparks authentic debate/shares (e.g. 'Whose fault is this—driver or mechanic?' or 'Would you stay calm here or lose it?').\n"
        "- Blank line, then STRICTLY 4 to 5 super-relevant niche English hashtags matching what happens in the video (NEVER more than 5 hashtags!).\n"
        "- Strictly Facebook Monetization & Policy-Safe: ZERO engagement bait words ('like', 'share', 'comment', 'follow', 'subscribe', 'tag someone').\n"
        "- ZERO Chinese/CJK characters and ZERO URLs.\n"
        "Return ONLY the final caption and 4-5 hashtags.\n\n"
        f"Chinese title: {chinese_title}"
    )
    if gemini_key:
        frames_b64 = extract_video_keyframes(video_path, work_dir, duration, count=6)
        parts: list[dict[str, Any]] = [{"inline_data": {"mime_type": "image/jpeg", "data": b}} for b in frames_b64]
        parts.append({"text": prompt})
        for model in GEMINI_MODELS:
            for attempt in range(2):
                try:
                    r = requests.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        headers={"Content-Type": "application/json", "x-goog-api-key": gemini_key},
                        json={
                            "contents": [{"parts": parts}],
                            "generationConfig": {"maxOutputTokens": 1024, "temperature": 0.75},
                        },
                        timeout=30,
                    )
                    if r.status_code == 200:
                        data = r.json()
                        cand = (data.get("candidates") or [{}])[0]
                        finish_reason = cand.get("finishReason")
                        text_parts = [
                            p.get("text", "")
                            for p in (cand.get("content") or {}).get("parts") or []
                            if isinstance(p, dict) and not p.get("thought") and p.get("text")
                        ]
                        raw = "\n".join(text_parts).strip()
                        has_tags = len(re.findall(r"#[A-Za-z0-9_]+", raw)) >= 2
                        formatted = format_caption_and_hashtags(raw)
                        if finish_reason == "STOP" and has_tags and len(formatted) >= 35:
                            print(f"[info] Caption generated with {model} (frames={len(frames_b64)}).")
                            return formatted
                        print(f"[warn] Gemini {model} incomplete output (finish={finish_reason}, tags={has_tags}); trying next...", file=sys.stderr)
                        break
                    elif r.status_code in (429, 500, 503):
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    else:
                        break
                except Exception as exc:
                    print(f"[warn] Gemini {model} failed: {redact(str(exc), secrets)}", file=sys.stderr)
                    break

    translated = ""
    if chinese_title:
        try:
            from deep_translator import GoogleTranslator
            translated = GoogleTranslator(source="auto", target="en").translate(chinese_title[:800]) or ""
        except Exception as exc:
            print(f"[warn] deep-translator fallback error: {exc}", file=sys.stderr)
    cleaned_en = strip_cjk(translated) or "Wait until the very last second—nobody saw that coming!"
    return format_caption_and_hashtags(
        f"{cleaned_en}\nWould you stay calm if this happened right in front of you?\n\n#comedy #unexpected #funnyvideos #reels"
    )


def rewind_file_kwargs(kwargs: dict[str, Any]) -> None:
    d = kwargs.get("data")
    if hasattr(d, "seek"):
        d.seek(0)
    f = kwargs.get("files")
    if isinstance(f, dict):
        for val in f.values():
            if isinstance(val, tuple) and len(val) >= 2 and hasattr(val[1], "seek"):
                val[1].seek(0)
            elif hasattr(val, "seek"):
                val.seek(0)


def fb_post(url: str, secrets: list[str], **kwargs: Any) -> dict[str, Any]:
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            rewind_file_kwargs(kwargs)
            r = requests.post(url, **kwargs)
            data = r.json() if r.content else {}
            if r.status_code >= 400 or "error" in data:
                raise RuntimeError(f"FB API HTTP {r.status_code}: {data.get('error', {}).get('message') or r.text[:250]}")
            return data
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(2 * (2**attempt))
    raise RuntimeError(redact(str(last_err), secrets))


def publish_reel_or_video(page_id: str, page_token: str, mp4_path: Path, caption: str, meta: dict[str, Any], secrets: list[str]) -> tuple[str, str]:
    dur = meta.get("duration") or 0.0
    w, h = meta.get("width") or 0, meta.get("height") or 0
    prefer_reels = dur <= 90.0 and (h >= w or w == 0)

    if prefer_reels:
        try:
            start = fb_post(
                f"https://graph.facebook.com/{FB_GRAPH_VERSION}/{page_id}/video_reels",
                secrets,
                data={"upload_phase": "start", "access_token": page_token},
                timeout=30,
            )
            vid = start["video_id"]
            up_url = start.get("upload_url") or f"https://rupload.facebook.com/video-upload/{FB_GRAPH_VERSION}/{vid}"
            fsize = mp4_path.stat().st_size
            with mp4_path.open("rb") as fh:
                up = fb_post(
                    up_url,
                    secrets,
                    headers={"Authorization": f"OAuth {page_token}", "offset": "0", "file_size": str(fsize)},
                    data=fh,
                    timeout=300,
                )
            if up.get("success") is False:
                raise RuntimeError(f"Reels upload unsuccessful: {up}")
            fin = fb_post(
                f"https://graph.facebook.com/{FB_GRAPH_VERSION}/{page_id}/video_reels",
                secrets,
                data={"upload_phase": "finish", "video_id": str(vid), "video_state": "PUBLISHED", "description": caption, "access_token": page_token},
                timeout=60,
            )
            if fin.get("success") is False:
                raise RuntimeError(f"Reels finish unsuccessful: {fin}")
            return str(vid), f"https://www.facebook.com/reel/{vid}"
        except Exception as exc:
            print(f"[warn] Reels API failed ({redact(str(exc), secrets)}), falling back to Page Videos API", file=sys.stderr)

    with mp4_path.open("rb") as fh:
        res = fb_post(
            f"https://graph.facebook.com/{FB_GRAPH_VERSION}/{page_id}/videos",
            secrets,
            data={"description": caption, "access_token": page_token},
            files={"source": (mp4_path.name, fh, "video/mp4")},
            timeout=300,
        )
    vid = str(res.get("id") or "published")
    return vid, f"https://www.facebook.com/{page_id}/videos/{vid}"


def load_posted_ids(path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        return [str(x) for x in json.loads(path.read_text(encoding="utf-8")).get("posted_ids", []) if x]
    except Exception:
        return []


def save_posted_ids(path: Path, ids: list[str]) -> None:
    path.write_text(json.dumps({"posted_ids": ids[-MAX_POSTED_IDS:]}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def deliver_item(
    item: dict[str, Any],
    page_id: str,
    page_token: str,
    gemini_key: str | None,
    cookies_path: Path | None,
    secrets: list[str],
) -> None:
    with tempfile.TemporaryDirectory(prefix="yt_fb_") as tmp:
        work_dir = Path(tmp)
        raw_mp4 = download_youtube_video(item, work_dir, cookies_path)
        final_mp4, meta = polish_and_strip_metadata(raw_mp4, work_dir)
        caption = generate_usa_caption(item["title"], final_mp4, work_dir, meta["duration"], gemini_key, secrets)
        fb_id, fb_url = publish_reel_or_video(page_id, page_token, final_mp4, caption, meta, secrets)
        size_mb = final_mp4.stat().st_size / (1024 * 1024)
        print(
            f"[ok] Published YT {item['id']} ({meta['width']}x{meta['height']}, {size_mb:.2f} MB, {meta['duration']:.1f}s) "
            f"-> FB {fb_id} ({fb_url})"
        )


def main() -> int:
    channel_id = os.environ.get("YT_CHANNEL_ID", DEFAULT_CHANNEL_ID).strip()
    page_id = os.environ.get("FB_PAGE_ID", "").strip()
    page_token = os.environ.get("FB_PAGE_TOKEN", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip() or None
    yt_cookies = os.environ.get("YT_COOKIES", "").strip() or None
    force_test_latest = os.environ.get("FORCE_TEST_LATEST", "").strip().lower() in ("1", "true", "yes")
    posted_path = Path(os.environ.get("POSTED_IDS_FILE", Path(__file__).resolve().parent / "posted_ids.json"))

    if not page_id or not page_token:
        print("Error: FB_PAGE_ID and FB_PAGE_TOKEN environment variables are required.", file=sys.stderr)
        return 1

    secrets = [page_token, gemini_key or "", yt_cookies or ""]
    cookies_file: Path | None = None
    try:
        if yt_cookies:
            fd, tmp_name = tempfile.mkstemp(prefix="yt_cookies_", suffix=".txt")
            os.close(fd)
            cookies_file = Path(tmp_name)
            cookies_file.write_text(yt_cookies, encoding="utf-8")

        entries = fetch_rss_entries(channel_id)
        if not entries:
            print("[info] No entries found in YouTube RSS feed.")
            return 0

        posted_ids = load_posted_ids(posted_path)
        seen = set(posted_ids)

        if force_test_latest:
            newest = entries[-1]
            print(f"[info] force_test_latest: publishing newest YT {newest['id']} and marking {len(entries)} seen.")
            deliver_item(newest, page_id, page_token, gemini_key, cookies_file, secrets)
            merged = list(dict.fromkeys([*posted_ids, *[e["id"] for e in entries]]))
            save_posted_ids(posted_path, merged)
            return 0

        if not posted_ids:
            newest = entries[-1]
            print(f"[info] First-run bootstrap: delivering {newest['id']} and marking {len(entries) - 1} older seen.")
            deliver_item(newest, page_id, page_token, gemini_key, cookies_file, secrets)
            ordered = [e["id"] for e in entries if e["id"] != newest["id"]] + [newest["id"]]
            save_posted_ids(posted_path, ordered)
            return 0

        unseen = [e for e in entries if e["id"] not in seen]
        if not unseen:
            print(f"[info] No new YouTube videos (checked {len(entries)}).")
            return 0

        print(f"[info] Found {len(unseen)} new YouTube video(s).")
        for entry in unseen:
            deliver_item(entry, page_id, page_token, gemini_key, cookies_file, secrets)
            posted_ids.append(entry["id"])
            save_posted_ids(posted_path, posted_ids)

        return 0
    finally:
        if cookies_file and cookies_file.exists():
            cookies_file.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
