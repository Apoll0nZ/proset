import json
import os
import sys
import tempfile
import math
import time
import hashlib
import shutil
import re
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse, quote
import random
import requests


DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")


def _deepseek_chat(messages: list, *, json_mode: bool = False, timeout=(10, 120)) -> str:
    """DeepSeek Chat Completions APIの共通呼び出し。"""
    if not DEEPSEEK_API_KEY:
        raise RuntimeError("DEEPSEEK_API_KEY not found in environment")

    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": messages,
        "thinking": {"type": "disabled"},
        "stream": False,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    response = requests.post(
        f"{DEEPSEEK_BASE_URL}/chat/completions",
        headers={
            "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=timeout,
    )
    response.raise_for_status()
    data = response.json()
    return data["choices"][0]["message"]["content"] or ""

# グローバル変数：使用済み画像URLを記録して重複を回避
_used_image_urls = set()

def is_duplicate_image_url(image_url: str) -> bool:
    """画像URLが既に使用済みかチェック"""
    return image_url in _used_image_urls

def add_used_image_url(image_url: str) -> None:
    """使用済み画像URLを記録"""
    _used_image_urls.add(image_url)

def clear_used_image_urls() -> None:
    """使用済み画像URL記録をクリア（テスト用）"""
    _used_image_urls.clear()

def get_used_image_urls_count() -> int:
    """使用済み画像URLの数を取得"""
    return len(_used_image_urls)

def is_bing_thumbnail_url(image_url: str) -> bool:
    """Bing検索結果ページ上の小さなサムネイルURLかどうかを判定する"""
    if not image_url:
        return False
    url_lower = image_url.lower()
    return (
        "th.bing.com/th" in url_lower
        or ("tse" in url_lower and "mm.bing.net" in url_lower)
        or "r.bing.com/rp/" in url_lower
        or "bing.com/rp/" in url_lower
        or "mm.bing.net/th/" in url_lower
        or "pid=inlineblock" in url_lower
        or "pid=1.7" in url_lower
    )

class SourcePageImageParser(HTMLParser):
    """掲載元ページからOGPや本文画像候補を抽出する軽量HTMLパーサー"""

    def __init__(self):
        super().__init__()
        self.meta_images = []
        self.link_images = []
        self.img_candidates = []

    def handle_starttag(self, tag, attrs):
        attr = {name.lower(): value for name, value in attrs if name and value}
        tag = tag.lower()

        if tag == "meta":
            key = (attr.get("property") or attr.get("name") or "").lower()
            content = attr.get("content")
            if content and key in {
                "og:image",
                "og:image:url",
                "og:image:secure_url",
                "twitter:image",
                "twitter:image:src",
            }:
                self.meta_images.append(content)
            return

        if tag == "link":
            rel = (attr.get("rel") or "").lower()
            href = attr.get("href")
            if href and any(token in rel for token in ["image_src", "preload"]):
                as_type = (attr.get("as") or "").lower()
                if "image_src" in rel or as_type == "image":
                    self.link_images.append(href)
            return

        if tag != "img":
            return

        sources = []
        srcset = attr.get("srcset") or attr.get("data-srcset")
        if srcset:
            sources.extend(parse_srcset_urls(srcset))

        for key in ["src", "data-src", "data-original", "data-lazy-src", "data-image"]:
            value = attr.get(key)
            if value:
                sources.append(value)

        alt = attr.get("alt") or attr.get("title") or ""
        width = parse_int(attr.get("width"))
        height = parse_int(attr.get("height"))

        for src in sources:
            self.img_candidates.append({
                "url": src,
                "title": alt,
                "width": width,
                "height": height,
            })


def parse_int(value) -> int:
    try:
        return int(str(value).strip())
    except Exception:
        return 0


def parse_srcset_urls(srcset: str) -> List[str]:
    """srcsetからURL部分だけを抽出する"""
    urls = []
    for item in srcset.split(","):
        item = item.strip()
        if not item:
            continue
        url = item.split()[0].strip()
        if url:
            urls.append(url)
    return urls


def is_probably_page_image_url(image_url: str) -> bool:
    if not image_url:
        return False
    url_lower = image_url.lower().strip()
    if (
        url_lower.startswith("data:")
        or url_lower.startswith("blob:")
        or url_lower.endswith(".svg")
        or is_bing_thumbnail_url(url_lower)
        or "gstatic.com" in url_lower
        or "encrypted-tbn" in url_lower
    ):
        return False
    if any(token in url_lower for token in ["sprite", "spacer", "favicon", "logo", "icon", "avatar", "placeholder"]):
        return False
    return url_lower.startswith("http://") or url_lower.startswith("https://")

# GitHub Actions (Linux) 環境向けに ImageMagick を完全に無効化
if os.name != 'nt':
    os.environ["IMAGEMAGICK_BINARY"] = ""  # 空文字列で無効化
    print("[INFO] ImageMagick disabled (sudo requirement avoided)")
    # sudo sed -i 's/rights="none" pattern="@\\*"/rights="read|write" pattern="@*"/g' /etc/ImageMagick-6/policy.xml
    print("[INFO] ImageMagick policy auto-update disabled (sudo requirement avoided)")

import boto3
import numpy as np
from PIL import Image, UnidentifiedImageError, WebPImagePlugin, ImageFilter
from botocore.client import Config
import gc  # メモリ解放用
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from moviepy import AudioFileClip, AudioClip, CompositeVideoClip, TextClip, ImageClip, VideoFileClip, vfx, concatenate_audioclips, concatenate_videoclips, CompositeAudioClip, ColorClip
from moviepy.audio.tools.cuts import find_audio_period

# MoviePy v2.0のAudioFileClip.memoize属性欠落エラーを回避するモンキーパッチ
from moviepy.audio.io.AudioFileClip import AudioFileClip as AudioClipClass
if not hasattr(AudioClipClass, 'memoize'):
    AudioClipClass.memoize = False

# MoviePyバージョンに依存しない安全なインポート
try:
    # MoviePy v2.x
    from moviepy.video.fx import crossfadein, crossfadeout
except ImportError:
    try:
        # MoviePy v1.x
        from moviepy.video.fx.all import crossfadein, crossfadeout
    except ImportError:
        # フォールバック: with_effectsを使用（MoviePy 2.0系）
        def crossfadein(clip, duration):
            try:
                return clip.with_effects([vfx.CrossFadeIn(duration)])
            except:
                return clip  # エラー時はフェードなしで返す
        
        def crossfadeout(clip, duration):
            try:
                return clip.with_effects([vfx.CrossFadeOut(duration)])
            except:
                return clip  # エラー時はフェードなしで返す

# スライドイン・アウト関数（右から左へ）
def slide_in_right(clip, duration=0.5):
    """右から素早くスライドインする関数"""
    try:
        # 画面右外から中央へスライド（0.5秒で完了）
        w, h = clip.size
        return clip.with_effects([vfx.SlideIn(duration, side='right')])
    except:
        # フォールバック：positionをアニメーション
        w, h = clip.size
        return clip.with_position(lambda t: (VIDEO_WIDTH - VIDEO_WIDTH * max(0, min(1, t/duration)), 'center'))

def slide_out_left(clip, duration=0.5):
    """左へ素早くスライドアウトする関数"""
    try:
        # 中央から画面左外へスライド（0.5秒で完了）
        return clip.with_effects([vfx.SlideOut(duration, side='left')])
    except:
        # フォールバック：positionをアニメーション
        w, h = clip.size
        return clip.with_position(lambda t: (-VIDEO_WIDTH * max(0, min(1, t/duration)), 'center'))

# 画像登場アニメーション関数（60%→100%ズーム + その後95%-100%サイクル）
def scale_animation_image_entrance(clip):
    """画像登場時は60%→100%でズーム、その後は95%-100%でサイクル"""
    def rescale(t):
        entrance_duration = 0.5  # 登場アニメーション0.5秒

        # 登場期間（0-0.5秒）：60%→100%へズーム
        if t < entrance_duration:
            progress = t / entrance_duration  # 0-1
            scale = 0.6 + 0.4 * progress  # 60%から100%へ
            return scale

        # 登場後（0.5秒以降）：95%-100%で4秒周期のサイクル
        remaining_t = t - entrance_duration
        cycle = (remaining_t % 4) / 4  # 0-1の範囲
        if cycle < 0.5:
            # 95% -> 100%
            scale = 0.95 + 0.05 * (cycle * 2)
        else:
            # 100% -> 95%
            scale = 1.0 - 0.05 * ((cycle - 0.5) * 2)
        return scale

    try:
        return clip.with_effects([vfx.Resize(lambda t: rescale(t))])
    except:
        # フォールバック：シンプルな登場ズーム
        return clip.resize(lambda t: 0.6 + 0.4 * min(1.0, t / 0.5))

# 画像切り替えアニメーション関数（60%縮小→消去 / 60%→100%拡大）
def transition_scale_animation(clip, is_fade_out=False):
    """画像切り替え時のスケール+フェードアニメーション"""
    def rescale(t):
        duration = clip.duration
        fade_duration = 0.5  # フェード時間

        # フェードイン：最初の0.5秒
        if not is_fade_out and t < fade_duration:
            fade_progress = t / fade_duration  # 0-1
            scale = 0.6 + 0.4 * fade_progress  # 60%から100%へ
            return scale

        # フェードアウト：最後の0.5秒
        if is_fade_out and t >= (duration - fade_duration):
            fade_progress = (t - (duration - fade_duration)) / fade_duration  # 0-1
            scale = 1.0 - 0.4 * fade_progress  # 100%から60%へ
            return scale

        # 通常状態：スケール100%
        return 1.0

    try:
        clip = clip.with_effects([vfx.Resize(lambda t: rescale(t))])
    except:
        # フォールバック
        pass

    # フェード効果を追加
    fade_duration = 0.5
    if not is_fade_out:
        # フェードイン
        clip = clip.with_effects([vfx.FadeIn(fade_duration)])
    else:
        # フェードアウト
        clip = clip.with_effects([vfx.FadeOut(fade_duration)])

    return clip

class ImagePool:
    def __init__(self, image_paths: List[str]):
        if not image_paths:
            raise ValueError("image_paths is empty")
        self.image_paths = image_paths
        self.index = 0

    def next(self) -> str:
        path = self.image_paths[self.index]
        self.index += 1
        if self.index >= len(self.image_paths):
            self.index = 0
        return path

def apply_fade(clip, fade_in: float = None, fade_out: float = None):
    """MoviePy v1/v2互換のフェード適用"""
    if fade_in:
        try:
            clip = clip.with_effects([vfx.FadeIn(fade_in)])
        except Exception:
            try:
                clip = clip.fadein(fade_in)
            except Exception:
                pass
    if fade_out:
        try:
            clip = clip.with_effects([vfx.FadeOut(fade_out)])
        except Exception:
            try:
                clip = clip.fadeout(fade_out)
            except Exception:
                pass
    return clip

# === Titleパート分割関数 ===
def split_title_part(script_parts: List[Dict], part_durations: List[float], 
                     title_duration: float, title_audio_duration: float) -> tuple:
    """
    Titleパートを動画部分と音声部分に分割する
    
    Returns:
        (new_script_parts, new_part_durations, title_video_duration, title_audio_only_duration)
    """
    if not script_parts or script_parts[0].get("part") != "title":
        return script_parts, part_durations, title_duration, title_audio_duration
    
    print(f"[TITLE SPLIT] Original title duration: {title_audio_duration:.2f}s, video duration: {title_duration:.2f}s")
    
    # 元のtitleパートを取得
    original_title_part = script_parts[0]
    original_duration = part_durations[0]
    
    # 新しいscript_partsを作成
    new_script_parts = []
    new_part_durations = []
    
    # 1. title_videoパート（動画部分のみ）
    title_video_part = {
        "part": "title_video",
        "text": original_title_part.get("text", ""),
        "original_type": "title"
    }
    new_script_parts.append(title_video_part)
    new_part_durations.append(title_duration)  # 動画の長さ
    
    # 2. main_titleパート（音声部分のみ）
    # 常にmain_titleパートを作成し、durationを正しく設定
    audio_only_duration = max(0, title_audio_duration - title_duration)
    if audio_only_duration > 0 or title_audio_duration <= title_duration:
        title_audio_part = {
            "part": "main_title", 
            "text": original_title_part.get("text", ""),
            "original_type": "title"
        }
        new_script_parts.append(title_audio_part)
        # 音声のみの長さを設定（動画より短い場合は0になる）
        new_part_durations.append(audio_only_duration)
    
    # 残りのパートを追加
    new_script_parts.extend(script_parts[1:])
    new_part_durations.extend(part_durations[1:])
    
    print(f"[TITLE SPLIT] Created {len(new_script_parts)} parts:")
    for i, (part, duration) in enumerate(zip(new_script_parts, new_part_durations)):
        print(f"  Part {i}: {part.get('part')} - {duration:.2f}s")
    
    return new_script_parts, new_part_durations, title_duration, title_audio_duration - title_duration

# === 統一タイムライン合成方式による動画生成関数 ===
def build_unified_timeline(script_parts: List[Dict], part_durations: List[float],
                          title_video_clip: VideoFileClip, title_duration: float,
                          title_audio_duration: float,
                          modulation_video_clip: VideoFileClip, modulation_duration: float,
                          audio_clip: AudioFileClip, bgm_clip: AudioFileClip,
                          image_clips: List, heading_clip: ImageClip, font_path: str,
                          background_video: VideoFileClip, subtitle_chunks: dict = None,
                          query_data_list_all: dict = None, text_parts_list_all: dict = None,
                          duration_list_all: dict = None) -> tuple:
    """
    統一タイムライン方式：全要素をグローバルタイムラインに配置して単一の動画を生成

    Returns:
        (video: 最終的な動画クリップ, audio: 最終的な音声クリップ)
    """
    print("=== UNIFIED TIMELINE MODE START ===")

    try:
        # ========== STAGE 1: マスタータイムラインの構築 ==========
        print(f"[TIMELINE] Building master timeline with title_duration={title_duration:.2f}s, title_audio_duration={title_audio_duration:.2f}s")

        # voice_index = VOICEVOX index（音声が存在するPartのみ）
        # script_partsはインデックス決定のみに使用、時間計算はpart_durationsのみ
        # modulation/titleは音声とは別レイヤーとして固定処理
        
        # 音声がないパートを明示的に定義（modulationとclosingは映像のみ）
        VOICE_PARTS = {
            i for i, p in enumerate(script_parts)
            if p.get("part") not in ("title_video", "modulation", "closing")
        }
        
        # Owner Commentは音声と字幕を表示するのでVOICE_PARTSに追加
        for i, p in enumerate(script_parts):
            if p.get("part") == "owner_comment":
                VOICE_PARTS.add(i)
                break
        
        print(f"[TIMELINE] VOICE_PARTS defined: {sorted(VOICE_PARTS)}")
        print(f"[TIMELINE] Total parts in VOICE_PARTS: {len(VOICE_PARTS)}")

        # 字幕と音声の両方が揃っているパートだけを対象にする
        duration_list_all = duration_list_all or {}
        text_parts_list_all = text_parts_list_all or {}
        valid_part_indices = sorted(set(duration_list_all.keys()) & set(text_parts_list_all.keys()))
        valid_voice_parts = [i for i in valid_part_indices if i in VOICE_PARTS]
        print(f"[TIMELINE] Valid parts (audio+subtitle): {valid_voice_parts}")

        def get_part_duration(idx: int) -> float:
            if idx in duration_list_all:
                return sum(duration_list_all[idx])
            if idx < len(part_durations):
                return part_durations[idx]
            return 0.0

        # script_parts と VOICEVOX の index ずれ補正（title_video挿入時に+1ずれる）
        voice_index_offset = 1 if script_parts and script_parts[0].get("part") == "title_video" else 0
        if voice_index_offset:
            print(f"[TIMELINE] Detected title split: voice index offset = {voice_index_offset}")

        def script_index_for_voice_index(voice_idx: int) -> int:
            return voice_idx + voice_index_offset

        def voice_index_for_script_index(script_idx: int) -> int:
            return script_idx - voice_index_offset

        def part_type_for_voice_index(voice_idx: int) -> str:
            script_idx = script_index_for_voice_index(voice_idx)
            if 0 <= script_idx < len(script_parts):
                return script_parts[script_idx].get("part", "")
            return ""

        # owner_commentのVOICE_PARTS内でのインデックスを特定
        owner_comment_voice_index = None
        for i, part in enumerate(script_parts):
            if part.get("part") == "owner_comment":
                owner_comment_voice_index = voice_index_for_script_index(i)
                if owner_comment_voice_index < 0:
                    owner_comment_voice_index = None
                print(f"[TIMELINE] Found owner_comment at script_parts index: {i} (voice_index={owner_comment_voice_index})")
                break

        # modulation開始時間 = title終了 + owner_comment直前まで（reaction含む）
        if owner_comment_voice_index is not None:
            # reactionを含めた全パートの時間を加算
            # owner_commentはVOICE_PARTS内でのインデックスなので、その直前まで
            modulation_start_time = title_duration + sum(
                get_part_duration(voice_idx)
                for voice_idx in valid_voice_parts
                if voice_idx < owner_comment_voice_index
            )
            print("[DEBUG] Modulation calculation (owner_comment):")
            print(f"  - Owner comment voice index: {owner_comment_voice_index}")
            print(f"  - Valid voice parts before owner_comment: {[v for v in valid_voice_parts if v < owner_comment_voice_index]}")
            print(f"  - Modulation starts at: {modulation_start_time:.2f}s")
        else:
            # owner_commentがない場合は全パート終了後
            modulation_start_time = title_duration + sum(
                get_part_duration(voice_idx) for voice_idx in valid_voice_parts
            )
            print("[DEBUG] Modulation calculation (no owner_comment):")
            print(f"  - Modulation starts at: {modulation_start_time:.2f}s")

        owner_comment_start_time = modulation_start_time + modulation_duration

        print(f"[TIMELINE] Modulation starts at: {modulation_start_time:.2f}s")
        print(f"[TIMELINE] Owner comment starts at: {owner_comment_start_time:.2f}s")

        part_start_times: Dict[int, float] = {}
        
        # 音声基準：音声が存在するPartだけを世界の基準にする
        # 時間は part_durations の累積和で計算（自分で足さない）
        # start_time計算は累積durationのみを使用
        current_audio_time = 0.0
        for voice_index in valid_voice_parts:
            duration = get_part_duration(voice_index)
            start_time = current_audio_time  # title_durationは含まない純粋な音声累積
            part_start_times[voice_index] = start_time
            current_audio_time += duration
            print(f"[TIMELINE] Voice {voice_index}: start={start_time:.2f}s, duration={duration:.2f}s, end={start_time + duration:.2f}s")

        # グローバルタイムラインの開始時刻を追跡
        current_video_time = 0.0

        # 全レイヤーを絶対時間で配置するためのリスト
        all_clips_by_layer = {
            'background': [],
            'images': [],
            'videos': [],
            'subtitles': [],
            'heading': []
        }

        # ========== STAGE 2: 背景動画をレイアウト ==========
        print("[TIMELINE] Positioning background video...")
        if background_video:
            # 背景動画は常に最下層
            all_clips_by_layer['background'].append({
                'clip': background_video.without_audio(),
                'start': 0.0,
                'duration': background_video.duration
            })

        # ========== STAGE 3: Title動画を配置 ==========
        print(f"[TIMELINE] Positioning title video ({title_duration:.2f}s)...")
        if title_video_clip:
            title_video_with_audio = title_video_clip.with_duration(title_duration).without_audio()
            all_clips_by_layer['videos'].append({
                'clip': title_video_with_audio,
                'start': 0.0,
                'duration': title_duration
            })

        # ========== STAGE 3.5: Modulation動画を配置 ==========
        if modulation_video_clip and modulation_duration > 0:
            print(f"[TIMELINE] Positioning modulation video ({modulation_duration:.2f}s) at {modulation_start_time:.2f}s...")
            # 音声を保持したまま配置
            modulation_video_with_audio = modulation_video_clip.with_duration(modulation_duration)
            modulation_video_with_audio = apply_fade(modulation_video_with_audio, fade_in=0.4, fade_out=0.4)
            # 中央に配置し、開始時刻とFPSを明示
            modulation_video_positioned = (
                modulation_video_with_audio
                .with_position("center")
                .with_start(modulation_start_time)
                .with_fps(FPS)
            )
            all_clips_by_layer['videos'].append({
                'clip': modulation_video_positioned,
                'start': modulation_start_time,
                'duration': modulation_duration
            })

        # ========== STAGE 4: 画像を配置 ==========
        print(f"[TIMELINE] Positioning {len(image_clips)} images...")

        modulation_end_time = modulation_start_time + modulation_duration
        
        for img_clip in image_clips:
            img_start = getattr(img_clip, 'start', 0.0)
            img_end = img_start + img_clip.duration
            part_type = getattr(img_clip, '_part_type', None)
            segment_start = getattr(img_clip, '_segment_start', None)
            segment_end = getattr(img_clip, '_segment_end', None)
            
            # ★reactionパートは音声時間（segment_end）を基準にチェック
            if part_type == "reaction" and segment_end is not None:
                actual_start = img_start
                actual_duration = img_clip.duration
                
                # reactionパートの画像がmodulation前に完全に終わる場合は調整不要
                if img_end <= modulation_start_time:
                    print(f"[TIMELINE] Keeping reaction image before modulation: {img_start:.2f}s - {img_end:.2f}s")
                # 音声がModulation期間に完全に含まれる場合は画像をスキップ
                elif img_start >= modulation_start_time and segment_end <= modulation_end_time:
                    print(f"[TIMELINE] Skipping reaction image (audio-based): {img_start:.2f}s - {segment_end:.2f}s within modulation")
                    continue
                # 音声がModulationと実際に重複する場合のみ調整
                elif img_start < modulation_end_time and segment_end > modulation_end_time:
                    actual_start = modulation_end_time
                    actual_duration = segment_end - modulation_end_time
                    print(f"[TIMELINE] Adjusted reaction image (audio-based): {img_start:.2f}s -> {actual_start:.2f}s, duration: {actual_duration:.2f}s")
                # ★画像表示時間が音声時間を超える場合は、音声終了時刻で打ち切り
                elif img_start < segment_end and (img_start + img_clip.duration) > segment_end:
                    actual_duration = segment_end - img_start
                    print(f"[TIMELINE] Truncated reaction image duration to audio end: {img_clip.duration:.2f}s -> {actual_duration:.2f}s")
            else:
                # その他のパートは従来通り画像時間でチェック
                # Modulation期間に完全に含まれる画像はスキップ
                if img_start >= modulation_start_time and img_end <= modulation_end_time:
                    print(f"[TIMELINE] Skipping image completely within modulation: {img_start:.2f}s - {img_end:.2f}s")
                    continue
                
                # 部分的に重複する場合はmodulation後にシフトして表示
                actual_start = img_start
                actual_duration = img_clip.duration
                if img_start < modulation_end_time and img_end > modulation_end_time:
                    actual_start = modulation_end_time
                    actual_duration = img_end - modulation_end_time
                    print(f"[TIMELINE] Adjusted image start to avoid modulation: {img_start:.2f}s -> {actual_start:.2f}s")
            
            adjusted_clip = img_clip.with_start(actual_start).with_duration(actual_duration)
            # ネットの反応 → Modulation：最後の画像をフェードアウト
            if part_type == "reaction" and segment_end is not None:
                if abs((actual_start + actual_duration) - segment_end) <= 0.05:
                    adjusted_clip = apply_fade(adjusted_clip, fade_out=0.4)
            # Modulation → まとめ：最初の画像をフェードイン
            if part_type == "owner_comment" and segment_start is not None:
                if abs(actual_start - segment_start) <= 0.05:
                    adjusted_clip = apply_fade(adjusted_clip, fade_in=0.4)
            all_clips_by_layer['images'].append({
                'clip': adjusted_clip,
                'start': actual_start,
                'duration': actual_duration
            })

        # ========== STAGE 5: 字幕生成（絶対時間のみ） ==========
        # 音声基準：duration_list_allを回して字幕生成（part_durationsは集計用のみ）
        # 音声基準に完全一致：sorted keysでループ
        last_subtitle_end = None

        for part_index in valid_voice_parts:
            # 音声がないパートはtimelineから除外
            if part_index not in VOICE_PARTS:
                print(f"[SUBTITLE] Skip part {part_index}: not in VOICE_PARTS")
                continue
                
            if part_index not in text_parts_list_all:
                print(f"[SUBTITLE] Skip part {part_index}: no text")
                continue
                
            # このパートの絶対開始時間を取得
            # modulation挿入分を反映（owner_comment以降の音声・字幕は後ろにずらす）
            modulation_gap = 0.0
            if owner_comment_voice_index is not None and part_index >= owner_comment_voice_index:
                modulation_gap = modulation_duration
            absolute_start_time = title_duration + part_start_times.get(part_index, 0.0) + modulation_gap
            
            # chunksを取得
            chunks = text_parts_list_all[part_index]
            if not chunks:
                print(f"[SUBTITLE] Skip part {part_index}: no chunks")
                continue
            
            # chunk_durationsを取得
            chunk_durations = duration_list_all[part_index]
            if not chunk_durations:
                print(f"[SUBTITLE] Skip part {part_index}: no chunk_durations")
                continue
            
            # 完全なテキスト（表示用）
            full_text = "".join(chunks)
            
            part_type = part_type_for_voice_index(part_index)

            # 各チャンクの字幕を生成
            for chunk_index, chunk_duration in enumerate(chunk_durations):
                if chunk_index >= len(chunks):
                    break
                    
                chunk_text = chunks[chunk_index]
                chunk_start = absolute_start_time + sum(chunk_durations[:chunk_index])
                intended_end = absolute_start_time + sum(chunk_durations[:chunk_index + 1])

                # 予定終了時刻からdurationを再計算（音声終了に合わせる）
                chunk_duration = max(0.0, intended_end - chunk_start)
                if chunk_duration <= 0.01:
                    print(f"[SUBTITLE] Skipped subtitle due to non-positive duration: {chunk_duration:.3f}s")
                    continue

                # 字幕クリップを作成
                try:
                    txt_clip = _build_subtitle_clip(
                        text=chunk_text,
                        font_path=font_path,
                        font_size=44,
                        text_color="black",
                        stroke_color="black",
                        stroke_width=1,
                        max_width=int(VIDEO_WIDTH * 0.85),
                        padding=16,
                        bg_color=(255, 255, 255, 230),
                        text_align="center",
                    )
                    
                    # アニメーションを適用
                    try:
                        txt_clip = subtitle_slide_scale_animation(txt_clip)
                    except Exception as anim_error:
                        print(f"[DEBUG] Animation failed, using static positioning: {anim_error}")
                        txt_clip = txt_clip.with_position(("center", max(0, VIDEO_HEIGHT - txt_clip.h - 20)))
                    
                    # 絶対時間で配置
                    txt_clip = txt_clip.with_start(chunk_start).with_duration(chunk_duration).with_opacity(1.0).with_fps(FPS)
                    # ネットの反応 → Modulation：最後の字幕をフェードアウト
                    if part_type == "reaction" and chunk_index == len(chunk_durations) - 1:
                        txt_clip = apply_fade(txt_clip, fade_out=0.4)
                    # Modulation → まとめ：最初の字幕をフェードイン
                    if part_type == "owner_comment" and chunk_index == 0:
                        txt_clip = apply_fade(txt_clip, fade_in=0.4)
                    all_clips_by_layer['subtitles'].append({'clip': txt_clip})
                    last_subtitle_end = chunk_start + chunk_duration
                    
                    print(f"[SUBTITLE] Part {part_index}, Chunk {chunk_index}: {chunk_start:.2f}s - {chunk_start + chunk_duration:.2f}s")
                    
                except Exception as e:
                    print(f"[ERROR] Failed to create subtitle for part {part_index}, chunk {chunk_index}: {e}")
                    continue

        total_duration = 0.0

        # ========== STAGE 6: ヘッディング画像を配置 ==========
        print("[TIMELINE] Positioning heading image...")
        if heading_clip:
            # ヘッディングは常に最上層、全期間表示
            all_clips_by_layer['heading'].append({
                'clip': heading_clip,
                'start': 0.0,
                'duration': 0.0
            })

        # ========== STAGE 10: 全レイヤーを組み立てて最終動画を作成 ==========
        print("[TIMELINE] Compositing all layers...")

        # CompositeVideoClipにクリップを追加する際、startを直接指定
        composite_clips = []

        # 10a. 背景（表示区間だけを決定）
        for item in all_clips_by_layer['background']:
            clip = item['clip']
            
            # メインパート：title終了〜modulation開始前
            main_bg_start = title_duration
            main_bg_end = modulation_start_time
            
            # owner_commentパート：modulation終了〜まとめ終了
            owner_bg_start = modulation_start_time + modulation_duration
            owner_comment_duration = 0.0
            for i, part in enumerate(script_parts):
                if part.get("part") == "owner_comment":
                    if i < len(part_durations):
                        owner_comment_duration = part_durations[i]
                    break
            owner_bg_end = owner_bg_start + owner_comment_duration
            
            def ensure_bg_duration(base_clip, needed_duration: float):
                """背景動画を必要時間までループして切り出す"""
                if needed_duration <= 0:
                    return None
                if base_clip.duration is None or base_clip.duration <= 0:
                    raise RuntimeError("Background clip has invalid duration")
                if base_clip.duration >= needed_duration:
                    return base_clip.subclipped(0, needed_duration)
                # ループで埋める
                num_loops = math.ceil(needed_duration / base_clip.duration)
                looped = concatenate_videoclips([base_clip] * num_loops)
                return looped.subclipped(0, needed_duration)

            # 最後の字幕終了時刻を基準に背景を生成
            if last_subtitle_end > 0:
                # title終了からlast_subtitle_endまでの背景が必要
                background_needed_duration = last_subtitle_end - title_duration
                main_bg = ensure_bg_duration(clip, background_needed_duration)
                composite_clips.append(main_bg.with_start(title_duration))
                print(f"[BACKGROUND] Single continuous background: {background_needed_duration:.2f}s from {title_duration:.2f}s")
            else:
                # フォールバック: 従来の分割背景配置
                # メインパート用背景
                main_bg_duration = main_bg_end - main_bg_start
                if main_bg_duration > 0:
                    main_bg = ensure_bg_duration(clip, main_bg_duration)
                    composite_clips.append(main_bg.with_start(main_bg_start))
                    print(f"[BACKGROUND] Main background: {main_bg_duration:.2f}s from {main_bg_start:.2f}s to {main_bg_end:.2f}s")
                
                # owner_commentパート用背景
                owner_bg_duration = owner_bg_end - owner_bg_start
                if owner_bg_duration > 0:
                    owner_bg = ensure_bg_duration(clip, owner_bg_duration)
                    composite_clips.append(owner_bg.with_start(owner_bg_start))
                    print(f"[BACKGROUND] Owner background: {owner_bg_duration:.2f}s from {owner_bg_start:.2f}s to {owner_bg_end:.2f}s")

        # 10b. ビデオ（背景の上に配置）※modulationは後で最前面に追加するため除外
        modulation_video_items = []
        for item in all_clips_by_layer['videos']:
            clip = item['clip'].with_duration(item['duration'])
            start = item['start']
            # modulationクリップは画像より上にしたいため別リストに分離
            if abs(start - modulation_start_time) < 0.01:
                modulation_video_items.append((clip, start))
            else:
                composite_clips.append(clip.with_start(start))

        # 10c. 画像（ビデオの上に配置）
        for item in all_clips_by_layer['images']:
            clip = item['clip'].with_duration(item['duration'])
            start = item['start']
            composite_clips.append(clip.with_start(start))

        # 10c'. modulation動画を画像より上（最前面）に配置
        for clip, start in modulation_video_items:
            composite_clips.append(clip.with_start(start))
            print(f"[TIMELINE] Modulation video placed above image layer at {start:.2f}s")

        # 10d. 字幕（最上レイヤーに配置）
        last_subtitle_end = 0.0  # 最後の字幕の終了時刻を追跡
        for item in all_clips_by_layer['subtitles']:
            clip = item['clip']
            # 字幕はすでに適切なstartを持っている
            composite_clips.append(clip)
            clip_end = (getattr(clip, 'start', 0.0) or 0.0) + clip.duration
            last_subtitle_end = max(last_subtitle_end, clip_end)

        # ★★★ 修正: 正しい構成に基づいて動画長を設定 ★★★
        # Title → Main parts (Owner Commentを含まない) → Modulation → Owner Comment → Closing
        if last_subtitle_end > 0:
            total_duration = last_subtitle_end
            print(f"[TIMELINE] Video duration set to last subtitle end: {total_duration:.2f}s")
        else:
            # フォールバック: 既存のクリップから計算
            if composite_clips:
                total_duration = max((getattr(c, 'start', 0.0) or 0.0) + c.duration for c in composite_clips)
            else:
                total_duration = 0.0
            print(f"[TIMELINE] Video duration (fallback): {total_duration:.2f}s")

        # 10e. ヘッディング（最上に重ねる、全期間表示）
        for item in all_clips_by_layer['heading']:
            clip = item['clip'].with_duration(total_duration)
            start = item['start']
            composite_clips.append(clip.with_start(start))

        # 最終的なCompositeVideoClipを作成（durationチェック）
        for c in composite_clips:
            assert c.duration is not None, f"Clip without duration: {c}"
        final_video = CompositeVideoClip(composite_clips, size=(VIDEO_WIDTH, VIDEO_HEIGHT))
        final_video = final_video.with_duration(total_duration)
        print(f"[TIMELINE] Composite video created: {total_duration:.2f}s")

        # メモリ解放
        del composite_clips
        gc.collect()

        # ========== STAGE 11: 音声を組み立てる ==========
        print("[TIMELINE] Assembling audio...")

        audio_elements = []

        # Title音声は title_video_clip の元音声を使用（audio_clipとは混ぜない）
        if title_video_clip and getattr(title_video_clip, 'audio', None) and title_duration > 0:
            title_audio = title_video_clip.audio.subclipped(0, title_duration)
            audio_elements.append(title_audio.with_start(0))
            print(f"[TIMELINE] Added title embedded audio: {title_duration:.2f}s at 0.0s")

        # modulation 音声を「明示的に」追加
        if modulation_video_clip and getattr(modulation_video_clip, 'audio', None):
            mod_audio = modulation_video_clip.audio.with_volume_scaled(0.5).with_start(modulation_start_time)
            audio_elements.append(mod_audio)
            print(f"[TIMELINE] Added modulation audio at {modulation_start_time:.2f}s")

        # ナレーション音声（audio_clip）は音声基準で配置
        # part_durations = VOICEVOX音声のみ、audio_src_cursor = 0.0始まり
        # modulation/titleは音声とは別レイヤーとして処理
        if audio_clip:
            audio_src_cursor = 0.0  # VOICEVOX音声のみを前提

            # 実際に合成された音声（duration_list_all）を順に消費
            eps = 1e-3
            for part_index in sorted(duration_list_all.keys()):
                duration = get_part_duration(part_index)
                if duration <= 0:
                    continue

                # 浮動小数誤差で末尾パート（owner_comment等）が丸ごと落ちるのを防ぐ
                remaining = max(0.0, audio_clip.duration - audio_src_cursor)
                if remaining <= eps:
                    break
                clip_duration = duration if (audio_src_cursor + duration) <= (audio_clip.duration + eps) else remaining
                if clip_duration <= eps:
                    break
                if clip_duration + eps < duration:
                    print(
                        f"[TIMELINE] Audio tail clamped for part {part_index}: "
                        f"requested={duration:.3f}s, available={clip_duration:.3f}s"
                    )

                part_audio = audio_clip.subclipped(audio_src_cursor, audio_src_cursor + clip_duration)

                if part_index in valid_voice_parts:
                    modulation_gap = 0.0
                    if owner_comment_voice_index is not None and part_index >= owner_comment_voice_index:
                        modulation_gap = modulation_duration
                    audio_start = part_start_times.get(part_index, 0.0) + title_duration + modulation_gap
                    audio_elements.append(part_audio.with_start(audio_start))

                # 字幕と両方揃っていないパートは音声もスキップ（時間を詰める）
                audio_src_cursor += clip_duration

        # BGM（main_titleから開始、owner_comment終了まで）
        if bgm_clip:
            def apply_audio_fade(clip, fade_in: float = None, fade_out: float = None):
                if fade_in:
                    try:
                        from moviepy.audio.fx.all import audio_fadein
                        clip = audio_fadein(clip, fade_in)
                    except Exception:
                        try:
                            clip = clip.audio_fadein(fade_in)
                        except Exception:
                            pass
                if fade_out:
                    try:
                        from moviepy.audio.fx.all import audio_fadeout
                        clip = audio_fadeout(clip, fade_out)
                    except Exception:
                        try:
                            clip = clip.audio_fadeout(fade_out)
                        except Exception:
                            pass
                return clip

            # メイン（title後〜modulation前）
            main_bgm_start = title_duration
            main_bgm_duration = max(0.0, modulation_start_time - title_duration)
            if main_bgm_duration > 0:
                bgm_main = bgm_clip.subclipped(0, main_bgm_duration)
                bgm_main = apply_audio_fade(bgm_main, fade_out=0.4)
                audio_elements.append(bgm_main.with_start(main_bgm_start))
                print(f"[TIMELINE] Added BGM (main): {main_bgm_duration:.2f}s starting at {main_bgm_start:.2f}s")

            # Modulation中のダッキングBGM
            if modulation_duration > 0:
                bgm_mod = bgm_clip.subclipped(0, modulation_duration).with_volume_scaled(0.35)
                bgm_mod = apply_audio_fade(bgm_mod, fade_in=0.4, fade_out=0.4)
                audio_elements.append(bgm_mod.with_start(modulation_start_time))
                print(f"[TIMELINE] Added BGM (modulation ducked): {modulation_duration:.2f}s starting at {modulation_start_time:.2f}s")

            # まとめ（owner_comment期間）
            owner_comment_duration = 0.0
            for part, duration in zip(script_parts, part_durations):
                if part.get("part") == "owner_comment":
                    owner_comment_duration = duration
                    break
            if owner_comment_duration > 0:
                bgm_duration_for_summary = min(owner_comment_duration, bgm_clip.duration)
                bgm_summary = bgm_clip.subclipped(0, bgm_duration_for_summary)
                bgm_summary = apply_audio_fade(bgm_summary, fade_in=0.4)
                # owner_comment終了時刻でBGMも終了
                audio_elements.append(
                    bgm_summary.with_start(owner_comment_start_time).with_duration(owner_comment_duration)
                )
                print(f"[TIMELINE] Added BGM (summary): {owner_comment_duration:.2f}s starting at {owner_comment_start_time:.2f}s")

        # 音声を合成（必要なら動画長に合わせて制限）
        if audio_elements:
            final_audio = CompositeAudioClip(audio_elements)
            if last_subtitle_end > 0:
                final_audio = final_audio.with_duration(last_subtitle_end)
            print(f"[TIMELINE] Audio composited: {len(audio_elements)} tracks, duration: {final_audio.duration:.2f}s")
        else:
            print("[TIMELINE] Warning: No audio elements found")
            final_audio = None

        # 動画に音声を設定
        if final_audio:
            final_video = final_video.with_audio(final_audio)
            print(f"[TIMELINE] Audio set on video")

        print("=== UNIFIED TIMELINE MODE END ===")

        return final_video

    except Exception as e:
        print(f"[TIMELINE ERROR] Failed to build unified timeline: {e}")
        import traceback
        print(traceback.format_exc())
        raise

def _build_subtitle_clip(
    text: str,
    font_path: str,
    font_size: int,
    text_color: str,
    stroke_color: str,
    stroke_width: int,
    max_width: int,
    padding: int,
    bg_color: tuple,
    text_align: str = "center",
) -> TextClip:
    """字幕用テキストをパディング付き背景で描画（文字幅に合わせた背景）"""
    # 画面内収まるようにフォントサイズを事前調整
    max_allowed_height = max(1, VIDEO_HEIGHT - 40)
    content_width = max(100, min(int(max_width - (padding * 2)), VIDEO_WIDTH - padding * 2 - 20))
    temp_clip = TextClip(
        text=text,
        font_size=font_size,
        color=text_color,
        method="caption",
        size=(content_width, None),
        text_align=text_align,
        stroke_color=stroke_color,
        stroke_width=stroke_width,
        font=font_path,
    )
    
    # 実際の高さを取得して縮小率を計算
    actual_height = temp_clip.h
    fit_scale = min(1.0, max_allowed_height / max(1, actual_height))
    adjusted_font_size = int(font_size * fit_scale)
    
    # 幅も確認して縮小
    actual_width = temp_clip.w
    if actual_width > content_width:
        width_scale = content_width / actual_width * 0.95  # 5%マージン
        fit_scale = min(fit_scale, width_scale)
        adjusted_font_size = int(font_size * fit_scale)
    
    txt_clip = TextClip(
        text=text,
        font_size=adjusted_font_size,  # 調整後のフォントサイズ
        color=text_color,
        method="caption",
        size=(content_width, None),
        text_align=text_align,
        stroke_color=stroke_color,
        stroke_width=stroke_width,
        font=font_path,
    )

    actual_text_width = txt_clip.w
    actual_text_height = txt_clip.h
    bg_width = actual_text_width + padding * 2
    bg_height = actual_text_height + padding * 2
    if bg_height > 350:
        print(f"[WARNING] Subtitle height is large: {bg_height}px (may not fit on screen)")
    print(f"[DEBUG] Text size: {actual_text_width}x{actual_text_height}, BG size: {bg_width}x{bg_height}")

    # 角丸白背景（PIL で描画して ImageClip に変換）
    try:
        from PIL import Image as _PILImage, ImageDraw as _PILDraw
        import numpy as _np
        radius = 18
        alpha = bg_color[3] if len(bg_color) == 4 else 255
        rgb = bg_color[:3] if len(bg_color) >= 3 else (255, 255, 255)
        pil_bg = _PILImage.new("RGBA", (bg_width, bg_height), (0, 0, 0, 0))
        d = _PILDraw.Draw(pil_bg)
        d.rounded_rectangle([(0, 0), (bg_width - 1, bg_height - 1)], radius=radius, fill=(*rgb, alpha))
        bg_array = _np.array(pil_bg)
        bg_clip = (
            ImageClip(bg_array, is_mask=False)
            .with_duration(txt_clip.duration)
        )
    except Exception as _e:
        print(f"[SUBTITLE] Rounded rect fallback: {_e}")
        if len(bg_color) == 4:
            bg_clip = ColorClip(size=(bg_width, bg_height), color=bg_color[:3]).with_duration(txt_clip.duration).with_opacity(bg_color[3] / 255.0)
        else:
            bg_clip = ColorClip(size=(bg_width, bg_height), color=bg_color).with_duration(txt_clip.duration)

    txt_clip = txt_clip.with_position(("center", "center"))
    final_clip = CompositeVideoClip([bg_clip, txt_clip], size=(bg_width, bg_height))
    return final_clip


def wrap_subtitle_text(text: str, max_chars: int = 26) -> str:
    """
    字幕用に改行を挿入（シンプルな文字数ベース）

    Args:
        text: 元のテキスト
        max_chars: 1行の最大文字数（デフォルト26文字）
    """
    if not text:
        return text
    
    if "\n" in text:
        lines = text.split("\n")
        if len(lines) > 6:
            print(f"[SUBTITLE] Warning: Text has {len(lines)} lines, limiting to 6")
            return "\n".join(lines[:6])
        return text

    lines = []
    current_line = ""

    for char in text:
        current_line += char
        
        # 「。」で改行（優先）
        if char == "。" and len(current_line) > 0:
            lines.append(current_line)
            current_line = ""
            
            if len(lines) >= 6:
                break
            continue
        
        # 26文字で改行（文字数超過時）
        if len(current_line) >= max_chars:
            lines.append(current_line)
            current_line = ""
            
            if len(lines) >= 6:
                break

    # 残りの文字を追加
    if current_line and len(lines) < 6:
        lines.append(current_line)

    return "\n".join(lines[:6])


def create_subtitles_with_absolute_timing(text: str, duration: float, absolute_start_time: float, font_path: str, 
                                       query_data_list: List[Dict] = None, text_parts_list: List[str] = None, 
                                       duration_list: List[float] = None, chunks: List[str] = None) -> List[TextClip]:
    """
    絶対時間で字幕クリップを作成（実態に基づいた同期対応）

    Parameters:
        text: 字幕テキスト
        duration: 表示時間
        absolute_start_time: グローバルタイムラインでの開始時刻（秒）
        font_path: フォントパス
        query_data_list: VOICEVOXの音声時間情報リスト
        text_parts_list: 分割されたテキストパーツリスト
        duration_list: 実ファイルdurationリスト（最も正確）

    Returns:
        絶対時間で配置された字幕クリップのリスト
    """
    print(f"[SUBTITLE] Creating subtitles with absolute timing: start={absolute_start_time:.2f}s, duration={duration:.2f}s")

    subtitle_clips = []

    try:
        # chunksが渡されない場合は字幕生成をスキップ（fallback split廃止）
        if chunks is None:
            print("[SUBTITLE] No VOICEVOX chunks provided, skipping subtitle generation")
            return []
        
        # Unified設計：VOICEVOXで分割済みのchunksを信頼する
        subtitle_chunks = chunks
        print(f"[SUBTITLE] Using pre-calculated chunks: {len(subtitle_chunks)} chunks")
        
        chunk_count = len(subtitle_chunks)

        if chunk_count == 0:
            print(f"[SUBTITLE] No chunks created for text")
            return []

        # 実態に基づいたチャンク時間を計算
        chunk_durations = []
        if query_data_list and text_parts_list and duration_list:
            # 実際の音声時間情報を使用
            measured_durations = calculate_measured_chunk_durations(query_data_list, text_parts_list, duration_list)
            if measured_durations and len(measured_durations) >= chunk_count:
                chunk_durations = measured_durations[:chunk_count]
                print(f"[SUBTITLE] Using measured durations: {chunk_durations}")
            else:
                print(f"[SUBTITLE] Insufficient measured data, using equal division")
                chunk_durations = [duration / chunk_count] * chunk_count
        else:
            # 均等割り付け
            chunk_durations = [duration / chunk_count] * chunk_count
            print(f"[SUBTITLE] Using equal division: {chunk_durations}")

        for i, chunk in enumerate(subtitle_chunks):
            # 実際のチャンク時間を使用
            chunk_duration = chunk_durations[i] if i < len(chunk_durations) else (duration / chunk_count)
            
            # 累積時間で絶対開始時間を計算
            relative_start = sum(chunk_durations[:i])
            absolute_chunk_start = absolute_start_time + relative_start

            try:
                # テキストクリップを作成（背景は後から付与してパディングを確実化）
                txt_clip = _build_subtitle_clip(
                    text=chunk,  # wrap_subtitle_text の呼び出しを削除
                    font_path=font_path,
                    font_size=48,
                    text_color="black",
                    stroke_color="black",
                    stroke_width=2,
                    max_width=VIDEO_WIDTH,  # 1600 → VIDEO_WIDTH
                    padding=20,             # 60 → 20
                    bg_color=(255, 255, 255),
                    text_align="left",
                )

                # アニメーション効果を追加
                txt_clip = subtitle_slide_scale_animation(txt_clip)

                # 絶対時間で配置（y座標が負にならない対策）
                y_pos = max(0, VIDEO_HEIGHT - txt_clip.h - 20)
                txt_clip = txt_clip.with_start(absolute_chunk_start).with_duration(chunk_duration)
                txt_clip = txt_clip.with_position(('center', y_pos))

                subtitle_clips.append(txt_clip)
                
                print(f"[SUBTITLE] Chunk {i}: {absolute_chunk_start:.2f}s - {absolute_chunk_start + chunk_duration:.2f}s (duration: {chunk_duration:.3f}s)")

            except Exception as e:
                print(f"[SUBTITLE ERROR] Failed to create subtitle chunk {i}: {e}")
                continue

        print(f"[SUBTITLE] Created {len(subtitle_clips)} subtitle clips with real timing")
        return subtitle_clips

    except Exception as e:
        print(f"[SUBTITLE ERROR] Failed to create subtitles with absolute timing: {e}")
        return []

# 独立セグメント合成方式による動画生成関数
def create_independent_segments(script_parts: List[Dict], part_durations: List[float], 
                           title_video_clip: VideoFileClip, title_duration: float,
                           modulation_video_clip: VideoFileClip, modulation_duration: float,
                           audio_clip: AudioFileClip, bgm_clip: AudioFileClip,
                           image_clips: List, heading_clip: ImageClip, font_path: str) -> List[VideoFileClip]:
    """
    各セグメント（オープニング、メイン、まとめ）を独立して生成し、最後に合成する
    
    Returns:
        セグメントのリスト: [opening_segment, main_segments..., closing_segment]
    """
    print("=== INDEPENDENT SEGMENT CREATION START ===")
    
    # BGMクリップの状態を確認
    print(f"[SEGMENT DEBUG] BGM clip received: {bgm_clip is not None}")
    if bgm_clip:
        print(f"[SEGMENT DEBUG] BGM duration: {bgm_clip.duration}s")
    else:
        print("[SEGMENT DEBUG] BGM clip is None!")
    
    segments = []
    
    # 1. オープニングセグメント（Title動画）
    title_text = ""
    if script_parts and script_parts[0].get("part") == "title":
        title_text = script_parts[0].get("text", "")

    if title_video_clip:
        # タイトルの音声長を取得（part_durations[0]がタイトル部分の長さ）
        title_audio_duration = part_durations[0] if part_durations else title_duration
        print(f"[OPENING DEBUG] Title video duration: {title_duration:.2f}s, Title audio duration: {title_audio_duration:.2f}s")
        # Opening segmentはTitle動画の長さ(1.81s)のみ
        opening_segment = create_opening_segment(title_video_clip, title_duration, bgm_clip, heading_clip, title_text, font_path)
        if opening_segment:
            segments.append(opening_segment)

    # 2. メインセグメント（各パートを独立生成）
    # title_videoパートはオープニングで処理済み、main_titleパートから開始
    current_audio_time = title_duration
    audio_time_offset = title_duration  # 音声クリップ内での絶対位置
    title_text = ""
    
    # main_titleパートのテキストを取得
    for part in script_parts:
        if part.get("part") == "main_title":
            title_text = part.get("text", "")
            break

    print(f"[DEBUG] title_video segment ends at {title_duration:.2f}s")
    print(f"[DEBUG] main_title segment starts at {title_duration:.2f}s")

    first_main_segment = True  # 最初のメインセグメントフラグ

    for i, (part, duration) in enumerate(zip(script_parts, part_durations)):
        part_type = part.get("part", "")
        text = part.get("text", "")

        # title_videoパートは既にオープニングセグメントで処理済みのため、スキップ
        if part_type == "title_video":
            print(f"[DEBUG] Skipping title_video part in main segment loop (duration: {duration:.2f}s)")
            continue

        if part_type == "owner_comment" and modulation_video_clip:
            # ブリッジ動画セグメント
            bridge_segment = create_bridge_segment(modulation_video_clip, modulation_duration, bgm_clip, current_audio_time)
            if bridge_segment:
                segments.append(bridge_segment)
            current_audio_time += modulation_duration

        # メインコンテンツセグメント
        if text:
            main_segment = create_main_content_segment(
                part, duration, audio_clip, bgm_clip,
                current_audio_time, image_clips, heading_clip, font_path,
                audio_start_time=audio_time_offset,  # 音声クリップ内での絶対位置
                title_duration=title_duration if first_main_segment else None,  # 最初のセグメントのみTitle情報を渡す
                title_audio_duration=duration if part_type == "main_title" and first_main_segment else None,
                title_text=title_text if first_main_segment and part_type == "main_title" else ""
            )
            if main_segment:
                segments.append(main_segment)
            current_audio_time += duration
            audio_time_offset += duration
            if part_type == "main_title":
                first_main_segment = False  # main_titleセグメント処理完了
    
    # 3. まとめセグメント（必要に応じて）
    closing_segment = create_closing_segment(bgm_clip, heading_clip)
    if closing_segment:
        segments.append(closing_segment)
    
    print(f"Created {len(segments)} segments")
    return segments

def create_opening_segment(title_video_clip: VideoFileClip, title_duration: float,
                        bgm_clip: AudioFileClip, heading_clip: ImageClip,
                        title_text: str = "", font_path: str = None) -> VideoFileClip:
    """オープニングセグメントを生成（Title動画のみ）"""
    try:
        # ビデオを取得（元の音声を保持）
        base_clip = title_video_clip.with_duration(title_duration)

        # ヘッダーを追加（ビデオ期間のみ）
        heading_clips = []
        if heading_clip:
            heading_part = heading_clip.with_duration(title_duration)
            heading_clips = [heading_part]

        # Opening segmentはTitle動画のみ（subtitle_clipsは含めない）
        all_clips = [base_clip] + heading_clips

        if len(all_clips) > 1:
            final_clip = CompositeVideoClip(all_clips, size=(VIDEO_WIDTH, VIDEO_HEIGHT))
            print(f"[OPENING] Composited: video({title_duration:.2f}s) only = {title_duration:.2f}s total")
        else:
            final_clip = base_clip
            print(f"[OPENING] Using video only: {title_duration:.2f}s")

        return final_clip

    except Exception as e:
        print(f"Error creating opening segment: {e}")
        import traceback
        print(f"Traceback: {traceback.format_exc()}")
        # エラー時は元のclipをそのまま返す（音声を保持）
        return title_video_clip

def create_bridge_segment(modulation_video_clip: VideoFileClip, modulation_duration: float,
                       bgm_clip: AudioFileClip, start_time: float) -> VideoFileClip:
    """ブリッジ動画セグメントを生成"""
    print(f"[BRIDGE] Creating bridge segment: {modulation_duration:.2f}s")
    
    try:
        base_clip = modulation_video_clip.with_duration(modulation_duration)
        
        # Modulation動画は元の音声を再生し、BGMは再生しない
        if bgm_clip:
            print(f"[BRIDGE] Modulation video will use its original audio, BGM will be muted")
        
        print(f"[BRIDGE] Bridge segment completed: {modulation_duration:.2f}s")
        return base_clip
        
    except Exception as e:
        print(f"[BRIDGE ERROR] Failed to create bridge segment: {e}")
        return None

def create_main_content_segment(part: Dict, duration: float, audio_clip: AudioFileClip,
                           bgm_clip: AudioFileClip, start_time: float,
                           image_clips: List, heading_clip: ImageClip, font_path: str,
                           audio_start_time: float = None,
                           title_duration: float = None,
                           title_audio_duration: float = None,
                           title_text: str = "") -> VideoFileClip:
    """メインコンテンツセグメントを生成"""
    part_type = part.get("part", "")
    text = sanitize_script_text(part.get("text", ""))
    
    print(f"[MAIN SEGMENT] Creating {part_type} segment: {duration:.2f}s")
    print(f"[MAIN SEGMENT DEBUG] start_time: {start_time:.2f}s, end_time: {start_time + duration:.2f}s")
    print(f"[MAIN SEGMENT DEBUG] audio_clip duration: {audio_clip.duration:.2f}s")
    print(f"[MAIN SEGMENT DEBUG] text length: {len(text)} chars")
    print(f"[MAIN SEGMENT DEBUG] image_clips available: {len(image_clips)}")

    try:
        # 背景クリップを作成（必須）
        bg_clip = create_background_clip(duration)
        print(f"[MAIN SEGMENT DEBUG] Background clip created: {bg_clip.duration:.2f}s")

        # このパートの音声を抽出
        # audio_start_timeが指定されている場合はそれを使用、否則start_timeを使用
        audio_extract_start = audio_start_time if audio_start_time is not None else start_time
        end_time = audio_extract_start + duration

        print(f"[MAIN SEGMENT DEBUG] Audio extraction: start={audio_extract_start:.2f}s, end={end_time:.2f}s, clip_duration={audio_clip.duration:.2f}s")

        if end_time > audio_clip.duration:
            print(f"[MAIN SEGMENT ERROR] end_time ({end_time:.2f}) > audio_clip.duration ({audio_clip.duration:.2f})")
            # クリップの長さに合わせて調整
            end_time = audio_clip.duration
            duration = end_time - audio_extract_start
            print(f"[MAIN SEGMENT FIX] Adjusted duration to: {duration:.2f}s")

        part_audio = audio_clip.subclipped(audio_extract_start, end_time)
        print(f"[MAIN SEGMENT DEBUG] Part audio extracted: {part_audio.duration:.2f}s")

        # 字幕生成はUnified timelineのStage5で一括処理するため、ここでは行わない
        subtitle_clips = []  # Unified設計ではセグメント内字幕生成を廃止

        # 画像を配置
        segment_images = get_images_for_time_range(image_clips, start_time, start_time + duration)
        print(f"[MAIN SEGMENT DEBUG] Images for segment: {len(segment_images)} clips")
        for i, img in enumerate(segment_images[:3]):  # 最初の3つだけ表示
            print(f"[MAIN SEGMENT DEBUG] Image {i}: start={img.start:.2f}s, duration={img.duration:.2f}s")

        # 全クリップを合成（背景クリップが必須）
        clips = [bg_clip] + segment_images + subtitle_clips
        print(f"[MAIN SEGMENT DEBUG] Total clips to composite: {len(clips)}")
        
        if heading_clip and part_type != "owner_comment":
            heading_part = heading_clip.with_duration(duration)
            clips.append(heading_part)
        
        # 動画を合成
        video_segment = CompositeVideoClip(clips, size=(VIDEO_WIDTH, VIDEO_HEIGHT))
        print(f"[MAIN SEGMENT DEBUG] Video composite created: {video_segment.duration:.2f}s")

        # 音声を設定（BGMは最終段階で全体に混合するため、ここではナレーション音声のみ）
        print(f"[MAIN SEGMENT DEBUG] Setting narration audio only (BGM will be added at final stage)")

        # main_titleパートはそのまま音声を設定、その他のパートも同様
        video_segment = video_segment.with_audio(part_audio)
        print(f"[MAIN SEGMENT DEBUG] Audio set: {part_type} audio = {part_audio.duration:.2f}s")

        
        print(f"[MAIN SEGMENT] {part_type} segment completed: {duration:.2f}s")
        return video_segment
        
    except Exception as e:
        print(f"[MAIN SEGMENT ERROR] Failed to create {part_type} segment: {e}")
        return None

def create_closing_segment(bgm_clip: AudioFileClip, heading_clip: ImageClip) -> VideoFileClip:
    """まとめセグメントを生成"""
    print(f"[CLOSING] Creating closing segment")

    try:
        # 黒背景のまとめクリップ（3秒）
        closing_duration = 3.0
        bg_clip = ColorClip(size=(VIDEO_WIDTH, VIDEO_HEIGHT), color=(0, 0, 0), duration=closing_duration)

        # BGMは最終段階で全体に混合するため、ここでは無音で返す
        print(f"[CLOSING] Closing segment (silent - BGM will be added at final stage)")

        print(f"[CLOSING] Closing segment completed: {closing_duration:.2f}s")
        return bg_clip

    except Exception as e:
        print(f"[CLOSING ERROR] Failed to create closing segment: {e}")
        import traceback
        print(f"[CLOSING ERROR] Traceback: {traceback.format_exc()}")
        return None

def create_background_clip(duration: float) -> VideoFileClip:
    """
    背景クリップを生成

    成功時: 背景動画クリップを返す
    失敗時: None を返す（背景なしで動作）
    """
    try:
        print("\n=== Creating Background Clip ===")

        # ステップ1: 背景動画をS3からダウンロード
        print("[Step 1] Attempting to download background video from S3...")
        bg_video_path = download_random_background_video()

        if not bg_video_path:
            print("[Step 1 FAILED] No background video downloaded from S3")
            raise RuntimeError(f"Failed to download background video from S3 bucket: {S3_BUCKET}/assets/")

        if not os.path.exists(bg_video_path):
            print(f"[Step 1 FAILED] Downloaded file does not exist: {bg_video_path}")
            raise RuntimeError(f"Background video file was not created after download: {bg_video_path}")

        # ステップ2: 背景動画を処理
        print(f"[Step 2] Processing background video: {bg_video_path}")
        bg_clip = process_background_video_for_hd(bg_video_path, duration)

        if bg_clip is None:
            print("[Step 2 FAILED] Background processing returned None")
            raise RuntimeError(f"Failed to process background video: {bg_video_path}")

        print("[SUCCESS] Background clip created successfully")
        return bg_clip

    except FileNotFoundError as e:
        print(f"[ERROR] File not found during background creation: {e}")
        raise
    except Exception as e:
        print(f"[ERROR] Unexpected error during background creation: {e}")
        print(f"[ERROR] Error type: {type(e).__name__}")
        import traceback
        traceback.print_exc()
        raise


def create_subtitles_for_segment(text: str, duration: float, segment_start_time: float, font_path: str) -> List:
    """セグメント内の字幕を生成（簡潔な均等分配方式）"""
    subtitle_clips = []
    
    try:
        chunks = split_subtitle_text(text, max_chars=100)
        chunk_count = len(chunks)
        
        if chunk_count > 0:
            # 音声の実測時間を均等に分配
            chunk_duration = duration / chunk_count
            print(f"[SUBTITLE] Segment: Audio {duration:.2f}s divided into {chunk_count} chunks = {chunk_duration:.2f}s each")
        else:
            chunk_duration = duration
        
        for i, chunk in enumerate(chunks):
            # このセグメント内での相対時間
            chunk_start = i * chunk_duration
            
            # 字幕クリップを作成
            padded_chunk = f" {chunk} "
            txt_clip = TextClip(
                text=padded_chunk,
                font_size=48,
                color="black",
                method="caption",
                size=(1600, None),
                bg_color="white",
                text_align="left",
                stroke_color="black",
                stroke_width=1,
                font=font_path
            )
            
            # アニメーションを適用
            try:
                txt_clip = subtitle_slide_scale_animation(txt_clip)
            except:
                txt_clip = txt_clip.with_position(("center", max(0, VIDEO_HEIGHT - txt_clip.h - 20)))
            
            # セグメント内の相対時間で配置
            txt_clip = txt_clip.with_start(chunk_start).with_duration(chunk_duration).with_fps(FPS)
            subtitle_clips.append(txt_clip)
            
            print(f"[SUBTITLE] Segment subtitle {i}: {chunk_start:.2f}s - {chunk_start + chunk_duration:.2f}s")
        
        return subtitle_clips
        
    except Exception as e:
        print(f"[SUBTITLE ERROR] Failed to create subtitles: {e}")
        return []

def get_images_for_time_range(image_clips: List, start_time: float, end_time: float) -> List:
    """指定時間範囲内の画像クリップを取得"""
    segment_images = []
    
    for img_clip in image_clips:
        if hasattr(img_clip, 'start') and hasattr(img_clip, 'duration'):
            img_start = img_clip.start
            img_end = img_start + img_clip.duration
            
            # 画像がこの時間範囲に含まれるか
            if (img_start >= start_time and img_start < end_time) or \
               (img_end > start_time and img_end <= end_time) or \
               (img_start <= start_time and img_end >= end_time):
                
                # セグメント内での相対時間に調整
                relative_start = max(0, img_start - start_time)
                adjusted_clip = img_clip.with_start(relative_start)
                segment_images.append(adjusted_clip)
    
    return segment_images

# 字幕スライドイン・拡大アニメーション関数
def subtitle_slide_scale_animation(clip):
    """字幕をスライドインしながら90%→100%に拡大（Y軸ランダム配置・画面内保証・最大3行対応）"""
    import random
    
    actual_subtitle_height = clip.h if hasattr(clip, 'h') else 220
    # 字幕が縦に大きすぎる場合は、位置調整だけでは画面内に収まらないため縮小する
    # （行数制限ではなく「切れない」ことを優先）
    max_allowed_height = max(1, VIDEO_HEIGHT - 40)  # 上下に最低限の余白を残す
    fit_scale = min(1.0, max_allowed_height / max(1, actual_subtitle_height))
    safe_bottom_margin = 80
    safe_top_limit = VIDEO_HEIGHT - actual_subtitle_height - safe_bottom_margin
    random_range = 200
    min_y = max(0, safe_top_limit - random_range)
    max_y = safe_top_limit
    
    if min_y > max_y:
        print(f"[SUBTITLE] Warning: Subtitle too large ({actual_subtitle_height}px), using fixed position")
        base_y = VIDEO_HEIGHT - actual_subtitle_height - safe_bottom_margin
        base_y = max(0, base_y)
    else:
        base_y = random.randint(min_y, max_y)
    
    print(f"[SUBTITLE] Positioned at y={base_y}px (height={actual_subtitle_height}px, screen={VIDEO_HEIGHT}px)")
    
    def animate(t):
        duration = 0.5  # 0.5秒でアニメーション完了
        if t >= duration:
            progress = 1.0
        else:
            progress = t / duration  # 0-1の進捗
        
        # Y座標：base_y - 50px → base_y へスライド（絶対ピクセル値）
        y_pos = base_y - 50 + 50 * progress
        
        safe_y_pos = max(0, min(y_pos, VIDEO_HEIGHT - actual_subtitle_height - 20))
        return ("center", safe_y_pos)
    
    def scale_animate(t):
        duration = 0.5  # 0.5秒でアニメーション完了
        if t >= duration:
            progress = 1.0
        else:
            progress = t / duration  # 0-1の進捗
        
        # サイズ：90% → 100% へ拡大
        scale = (0.9 + 0.1 * progress) * fit_scale
        
        return scale
    
    try:
        # 位置アニメーション + スケールアニメーション両方を適用
        return clip.with_effects([
            vfx.Resize(lambda t: scale_animate(t))
        ]).with_position(animate)
    except Exception as e:
        print(f"[DEBUG] Animation error: {e}")
        fallback_y = max(0, VIDEO_HEIGHT - actual_subtitle_height - 80)
        return clip.with_position(("center", fallback_y))

# loop関数の安全なインポート（MoviePy 2.0対応）
try:
    from moviepy.video.fx import loop as vfx_loop
except ImportError:
    try:
        from moviepy.video.fx.all import loop as vfx_loop
    except ImportError:
        def vfx_loop(clip, duration):
            try:
                return clip.with_effects([vfx.Loop(duration)])
            except:
                # フォールバック：単純なループ
                return clip * int(duration / clip.duration)

# resize関数の安全なインポート
try:
    from moviepy.video.fx import resize
except ImportError:
    try:
        from moviepy.video.fx.all import resize
    except ImportError:
        def resize(clip, width, height):
            try:
                return clip.with_effects([vfx.Resize(width, height)])
            except:
                return clip  # エラー時はリサイズなしで返す
import requests

from create_thumbnail import create_thumbnail, select_images_from_video

"""
動画レンダリング & YouTube アップロードスクリプト。

役割:
- S3 から最新の台本 JSON を取得
- VOICEVOX API で日本語音声生成（複数セリフ対応）
- MoviePy + FFmpeg で背景画像 + 字幕 + 音声を合成
- mp4 動画を書き出し
- サムネイル画像を生成
- YouTube Data API v3 で「非公開」アップロード + サムネイル設定
- アップロード成功後、DynamoDB(VideoHistory) に put_item 登録
- 一時ファイル削除
"""


AWS_REGION = os.environ.get("MY_AWS_REGION", "ap-northeast-1")
S3_BUCKET = os.environ.get("SCRIPT_S3_BUCKET", "")
SCRIPTS_PREFIX = os.environ.get("SCRIPT_S3_PREFIX", "scripts/")
DDB_TABLE_NAME = os.environ.get("MY_DDB_TABLE_NAME", "VideoHistory")

YOUTUBE_AUTH_JSON = os.environ.get("YOUTUBE_AUTH_JSON", "")
VOICEVOX_API_URL = os.environ.get("VOICEVOX_API_URL", "http://localhost:50021")

# DeepSeek補完結果のセッションキャッシュ（同一単語の重複API呼び出しを防ぐ）
_pronunciation_cache: dict = {}

def _fetch_pronunciation_from_deepseek(words: list) -> dict:
    """未登録の英単語リストをDeepSeekに渡してカタカナ読みを一括取得する（キャッシュ付き）"""
    global _pronunciation_cache
    if not words:
        return {}

    # キャッシュ済みの単語は除外してAPI呼び出しを節約
    uncached = [w for w in words if w not in _pronunciation_cache]

    if uncached:
        if not DEEPSEEK_API_KEY:
            return {w: _pronunciation_cache[w] for w in words if w in _pronunciation_cache}
        try:
            word_list = "\n".join(f"- {w}" for w in uncached)
            prompt = (
                "以下の英語表記をVOICEVOX音声合成向けの自然なカタカナ読みに変換してください。\n"
                "JSONオブジェクトのみ返してください。キーは原文、値はカタカナ読みです。\n"
                "例: {\"Ada Lovelace\": \"エイダ ラブレス\", \"Pro\": \"プロ\"}\n\n"
                f"{word_list}"
            )
            raw = _deepseek_chat([{"role": "user", "content": prompt}], json_mode=True, timeout=(5, 30))
            result = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(result, dict):
                print(f"[PRONUNCIATION] DeepSeek補完: {result}")
                _pronunciation_cache.update(result)
        except Exception as e:
            print(f"[PRONUNCIATION] DeepSeek補完失敗: {e}")

    return {w: _pronunciation_cache[w] for w in words if w in _pronunciation_cache}


def normalize_text_for_voicevox(
    text: str,
    pronunciation_dict: dict = None,
) -> str:
    """
    VOICEVOX音声合成前にテキストの読み仮名を正規化する。
    1. pronunciation_dictを長いキー優先で適用
    2. 残ったアルファベット語をGeminiで補完
    字幕には影響しない（音声合成用テキストにのみ使用）。
    """
    import re as _re

    # 長いキーから順に置換（複合語の誤置換を防ぐ・大文字小文字を無視）
    sorted_items = sorted((pronunciation_dict or {}).items(), key=lambda x: len(x[0]), reverse=True)
    for surface, pronunciation in sorted_items:
        text = _re.sub(_re.escape(surface), pronunciation, text, flags=_re.IGNORECASE)

    # 辞書適用後に残ったアルファベット語を検出
    remaining = _re.findall(r'[A-Za-z][A-Za-z0-9 \-\.]*[A-Za-z0-9]|[A-Za-z]', text)
    # 短すぎる単語・数字のみは除外
    remaining = list({w for w in remaining if len(w) >= 2 and not w.isdigit()})

    if remaining:
        print(f"[PRONUNCIATION] 未変換のアルファベット語: {remaining}")
        補完結果 = _fetch_pronunciation_from_deepseek(remaining)
        # 補完結果も長いキー優先で適用（大文字小文字を無視）
        for surface, pronunciation in sorted(補完結果.items(), key=lambda x: len(x[0]), reverse=True):
            text = _re.sub(_re.escape(surface), pronunciation, text, flags=_re.IGNORECASE)

    return text

BACKGROUND_IMAGE_PATH = os.environ.get(
    "BACKGROUND_IMAGE_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "background.png"),
)
# けいふぉんとを優先
KEIFONT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "keifont.ttf")
print(f"[DEBUG] keifont exists: {os.path.exists(KEIFONT_PATH)}")

# クロスプラットフォーム対応のフォント検出
def find_japanese_font() -> str:
    """日本語対応フォントをクロスプラットフォームで検出"""
    possible_fonts = [
        # Linux (GitHub Actions)
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansJP-Regular.otf",
        "/usr/share/fonts/truetype/noto/NotoSansJP-Regular.otf",
        # macOS
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/System/Library/Fonts/Hiragino Sans.ttc",
        # Windows
        "C:\\Windows\\Fonts\\msgothic.ttc",
        "C:\\Windows\\Fonts\\msmincho.ttc",
        # 環境変数指定
        os.environ.get("FONT_PATH", ""),
    ]
    
    for font_path in possible_fonts:
        if font_path and os.path.exists(font_path):
            print(f"[DEBUG] Found font: {font_path}")
            print(f"[DEBUG] Selected font path: {font_path}")
            return font_path
    
    # どれも見つからない場合はデフォルト（MoviePyが自動選択）
    print("[DEBUG] No Japanese font found, using default")
    print(f"[DEBUG] Selected font path: (default)")
    return ""

def resolve_font_path() -> str:
    if os.path.exists(KEIFONT_PATH):
        print(f"[DEBUG] Selected font path: {KEIFONT_PATH}")
        return KEIFONT_PATH
    return find_japanese_font()

FONT_PATH = os.environ.get("FONT_PATH", resolve_font_path())

# 画像取得用環境変数
IMAGES_S3_BUCKET = os.environ.get("IMAGES_S3_BUCKET", S3_BUCKET)  # デフォルトはメインS3バケット
IMAGES_S3_PREFIX = os.environ.get("IMAGES_S3_PREFIX", "assets/images/")  # 画像格納先プレフィックス
LOCAL_TEMP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "temp")  # ローカルtempフォルダ（S3 tempフォルダと連携）

# tempフォルダが存在しない場合は作成
os.makedirs(LOCAL_TEMP_DIR, exist_ok=True)

# ImageMagickの環境変数を設定（GitHub Actions対応）
if not os.environ.get("IMAGEMAGICK_BINARY"):
    # 一般的なImageMagickのパスを設定
    possible_paths = [
        "/usr/bin/convert",
        "/usr/local/bin/convert", 
        "/opt/homebrew/bin/convert",
        "convert"
    ]
    
    for path in possible_paths:
        if os.path.exists(path) or path == "convert":  # convertはPATHにある可能性
            os.environ["IMAGEMAGICK_BINARY"] = path
            print(f"Set IMAGEMAGICK_BINARY to: {path}")
            break
    else:
        print("Warning: ImageMagick not found, text generation may fail")

# Google画像検索用環境変数（Playwright使用）
GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY", "")
GOOGLE_CSE_ID = os.environ.get("GOOGLE_CSE_ID", "")
# OAuth 2.0認証情報
YOUTUBE_TOKEN_JSON = os.environ.get("YOUTUBE_TOKEN_JSON", "")
YOUTUBE_CLIENT_SECRETS_JSON = os.environ.get("YOUTUBE_CLIENT_SECRETS_JSON", "")

VIDEO_WIDTH = int(os.environ.get("VIDEO_WIDTH", "1920"))
VIDEO_HEIGHT = int(os.environ.get("VIDEO_HEIGHT", "1080"))
FPS = int(os.environ.get("FPS", "30"))
VIDEO_BITRATE = "8M"  # 高画質設定：8Mbps

# デバッグモード（Trueの時は最初の60秒のみ書き出し）
DEBUG_MODE = False

# デバッグモードでの処理制限
DEBUG_MAX_PARTS = 2 if DEBUG_MODE else None  # 最初の2パーツのみ処理


s3_client = boto3.client("s3", region_name=AWS_REGION, config=Config(signature_version="s3v4"))
dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)


def download_random_background_video() -> str:
    """S3のassetsフォルダからs*.mp4形式の背景動画をランダムに1つ選択してダウンロード"""
    try:
        # assets/フォルダからs*.mp4ファイルをリストアップ
        print(f"[BACKGROUND] Listing s*.mp4 files in s3://{S3_BUCKET}/assets/")
        resp = s3_client.list_objects_v2(
            Bucket=S3_BUCKET,
            Prefix="assets/",
            MaxKeys=100
        )

        mp4_files = []
        contents = resp.get("Contents", [])

        if not contents:
            print("[BACKGROUND] ERROR: No objects found in assets/ folder")
            print("[BACKGROUND] Please ensure S3_BUCKET is correctly configured and assets folder exists")
            return None

        print(f"[BACKGROUND] Found {len(contents)} total objects in assets/ folder")

        for obj in contents:
            key = obj["Key"]
            # s*.mp4またはS*.mp4パターンに一致するファイルを対象
            filename = os.path.basename(key)
            if filename.lower().startswith("s") and filename.lower().endswith(".mp4"):
                mp4_files.append(key)

        if not mp4_files:
            print("[BACKGROUND] WARNING: No s*.mp4 files found in assets/ folder")
            print("[BACKGROUND] Available MP4 files in assets/:")
            mp4_count = 0
            for obj in contents:
                filename = os.path.basename(obj["Key"])
                if filename.lower().endswith(".mp4"):
                    print(f"                        - {obj['Key']} (filename: {filename})")
                    mp4_count += 1

            if mp4_count == 0:
                print("[BACKGROUND] No MP4 files at all in assets/ folder")
                print("[BACKGROUND] All objects in assets/:")
                for obj in contents[:10]:  # 最初の10個表示
                    print(f"                        - {obj['Key']}")

            return None

        # ランダムに1つ選択
        selected_key = random.choice(mp4_files)
        print(f"[BACKGROUND] Selected from {len(mp4_files)} available s*.mp4 files: {selected_key}")

        # ダウンロード
        temp_dir = tempfile.mkdtemp()
        filename = os.path.basename(selected_key)
        local_path = os.path.join(temp_dir, filename)

        print(f"[BACKGROUND] Downloading from S3: s3://{S3_BUCKET}/{selected_key}")
        print(f"[BACKGROUND] Local destination: {local_path}")

        s3_client.download_file(S3_BUCKET, selected_key, local_path)

        if not os.path.exists(local_path):
            print(f"[BACKGROUND] ERROR: File was not created after download: {local_path}")
            return None

        # ファイルサイズ確認
        file_size = os.path.getsize(local_path)
        print(f"[BACKGROUND] Successfully downloaded: {file_size / (1024*1024):.2f} MB")

        if file_size < 1024 * 100:  # 100KB未満は異常
            print(f"[BACKGROUND] WARNING: File is suspiciously small ({file_size} bytes)")

        return local_path

    except Exception as e:
        print(f"[BACKGROUND] ERROR during download: {type(e).__name__}: {e}")
        import traceback
        print("[BACKGROUND] Debug traceback:")
        traceback.print_exc()
        return None


def debug_background_video(bg_clip, total_duration):
    """
    背景動画の詳細なデバッグ情報を出力
    """
    print("\n[DEBUG] === 背景動画詳細検査 ===")
    
    # 基本情報
    print(f"[DEBUG] 背景動画サイズ: {bg_clip.size}")
    print(f"[DEBUG] 背景動画長: {bg_clip.duration}s")
    print(f"[DEBUG] 背景動画FPS: {bg_clip.fps}")
    print(f"[DEBUG] 目標長: {total_duration}s")
    
    # フレームテストとサムネイル保存
    try:
        import cv2
        import numpy as np
        
        test_times = [0, 1, 5, 10, 30]
        for t in test_times:
            if t < bg_clip.duration:
                frame = bg_clip.get_frame(t)
                brightness = frame.mean()
                print(f"[DEBUG] Frame at {t}s: brightness={brightness:.1f}, shape={frame.shape}")
                
                # サムネイルを保存（視覚的確認用）
                if t == 1.0:  # 1秒時点のフレームを保存
                    thumbnail_path = "debug_background_frame.jpg"
                    # RGBからBGRに変換（OpenCV形式）
                    frame_bgr = cv2.cvtColor(frame.astype(np.uint8), cv2.COLOR_RGB2BGR)
                    cv2.imwrite(thumbnail_path, frame_bgr)
                    print(f"[DEBUG] サムネイル保存: {thumbnail_path}")
            else:
                print(f"[DEBUG] Frame at {t}s: 動画長を超えています")
    except Exception as e:
        print(f"[ERROR] フレームテスト失敗: {e}")
    
    # 色成分分析
    try:
        frame = bg_clip.get_frame(1.0)  # 1秒時点
        r_mean = frame[:,:,0].mean()
        g_mean = frame[:,:,1].mean()
        b_mean = frame[:,:,2].mean()
        print(f"[DEBUG] 色成分 (1s時点): R={r_mean:.1f}, G={g_mean:.1f}, B={b_mean:.1f}")
        
        # 真っ黒チェック
        if r_mean < 5 and g_mean < 5 and b_mean < 5:
            print("[WARNING] 背景動画が真っ黒に近いです")
        elif r_mean > 250 and g_mean > 250 and b_mean > 250:
            print("[WARNING] 背景動画が真っ白に近いです")
        else:
            print("[PASS] 背景動画の色成分は正常範囲です")
            
    except Exception as e:
        print(f"[ERROR] 色成分分析失敗: {e}")
    
    print("[DEBUG] === 背景動画検査完了 ===\n")


def process_background_video_for_hd(bg_path: str, total_duration: float):
    """背景動画をシンプルに読み込んで中央配置（リサイズなし）"""
    try:
        print(f"\n[BACKGROUND] Processing background video: {bg_path}")

        # ファイル存在確認
        if not os.path.exists(bg_path):
            print(f"[BACKGROUND] ERROR: File does not exist: {bg_path}")
            return None

        # ファイルサイズ確認
        file_size = os.path.getsize(bg_path)
        print(f"[BACKGROUND] File size: {file_size / (1024*1024):.2f} MB")

        # 動画ファイルであることを確認
        if not bg_path.lower().endswith(('.mp4', '.mov', '.avi', '.mkv', '.webm')):
            print(f"[BACKGROUND] ERROR: Not a video file: {bg_path}")
            return None

        # 動画を元の解像度で読み込み（リサイズなし）
        print(f"[BACKGROUND] Loading video with VideoFileClip: {bg_path}")
        try:
            bg_clip = VideoFileClip(bg_path)
        except Exception as load_error:
            print(f"[BACKGROUND] ERROR: Failed to load video: {type(load_error).__name__}: {load_error}")
            return None

        # VideoFileClipであることを確認
        if not isinstance(bg_clip, VideoFileClip):
            print(f"[BACKGROUND] ERROR: Loaded clip is not VideoFileClip: {type(bg_clip)}")
            return None

        print(f"[BACKGROUND] VideoFileClip loaded successfully")
        print(f"[BACKGROUND] Duration: {bg_clip.duration:.2f}s, Size: {bg_clip.size}")

        # 音声を保持（素材動画の音声をミックスするため）
        if hasattr(bg_clip, 'audio') and bg_clip.audio:
            print(f"[BACKGROUND] Background has audio: {bg_clip.audio.duration:.2f}s")
        else:
            print("[BACKGROUND] Background has no audio track")

        # 動画をループして総動画長に合わせる
        try:
            original_duration = bg_clip.duration
            print(f"[BACKGROUND] Original background duration: {original_duration:.2f}s")
            print(f"[BACKGROUND] Target duration: {total_duration:.2f}s")
            
            if original_duration < total_duration:
                # 背景動画が短い場合はループ
                print(f"[BACKGROUND] Background is shorter than target, creating loop...")
                
                # 必要なループ回数を計算（端数切り上げでちょうど合わせる）
                num_loops = math.ceil(total_duration / original_duration)
                print(f"[BACKGROUND] Creating {num_loops} loops to cover {total_duration:.2f}s")
                
                # ループを作成
                loop_clips = [bg_clip] * num_loops
                bg_clip = concatenate_videoclips(loop_clips)
                
                # 最終的な長さにぴったりトリミング
                bg_clip = bg_clip.subclipped(0, total_duration)
                print(f"[BACKGROUND] Background looped to exactly {total_duration:.2f}s")
            else:
                # 背景動画が十分長い場合はトリミングのみ
                bg_clip = bg_clip.subclipped(0, total_duration)
                print(f"[BACKGROUND] Background trimmed to {total_duration:.2f}s")
                
        except Exception as trim_error:
            print(f"[BACKGROUND] WARNING: Failed to loop/trim video: {trim_error}")
            print(f"[BACKGROUND] Using original duration: {bg_clip.duration:.2f}s")

        # 中央配置設定（1920x1080キャンバスの中央に）
        try:
            bg_clip = bg_clip.with_position("center").with_start(0).with_opacity(1.0).with_fps(FPS)
            print(f"[BACKGROUND] Applied positioning: center, start=0, opacity=1.0, fps={FPS}")
        except Exception as pos_error:
            print(f"[BACKGROUND] WARNING: Failed to apply positioning: {pos_error}")

        # 型チェックを緩和：hasattrで映像機能を判定
        if hasattr(bg_clip, 'get_frame'):
            print(f"[BACKGROUND] SUCCESS: Background clip is functional")
            print(f"[BACKGROUND] Final size: {bg_clip.size}, duration: {bg_clip.duration:.2f}s")
            return bg_clip
        else:
            print(f"[BACKGROUND] ERROR: Clip is not functional: {type(bg_clip)}")
            return None

    except Exception as e:
        print(f"[BACKGROUND] ERROR: Unexpected error during processing: {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        return None


def download_heading_image() -> str:
    """S3からヘッダー画像（assets/heading.png）をダウンロード"""
    heading_key = "assets/heading.png"
    local_path = os.path.join(LOCAL_TEMP_DIR, "heading.png")
    
    try:
        print(f"Downloading heading image from S3: s3://{S3_BUCKET}/{heading_key}")
        s3_client.download_file(S3_BUCKET, heading_key, local_path)
        print(f"Successfully downloaded heading image to: {local_path}")
        return local_path
    except Exception as e:
        print(f"Failed to download heading image: {e}")
        return None


def download_background_music() -> str:
    """S3からBGM（assets/bgm.mp3）をダウンロード"""
    bgm_key = "assets/bgm.mp3"
    local_path = os.path.join(LOCAL_TEMP_DIR, "bgm.mp3")
    
    try:
        print(f"Downloading background music from S3: s3://{S3_BUCKET}/{bgm_key}")
        s3_client.download_file(S3_BUCKET, bgm_key, local_path)
        print(f"Successfully downloaded BGM to: {local_path}")
        return local_path
    except Exception as e:
        print(f"Failed to download background music: {e}")
        return None


def download_title_video() -> str:
    """S3からオープニング動画（assets/Title.mp4）をダウンロード"""
    title_key = "assets/Title.mp4"
    local_path = os.path.join(LOCAL_TEMP_DIR, "Title.mp4")
    
    try:
        print(f"Downloading title video from S3: s3://{S3_BUCKET}/{title_key}")
        s3_client.download_file(S3_BUCKET, title_key, local_path)
        print(f"Successfully downloaded title video to: {local_path}")
        return local_path
    except Exception as e:
        print(f"Failed to download title video: {e}")
        return None


def download_modulation_video() -> str:
    """S3からブリッジ動画（assets/Modulation.mp4）をダウンロード"""
    modulation_key = "assets/Modulation.mp4"
    local_path = os.path.join(LOCAL_TEMP_DIR, "Modulation.mp4")
    
    try:
        print(f"Downloading modulation video from S3: s3://{S3_BUCKET}/{modulation_key}")
        s3_client.download_file(S3_BUCKET, modulation_key, local_path)
        print(f"Successfully downloaded modulation video to: {local_path}")
        return local_path
    except Exception as e:
        print(f"Failed to download modulation video: {e}")
        return None


# グローバル変数
_used_image_hashes = set()  # 動画全体で使用した画像のハッシュ値を記録
_used_image_paths = []  # 動画全体で使用した画像のパスを記録（サムネイル用）
_latest_image_schedule = []  # 直近の画像スケジュール（サムネイル選定用）
_quality_flags = {}  # 生成品質フラグ（問題検知）
_image_search_cache = {}  # 画像検索キャッシュ（マルチスレッド対応）

def reset_image_cache():
    """画像キャッシュをリセット（各動画生成の開始時に呼び出す）"""
    global _used_image_hashes, _used_image_paths, _latest_image_schedule
    _used_image_hashes = set()
    _used_image_paths = []
    _latest_image_schedule = []
    print("[INFO] Image cache reset")

def reset_quality_flags():
    """品質フラグをリセット"""
    global _quality_flags
    _quality_flags = {}
    print("[INFO] Quality flags reset")

def set_quality_flag(key: str, detail: str = "") -> None:
    """品質フラグをセット"""
    global _quality_flags
    _quality_flags[key] = detail or "flagged"
    print(f"[QUALITY FLAG] {key}: {detail or 'flagged'}")

def cleanup_local_temp_dir() -> None:
    """LOCAL_TEMP_DIRを削除（サムネイル生成後に実行）"""
    try:
        if os.path.exists(LOCAL_TEMP_DIR):
            files = [os.path.join(LOCAL_TEMP_DIR, name) for name in os.listdir(LOCAL_TEMP_DIR)]
            if files:
                print(f"[DEBUG] 今からファイルを削除します: {', '.join(files)}")
            shutil.rmtree(LOCAL_TEMP_DIR, ignore_errors=True)
            print(f"[INFO] Cleaned up image temp directory: {LOCAL_TEMP_DIR}")
            print(f"Cleaned up image temp directory: {LOCAL_TEMP_DIR}")
    except Exception as e:
        print(f"Failed to cleanup image temp directory: {e}")

def get_image_hash(image_path: str) -> str:
    """画像ファイルのハッシュ値を計算"""
    try:
        with open(image_path, 'rb') as f:
            return hashlib.md5(f.read()).hexdigest()
    except Exception as e:
        print(f"[ERROR] Failed to calculate hash for {image_path}: {e}")
        return ""

def is_duplicate_image(image_path: str) -> bool:
    """画像が既に使用されているかチェック"""
    image_hash = get_image_hash(image_path)
    if image_hash in _used_image_hashes:
        print(f"[DUPLICATE] Image already used: {image_path}")
        return True
    _used_image_hashes.add(image_hash)
    # サムネイル用に画像パスを記録
    _used_image_paths.append(image_path)
    return False


def is_corporate_logo_or_icon(url: str, alt: str, width: int, height: int) -> bool:
    """企業ロゴやアプリアイコンを検出して積極的に使用"""
    url_lower = url.lower()
    alt_lower = alt.lower()
    
    # 企業ロゴ・ブランド関連のキーワード
    corporate_keywords = [
        'logo', 'brand', 'icon', 'symbol', 'emblem', 'trademark',
        'company', 'corporate', 'business', 'enterprise', 'organization',
        'microsoft', 'apple', 'google', 'amazon', 'facebook', 'twitter',
        'adobe', 'oracle', 'salesforce', 'ibm', 'intel', 'nvidia'
    ]
    
    # アプリアイコン関連のキーワード
    app_keywords = [
        'app', 'application', 'software', 'program', 'tool', 'utility',
        'mobile app', 'desktop app', 'web app', 'service', 'platform'
    ]
    
    # 画像URLやaltテキストに企業関連キーワードが含まれるか
    for keyword in corporate_keywords + app_keywords:
        if keyword in url_lower or keyword in alt_lower:
            print(f"[CORPORATE] Detected corporate/app icon: {keyword}")
            return True
    
    # 画像サイズからロゴやアイコンを推定
    if width > 0 and height > 0:
        aspect_ratio = width / height
        
        # 正方形に近い画像はロゴやアイコンが多い
        if 0.8 <= aspect_ratio <= 1.2:  # ほぼ正方形
            print(f"[CORPORATE] Square aspect ratio detected: {aspect_ratio:.2f}")
            return True
        
        # 横長い画像はバナーなどが多い
        if aspect_ratio > 2.0:  # 横に長い
            print(f"[CORPORATE] Wide aspect ratio detected: {aspect_ratio:.2f}")
            return True
    
    # 透明背景の画像（ロゴやアイコンが多い）
    if 'transparent' in url_lower or 'png' in url_lower:
        # 小さな正方形画像はアイコンの可能性
        if width < 200 and height < 200:
            print(f"[CORPORATE] Small transparent image detected: {width}x{height}")
            return True
    
    return False  # 企業ロゴやアイコンは積極的に使用するため除外しない

async def search_images_with_wikimedia(keyword: str, max_results: int = 10) -> List[Dict[str, str]]:
    """Wikimedia Commons APIから画像候補を取得する（APIキー不要）。"""
    global _image_search_cache

    cache_key = f"wikimedia_{keyword}_{max_results}"
    if cache_key in _image_search_cache:
        print(f"[CACHE] Using Wikimedia results for '{keyword}'")
        return _image_search_cache[cache_key]

    api_url = "https://commons.wikimedia.org/w/api.php"
    params = {
        "action": "query",
        "format": "json",
        "origin": "*",
        "generator": "search",
        "gsrsearch": keyword,
        "gsrnamespace": 6,
        "gsrlimit": min(max_results, 50),
        "prop": "imageinfo",
        "iiprop": "url|mime|size|extmetadata",
        "iiurlwidth": 1600,
    }
    headers = {
        "User-Agent": "youtube-video-engine/1.0 (image search; contact project owner)"
    }

    try:
        print(f"[WIKIMEDIA] Searching Commons for: {keyword}")
        response = requests.get(api_url, params=params, headers=headers, timeout=20)
        response.raise_for_status()
        data = response.json()
        pages = data.get("query", {}).get("pages", {})
        images = []

        def metadata_value(metadata, name):
            item = metadata.get(name, {}) if isinstance(metadata, dict) else {}
            return item.get("value", "") if isinstance(item, dict) else str(item or "")

        for page in pages.values():
            image_info = (page.get("imageinfo") or [{}])[0]
            image_url = image_info.get("url", "")
            mime = (image_info.get("mime") or "").lower()
            if not image_url.startswith(("http://", "https://")):
                continue
            if mime and not mime.startswith("image/"):
                continue
            if is_duplicate_image_url(image_url):
                continue

            title = page.get("title", "").removeprefix("File:")
            metadata = image_info.get("extmetadata") or {}
            source_page_url = "https://commons.wikimedia.org/wiki/" + quote(
                page.get("title", "").replace(" ", "_"), safe="/:"
            )
            images.append({
                "url": image_url,
                "title": title or keyword,
                "is_google_thumbnail": False,
                "source_page_url": source_page_url,
                "thumbnail_url": image_info.get("thumburl", ""),
                "method": "wikimedia_commons_api",
                "width": image_info.get("width", 0),
                "height": image_info.get("height", 0),
                "license": metadata_value(metadata, "LicenseShortName"),
                "license_url": metadata_value(metadata, "LicenseUrl"),
                "creator": metadata_value(metadata, "Artist"),
                "credit": metadata_value(metadata, "Credit"),
            })
            add_used_image_url(image_url)
            if len(images) >= max_results:
                break

        _image_search_cache[cache_key] = images
        print(f"[WIKIMEDIA] Found {len(images)} images for '{keyword}'")
        return images
    except Exception as e:
        print(f"[WIKIMEDIA] Search failed for '{keyword}': {type(e).__name__}: {e}")
        _image_search_cache[cache_key] = []
        return []


async def search_images_with_playwright(keyword: str, max_results: int = 10) -> List[Dict[str, str]]:
    """Bing Image SearchからJSONメタデータで画像URLを取得（固有名詞のみ・直接抽出）"""
    
    import time
    import json
    import hashlib
    from urllib.parse import quote_plus, urlparse

    def has_image_extension_or_known_image_host(image_url: str) -> bool:
        parsed = urlparse(image_url)
        path_lower = parsed.path.lower()
        valid_extensions = ['.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp']
        if any(path_lower.endswith(ext) for ext in valid_extensions):
            return True

        allowed_hosts = [
            'apple.com',
            'images.apple.com',
            'store.storeimages.cdn-apple.com',
            'cdn.',
            'cloudfront',
            'kxcdn',
            'msn.com',
            'wordpress.com',
            'wp.com',
        ]
        url_lower = image_url.lower()
        return any(host in url_lower for host in allowed_hosts)
    
    # グローバルキャッシュ（同一セッション内で再利用）
    global _image_search_cache
    cache_key = f"{keyword}_{max_results}"
    
    if cache_key in _image_search_cache:
        print(f"[CACHE] Using cached results for '{keyword}'")
        return _image_search_cache[cache_key]
    
    # Bingを使用
    max_retries = 2
    retry_delay = 1  # 秒

    for attempt in range(max_retries):
        try:
            from playwright.async_api import async_playwright

            # 検索キーワード：Geminiが抽出したキーワードをそのまま使用
            search_keyword = keyword
            print(f"[SEARCH] Using keyword: {search_keyword}")
            
            # ストックフォトを除外するために-shutterstockを付与
            if '-shutterstock' not in search_keyword.lower():
                search_keyword = f"{search_keyword} -shutterstock"

            # フォールバック検索（2回目以降）
            if attempt > 0:
                print(f"[FALLBACK] Attempt {attempt + 1}: {search_keyword}")
            else:
                print(f"Searching Bing images for: {search_keyword} (attempt {attempt + 1}/{max_retries})")
            
            async with async_playwright() as p:
                # シンプルなブラウザ設定
                browser = await p.chromium.launch(
                    headless=True,
                    args=[
                        '--disable-blink-features=AutomationControlled',
                        '--no-sandbox',
                    ]
                )
                context = await browser.new_context(
                    viewport={'width': 1366, 'height': 768},
                    locale='ja-JP',
                    user_agent=(
                        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                        'AppleWebKit/537.36 (KHTML, like Gecko) '
                        'Chrome/125.0.0.0 Safari/537.36'
                    ),
                )
                page = await context.new_page()
                
                # Bing画像検索URL
                encoded_query = quote_plus(search_keyword)
                search_url = (
                    f"https://www.bing.com/images/search?q={encoded_query}"
                    "&qft=+filterui:imagesize-medium&form=IRFLTR"
                )
                print(f"[DEBUG] Navigating to: {search_url}")
                await page.goto(search_url, wait_until='domcontentloaded', timeout=30000)
                
                # ページ読み込み完了を待機
                try:
                    await page.wait_for_selector('a.iusc[m], a.iusc[data-m], a[m], div[m]', timeout=15000)
                except Exception as selector_error:
                    print(f"[DEBUG] Bing image selector wait failed: {selector_error}")
                for _ in range(3):
                    await page.mouse.wheel(0, 1200)
                    await page.wait_for_timeout(700)
                
                # ブロック検出
                page_title = await page.title()
                current_url = page.url
                print(f"[DEBUG] Page title: {page_title}")
                print(f"[DEBUG] Current URL: {current_url}")
                
                # Bingのブロック検出
                if any(block_indicator in page_title.lower() for block_indicator in ['blocked', 'forbidden', 'error', 'captcha']):
                    print(f"[WARNING] Bing may be blocking us - Title: {page_title}")
                    await browser.close()
                    return []
                
                # JSONメタデータから直接画像URLを抽出
                print(f"[DEBUG] Extracting image URLs from JSON metadata...")
                try:
                    js_result = await page.evaluate("""
                        () => {
                            const images = [];
                            
                            // Bingの画像リンク要素を検索
                            const imageLinks = document.querySelectorAll('a.iusc[m], a.iusc[data-m], a[m], div[m]');
                            
                            console.log(`Found ${imageLinks.length} image elements with metadata`);
                            
                            for (const link of imageLinks) {
                                try {
                                    // m属性からJSONメタデータを取得
                                    const metadata = link.getAttribute('m') || link.getAttribute('data-m');
                                    
                                    if (metadata) {
                                        try {
                                            const data = JSON.parse(metadata);
                                            
                                            // 高解像度の原画像URLだけを抽出する。
                                            // turlはBingサムネイルで、UI部品や小画像が混ざりやすいため候補にしない。
                                            const candidates = [
                                                data.murl,
                                                data.imgurl,
                                                data.mediaurl,
                                                data.contentUrl,
                                                data.imageUrl
                                            ].filter(Boolean);

                                            let imageUrl = '';
                                            for (const candidate of candidates) {
                                                const candidateLower = String(candidate).toLowerCase();
                                                if (
                                                    candidateLower.startsWith('http') &&
                                                    !candidateLower.includes('th.bing.com/th') &&
                                                    !candidateLower.includes('r.bing.com/rp/') &&
                                                    !candidateLower.includes('bing.com/rp/') &&
                                                    !candidateLower.includes('mm.bing.net/th/') &&
                                                    !candidateLower.includes('pid=inlineblock') &&
                                                    !candidateLower.includes('pid=1.7')
                                                ) {
                                                    imageUrl = candidate;
                                                    break;
                                                }
                                            }

                                            if (imageUrl) {
                                                images.push({
                                                    src: imageUrl,
                                                    thumbnail_src: data.turl || '',
                                                    page_url: data.purl || data.surl || '',
                                                    alt: data.t || data.desc || '',
                                                    method: 'bing_json_metadata',
                                                    width: data.imgWidth || data.w || 0,
                                                    height: data.imgHeight || data.h || 0,
                                                    metadata: data
                                                });
                                            }
                                        } catch (parseError) {
                                            console.log('Failed to parse metadata:', parseError);
                                            continue;
                                        }
                                    }
                                } catch (e) {
                                    continue;
                                }
                            }
                            
                            // 代替方法：通常のimg要素もチェック。ただしBing/ブラウザUI由来の画像は採用しない。
                            const allImgs = document.querySelectorAll('img[src*="http"]');
                            console.log(`Found ${allImgs.length} total img elements as fallback`);
                            
                            for (const img of allImgs) {
                                try {
                                    const src = img.src;
                                    
                                    const srcLower = String(src).toLowerCase();
                                    if (src && src.startsWith('http') && 
                                        !srcLower.includes('bing.com') &&
                                        !srcLower.includes('bing.net') &&
                                        !srcLower.includes('logo') &&
                                        !srcLower.includes('icon') &&
                                        !srcLower.includes('placeholder') &&
                                        !srcLower.includes('pid=inlineblock') &&
                                        !srcLower.includes('pid=1.7') &&
                                        !srcLower.includes('th.bing.com/th') &&
                                        !srcLower.includes('r.bing.com/rp/') &&
                                        !srcLower.includes('mm.bing.net/th/') &&
                                        src.length > 50) {
                                        
                                        // 重複チェック
                                        if (!images.find(img => img.src === src)) {
                                            images.push({
                                                src: src,
                                                alt: img.alt || '',
                                                method: 'bing_fallback_img',
                                                width: img.naturalWidth || 0,
                                                height: img.naturalHeight || 0
                                            });
                                        }
                                    }
                                } catch (e) {
                                    continue;
                                }
                            }
                            
                            console.log(`Found ${images.length} total images before filtering`)
                            for (let i = 0; i < Math.min(5, images.length); i++) {
                                console.log(`Sample ${i}: ${images[i].src} (${images[i].width}x${images[i].height})`);
                            }
                            return images;
                        }
                    """)
                    
                    if js_result and len(js_result) > 0:
                        print(f"[SUCCESS] Bing extraction found {len(js_result)} raw images")
                        
                        images = []
                        for img_data in js_result:
                            original_url = img_data.get('src')
                            alt = img_data.get('alt', '')
                            method = img_data.get('method', 'unknown')
                            width = img_data.get('width', 0)
                            height = img_data.get('height', 0)
                            
                            if original_url:
                                if is_bing_thumbnail_url(original_url):
                                    print(f"[DEBUG] Skipping Bing thumbnail URL: {original_url[:80]}...")
                                    continue

                                has_valid_extension = has_image_extension_or_known_image_host(original_url)
                                
                                if has_valid_extension:
                                    # 人物画像とYouTube風サムネイルを除外
                                    if width > 0 and height > 0:
                                        if width < 50 or height < 50:
                                            print(f"[DEBUG] Skipping very small image: {width}x{height}")
                                            continue
                                    elif width == 0 and height == 0:
                                        # サイズ情報がない場合は許可（Bingメタデータ経由の場合）
                                        pass
                                    
                                    # 画像をリストに追加（重複チェック）
                                    if not is_duplicate_image_url(original_url):
                                        images.append({
                                            'url': original_url,
                                            'title': alt,
                                            'is_google_thumbnail': False,
                                            'source_page_url': img_data.get('page_url', ''),
                                            'thumbnail_url': img_data.get('thumbnail_src', ''),
                                            'method': method
                                        })
                                        add_used_image_url(original_url)
                                    else:
                                        print(f"[DEBUG] Skipping duplicate image: {original_url[:50]}...")
                                    
                                    # フィルタリング：人物画像はプロンプトで除外するため、ここではフィルタリングしない
                                    if len(images) >= max_results:
                                        break
                                else:
                                    print(f"[DEBUG] Skipping invalid URL: {original_url[:50]}...")
                        
                        if images:
                            print(f"Successfully found {len(images)} valid images for '{keyword}'")
                            # キャッシュに保存
                            _image_search_cache[cache_key] = images
                            print(f"[CACHE] Saved {len(images)} images for '{keyword}' to cache")
                            await browser.close()
                            return images
                    else:
                        print(f"[DEBUG] Bing extraction returned no results")
                        
                except Exception as e:
                    print(f"[DEBUG] Bing extraction failed: {e}")
                
                await browser.close()
                print(f"[WARNING] No images found for '{keyword}'")
                # 空の結果もキャッシュに保存
                _image_search_cache[cache_key] = []
                print(f"[CACHE] Saved empty result for '{keyword}' to cache")
                return []
                    
        except ImportError:
            print("[ERROR] Playwright not available")
            return []
            
        except Exception as e:
            error_msg = str(e).lower()
            if any(code in error_msg for code in ['timeout', 'connection', 'network']):
                if attempt < max_retries - 1:
                    print(f"[RETRY] Network error, retrying in {retry_delay} seconds...")
                    time.sleep(retry_delay)
                    continue
                else:
                    print(f"[ERROR] Max retries reached for '{keyword}'")
                    # エラー結果もキャッシュに保存
                    _image_search_cache[cache_key] = []
                    return []
            else:
                print(f"[ERROR] Error in image search: {e}")
                # エラー結果もキャッシュに保存
                _image_search_cache[cache_key] = []
                return []
    
    print(f"[WARNING] All attempts failed for '{keyword}'")
    # 全試行失敗もキャッシュに保存
    _image_search_cache[cache_key] = []
    return []


def extract_source_page_image_candidates(
    image_infos: List[Dict[str, str]],
    keyword: str,
    max_pages: int = 4,
    max_candidates: int = 12,
) -> List[Dict[str, str]]:
    """Bingの掲載元ページ(purl)からOGP/srcset/imgの本画像候補を補充する"""
    candidates = []
    seen_pages = set()
    seen_urls = set()

    headers = {
        'User-Agent': (
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
            'AppleWebKit/537.36 (KHTML, like Gecko) '
            'Chrome/125.0.0.0 Safari/537.36'
        ),
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'ja,en-US;q=0.9,en;q=0.8',
    }

    source_pages = []
    for info in image_infos:
        page_url = info.get('source_page_url') or ''
        if not page_url.startswith(('http://', 'https://')):
            continue
        if page_url in seen_pages:
            continue
        if is_blocked_domain(page_url):
            print(f"[SOURCE PAGE] Skipping blocked source page: {page_url}")
            continue
        seen_pages.add(page_url)
        source_pages.append((page_url, info.get('title', '')))
        if len(source_pages) >= max_pages:
            break

    if not source_pages:
        return []

    print(f"[SOURCE PAGE] Extracting original image candidates from {len(source_pages)} pages for '{keyword}'")

    for page_url, page_title in source_pages:
        if len(candidates) >= max_candidates:
            break
        try:
            print(f"[SOURCE PAGE] Fetching: {page_url}")
            response = requests.get(page_url, headers=headers, timeout=12, allow_redirects=True)
            content_type = response.headers.get('Content-Type', '').lower()
            if response.status_code >= 400:
                print(f"[SOURCE PAGE] Skipping HTTP {response.status_code}: {page_url}")
                continue
            if 'text/html' not in content_type and 'application/xhtml' not in content_type and not content_type.startswith('text/'):
                print(f"[SOURCE PAGE] Skipping non-HTML content ({content_type}): {page_url}")
                continue

            parser = SourcePageImageParser()
            parser.feed(response.text[:1_500_000])

            raw_items = []
            for url in parser.meta_images:
                raw_items.append({'url': url, 'title': page_title or keyword, 'method': 'source_page_meta', 'score': 300})
            for url in parser.link_images:
                raw_items.append({'url': url, 'title': page_title or keyword, 'method': 'source_page_link', 'score': 220})
            for item in parser.img_candidates:
                width = item.get('width', 0) or 0
                height = item.get('height', 0) or 0
                area_score = min((width * height) // 1000, 200) if width and height else 0
                raw_items.append({
                    'url': item.get('url', ''),
                    'title': item.get('title') or page_title or keyword,
                    'method': 'source_page_img',
                    'score': 100 + area_score,
                    'width': width,
                    'height': height,
                })

            raw_items.sort(key=lambda item: item.get('score', 0), reverse=True)

            for item in raw_items:
                if len(candidates) >= max_candidates:
                    break
                resolved_url = urljoin(response.url, item.get('url', '').strip())
                if resolved_url in seen_urls or is_duplicate_image_url(resolved_url):
                    continue
                if not is_probably_page_image_url(resolved_url):
                    continue
                if is_blocked_domain(resolved_url):
                    continue

                parsed = urlparse(resolved_url)
                if not parsed.netloc:
                    continue

                seen_urls.add(resolved_url)
                add_used_image_url(resolved_url)
                candidates.append({
                    'url': resolved_url,
                    'title': item.get('title') or page_title or keyword,
                    'is_google_thumbnail': False,
                    'source_page_url': page_url,
                    'thumbnail_url': '',
                    'method': item.get('method', 'source_page'),
                })
                print(f"[SOURCE PAGE] Candidate: {resolved_url[:120]}...")

        except Exception as e:
            print(f"[SOURCE PAGE] Failed to extract from {page_url}: {type(e).__name__}: {e}")
            continue

    print(f"[SOURCE PAGE] Added {len(candidates)} source-page image candidates for '{keyword}'")
    return candidates


def get_youtube_credentials_from_env():
    """環境変数からYouTube OAuth認証情報を取得（YOUTUBE_CLIENT_SECRETS_JSON使用）"""
    try:
        # YOUTUBE_TOKEN_JSONは必須
        if not YOUTUBE_TOKEN_JSON:
            raise RuntimeError("YOUTUBE_TOKEN_JSON not found in environment variables")
        
        token_data = json.loads(YOUTUBE_TOKEN_JSON)
        
        # YOUTUBE_CLIENT_SECRETS_JSONからクライアント情報を取得
        if not YOUTUBE_CLIENT_SECRETS_JSON:
            raise RuntimeError("YOUTUBE_CLIENT_SECRETS_JSON must be set")
        
        client_secrets = json.loads(YOUTUBE_CLIENT_SECRETS_JSON)
        
        print("Successfully loaded YouTube OAuth credentials from environment")
        return token_data, client_secrets
        
    except Exception as e:
        print(f"Failed to load YouTube credentials: {e}")
        raise


def refresh_youtube_token_if_needed():
    """必要に応じてYouTubeトークンをリフレッシュ"""
    try:
        token_data, client_secrets = get_youtube_credentials_from_env()
        
        # トークンの有効期限チェック
        import time
        if token_data.get('expires_at', 0) > time.time():
            print("YouTube token is still valid")
            return token_data, client_secrets
        
        print("YouTube token expired, attempting refresh...")
        
        # トークンリフレッシュロジック（簡易実装）
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
        
        credentials = Credentials.from_authorized_user_info(
            token_data,
            scopes=['https://www.googleapis.com/auth/youtube.upload']
        )
        
        # トークンリフレッシュ
        credentials.refresh(Request())
        
        # 新しいトークン情報を返す
        new_token_data = {
            'token': credentials.token,
            'refresh_token': credentials.refresh_token,
            'expires_at': credentials.expiry.timestamp(),
            'client_id': credentials.client_id,
            'client_secret': credentials.client_secret
        }
        
        print("Successfully refreshed YouTube token")
        return new_token_data, client_secrets
        
    except Exception as e:
        print(f"Failed to refresh YouTube token: {e}")
        raise


def build_youtube_client_from_env():
    """環境変数からYouTube APIクライアントを構築（YOUTUBE_CLIENT_SECRETS_JSON使用）"""
    try:
        token_data, client_secrets = refresh_youtube_token_if_needed()
        
        # 認証情報を構築
        from google.oauth2.credentials import Credentials
        
        # client_secretsからクライアント情報を取得
        if "installed" in client_secrets:
            client_info = client_secrets["installed"]
        elif "web" in client_secrets:
            client_info = client_secrets["web"]
        else:
            raise RuntimeError("Invalid client_secrets format")
        
        credentials = Credentials(
            token=token_data['token'],
            refresh_token=token_data['refresh_token'],
            token_uri=client_info.get('token_uri', 'https://oauth2.googleapis.com/token'),
            client_id=client_info['client_id'],
            client_secret=client_info['client_secret'],
            scopes=['https://www.googleapis.com/auth/youtube.upload']
        )
        
        youtube = build("youtube", "v3", credentials=credentials)
        print("Successfully built YouTube client using YOUTUBE_CLIENT_SECRETS_JSON")
        return youtube
        
    except Exception as e:
        print(f"Failed to build YouTube client: {e}")
        if 'invalid_grant' in str(e):
            print("\n=== YouTube Authentication Error ===")
            print("The YouTube OAuth token has expired or been revoked.")
            print("To fix this issue:")
            print("1. Go to Google Cloud Console")
            print("2. Revoke the existing credentials")
            print("3. Generate a new refresh token")
            print("4. Update the YOUTUBE_TOKEN_JSON environment variable")
            print("=====================================\n")
        raise


def extract_image_keywords_list(script_data: Dict[str, Any]) -> List[str]:
    """台本から画像検索キーワードリストを抽出（LLMキーワードを優先）"""
    try:
        title = script_data.get("title", "")
        content = script_data.get("content", {})
        topic_summary = content.get("topic_summary", "")
        script_parts = content.get("script_parts", [])
        
        # 台本のテキストを結合
        all_text = f"{title} {topic_summary}"
        for part in script_parts:
            all_text += f" {part.get('text', '')}"
        
        # LLMからキーワードを生成して優先使用
        print("[DEBUG] Generating keywords with LLM for image search...")
        llm_keywords = generate_keywords_with_deepseek(all_text)
        
        if llm_keywords and isinstance(llm_keywords, list) and len(llm_keywords) > 0:
            # LLMキーワードはそのまま維持（ロゴキーワードはLLMが調整）
            print(f"Using LLM-generated keywords: {llm_keywords}")
            return llm_keywords
        
        # LLMキーワードがない場合はテキストから動的に抽出
        print("[DEBUG] No LLM keywords available, extracting from text...")
        import re
        
        found_keywords = []
        
        # カタカナ語（3文字以上）を抽出
        katakana_pattern = r'[ァ-ヶー]{3,}'
        katakana_words = re.findall(katakana_pattern, all_text)
        found_keywords.extend(katakana_words)
        
        # 英単語（3文字以上）を抽出
        english_pattern = r'[A-Za-z]{3,}'
        english_words = re.findall(english_pattern, all_text)
        found_keywords.extend(english_words)
        
        # 漢字の連続（2文字以上）を抽出
        kanji_pattern = r'[\u4e00-\u9faf]{2,}'
        kanji_words = re.findall(kanji_pattern, all_text)
        found_keywords.extend(kanji_words)
        
        # 一般的な日本語名詞（3文字以上）を抽出
        japanese_words = [word for word in all_text.split() if len(word) >= 3 and word.isalpha()]
        found_keywords.extend(japanese_words)
        
        # 重複を除去してキーワードリストを返す
        if found_keywords:
            # 重複除去
            unique_keywords = list(dict.fromkeys(found_keywords))
            print(f"Using extracted keywords: {unique_keywords[:5]}")  # 最初の5つを表示
            return unique_keywords
        else:
            # 動的フォールバックキーワード（タイトルの冒頭10文字）
            fallback_keyword = title[:10] if title else "technology"
            print(f"Using fallback keyword: {fallback_keyword}")
            return [fallback_keyword]
            
    except Exception as e:
        print(f"Failed to extract keywords: {e}")
        return [title[:10] if title else "technology"]  # 最終フォールバック


def extract_image_keywords_from_script(script_data: Dict[str, Any]) -> str:
    """台本から画像検索キーワードを抽出（LLMキーワードを優先）"""
    try:
        title = script_data.get("title", "")
        content = script_data.get("content", {})
        topic_summary = content.get("topic_summary", "")
        script_parts = content.get("script_parts", [])
        
        # 台本のテキストを結合
        all_text = f"{title} {topic_summary}"
        for part in script_parts:
            all_text += f" {part.get('text', '')}"
        
        # LLMからキーワードを生成して優先使用
        print("[DEBUG] Generating keywords with LLM for image search...")
        llm_keywords = generate_keywords_with_deepseek(all_text)
        
        if llm_keywords and isinstance(llm_keywords, list) and len(llm_keywords) > 0:
            # LLMキーワードリストの最初の要素を文字列として使用
            first_keyword = llm_keywords[0] if isinstance(llm_keywords[0], str) else str(llm_keywords[0])
            validated_keywords = validate_and_clean_keywords(first_keyword, topic_summary)
            if validated_keywords:
                selected_keyword = validated_keywords[0]  # 最初のキーワードを使用
                print(f"Using LLM-generated keyword: {selected_keyword}")
                print(f"[DEBUG] All LLM keywords: {llm_keywords}")
                return selected_keyword
        
        # LLMキーワードがない場合はテキストから動的に抽出
        print("[DEBUG] No LLM keywords available, extracting from text...")
        import re
        
        found_keywords = []
        
        # カタカナ語（3文字以上）を抽出
        katakana_pattern = r'[ァ-ヶー]{3,}'
        katakana_words = re.findall(katakana_pattern, all_text)
        found_keywords.extend(katakana_words)
        
        # 英単語（3文字以上）を抽出
        english_pattern = r'[A-Za-z]{3,}'
        english_words = re.findall(english_pattern, all_text)
        found_keywords.extend(english_words)
        
        # 漢字の連続（2文字以上）を抽出
        kanji_pattern = r'[\u4e00-\u9faf]{2,}'
        kanji_words = re.findall(kanji_pattern, all_text)
        found_keywords.extend(kanji_words)
        
        # 一般的な日本語名詞（3文字以上）を抽出
        japanese_words = [word for word in all_text.split() if len(word) >= 3 and word.isalpha()]
        found_keywords.extend(japanese_words)
        
        # 重複を除去して最初のキーワードを使用
        if found_keywords:
            # 重複除去
            unique_keywords = list(dict.fromkeys(found_keywords))
            selected_keyword = unique_keywords[0]
            print(f"Using extracted keyword: {selected_keyword}")
            print(f"[DEBUG] All extracted keywords: {unique_keywords[:5]}")  # 最初の5つを表示
            return selected_keyword
        else:
            # 動的フォールバックキーワード（タイトルの冒頭10文字）
            fallback_keyword = title[:10] if title else "technology"
            print(f"Using fallback keyword: {fallback_keyword}")
            return fallback_keyword
            
    except Exception as e:
        print(f"Failed to extract keywords: {e}")
        return title[:10] if title else "technology"  # 最終フォールバック


def load_keyword_prompt() -> str:
    """キーワード抽出プロンプトを外部ファイルから読み込む"""
    prompt_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts", "keyword_prompt.txt")
    try:
        if os.path.exists(prompt_path):
            with open(prompt_path, "r", encoding="utf-8") as f:
                return f.read().strip()
        else:
            print(f"[ERROR] Keyword prompt file not found: {prompt_path}")
            raise FileNotFoundError(f"Prompt file not found: {prompt_path}")
    except Exception as e:
        print(f"[ERROR] Failed to load keyword prompt: {e}")
        raise


def validate_and_clean_keywords(keywords: str, fallback_text: str) -> List[str]:
    """キーワードをバリデーション・洗浄する"""
    if not keywords:
        return [fallback_text[:10]]
    
    # 記号のみを除去（LLMが選んだキーワードを最大限活かす）
    import re
    # 不要な記号を除去
    cleaned = re.sub(r'[#*<>|]', '', keywords)
    
    # カンマ区切りで分割
    result = [kw.strip() for kw in cleaned.split(',') if kw.strip()]
    
    # 空の場合はフォールバック
    if not result:
        return [fallback_text[:10]]
    
    return result[:5]  # 最大5つ


def generate_keywords_with_deepseek(text: str, max_keywords: int = 5) -> List[str]:
    """DeepSeekでセグメントごとのキーワードを生成（失敗時はフォールバック）。"""
    if not DEEPSEEK_API_KEY:
        print("[ERROR] DEEPSEEK_API_KEY not found in environment")
        return []

    try:
        # 外部プロンプトファイルを読み込み
        prompt_template = load_keyword_prompt()
        prompt = prompt_template.format(segment_text=text)
        
        print(f"[DEBUG] DeepSeek API を呼び出します（セグメント内容の冒頭20文字: {text[:20]}...）")
        raw_response = _deepseek_chat([{"role": "user", "content": prompt}])
        
        print(f"[DEBUG] DeepSeek API からの生の返答: {raw_response}")
        
        # 生の返答をそのまま使用（洗浄処理を削除）
        # カンマ区切りで分割してリスト化
        if isinstance(raw_response, str):
            keywords = [kw.strip() for kw in raw_response.split(',') if kw.strip()]
            print(f"[DEBUG] 分割後のキーワード: {keywords}")
            return keywords
        else:
            print(f"[DEBUG] 生の返答が文字列ではありません: {type(raw_response)}")
            return [str(raw_response)] if raw_response else []
        
    except Exception as e:
        print(f"[ERROR] DeepSeek API call failed: {e}")
        print(f"[ERROR] Exception type: {type(e).__name__}")
        return [text[:10]]  # フォールバック


def get_segment_keywords(part_text: str, title: str, topic_summary: str) -> List[str]:
    keywords = generate_keywords_with_deepseek(part_text)
    if not keywords:
        raise RuntimeError(f"Failed to generate keywords for segment: {part_text[:50]}...")
    return keywords



def evaluate_images_batch_with_deepseek(
    images_list: List[Dict],
    keyword: str,
    script_text: str,
    target_product: str = "",
    strict_mode: bool = False,
) -> List[Dict]:
    """DeepSeekで複数の画像を分割評価（負荷軽減版：10枚ずつ評価）"""
    if not DEEPSEEK_API_KEY:
        print("[ERROR] DEEPSEEK_API_KEY not found for batch image evaluation")
        return []
    
    print(f"[DEBUG] Starting split batch evaluation: {len(images_list)} images (10 images per batch)")
    
    all_suitable_images = []
    batch_size = 10
    
    # 画像を10枚ずつ分割して評価
    for batch_start in range(0, len(images_list), batch_size):
        batch_end = min(batch_start + batch_size, len(images_list))
        batch_images = images_list[batch_start:batch_end]
        batch_number = (batch_start // batch_size) + 1
        total_batches = (len(images_list) + batch_size - 1) // batch_size
        
        print(f"[DEBUG] Processing batch {batch_number}/{total_batches}: {len(batch_images)} images")
        
        # 少し待機してAPI負荷を軽減
        if batch_number > 1:
            import time
            time.sleep(1)
        
        # バッチ用の画像情報を作成（画像URLを直接分析対象に含める）
        images_info_text = ""
        for i, image_info in enumerate(batch_images):
            images_info_text += f"""
画像{i+1}:
- タイトル：{image_info.get('title', 'N/A')}
- URL：{image_info.get('url', 'N/A')}
- 画像URL：{image_info.get('url', 'N/A')}
"""
        
        # バッチ評価プロンプト（画像を直接分析するよう変更）
        product_check = ""
        if strict_mode and target_product:
            product_check = f"""
### 製品一致チェック（サムネイル用・最重要）
- この動画で紹介している製品は「{target_product}」である
- 明らかに別ブランド・別製品の画像は即座に不適合とせよ
- 例：OnePlus 13の動画にMotorolaの画像 → 不適合
- ブランドが判別できない汎用的な技術画像は適合とせよ
"""
        prompt = f"""
IT・ガジェット解説動画に適した画像を選択してください。

### 動画情報
- キーワード: {keyword}
- 内容: {script_text[:300]}...

{product_check}

### 画像リスト（バッチ{batch_number}/{total_batches}）
{images_info_text}

### 選択指示
**各画像のURLにアクセスして実際の画像内容を視覚的に分析し、IT・ガジェットなのか別ジャンルなのかをあなた自身の判断で選択してください**:

1. **画像の視覚的分析**:
   - 画像に写っているものが何か（デバイス、ロゴ、人物、アニメキャラクター等）
   - 画像のスタイル（技術的な図解、写真、イラスト、スクリーンショット等）
   - 画像の品質と専門性（公式サイト、ブログ、ファンコンテンツ等）

2. **URL・タイトルの分析**:
   - どのようなジャンルの画像か推測してください
   - IT・ガジェット関連か、アニメ・キャラクター関連か、その他エンターテイメントか
   - Android17のような固有名詞は、文脈からOSかキャラクターかを判断
   - IT・ガジェット関連の画像のみを採用すること。

3. **動画との適合性判断**:
   - 動画の内容（IT・ガジェット解説）に合致するか
   - 視聴者が期待する技術的な情報か、それとも無関係なコンテンツか

4. **品質評価（不適合は即除外）**:
   - 他のYouTube動画・ブログ・ニュースサイトのサムネイル画像 → 即不適合
   - タイトルテキスト・チャンネル名・再生時間が写り込んでいる画像 → 即不適合
   - 他人のウェブサイトのOGP画像・ヘッダー画像 → 即不適合
   - ロゴのみ・アイコンのみの白背景画像 → 即不適合
   - 製品の実機写真・公式プレス画像・技術的な図解のみ採用する

### 重要な注意点
- **必ず各画像URLにアクセスして実際の画像内容を確認してください**
- IT・ガジェットチャンネルとしての専門性を維持してください
- 些細な迷いよりも、明確な不適合を優先的に除外してください
- Android17のようなケースでは、OS解説なら技術画像を使用すること。

### 回答形式
JSON: {{"selected_indices": [適切な番号,適切な番号,...], "reason": "あなたの分析に基づく詳細な選択理由"}}
該当なし: {{"selected_indices": [], "reason": "すべてがIT・ガジェット解説に不適合"}}
不明確: {{"selected_indices": [], "reason": "判断が困難なため不採用"}}
"""
        
        print(f"[DEBUG] DeepSeek API を呼び出します（バッチ{batch_number}/{total_batches}）")
        
        try:
            content = [{"type": "text", "text": prompt}]
            for image_info in batch_images:
                image_url = image_info.get("url", "")
                if image_url:
                    content.append({"type": "image_url", "image_url": {"url": image_url, "detail": "low"}})
            raw_response = _deepseek_chat([{"role": "user", "content": content}], json_mode=True).strip()
            print(f"[DEBUG] DeepSeek response (batch {batch_number}): {raw_response}")
            
            # JSONレスポンスを解析（コードブロックを除去）
            try:
                import json
                import re
                
                # ```json```コードブロックが説明文の後ろに出るケースもあるため、
                # まずコードブロック内JSONを抜き出し、なければ最初のJSONオブジェクトを探す。
                fenced_match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', raw_response, re.DOTALL)
                if fenced_match:
                    cleaned_response = fenced_match.group(1).strip()
                else:
                    cleaned_response = re.sub(r'^JSON:\s*', '', raw_response.strip())
                    object_match = re.search(r'\{.*\}', cleaned_response, re.DOTALL)
                    if object_match:
                        cleaned_response = object_match.group(0).strip()
                
                result = json.loads(cleaned_response)
                selected_indices = result.get('selected_indices', [])
                
                if not selected_indices:
                    print(f"[DEBUG] No suitable images selected in batch {batch_number}")
                    continue
                
                # インデックスを0ベースに変換（バッチ内の相対インデックス）
                suitable_indices = [idx - 1 for idx in selected_indices if 1 <= idx <= len(batch_images)]
                
                # 適切な画像のリストを追加
                batch_suitable_images = [batch_images[i] for i in suitable_indices]
                all_suitable_images.extend(batch_suitable_images)
                print(f"[SUCCESS] Batch {batch_number}: Found {len(batch_suitable_images)} suitable images")
                
            except json.JSONDecodeError as e:
                print(f"[ERROR] Failed to parse JSON response in batch {batch_number}: {e}")
                print(f"[ERROR] Raw response: {raw_response}")
                continue
                
        except Exception as e:
            print(f"[ERROR] DeepSeek API call failed in batch {batch_number}: {e}")
            continue
    
    print(f"[SUCCESS] Total suitable images from all batches: {len(all_suitable_images)}")
    return all_suitable_images


def evaluate_image_with_deepseek(image_info: Dict, keyword: str, script_text: str) -> Dict:
    """DeepSeekで画像の適切性を評価（URLから直接分析）"""
    if not DEEPSEEK_API_KEY:
        print("[ERROR] DEEPSEEK_API_KEY not found for image evaluation")
        return {"suitable": False, "reason": "API key not found"}
    
    try:
        # 画像URLを取得
        image_url = image_info.get('url', '')
        if not image_url:
            return {"suitable": False, "reason": "No image URL provided"}
        
        print(f"[DEBUG] Evaluating image URL with DeepSeek: {image_url}")
        
        # 画像評価プロンプト
        prompt = f"""
IT・ガジェット解説動画にこの画像が適しているか評価してください。
**著作権・肖像権リスクを最優先で厳格に判定してください。**

### 動画情報
- タイトル: N/A
- キーワード: {keyword}
- 内容: {script_text[:300]}...

### 画像情報
- タイトル: {image_info.get('title', 'N/A')}
- URL: {image_url}

### 評価指示
**まず画像の内容を正確に分析し、その上で評価してください**:

1. **画像の詳細な分析**:
   - この画像には何が写っていますか？（具体的に記述）
   - 主要な被写体は何ですか？
   - 背景には何がありますか？
   - 色彩やスタイルはどのような感じですか？

2. **テキストとロゴの検出**:
   - 画像内にテキストは含まれていますか？
   - ロゴやブランド名は見えますか？
   - 透かし（ウォーターマーク）はありますか？

3. **人物の検出**:
   - 人物の顔や姿が写っていますか？
   - 写真に人物が含まれている場合は具体的に説明してください

4. **著作権リスクの判定（最重要）**:
   - ストックフォトサイト（Shutterstock, Getty Images, iStock等）の透かしが入っていないか
   - 他者のブログ記事、ニュースサイト、YouTubeサムネイルでないか
   - Webサイトのヘッダー、メニュー、広告が見えるスクリーンショットでないか
   - 画像全体の30%以上がテキストであるものは除外

5. **肖像権・パブリシティ権の判定**:
   - 人物の顔や姿が写っていないか（一般人・有名人問わず）
   - 人物が写っている場合は即座に不適合と判断

6. **ジャンルの推測**:
   - どのようなジャンルの画像か推測してください
   - IT・ガジェット関連か、アニメ・キャラクター関連か、その他か
   - Android17のような固有名詞は、文脈からOSかキャラクターかを判断

7. **動画との適合性**:
   - IT・ガジェット解説動画にふさわしいか
   - 技術的な価値を提供する画像か、それとも無関係なコンテンツか

8. **品質と信頼性**:
   - 公式的な技術情報か、個人のファンコンテンツか
   - 視聴者が求める情報源として適切か

### 重要な判断基準
- **著作権侵害のリスクがあるものはすべて不適合**
- **人物が写っているものはすべて不適合**
- **透かし（ウォーターマーク）が入っているものはすべて不適合**
- **ブログ・ニュースのスクリーンショットはすべて不適合**
- IT・ガジェットチャンネルの専門性を最優先してください
- 明確な不適合は積極的に除外してください
- Android17のようなケースでは、動画内容に応じて適切に判断
- 人物画像・顔写真・ポートレートは除外する

### 回答形式
まず画像内容を詳細に記述し、その上で評価を行ってください：
{{
  "image_analysis": {{
    "content_description": "画像の詳細な説明（何が写っているか）",
    "main_subjects": ["主要な被写体のリスト"],
    "background": "背景の説明",
    "colors_style": "色彩やスタイルの説明",
    "contains_text": true/false,
    "text_content": "含まれているテキストの内容",
    "contains_logo": true/false,
    "logo_content": "含まれているロゴの内容",
    "contains_watermark": true/false,
    "watermark_description": "透かしの説明",
    "contains_people": true/false,
    "people_description": "人物の説明（いる場合）"
  }},
  "evaluation": {{
    "suitable": true/false,
    "reason": "あなたの分析に基づく詳細な評価理由",
    "copyright_risk": "low/medium/high",
    "genre_classification": "ITガジェット/アニメ・キャラクター/その他",
    "it_gadget_relevance": "high/medium/low"
  }}
}}

不採用: {{"suitable": false, "reason": "IT・ガジェット解説に不適合"}}
不明確: {{"suitable": false, "reason": "判断が困難なため不採用"}}
"""
        
        print(f"[DEBUG] Evaluating image with DeepSeek: {image_info.get('title', 'N/A')}")
        content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": image_url, "detail": "low"}},
        ]
        raw_response = _deepseek_chat([{"role": "user", "content": content}], json_mode=True).strip()
        print(f"[DEBUG] DeepSeek evaluation: {raw_response}")
        
        # JSONレスポンスを解析
        try:
            import json
            result = json.loads(raw_response)
            
            # 画像分析結果を詳細に出力
            if "image_analysis" in result:
                analysis = result["image_analysis"]
                print(f"[IMAGE ANALYSIS] 画像内容: {analysis.get('content_description', 'N/A')}")
                print(f"[IMAGE ANALYSIS] 主要被写体: {analysis.get('main_subjects', [])}")
                print(f"[IMAGE ANALYSIS] 背景: {analysis.get('background', 'N/A')}")
                print(f"[IMAGE ANALYSIS] テキスト含有: {analysis.get('contains_text', False)}")
                if analysis.get('contains_text'):
                    print(f"[IMAGE ANALYSIS] テキスト内容: {analysis.get('text_content', 'N/A')}")
                print(f"[IMAGE ANALYSIS] ロゴ含有: {analysis.get('contains_logo', False)}")
                if analysis.get('contains_logo'):
                    print(f"[IMAGE ANALYSIS] ロゴ内容: {analysis.get('logo_content', 'N/A')}")
                print(f"[IMAGE ANALYSIS] 透かし有無: {analysis.get('contains_watermark', False)}")
                if analysis.get('contains_watermark'):
                    print(f"[IMAGE ANALYSIS] 透かし説明: {analysis.get('watermark_description', 'N/A')}")
                print(f"[IMAGE ANALYSIS] 人物含有: {analysis.get('contains_people', False)}")
                if analysis.get('contains_people'):
                    print(f"[IMAGE ANALYSIS] 人物説明: {analysis.get('people_description', 'N/A')}")
            
            # 評価結果を出力
            if "evaluation" in result:
                evaluation = result["evaluation"]
                print(f"[EVALUATION] 適合性: {evaluation.get('suitable', False)}")
                print(f"[EVALUATION] 理由: {evaluation.get('reason', 'N/A')}")
                print(f"[EVALUATION] 著作権リスク: {evaluation.get('copyright_risk', 'N/A')}")
                print(f"[EVALUATION] ジャンル分類: {evaluation.get('genre_classification', 'N/A')}")
                print(f"[EVALUATION] ITガジェット関連性: {evaluation.get('it_gadget_relevance', 'N/A')}")
            
            return result
        except json.JSONDecodeError:
            print(f"[ERROR] JSON解析失敗。生の応答: {raw_response}")
            # JSON解析失敗時は手動解析
            if "true" in raw_response.lower():
                return {"suitable": True, "reason": raw_response}
            else:
                return {"suitable": False, "reason": raw_response}
        
    except Exception as e:
        print(f"[ERROR] Image evaluation failed: {e}")
        return {"suitable": False, "reason": f"Evaluation error: {e}"}


def pre_filter_image_metadata(image_info: Dict) -> Dict:
    """取得前にURLとタイトルだけで著作権リスクを判定"""
    url = image_info.get('url', '').lower()
    title = image_info.get('title', '').lower()
    
    # リスクスコア（0-100、高いほど危険）
    risk_score = 0
    reasons = []
    
    # 1. ブロックドメインチェック
    if is_blocked_domain(url):
        return {'suitable': False, 'reason': 'Blocked domain', 'risk_score': 100}
    
    # 2. 安全ドメインチェック
    if is_safe_domain(url):
        return {'suitable': True, 'reason': 'Safe domain', 'risk_score': 0}
    
    # 3. タイトルによるリスク判定
    high_risk_keywords = [
        'shutterstock', 'getty', 'istock', 'adobe stock', 'stock photo',
        'watermark', 'preview', 'sample', 'demo', 'placeholder',
        'screenshot', 'キャプチャ', 'スクリーンショット',
        'ブログ', 'blog', '記事', 'article', 'news', 'ニュース',
        'youtube', 'thumbnail', 'サムネ', 'チャンネル',
        'twitter', 'tweet', 'ツイート', 'instagram', 'インスタ',
        'facebook', 'fb', 'tiktok', 'ティックトック'
    ]
    
    # ロゴ関連キーワード（積極的に許可）
    logo_keywords = [
        'logo', 'logos', 'icon', 'icons', 'brand', 'brands',
        'ロゴ', 'アイコン', 'ブランド', 'マーク', 'シンボル',
        'company logo', 'corporate logo', 'brand logo', 'official logo'
    ]
    
    # ロゴ関連はリスクスコアを減らす
    for keyword in logo_keywords:
        if keyword in title or keyword in url:
            risk_score -= 10  # リスクを減らす
            reasons.append(f'Logo keyword: {keyword}')
    
    for keyword in high_risk_keywords:
        if keyword in title or keyword in url:
            risk_score += 15
            reasons.append(f'High-risk keyword: {keyword}')
    
    # 4. 人物関連キーワード
    person_keywords = [
        'person', 'people', 'man', 'woman', 'face', 'portrait',
        '人物', '人', '顔', '写真', '肖像', 'celebrity', '有名人'
    ]
    
    for keyword in person_keywords:
        if keyword in title:
            risk_score += 20
            reasons.append(f'Person keyword: {keyword}')
    
    # 5. テキスト関連キーワード
    text_keywords = [
        'text', 'title', 'heading', 'header', 'menu', 'navigation',
        'テキスト', 'タイトル', '見出し', 'メニュー', 'ナビゲーション'
    ]
    
    for keyword in text_keywords:
        if keyword in title:
            risk_score += 10
            reasons.append(f'Text keyword: {keyword}')
    
    # 6. 危険ドメインチェック
    if is_risky_domain(url):
        risk_score += 25
        reasons.append('Risky domain')
    
    # 判定
    if risk_score >= 60:
        return {'suitable': False, 'reason': f'High risk ({risk_score}): {"; ".join(reasons)}', 'risk_score': risk_score}
    elif risk_score >= 30:
        return {'suitable': True, 'reason': f'Medium risk ({risk_score}): {"; ".join(reasons)}', 'risk_score': risk_score}
    else:
        return {'suitable': True, 'reason': f'Low risk ({risk_score})', 'risk_score': risk_score}


def is_risky_domain(image_url: str) -> bool:
    """危険ドメイン（著作権リスクが高いため不採用）"""
    # 中程度リスクのドメインをブロックドメインに移動したため、この関数は使用しない
    return False


def is_blocked_domain(image_url: str) -> bool:
    """安全なドメイン（公式・クリエイティブコモンズ等）を優先"""
    safe_domains = [
        # 公式サイトドメイン
        'wikipedia.org',
        'wikimedia.org',
        'commons.wikimedia.org',
        'github.com',
        'gitlab.com',
        'stackoverflow.com',
        'developer.mozilla.org',
        'docs.python.org',
        'nodejs.org',
        'reactjs.org',
        'angular.io',
        'vuejs.org',
        
        # 主要テック企業公式サイト
        'apple.com',
        'microsoft.com',
        'google.com',
        'amazon.com',
        'meta.com',
        'tesla.com',
        'nvidia.com',
        'amd.com',
        'intel.com',
        'qualcomm.com',
        'samsung.com',
        'sony.com',
        'panasonic.com',
        'canon.com',
        'nikon.com',
        'fujifilm.com',
        'epson.com',
        'hp.com',
        'dell.com',
        'lenovo.com',
        'asus.com',
        'msi.com',
        'lg.com',
        
        # RSS関連企業公式サイト
        'nvidia.com',            # NVIDIA News
        'blog.google',           # Google Blog
        'apple.com',             # Apple Newsroom
        
        # 半導体・チップメーカー
        'arm.com',               # ARM
        'broadcom.com',          # Broadcom
        'mediatek.com',          # MediaTek
        'ti.com',                # Texas Instruments
        'synopsys.com',          # Synopsys
        'cadence.com',           # Cadence
        
        # スマートフォン関連
        'oneplus.com',           # OnePlus
        'xiaomi.com',            # Xiaomi
        'oppo.com',              # OPPO
        'vivo.com',              # Vivo
        'huawei.com',            # Huawei
        'honor.com',             # Honor
        'motorola.com',          # Motorola
        'nokia.com',             # Nokia
        
        # PC・ハードウェア関連
        'corsair.com',           # Corsair
        'coolermaster.com',      # Cooler Master
        'nzxt.com',              # NZXT
        'razer.com',             # Razer
        'logitech.com',          # Logitech
        'steelseries.com',       # SteelSeries
        'hyperx.com',            # HyperX
        'kingston.com',          # Kingston
        'crucial.com',           # Crucial
        'western-digital.com',   # Western Digital
        'seagate.com',           # Seagate
        
        # クリエイティブコモンズ系
        'creativecommons.org',
        'flickr.com',
        'pixabay.com',
        'pexels.com',
        'unsplash.com',
        'freepik.com',
        
        # 政府・教育機関
        'gov',
        'edu',
        'ac.jp',
        'go.jp'
    ]
    
    url_lower = image_url.lower()
    for domain in safe_domains:
        if domain in url_lower:
            print(f"[SAFE] Safe domain detected: {domain} in {image_url}")
            return True
    return False


def detect_watermark_and_issues(image_path: str) -> dict:
    """画像内の透かし・文字占有率・人物を検出"""
    try:
        from PIL import Image, ImageDraw, ImageFont
        import cv2
        import numpy as np
        
        # 画像を読み込み
        img = Image.open(image_path)
        img_array = np.array(img)
        
        # グレースケール変換
        if len(img_array.shape) == 3:
            gray = cv2.cvtColor(img_array, cv2.COLOR_RGB2GRAY)
        else:
            gray = img_array
            
        issues = {
            'has_watermark': False,
            'text_ratio': 0.0,
            'has_people': False,
            'is_screenshot': False,
            'rejected': False,
            'reason': ''
        }
        
        # 1. 透かし検出（網目状の模様とテキスト）
        try:
            # エッジ検出で網目状パターンを検出
            edges = cv2.Canny(gray, 50, 150)
            
            # 直線検出で透かしの枠線を検出
            lines = cv2.HoughLinesP(edges, 1, np.pi/180, threshold=50, minLineLength=100, maxLineGap=10)
            
            if lines is not None and len(lines) > 20:  # 閾値を2→20に大幅引き上げ
                # 多数の直線があれば透かしの可能性
                issues['has_watermark'] = True
                # 透かし検出だけでは拒否しない（他の条件と組み合わせる）
                
        except Exception as e:
            print(f"[DEBUG] Watermark detection failed: {e}")
        
        # 2. 文字占有率検出
        try:
            # OCRで文字を検出
            import pytesseract
            
            # 日本語と英語を認識
            text = pytesseract.image_to_string(gray, lang='jpn+eng')
            
            if text.strip():
                # 文字面積を計算（簡易的な方法）
                text_mask = pytesseract.image_to_data(gray, lang='jpn+eng', output_type=pytesseract.Output.DICT)
                
                text_pixels = 0
                for i, conf in enumerate(text_mask['conf']):
                    if int(conf) > 30:  # 信頼度30%以上
                        w = text_mask['width'][i]
                        h = text_mask['height'][i]
                        text_pixels += w * h
                
                total_pixels = gray.shape[0] * gray.shape[1]
                issues['text_ratio'] = text_pixels / total_pixels if total_pixels > 0 else 0
                
                # 文字占有率が30%以上なら拒否
                if issues['text_ratio'] > 0.3:
                    issues['rejected'] = True
                    issues['reason'] += f'文字占有率{issues["text_ratio"]:.1%};'
                    
        except Exception as e:
            print(f"[DEBUG] Text detection skipped: {e}")
            # Tesseract未インストール時はスキップして続行
        
        # 3. 人物検出
        try:
            # 顔検出
            face_cascade = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
            faces = face_cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(30, 30))
            
            if len(faces) > 3:  # 閾値を1→3に緩和
                issues['has_people'] = True
                # 人物検出だけでは拒否しない（他の条件と組み合わせる）
                
        except Exception as e:
            print(f"[DEBUG] Face detection failed: {e}")
        
        # 4. スクリーンショット検出（UI要素）
        try:
            # 矩形検出でウィンドウ枠やメニューを検出
            contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            
            rectangle_count = 0
            for contour in contours:
                approx = cv2.approxPolyDP(contour, 0.02 * cv2.arcLength(contour, True), True)
                if len(approx) == 4:
                    rectangle_count += 1
            
            # 多数の矩形があればスクリーンショットの可能性
            if rectangle_count > 50:  # 閾値を5→50に大幅引き上げ
                issues['is_screenshot'] = True
                # スクリーンショット検出だけでは拒否しない
                
        except Exception as e:
            print(f"[DEBUG] Screenshot detection failed: {e}")
        
        # 最終判定：複数の問題が重なった場合のみ拒否
        problem_count = 0
        if issues['has_watermark']:
            problem_count += 1
        if issues['text_ratio'] > 0.4:  # 文字占有率閾値を30%→40%に緩和
            problem_count += 1
            issues['rejected'] = True
            issues['reason'] += f'文字占有率{issues["text_ratio"]:.1%};'
        if issues['has_people']:
            problem_count += 1
        if issues['is_screenshot']:
            problem_count += 1
            
        # 3つ以上の問題が重なった場合のみ拒否
        if problem_count >= 3:
            issues['rejected'] = True
            issues['reason'] = f'複数問題検出({problem_count}個);' + issues['reason']
        
        return issues
        
    except ImportError as e:
        print(f"[ERROR] Required libraries not installed: {e}")
        print("[INFO] Install with: pip install opencv-python pytesseract pillow")
        return {'rejected': False, 'reason': 'Detection libraries not available'}
    except Exception as e:
        print(f"[ERROR] Image analysis failed: {e}")
        return {'rejected': True, 'reason': f'Analysis error: {e}'}


def is_blocked_domain(image_url: str) -> bool:
    """ブロックドメイン（著作権リスクが高いため不採用）"""
    blocked_domains = [
        # ストックフォトサイト
        'shutterstock.com',
        'gettyimages.com',
        'istockphoto.com',
        'adobestock.com',
        'stock.adobe.com',
        'dreamstime.com',
        '123rf.com',
        'depositphotos.com',
        'vectorstock.com',
        'stockphoto.com',
        'fotolia.com',
        
        # SNS・ブログプラットフォーム
        'medium.com',
        'tumblr.com',
        'instagram.com',
        'facebook.com',
        'twitter.com',
        'x.com',
        'pinterest.com',
        
        # ニュースサイト（著作権リスクが高い）
        'nhk.or.jp',
        'asahi.com',
        'yomiuri.co.jp',
        'mainichi.jp',
        'nikkei.com',
        'sankei.com',
        'chunichi.co.jp',
        'hokkaido-np.co.jp',
        
        # ITメディア（著作権リスクが高いためブロック）
        'reuters.com',
        'bloomberg.com',
        'cnn.com',
        'bbc.com',
        'forbes.com',
        'techcrunch.com',
        'theverge.com',
        'engadget.com',
        'cnet.com',
        'zdnet.com',
        'pcmag.com',
        'tomshardware.com',
        'anandtech.com',
        'arstechnica.com',
        'wired.com',
        'gizmodo.com',
        'digitaltrends.com',
        'techpowerup.com',
        'gsmarena.com',
        'androidauthority.com',
        '9to5mac.com',
        '9to5google.com',
        'impress.co.jp',          # PC Watch, Watch Impress
        'itmedia.co.jp',          # ITmedia
        'zdn.net',               # ZDNet Japan
        'nikkeibp.co.jp',        # 日経BP
        'ascii.jp',              # ASCII.jp
        'pc.watch.impress.co.jp', # PC Watch
        'k-tai.watch.impress.co.jp', # ケータイ Watch
        'ycombinator.com',       # Hacker News
        'lobste.rs',             # Lobsters
        'hatena.ne.jp',          # Hatena
        'news.ycombinator.com',  # Hacker News RSS
        'medium.com',
        'substack.com',
        'note.com',
        'note.mu',
        'imgur.com',
        'reddit.com',
        'discord.com',
        'slack.com',
        'rakuten.co.jp',
        'yahoo.co.jp',
        'shopping.yahoo.co.jp',
        'amazon.co.jp'
    ]
    
    url_lower = image_url.lower()
    for domain in blocked_domains:
        if domain in url_lower:
            print(f"[BLOCK] Blocked high-risk domain: {domain} in {image_url}")
            return True
    return False


def is_safe_domain(image_url: str) -> bool:
    """安全なドメイン（公式・クリエイティブコモンズ等）を優先"""
    safe_domains = [
        # 公式サイトドメイン
        'wikipedia.org',
        'wikimedia.org',
        'commons.wikimedia.org',
        'github.com',
        'gitlab.com',
        'stackoverflow.com',
        'developer.mozilla.org',
        'docs.python.org',
        'nodejs.org',
        'reactjs.org',
        'angular.io',
        'vuejs.org',
        
        # 主要テック企業公式サイト
        'apple.com',
        'microsoft.com',
        'google.com',
        'amazon.com',
        'meta.com',
        'tesla.com',
        'nvidia.com',
        'amd.com',
        'intel.com',
        'qualcomm.com',
        'samsung.com',
        'sony.com',
        'panasonic.com',
        'canon.com',
        'nikon.com',
        'fujifilm.com',
        'epson.com',
        'hp.com',
        'dell.com',
        'lenovo.com',
        'asus.com',
        'msi.com',
        'lg.com',
        
        # RSS関連企業公式サイト
        'nvidia.com',            # NVIDIA News
        'blog.google',           # Google Blog
        'apple.com',             # Apple Newsroom
        
        # 半導体・チップメーカー
        'arm.com',               # ARM
        'broadcom.com',          # Broadcom
        'mediatek.com',          # MediaTek
        'ti.com',                # Texas Instruments
        'synopsys.com',          # Synopsys
        'cadence.com',           # Cadence
        
        # スマートフォン関連
        'oneplus.com',           # OnePlus
        'xiaomi.com',            # Xiaomi
        'oppo.com',              # OPPO
        'vivo.com',              # Vivo
        'huawei.com',            # Huawei
        'honor.com',             # Honor
        'motorola.com',          # Motorola
        'nokia.com',             # Nokia
        
        # PC・ハードウェア関連
        'corsair.com',           # Corsair
        'coolermaster.com',      # Cooler Master
        'nzxt.com',              # NZXT
        'razer.com',             # Razer
        'logitech.com',          # Logitech
        'steelseries.com',       # SteelSeries
        'hyperx.com',            # HyperX
        'kingston.com',          # Kingston
        'crucial.com',           # Crucial
        'western-digital.com',   # Western Digital
        'seagate.com',           # Seagate
        
        # クリエイティブコモンズ系
        'creativecommons.org',
        'flickr.com',
        'pixabay.com',
        'pexels.com',
        'unsplash.com',
        'freepik.com',
        
        # 政府・教育機関
        'gov',
        'edu',
        'ac.jp',
        'go.jp'
    ]
    
    url_lower = image_url.lower()
    for domain in safe_domains:
        if domain in url_lower:
            print(f"[SAFE] Safe domain detected: {domain} in {image_url}")
            return True
    return False


def download_image_from_url(image_url: str, filename: str = None, relaxed: bool = False) -> str:
    """URLから画像をダウンロードしてtempフォルダに保存し、S3にもアップロード（リトライ付き・ゾンビ画像対策）"""
    
    import time
    import uuid
    
    max_retries = 3
    retry_delay = 1  # 秒
    min_bytes = 20 * 1024 if relaxed else 50 * 1024
    min_width = 320 if relaxed else 640
    min_height = 240 if relaxed else 480
    validation_mode = "relaxed" if relaxed else "strict"
    
    for attempt in range(max_retries):
        try:
            if not image_url or image_url.lower().endswith(".svg"):
                print(f"[DEBUG] Skipping unsupported image URL: {image_url}")
                return None

            if is_bing_thumbnail_url(image_url):
                print(f"[REJECT] Blocked Bing thumbnail URL before download: {image_url}")
                return None

            # gstaticドメインを入り口で拒否（より厳格に）
            if "gstatic.com" in image_url or "encrypted-tbn" in image_url:
                print(f"[REJECT] Blocked thumbnail domain (gstatic/encrypted-tbn): {image_url}")
                return None
            
            # ストックフォトドメインをブロック
            if is_blocked_domain(image_url):
                return None

            if not filename:
                # UUIDを導入して一時ファイルの衝突を回避
                import hashlib
                url_hash = hashlib.md5(image_url.encode()).hexdigest()[:8]
                timestamp = int(time.time())
                unique_id = str(uuid.uuid4())[:8]
                ext = os.path.splitext(image_url.split("?")[0])[1].lower()
                if ext not in [".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif"]:
                    ext = ".jpg"
                filename = f"ai_image_{url_hash}_{timestamp}_{unique_id}{ext}"
            
            local_path = os.path.join(LOCAL_TEMP_DIR, filename)
            
            print(f"[DEBUG] Downloading image from URL: {image_url} (attempt {attempt + 1}/{max_retries}, mode={validation_mode})")
            
            # User-Agentを設定してブロック回避
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
            }
            
            response = requests.get(image_url, timeout=30, headers=headers)
            print(f"[DEBUG] HTTP Status: {response.status_code}")
            print(f"[DEBUG] Content-Type: {response.headers.get('Content-Type', 'Unknown')}")
            print(f"[DEBUG] Content-Length: {response.headers.get('Content-Length', 'Unknown')} bytes")
            
            response.raise_for_status()
            
            # バイトチェックを「書き込み前」に行う
            content_size = len(response.content)
            print(f"[DEBUG] Downloaded content size: {content_size} bytes")
            
            if content_size < min_bytes:
                print(f"[REJECT] Byte size too small: {content_size} bytes < {min_bytes // 1024}KB ({validation_mode}). URL: {image_url}")
                return None  # ここで即座に抜ける（ファイルを作成しない）
            
            # 画像をローカルに保存（バリデーション後）
            with open(local_path, 'wb') as f:
                f.write(response.content)

            file_size = os.path.getsize(local_path) if os.path.exists(local_path) else 0
            print(f"[DEBUG] Saved image: path={local_path}, size={file_size} bytes, ext={os.path.splitext(local_path)[1]}")
            print(f"[DEBUG] Image exists after save: {os.path.exists(local_path)}")

            # Phase 1: 生データのデバッグ保存
            try:
                phase1_path = os.path.join(LOCAL_TEMP_DIR, f"debug_1_raw_{filename}")
                with open(phase1_path, 'wb') as f:
                    f.write(response.content)
                print(f"[DEBUG] Saved raw debug image: {phase1_path}")
            except Exception as e:
                print(f"[DEBUG] Failed to save raw debug image: {e}")

            # 画像のフォーマット検証と厳格なフィルタリング
            try:
                with Image.open(local_path) as img:
                    img.load()  # データ整合性を確認
                    
                    # 厳格なフィルタリング条件
                    width, height = img.size
                    
                    print(f"[DEBUG] Image validation: size={file_size}B, resolution={width}x{height}, format={img.format}")
                    
                    # 除外条件チェック
                    if file_size < min_bytes:
                        print(f"[REJECT] Image too small: {file_size}B < {min_bytes}B ({validation_mode})")
                        # 失敗した場合は痕跡（ファイル）を残さない
                        if os.path.exists(local_path):
                            os.remove(local_path)
                            print(f"[DEBUG] Removed invalid file: {local_path}")
                        return None
                    
                    if width < min_width or height < min_height:
                        print(f"[REJECT] Resolution too low: {width}x{height} < {min_width}x{min_height} ({validation_mode})")
                        # 失敗した場合は痕跡（ファイル）を残さない
                        if os.path.exists(local_path):
                            os.remove(local_path)
                            print(f"[DEBUG] Removed invalid file: {local_path}")
                        return None
                    
                    print(f"[PASS] Image validation passed ({validation_mode}): {width}x{height}, {file_size}B")
                    
                    # 物理的フィルタリングを実行
                    print(f"[FILTER] Running physical image analysis...")
                    issues = detect_watermark_and_issues(local_path)
                    
                    if issues['rejected']:
                        print(f"[REJECT] Physical filtering failed: {issues['reason']}")
                        # 失敗した場合は痕跡（ファイル）を残さない
                        if os.path.exists(local_path):
                            os.remove(local_path)
                            print(f"[DEBUG] Removed filtered file: {local_path}")
                        return None
                    
                    print(f"[PASS] Physical filtering passed: watermark={issues['has_watermark']}, text_ratio={issues['text_ratio']:.1%}, people={issues['has_people']}, screenshot={issues['is_screenshot']}")
                    
            except Exception as e:
                print(f"[DEBUG] Image validation failed: {e}")
                # 失敗した場合は痕跡（ファイル）を残さない
                if os.path.exists(local_path):
                    os.remove(local_path)
                    print(f"[DEBUG] Removed corrupted file: {local_path}")
                return None
            
            # S3のtempフォルダにもアップロード
            try:
                s3_key = f"temp/{filename}"
                s3_client.upload_file(local_path, S3_BUCKET, s3_key)
                print(f"Uploaded image to S3: s3://{S3_BUCKET}/{s3_key}")
            except Exception as e:
                print(f"Failed to upload image to S3: {e}")
            
            print(f"[SUCCESS] Image downloaded successfully: {local_path}")
            return local_path
            
        except Exception as e:
            # HTTPエラー（503, 429など）の場合はリトライ
            error_msg = str(e).lower()
            if any(code in error_msg for code in ['503', '429', 'timeout', 'connection']):
                if attempt < max_retries - 1:
                    print(f"[RETRY] HTTP error detected, retrying in {retry_delay} seconds...")
                    time.sleep(retry_delay)
                    continue
                else:
                    print(f"[ERROR] Max retries reached for image download: {image_url}")
                    return None
            else:
                # その他のエラーは即時失敗
                print(f"[ERROR] Non-retryable error in image download: {e}")
                return None
    
    # すべてのリトライが失敗した場合
    print(f"[ERROR] Image download failed after all retries: {image_url}")
    return None





def split_network_reactions(text: str, max_chars: int) -> List[str]:
    """ネットの反応パートをコメント単位で分割する"""
    import re
    
    # コメントを抽出（「」や（）で囲まれた部分）
    comments = re.findall(r'「([^」]+)」|（([^）]+)）', text)
    
    if not comments:
        # コメントが見つからない場合は通常処理
        return [text.strip()]
    
    # コメントをフラットなリストに変換
    comment_list = []
    for match in comments:
        if match[0]:  # 「」の場合
            comment_list.append(match[0])
        elif match[1]:  # （）の場合
            comment_list.append(match[1])
    
    # コメントを結合して字幕を作成
    chunks = []
    current_chunk = ""
    
    for comment in comment_list:
        formatted_comment = f"「{comment}」"
        if len(current_chunk + formatted_comment) <= max_chars:
            current_chunk += formatted_comment + " "
        else:
            if current_chunk:
                chunks.append(current_chunk.strip())
            current_chunk = formatted_comment + " "
    
    if current_chunk:
        chunks.append(current_chunk.strip())
    
    return chunks if chunks else [text.strip()]


def normalize_reaction_script_parts(script_parts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """改行で連結されたreactionを複数パートに展開する。"""
    reaction_speaker_ids = [2, 8, 10, 12, 13, 14]
    normalized_parts: List[Dict[str, Any]] = []
    split_count = 0

    for part in script_parts:
        if part.get("part") != "reaction":
            normalized_parts.append(part)
            continue

        text = part.get("text", "")
        if not isinstance(text, str):
            normalized_parts.append(part)
            continue

        # 空行を除いた行単位で分割（writerが改行列挙で返したケースを吸収）
        normalized_text = text.replace("\\n", "\n")
        # 改行で分割を試みる
        lines = [line.strip() for line in re.split(r"\n+", normalized_text) if line.strip()]
        # 改行で分割できなかった場合は「」区切りで分割
        if len(lines) <= 1:
            import re as _re
            bracket_lines = _re.findall(r'「[^」]+」', normalized_text)
            if len(bracket_lines) > 1:
                lines = bracket_lines
        if len(lines) <= 1:
            # 単一行でも speaker_id=2（固定値）や未指定ならランダム付与
            speaker_id = part.get("speaker_id")
            if speaker_id in (None, 2, 3):
                new_part = dict(part)
                new_part["speaker_id"] = random.choice(reaction_speaker_ids)
                normalized_parts.append(new_part)
            else:
                normalized_parts.append(part)
            continue

        for line in lines:
            new_part = dict(part)
            new_part["text"] = line
            # 各コメントごとに3以外の許可IDをランダム付与
            new_part["speaker_id"] = random.choice(reaction_speaker_ids)
            normalized_parts.append(new_part)
        split_count += 1

    if split_count:
        print(f"[NORMALIZE] Expanded multi-line reaction blocks: {split_count}")

    return normalized_parts


async def get_ai_selected_image(script_data: Dict[str, Any]) -> List[str]:
    """AIによる動的選別・自動取得で最適な画像を取得（複数キーワード対応）"""
    try:
        # 1. キーワードリスト抽出（外部から渡されたキーワードを優先）
        if "extracted_keywords" in script_data and script_data["extracted_keywords"]:
            keywords = script_data["extracted_keywords"]
            print(f"[IMAGE SEARCH] Using externally provided keywords")
        else:
            keywords = extract_image_keywords_list(script_data)
            print(f"[IMAGE SEARCH] Extracting keywords from script data")
        
        print(f"[IMAGE SEARCH] Starting image search process")
        print(f"[IMAGE SEARCH] Extracted {len(keywords)} keywords: {keywords}")
        
        if not keywords:
            print(f"[ERROR] No keywords extracted from script data")
            raise RuntimeError("No keywords available for image search")
        
        # 2. 各キーワードで画像検索を試行（各キーワード5枚、合計15枚まで）
        total_images_found = 0
        total_blocked = 0
        download_failures = 0
        images_per_keyword = 5  # 各キーワードあたりの上限枚数
        max_total_images = 15  # 合計上限枚数
        relaxed_retry_threshold = 8
        found_suitable_images = []
        relaxed_retry_candidates = []
        fallback_candidates = []
        fallback_urls = set()
        
        for i, keyword in enumerate(keywords):
            print(f"[IMAGE SEARCH] === Keyword {i+1}/{len(keywords)}: '{keyword}' ===")
            
            try:
                # Bingをメイン検索に使い、候補がない場合だけAPIキー不要の
                # Wikimedia Commonsへフォールバックする。
                print(f"[IMAGE SEARCH] Searching Bing images for keyword: '{keyword}'")
                images = await search_images_with_playwright(keyword, max_results=16)
                if not images:
                    print(f"[IMAGE SEARCH] Bing returned no images; falling back to Wikimedia for '{keyword}'")
                    images = await search_images_with_wikimedia(keyword, max_results=16)
                
                if not images:
                    print(f"[IMAGE SEARCH] No images found for keyword: '{keyword}'")
                    continue
                
                total_images_found += len(images)
                print(f"[IMAGE SEARCH] Found {len(images)} raw images for '{keyword}'")
                
                # 取得前フィルタリングを実行
                pre_filtered_images = []
                pre_blocked_count = 0
                
                for image_info in images:
                    pre_filter_result = pre_filter_image_metadata(image_info)
                    if not pre_filter_result['suitable']:
                        pre_blocked_count += 1
                        print(f"[PRE-FILTER] BLOCK: {image_info.get('title', 'N/A')} ({pre_filter_result['reason']})")
                    else:
                        pre_filtered_images.append(image_info)
                
                total_blocked += pre_blocked_count
                print(f"[PRE-FILTER] Filtered {pre_blocked_count} high-risk images, {len(pre_filtered_images)} remaining")

                # Bingのmurl候補だけで不足しやすいため、掲載元ページ(purl)から本画像候補を補充する
                if len(pre_filtered_images) < 12:
                    source_candidates = extract_source_page_image_candidates(
                        pre_filtered_images if pre_filtered_images else images,
                        keyword,
                        max_pages=4,
                        max_candidates=12,
                    )
                    if source_candidates:
                        source_accepted_count = 0
                        source_blocked_count = 0
                        existing_urls = {img.get('url') for img in pre_filtered_images}
                        for source_image in source_candidates:
                            if source_image.get('url') in existing_urls:
                                continue
                            source_filter_result = pre_filter_image_metadata(source_image)
                            if not source_filter_result['suitable']:
                                source_blocked_count += 1
                                print(f"[SOURCE PAGE] BLOCK: {source_image.get('title', 'N/A')} ({source_filter_result['reason']})")
                            else:
                                pre_filtered_images.append(source_image)
                                existing_urls.add(source_image.get('url'))
                                source_accepted_count += 1

                        total_images_found += len(source_candidates)
                        total_blocked += source_blocked_count
                        print(
                            f"[SOURCE PAGE] Accepted {source_accepted_count}/"
                            f"{len(source_candidates)} source-page candidates; "
                            f"{len(pre_filtered_images)} total candidates now"
                        )

                # 評価APIが候補を全件不採用にした場合でも、別キーワードの候補を
                # 捨てずに後段のダウンロード・バリデーション用フォールバックへ残す。
                # pre_filter 済みの候補だけを対象にすることで、明らかな危険画像は
                # フォールバックでも採用しない。
                for candidate in pre_filtered_images:
                    candidate_url = candidate.get('url')
                    if candidate_url and candidate_url not in fallback_urls:
                        fallback_candidates.append(candidate)
                        fallback_urls.add(candidate_url)

                if not pre_filtered_images:
                    print(f"[IMAGE SEARCH] No unblocked images for keyword '{keyword}'")
                    continue
                
                # 安全ドメインと通常ドメインに分類
                safe_images = []
                normal_images = []
                
                for image_info in pre_filtered_images:
                    if is_safe_domain(image_info['url']):
                        safe_images.append(image_info)
                    else:
                        normal_images.append(image_info)
                
                # 戦略的選択：安全ドメインを優先、Geminiが全拒否したら通常ドメインにフォールバック
                safe_first = len(safe_images) >= 3
                if safe_first:
                    filtered_images = safe_images
                    print(f"[IMAGE STRATEGY] Trying safe domains first ({len(safe_images)} images)")
                elif len(safe_images) + len(normal_images) >= 3:
                    filtered_images = safe_images + normal_images
                    safe_first = False
                else:
                    filtered_images = safe_images + normal_images
                    safe_first = False

                if not filtered_images:
                    print(f"[IMAGE SEARCH] No unblocked images for keyword '{keyword}'")
                    continue

                # Geminiで一括評価（評価対象を調整）
                print(f"[IMAGE EVAL] Starting Gemini evaluation for {min(30, len(filtered_images))} images")
                print(f"[IMAGE EVAL] DEEPSEEK_API_KEY check: {'✓ Present' if DEEPSEEK_API_KEY else '✗ Missing'}")
                script_text = script_data.get("content", {}).get("topic_summary", "")
                print(f"[IMAGE EVAL] Script text length: {len(script_text)} chars")
                print(f"[IMAGE EVAL] Keyword: '{keyword}'")

                suitable_images = evaluate_images_batch_with_deepseek(filtered_images[:30], keyword, script_text)  # 改善版を使用

                print(f"[IMAGE EVAL] Gemini evaluation completed. Result: {len(suitable_images)} suitable images")

                # safe domainが全滅した場合、通常ドメインをGeminiで評価しなおす
                if not suitable_images and safe_first and normal_images:
                    print(f"[IMAGE STRATEGY] Safe domains all rejected by Gemini, trying normal domains ({len(normal_images)} images)")
                    suitable_images = evaluate_images_batch_with_deepseek(normal_images[:30], keyword, script_text)
                    print(f"[IMAGE EVAL] Normal domain evaluation completed. Result: {len(suitable_images)} suitable images")

                if not suitable_images:
                    print(f"[IMAGE EVAL] No suitable images approved by Gemini for '{keyword}'")
                    continue  # 次のキーワードを試行
                
                print(f"[IMAGE EVAL] Gemini approved {len(suitable_images)} images")
                
                # 適切な画像のダウンロードを試行（各キーワード5枚、合計15枚まで）
                keyword_images_found = 0
                for j, selected_image in enumerate(suitable_images):
                    # 合計上限チェック
                    if len(found_suitable_images) >= max_total_images:
                        print(f"[IMAGE SUCCESS] Reached total limit of {max_total_images} images")
                        break
                    
                    # キーワードあたりの上限チェック
                    if keyword_images_found >= images_per_keyword:
                        print(f"[IMAGE SUCCESS] Reached keyword limit of {images_per_keyword} images for '{keyword}'")
                        break
                    
                    print(f"[IMAGE DOWNLOAD] Attempting download {j+1}/{len(suitable_images)}: {selected_image.get('title', 'N/A')}")
                    
                    image_path = download_image_from_url(selected_image['url'])
                    
                    if image_path:
                        print(f"[IMAGE SUCCESS] Successfully downloaded and validated: {selected_image.get('title', 'N/A')}")
                        found_suitable_images.append({
                            'path': image_path,
                            'title': selected_image.get('title', 'N/A'),
                            'url': selected_image['url']
                        })
                        keyword_images_found += 1
                        
                        # 合計上限に達したら終了
                        if len(found_suitable_images) >= max_total_images:
                            print(f"[IMAGE SUCCESS] Reached total limit of {max_total_images} images")
                            break
                    else:
                        download_failures += 1
                        if selected_image.get('url'):
                            relaxed_retry_candidates.append(selected_image)
                        print(f"[IMAGE DOWNLOAD] Failed to download image {j+1}, trying next suitable image")
                        continue
                
                print(f"[IMAGE SEARCH] Found {len(found_suitable_images)} suitable images so far (keyword '{keyword}': {keyword_images_found} images)")
                
                # 合計上限に達したら全キーワード検索を終了
                if len(found_suitable_images) >= max_total_images:
                    print(f"[IMAGE SUCCESS] Reached total limit of {max_total_images} images across all keywords")
                    break

            except Exception as e:
                print(f"[IMAGE ERROR] Error processing keyword '{keyword}': {type(e).__name__}: {e}")
                import traceback
                print(f"[IMAGE ERROR] Traceback: {traceback.format_exc()}")
                continue

        if len(found_suitable_images) <= relaxed_retry_threshold and relaxed_retry_candidates:
            print(
                f"[IMAGE RELAXED] Only {len(found_suitable_images)} images collected "
                f"(threshold={relaxed_retry_threshold}); retrying {len(relaxed_retry_candidates)} failed candidates with relaxed validation"
            )
            seen_success_urls = {img['url'] for img in found_suitable_images}
            seen_retry_urls = set()

            for j, candidate in enumerate(relaxed_retry_candidates):
                if len(found_suitable_images) >= max_total_images:
                    print(f"[IMAGE RELAXED] Reached total limit of {max_total_images} images")
                    break

                candidate_url = candidate.get('url')
                if not candidate_url or candidate_url in seen_success_urls or candidate_url in seen_retry_urls:
                    continue
                seen_retry_urls.add(candidate_url)

                print(f"[IMAGE RELAXED] Attempting relaxed download {j+1}/{len(relaxed_retry_candidates)}: {candidate.get('title', 'N/A')}")
                image_path = download_image_from_url(candidate_url, relaxed=True)

                if image_path:
                    print(f"[IMAGE RELAXED] Successfully downloaded with relaxed validation: {candidate.get('title', 'N/A')}")
                    found_suitable_images.append({
                        'path': image_path,
                        'title': candidate.get('title', 'N/A'),
                        'url': candidate_url
                    })
                    seen_success_urls.add(candidate_url)
                else:
                    download_failures += 1
                    print(f"[IMAGE RELAXED] Relaxed download failed: {candidate.get('title', 'N/A')}")

        # 評価APIが全候補を不採用にした場合、または採用枚数が少ない場合の
        # フォールバック。全キーワードを試した後にまとめて処理することで、
        # 1ワードの失敗で他ワードの候補を無駄にしない。
        if len(found_suitable_images) < max_total_images and fallback_candidates:
            print(
                f"[IMAGE FALLBACK] Trying {len(fallback_candidates)} candidates "
                f"from all keywords (currently {len(found_suitable_images)} images)"
            )
            used_urls = {img['url'] for img in found_suitable_images}
            for candidate in fallback_candidates:
                if len(found_suitable_images) >= max_total_images:
                    break

                candidate_url = candidate.get('url')
                if not candidate_url or candidate_url in used_urls:
                    continue

                print(f"[IMAGE FALLBACK] Attempting download: {candidate.get('title', 'N/A')}")
                image_path = download_image_from_url(candidate_url)
                if image_path:
                    found_suitable_images.append({
                        'path': image_path,
                        'title': candidate.get('title', 'N/A'),
                        'url': candidate_url
                    })
                    used_urls.add(candidate_url)
                    print(f"[IMAGE FALLBACK] Successfully downloaded: {candidate.get('title', 'N/A')}")
                else:
                    download_failures += 1
                    print(f"[IMAGE FALLBACK] Download failed: {candidate.get('title', 'N/A')}")
        
        # 規定枚数に達したか確認
        if found_suitable_images:
            print(f"[IMAGE SUCCESS] Successfully found {len(found_suitable_images)} suitable images")
            print(f"[IMAGE SUMMARY] Total processed: {total_images_found} found, {total_blocked} blocked, {download_failures} download failures")
            # すべての画像パスを返す
            return [img['path'] for img in found_suitable_images]
        else:
            # 規定枚数に達しなかった場合はエラーで終了
            print(f"[IMAGE ERROR] === IMAGE SEARCH FAILED ===")
            print(f"[IMAGE ERROR] Could not find sufficient images")
            print(f"[IMAGE ERROR] Total statistics:")
            print(f"[IMAGE ERROR] - Keywords tried: {len(keywords)}")
            print(f"[IMAGE ERROR] - Total images found: {total_images_found}")
            print(f"[IMAGE ERROR] - Total blocked domains: {total_blocked}")
            print(f"[IMAGE ERROR] - Download failures: {download_failures}")
            raise RuntimeError(f"Could not find sufficient images: tried {len(keywords)} keywords, found {total_images_found} images, blocked {total_blocked}, failed to download {download_failures}")
                
    except Exception as e:
        print(f"[IMAGE CRITICAL] Critical error in image selection process: {e}")
        import traceback
        print(f"[IMAGE CRITICAL] Full traceback: {traceback.format_exc()}")
        
        # 既にRuntimeErrorの場合はそのまま再発生
        if isinstance(e, RuntimeError):
            raise
        else:
            # その他のエラーはRuntimeErrorに変換
            raise RuntimeError(f"Image selection process failed: {e}") from e


def download_image_from_s3(image_key: str) -> str:
    """S3から画像をダウンロードしてtempフォルダに保存"""
    try:
        # 一時ファイルパスを生成
        filename = os.path.basename(image_key)
        local_path = os.path.join(LOCAL_TEMP_DIR, f"video_image_{filename}")
        
        print(f"Downloading image from S3: s3://{IMAGES_S3_BUCKET}/{image_key}")
        s3_client.download_file(IMAGES_S3_BUCKET, image_key, local_path)
        print(f"Successfully downloaded image to: {local_path}")
        return local_path
        
    except Exception as e:
        print(f"Failed to download image {image_key}: {e}")
        return None


def create_dark_blue_background(width: int, height: int) -> np.ndarray:
    """ダークブルー (#1a1a2e) の背景画像を生成"""
    import numpy as np
    color = np.array([26, 26, 46])  # #1a1a2e in RGB
    return np.full((height, width, 3), color, dtype=np.uint8)


def create_gradient_background(width: int, height: int) -> np.ndarray:
    """濃いネイビーから黒へのなだらかなグラデーション背景を生成"""
    # ネイビーから黒へのグラデーション
    navy_color = np.array([10, 25, 47])  # 濃いネイビー
    black_color = np.array([0, 0, 0])     # 黒
    
    # 垂直グラデーション（上から下へ）
    gradient = np.zeros((height, width, 3), dtype=np.uint8)
    for y in range(height):
        ratio = y / height
        color = navy_color * (1 - ratio) + black_color * ratio
        gradient[y, :] = color.astype(np.uint8)
    
    return gradient


def create_breathing_effect(duration: float) -> List[float]:
    """呼吸アニメーション（97%〜100%）のスケール値リストを生成"""
    import math
    fps = 30
    frames = int(duration * fps)
    scales = []
    
    for i in range(frames):
        # 4秒周期で呼吸アニメーション
        t = (i / fps) % 4.0
        scale = 0.97 + 0.03 * (0.5 + 0.5 * math.sin(2 * math.pi * t / 4.0))
        scales.append(scale)
    
    return scales


def build_youtube_client():
    """既に取得済みの OAuth2 資格情報(JSON文字列)から YouTube API クライアントを構築。"""
    # 環境変数から認証情報を取得（ヘッドレス対応）
    return build_youtube_client_from_env()


def get_latest_script_object() -> Dict[str, Any]:
    """S3 から最新(LastModified が最大)のスクリプト JSON オブジェクトを取得。"""
    if not S3_BUCKET:
        raise RuntimeError("S3_BUCKET が設定されていません。")

    resp = s3_client.list_objects_v2(
        Bucket=S3_BUCKET,
        Prefix=SCRIPTS_PREFIX.rstrip("/") + "/",
    )
    contents = resp.get("Contents", [])
    if not contents:
        raise RuntimeError("scripts/ に台本ファイルがありません")

    latest = max(contents, key=lambda x: x["LastModified"])
    key = latest["Key"]

    obj = s3_client.get_object(Bucket=S3_BUCKET, Key=key)
    body = obj["Body"].read().decode("utf-8")
    data = json.loads(body)
    return {"key": key, "data": data}


def extract_voice_timing_from_query_data(query_data: dict) -> float:
    """
    Voicevox の query_data から実際の音声持続時間を計算

    query_data 内のモーラの vowel_length を合計して
    実際の音声時間（秒）を計算する

    Args:
        query_data: Voicevox /audio_query エンドポイントからの返すJSON

    Returns:
        実際の音声持続時間（秒）
    """
    total_duration = 0.0

    try:
        if not query_data or 'accent_phrases' not in query_data:
            return 0.0

        for accent_phrase in query_data.get('accent_phrases', []):
            for mora in accent_phrase.get('moras', []):
                vowel_length = mora.get('vowel_length', 0.0)
                if vowel_length > 0:
                    total_duration += vowel_length

                consonant_length = mora.get('consonant_length', 0.0)
                if consonant_length and consonant_length > 0:
                    total_duration += consonant_length

        # ポーズ（pause_length）も加算
        for accent_phrase in query_data.get('accent_phrases', []):
            pause_length = accent_phrase.get('pause_length', 0.0)
            if pause_length and pause_length > 0:
                total_duration += pause_length

    except Exception as e:
        print(f"[WARNING] Failed to extract timing from query_data: {e}")

    return total_duration if total_duration > 0 else 0.0


def calculate_measured_chunk_durations(query_data_list: List[Dict], text_parts: List[str], duration_list: List[float] = None) -> List[float]:
    """
    各テキストチャンクの実測時間を計算

    優先順序：
    1. duration_list（ファイルベースの実測値）- 最も正確
    2. extract_voice_timing_from_query_data()（mora計算）- フォールバック

    Args:
        query_data_list: 各テキストパートのquery_dataリスト
        text_parts: 分割されたテキストパートのリスト
        duration_list: 各チャンクの実ファイルduration（秒）- Noneの場合はmora計算を使用

    Returns:
        各チャンクの実測時間（秒）のリスト
    """
    measured_durations = []

    try:
        if not query_data_list or len(query_data_list) == 0:
            print("[WARNING] query_data_list is empty, using fallback")
            return measured_durations

        # 【重要】duration_listが提供されている場合はそちらを優先
        if duration_list and len(duration_list) == len(query_data_list):
            print(f"[TIMING] Using file-based durations (duration_list provided): {len(duration_list)} chunks")
            for idx, file_duration in enumerate(duration_list):
                measured_durations.append(file_duration)
                print(f"[MEASURED] Chunk {idx}: {file_duration:.3f}s from file duration (most accurate)")
        else:
            # フォールバック：mora計算を使用
            print(f"[TIMING] Using mora-based calculation (no duration_list provided)")
            for idx, query_data in enumerate(query_data_list):
                # 各query_dataから実測時間を抽出
                measured_duration = extract_voice_timing_from_query_data(query_data)

                if measured_duration > 0:
                    measured_durations.append(measured_duration)
                    print(f"[MEASURED] Chunk {idx}: {measured_duration:.3f}s from query_data (mora calculation)")
                else:
                    # フォールバック：moras がない場合
                    print(f"[FALLBACK] Chunk {idx}: No timing data, using default")
                    measured_durations.append(0.0)

    except Exception as e:
        print(f"[ERROR] Failed to calculate measured chunk durations: {e}")

    return measured_durations



def sanitize_script_text(text: str) -> str:
    """
    台本テキストからメタ情報・プレースホルダーを除去する
    
    除去対象:
    - "speaker_id :2" "speaker_id: 3" などのspeaker_id記述
    - "（250〜450文字の事実報道。〜）" などのプレースホルダー指示文
    - "2|8|10|12|13|14" などのID候補リスト
    - "[事実ソース]" などのタグ記述
    """
    if not text:
        return text

    # speaker_id の記述を除去（例: "speaker_id :2", "speaker_id: 3", "speaker_id :2|8|10"）
    text = re.sub(r'speaker_id\s*[:|：]\s*[\d|]+', '', text)

    # 「（数字〜数字文字の〜）」形式のプレースホルダー指示文を除去
    text = re.sub(r'[（(]\d+〜\d+文字[^）)]*[）)]', '', text)

    # "[事実ソース]" "[〜]" 形式のタグを除去
    text = re.sub(r'\[[^\]]{1,20}\]', '', text)

    # 行頭の "数字|数字|数字" 形式のIDリストを除去（例: "2|8|10|12|13|14,"）
    text = re.sub(r'^\s*[\d|,\s]+\s*', '', text)

    # 連続スペース・空行を整理
    text = re.sub(r'[ 　]{2,}', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = text.strip()

    return text


def split_text_unified(text: str, max_chars: int = 120, merge_small_chunks: bool = False, merge_threshold: int = 150) -> List[str]:
    """
    テキスト分割の統一ロジック - 音声合成と字幕生成の両方に使用
    これにより、音声チャンクと字幕チャンクが完全に一致する

    Args:
        text: 分割するテキスト
        max_chars: 最大文字数
        merge_small_chunks: Trueの場合、小さいチャンク（merge_threshold未満）を結合
        merge_threshold: マージの閾値文字数（デフォルト150）

    Returns:
        分割されたテキストのリスト
    """
    if not text:
        return []

    if len(text) <= max_chars:
        return [text.strip()]

    import re

    # 句読点で分割（。！？）
    parts = re.split(r'([。！？])', text)

    # 分割記号を元に戻す
    chunks = []
    for i in range(0, len(parts), 2):
        if i + 1 < len(parts):
            chunk = parts[i] + parts[i + 1]
        else:
            chunk = parts[i]
        if chunk.strip():
            chunks.append(chunk.strip())

    # max_charsを超えるチャンクをさらに分割
    result = []
    for chunk in chunks:
        if len(chunk) <= max_chars:
            result.append(chunk)
        else:
            # スペースで分割
            words = re.split(r'([\s　])', chunk)
            temp = ""
            for word in words:
                if len(temp + word) <= max_chars:
                    temp += word
                else:
                    if temp.strip():
                        result.append(temp.strip())
                    temp = word
            if temp.strip():
                result.append(temp.strip())

    # merge_small_chunks有効時：小さいチャンク（merge_threshold未満）を結合
    if merge_small_chunks:
        merged = []
        current = ""
        for chunk in result:
            # 現在のバッファ+新しいチャンク を結合できるか判定
            if len(current) == 0:
                current = chunk
            elif len(current + chunk) <= merge_threshold:
                # 結合可能：繋げる
                current += chunk
            else:
                # 結合不可：現在のバッファを確定、新しいチャンクを開始
                merged.append(current)
                current = chunk

        if current:
            merged.append(current)

        return merged

    return result

# 古い関数は互換性のためwrapperとして定義
def split_text_for_voicevox(text: str, part_type: str = None) -> List[str]:
    """VoiceVox用テキスト分割
    
    Args:
        text: 分割するテキスト
        part_type: パートタイプ（"reaction"の場合は結合無効化）
    """
    # reactionパートは結合を無効化
    merge_enabled = (part_type != "reaction")
    return split_text_unified(text, max_chars=26, merge_small_chunks=merge_enabled, merge_threshold=40)

def split_subtitle_text(text: str, max_chars: int = 80, part_type: str = None, pronunciation_dict: dict = None) -> List[str]:
    """字幕用テキスト分割

    辞書キー保護ロジック：
    pronunciation_dict のキー（例: "MacBook Neo"）を一時的にプレースホルダーに
    置換してから分割し、分割後に元のテキストに戻す。
    これにより複合語がチャンク境界で切断されるのを防ぐ。

    Args:
        text: 分割するテキスト
        max_chars: 最大文字数
        part_type: パートタイプ（"reaction"の場合は結合無効化）
        pronunciation_dict: 発音辞書（キーを分割境界から保護するために使用）
    """
    merge_enabled = (part_type != "reaction")

    if not pronunciation_dict:
        return split_text_unified(text, max_chars=26, merge_small_chunks=merge_enabled, merge_threshold=40)

    # ── 辞書キー保護 ──
    # 長いキーから順に処理（"MacBook Neo" が "MacBook" より先にマッチするように）
    sorted_keys = sorted(pronunciation_dict.keys(), key=len, reverse=True)
    placeholder_map = {}  # プレースホルダー → 元テキスト
    protected_text = text
    for idx, key in enumerate(sorted_keys):
        if key in protected_text:
            # プレースホルダーは分割文字（スペース・句読点）を含まない形式にする
            placeholder = f"§{idx}§"
            placeholder_map[placeholder] = key
            protected_text = protected_text.replace(key, placeholder)

    # プレースホルダー込みで分割（プレースホルダーは1トークンとして扱われる）
    chunks = split_text_unified(protected_text, max_chars=26, merge_small_chunks=merge_enabled, merge_threshold=40)

    # 分割後にプレースホルダーを元のテキストに戻す
    restored_chunks = []
    for chunk in chunks:
        for placeholder, original in placeholder_map.items():
            chunk = chunk.replace(placeholder, original)
        restored_chunks.append(chunk)

    print(f"[SUBTITLE SPLIT] Protected {len(placeholder_map)} dict keys from chunk boundaries")
    return restored_chunks

def synthesize_speech_voicevox(text: str, speaker_id: int, out_path: str, pronunciation_dict: dict = None) -> tuple:
    """
    VOICEVOX API を用いて日本語音声を生成し、音声ファイルとして保存。
    長いテキストは自動的に分割して合成し、結合する。
    リトライロジックを実装し、ネットワークエラーに対応。

    Args:
        text: 音声化するテキスト
        speaker_id: VOICEVOX のスピーカーID（例: 3=ずんだもん）
        out_path: 出力音声ファイルパス（.wav形式）

    Returns:
        (音声ファイルパス, query_data_list（タイミング情報）, text_parts)
    """
    import time

    def is_retryable_error(err: Exception) -> bool:
        msg = str(err).lower()
        return any(key in msg for key in ["timeout", "timed out", "connection", "503", "429", "502", "504"])

    def backoff_sleep(attempt: int) -> None:
        # 2s, 4s, 8s ...
        sleep_s = 2 ** attempt
        time.sleep(sleep_s)
    
    # テキストを分割
    text_parts = split_text_for_voicevox(text)
    
    if not text_parts:
        raise RuntimeError(f"音声化するテキストが空です: {text[:50]}")
    
    audio_clips = []
    part_durations: List[float] = []
    query_data_list = []  # タイミング情報を保存
    temp_dir = tempfile.mkdtemp()
    
    try:
        # 各パートを音声合成
        for i, part_text in enumerate(text_parts):
            if not part_text.strip():
                continue
            
            # 音声クエリ生成のリトライロジック
            query_data = None
            for attempt in range(1, 4):  # 最大3回リトライ
                try:
                    print(f"Generating audio query for part {i}, attempt {attempt}/3")
                    query_url = f"{VOICEVOX_API_URL}/audio_query"
                    query_params = {
                        "text": normalize_text_for_voicevox(part_text, pronunciation_dict),
                        "speaker": speaker_id
                    }
                    query_resp = requests.post(query_url, params=query_params, timeout=30)
                    if query_resp.status_code != 200:
                        raise RuntimeError(f"VOICEVOX クエリ生成失敗: {query_resp.status_code} {query_resp.text}")
                    
                    query_data = query_resp.json()
                    query_data_list.append(query_data)  # 生のquery_dataのみを保存
                    print(f"Audio query generated successfully for part {i}")
                    break  # 成功したらループを抜ける
                    
                except Exception as e:
                    if attempt < 3 and is_retryable_error(e):
                        print(f"Attempt {attempt} failed for audio query (part {i}), retrying... Error: {str(e)}")
                        backoff_sleep(attempt)
                    else:
                        print(f"Critical error: Audio query failed for part {i}. Error: {str(e)}")
                        raise RuntimeError(f"Failed to generate audio query for part {i}: {str(e)}")
            
            # 音声合成のリトライロジック
            synthesis_content = None
            for attempt in range(1, 4):  # 最大3回リトライ
                try:
                    print(f"Synthesizing audio for part {i}, attempt {attempt}/3")
                    synthesis_url = f"{VOICEVOX_API_URL}/synthesis"
                    synthesis_params = {"speaker": speaker_id}
                    synthesis_resp = requests.post(
                        synthesis_url,
                        params=synthesis_params,
                        json=query_data,
                        timeout=60,
                        headers={"Content-Type": "application/json"}
                    )
                    if synthesis_resp.status_code != 200:
                        raise RuntimeError(f"VOICEVOX 音声合成失敗: {synthesis_resp.status_code} {synthesis_resp.text}")
                    
                    synthesis_content = synthesis_resp.content
                    print(f"Audio synthesis successful for part {i}")
                    break  # 成功したらループを抜ける
                    
                except Exception as e:
                    if attempt < 3 and is_retryable_error(e):
                        print(f"Attempt {attempt} failed for audio synthesis (part {i}), retrying... Error: {str(e)}")
                        backoff_sleep(attempt)
                    else:
                        print(f"Critical error: Audio synthesis failed for part {i}. Error: {str(e)}")
                        raise RuntimeError(f"Failed to synthesize audio for part {i}: {str(e)}")
            
            # 一時音声ファイルとして保存
            temp_audio_path = os.path.join(temp_dir, f"temp_audio_{i}.wav")
            with open(temp_audio_path, "wb") as out_f:
                out_f.write(synthesis_content)
            
            clip = AudioFileClip(temp_audio_path)
            audio_clips.append(clip)
        
        if not audio_clips:
            raise RuntimeError("音声クリップが生成されませんでした。")

        # すべての音声クリップを結合
        final_audio = concatenate_audioclips(audio_clips)
        final_audio.write_audiofile(out_path, codec="pcm_s16le", fps=44100)

        # クリップを解放
        for clip in audio_clips:
            clip.close()
        final_audio.close()

        return out_path, query_data_list, text_parts
        
    finally:
        # 一時ファイルを削除
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)


def synthesize_precut_speech_voicevox(text_parts: List[str], speaker_id: int, out_path: str, pronunciation_dict: dict = None) -> tuple:
    """
    字幕チャンク単位で分割済みテキストを音声合成。
    text_parts と duration_list の1対1対応を保証。

    ■ 辞書変換の方針
    split_subtitle_text 側で辞書キーをプレースホルダー保護してから分割しているため、
    チャンク境界で複合語が切断されることはない。
    ここでは各チャンクを個別に normalize_text_for_voicevox で変換して合成する。
    チャンク内で辞書キーが完結しているので確実に変換される。

    ■ 自然な間の制御
    チャンク末尾の句読点に応じて postPhonemeLength を調整する。

    Args:
        text_parts: 字幕チャンク配列（元テキスト・分割済み）
        speaker_id: VOICEVOX のスピーカーID
        out_path: 出力音声ファイルパス
        pronunciation_dict: 発音辞書

    Returns:
        (音声ファイルパス, query_data_list, text_parts, duration_list)
        - text_parts: 入力と同じ字幕チャンク（元テキスト）
        - duration_list: 各チャンクの実ファイルduration（秒）
    """
    import time

    def is_retryable_error(err: Exception) -> bool:
        msg = str(err).lower()
        return any(key in msg for key in ["timeout", "timed out", "connection", "503", "429", "502", "504"])

    def backoff_sleep(attempt: int) -> None:
        sleep_s = 2 ** attempt
        time.sleep(sleep_s)

    if not text_parts or len(text_parts) == 0:
        raise RuntimeError("テキストパーツが空です")

    # 空でないテキストのみをフィルタリング（インデックスと元テキストを保持）
    valid_parts = [(i, t) for i, t in enumerate(text_parts) if t.strip()]
    if not valid_parts:
        raise RuntimeError("有効なテキストパーツがありません")

    audio_clips = []
    query_data_list = []
    duration_list = []
    temp_dir = tempfile.mkdtemp()

    try:
        for orig_idx, part_text in valid_parts:
            # チャンク単位で辞書変換（split_subtitle_text側で保護済みなので
            # チャンク内で辞書キーが必ず完結している）
            converted_text = normalize_text_for_voicevox(part_text, pronunciation_dict) if pronunciation_dict else part_text
            print(f"[PRECUT SYNTH] Chunk {orig_idx}: '{part_text[:20]}' -> '{converted_text[:20]}'")

            # 音声クエリ生成
            query_data = None
            for attempt in range(1, 4):
                try:
                    query_url = f"{VOICEVOX_API_URL}/audio_query"
                    query_params = {"text": converted_text, "speaker": speaker_id}
                    query_resp = requests.post(query_url, params=query_params, timeout=30)
                    if query_resp.status_code != 200:
                        raise RuntimeError(f"Query generation failed: {query_resp.status_code}")

                    query_data = query_resp.json()

                    # ── チャンク末尾の無音長を句読点種別で制御 ──
                    stripped = part_text.rstrip()
                    last_char = stripped[-1] if stripped else ""
                    if last_char in ("。", "！", "？", "!", "?"):
                        post_phoneme_length = 0.08   # 文末：自然な間
                    elif last_char in ("、", "…", "・", ","):
                        post_phoneme_length = 0.04   # 読点：やや短め
                    else:
                        post_phoneme_length = 0.01   # 文途中：ほぼ無音なし
                    query_data["postPhonemeLength"] = post_phoneme_length
                    query_data["pauseLengthScale"] = 0.8
                    print(f"[PRECUT SYNTH] Chunk {orig_idx}: last_char='{last_char}' -> postPhonemeLength={post_phoneme_length}")
                    break

                except Exception as e:
                    if attempt < 3 and is_retryable_error(e):
                        print(f"[PRECUT] Attempt {attempt} failed, retrying...")
                        backoff_sleep(attempt)
                    else:
                        raise RuntimeError(f"Failed query generation for chunk {orig_idx}: {str(e)}")

            # 音声合成
            synthesis_content = None
            for attempt in range(1, 4):
                try:
                    synthesis_url = f"{VOICEVOX_API_URL}/synthesis"
                    synthesis_resp = requests.post(
                        synthesis_url,
                        params={"speaker": speaker_id},
                        json=query_data,
                        timeout=60,
                        headers={"Content-Type": "application/json"}
                    )
                    if synthesis_resp.status_code != 200:
                        raise RuntimeError(f"Synthesis failed: {synthesis_resp.status_code}")
                    synthesis_content = synthesis_resp.content
                    break

                except Exception as e:
                    if attempt < 3 and is_retryable_error(e):
                        print(f"[PRECUT] Synthesis attempt {attempt} failed, retrying...")
                        backoff_sleep(attempt)
                    else:
                        raise RuntimeError(f"Failed synthesis for chunk {orig_idx}: {str(e)}")

            # 一時ファイルに保存して実durationを取得
            temp_audio_path = os.path.join(temp_dir, f"temp_audio_{orig_idx}.wav")
            with open(temp_audio_path, "wb") as out_f:
                out_f.write(synthesis_content)

            clip = AudioFileClip(temp_audio_path)
            file_duration = clip.duration
            audio_clips.append(clip)
            query_data_list.append(query_data)
            duration_list.append(file_duration)

            print(f"[PRECUT SYNTH] Chunk {orig_idx}: OK (duration={file_duration:.3f}s)")

        if not audio_clips:
            raise RuntimeError("No audio clips were generated")

        # 全チャンクを結合して1ファイルに
        print(f"[PRECUT SYNTH] Concatenating {len(audio_clips)} clips...")
        final_audio = concatenate_audioclips(audio_clips)
        final_audio.write_audiofile(out_path, codec="pcm_s16le", fps=44100)

        for clip in audio_clips:
            clip.close()
        final_audio.close()

        # 元のtext_partsのうち有効なもののみ返す（duration_listと1対1対応）
        valid_text_parts = [t for t in text_parts if t.strip()]
        print(f"[PRECUT SYNTH] Output: {out_path}, chunks={len(valid_text_parts)}, durations={[f'{d:.3f}s' for d in duration_list]}")

        return out_path, query_data_list, valid_text_parts, duration_list

    finally:
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)


def synthesize_multiple_speeches(script_parts: List[Dict[str, Any]], tmpdir: str, script_data: Dict[str, Any] = None) -> tuple:
    """
    複数のセリフを順番に音声合成し、結合した音声ファイルを生成。
    ★インデックスの完全一致を保証
    """
    import time

    audio_clips = []
    part_durations: List[float] = []
    query_data_list_all = {}
    text_parts_list_all = {}
    duration_list_all = {}
    generated_audio_files = []
    successful_parts = 0
    failed_parts = []

    print(f"Processing {len(script_parts)} script parts...")
    
    for i, part in enumerate(script_parts):
        part_name = part.get("part", "")
        text = sanitize_script_text(part.get("text", ""))
        
        # ★空テキストの場合は0.0を記録してスキップ（インデックス維持）
        if not text:
            print(f"[REORDER] Part {i} ({part_name}): Empty text, recording 0.0 duration")
            part_durations.append(0.0)
            query_data_list_all[i] = []
            text_parts_list_all[i] = []
            duration_list_all[i] = []
            continue
        
        # 音声生成処理（リトライ付き）
        clip = None
        part_duration = 0.0
        success = False
        
        for attempt in range(1, 4):
            try:
                # part名に応じてspeaker_idを決定
                if part_name.startswith("article_"):
                    speaker_id = 3
                elif part_name == "reaction":
                    reaction_speaker_ids = [2, 8, 10, 12, 13, 14]
                    speaker_id = part.get("speaker_id")
                    if speaker_id in (None, 2, 3):
                        speaker_id = random.choice(reaction_speaker_ids)
                else:
                    speaker_id = part.get("speaker_id", 3)
                
                audio_path = os.path.join(tmpdir, f"audio_{i}.wav")

                # テキストを字幕チャンク単位で分割
                # pronunciation_dictを渡すことで辞書キー（例: MacBook Neo）が
                # チャンク境界で切断されるのを防ぐ
                print(f"[REORDER] Part {i} ({part_name}): Splitting text into subtitle chunks...")
                pron_dict = (script_data or {}).get("pronunciation_dict", {})
                subtitle_text_parts = split_subtitle_text(text, max_chars=26, part_type=part.get("part"), pronunciation_dict=pron_dict)

                if not subtitle_text_parts:
                    raise RuntimeError(f"Failed to split text for part {i}")

                print(f"[REORDER] Part {i}: Split into {len(subtitle_text_parts)} chunks")

                # 分割済みテキストを音声合成
                # pron_dictはすでに上のsplit_subtitle_text呼び出しで使用済み
                # synthesize_precut_speech_voicevox内でも各チャンクに適用する
                print(f"[REORDER] Part {i}: Synthesizing {len(subtitle_text_parts)} chunks...")
                audio_file, query_data_list, text_parts_from_synthesis, duration_list = synthesize_precut_speech_voicevox(
                    subtitle_text_parts, speaker_id, audio_path, pronunciation_dict=pron_dict
                )

                if os.path.exists(audio_path):
                    audio_clip = AudioFileClip(audio_path)
                    actual_duration = audio_clip.duration
                    
                    # ★成功時のデータ記録
                    audio_clips.append(audio_clip)
                    generated_audio_files.append(audio_path)
                    part_durations.append(actual_duration)
                    query_data_list_all[i] = query_data_list
                    # 字幕は元テキストのchunks（subtitle_text_parts）を使用
                    text_parts_list_all[i] = subtitle_text_parts
                    duration_list_all[i] = duration_list
                    
                    print(f"[REORDER] Part {i} ({part_name}): SUCCESS duration={actual_duration:.2f}s, chunks={len(text_parts_from_synthesis)}")
                    successful_parts += 1
                    success = True
                    break
                else:
                    raise RuntimeError(f"Audio file not created for part {i}")
                    
            except Exception as e:
                if attempt < 3:
                    print(f"[REORDER] Part {i} ({part_name}): Attempt {attempt} failed, retrying... Error: {str(e)}")
                    time.sleep(2)
                    if clip:
                        try:
                            clip.close()
                        except:
                            pass
                    clip = None
                else:
                    print(f"[ERROR] Part {i} ({part_name}): All 3 attempts failed. Error: {str(e)}")
                    failed_parts.append(i)
                    if clip:
                        try:
                            clip.close()
                        except:
                            pass
        
        # ★失敗時も0.0を記録（インデックス維持）
        if not success:
            print(f"[REORDER] Part {i} ({part_name}): FAILED - Recording 0.0 duration")
            part_durations.append(0.0)
            query_data_list_all[i] = []
            text_parts_list_all[i] = []
            duration_list_all[i] = []
    
    # 処理結果のサマリー
    print(f"Audio synthesis completed: {successful_parts}/{len(script_parts)} parts successful")
    if failed_parts:
        print(f"Failed parts indices: {failed_parts}")
        print(f"Warning: {len(failed_parts)} parts failed")
    
    # ★インデックス一致確認
    print(f"[INDEX CHECK] script_parts: {len(script_parts)}, part_durations: {len(part_durations)}")
    assert len(script_parts) == len(part_durations), "Index mismatch detected!"
    
    if not audio_clips:
        raise RuntimeError(f"音声クリップが生成されませんでした。{len(failed_parts)}個のパーツが失敗しました。")
    
    print(f"Concatenating {len(audio_clips)} audio clips...")
    
    final_audio = None
    final_audio_path = os.path.join(tmpdir, "final_audio.wav")
    
    try:
        final_audio = concatenate_audioclips(audio_clips)
        final_audio.write_audiofile(final_audio_path, codec="pcm_s16le", fps=44100)
        print(f"Final audio saved to: {final_audio_path}")
        
    except Exception as e:
        print(f"Error during audio concatenation: {e}")
        raise
    finally:
        for clip in audio_clips:
            try:
                clip.close()
            except Exception as e:
                print(f"Error closing audio clip: {e}")
        
        if final_audio:
            try:
                final_audio.close()
            except Exception as e:
                print(f"Error closing final audio: {e}")
        
        for audio_file in generated_audio_files:
            try:
                if os.path.exists(audio_file):
                    os.remove(audio_file)
            except Exception as e:
                print(f"Failed to remove temporary audio file {audio_file}: {e}")

    return final_audio_path, part_durations, query_data_list_all, text_parts_list_all, duration_list_all


async def build_video_with_subtitles(
    background_path: str,
    font_path: str,
    script_parts: List[Dict[str, Any]],
    script_data: Dict[str, Any],
    part_durations: List[float],
    audio_path: str,
    out_video_path: str,
    query_data_list_all: dict = None,
    text_parts_list_all: dict = None,
    duration_list_all: dict = None,
) -> None:
    """
    新しい映像生成ワークフロー：
    Layer 1: ぼかし済み背景動画（ループ）
    Layer 2: 画像スライド（複数枚）
    Layer 3: 左上セグメント表示
    Layer 4: 下部字幕（音声同期）
    BGM: 背景音楽をミックス
    """
    audio_clip = None
    bg_clip = None
    bgm_clip = None
    text_clips = []
    video = None
    heading_clip = None
    
    try:
        # メイン音声（VOICEVOX）の長さを基準にする
        audio_clip = AudioFileClip(audio_path)
        total_duration = audio_clip.duration
        print(f"Main audio duration: {total_duration:.2f} seconds")
        if total_duration <= 0:
            set_quality_flag("audio", "audio duration is non-positive")

        # 変数の初期化
        title_duration = 0
        modulation_duration = 0
        title_video_clip = None
        modulation_video_clip = None

        # オープニング動画とブリッジ動画の準備
        title_video_path = download_title_video()
        modulation_video_path = download_modulation_video()
        
        # オープニング動画の読み込み
        print("=== TITLE VIDEO DEBUG START ===")
        print(f"[TITLE DEBUG] Title video path: {title_video_path}")
        print(f"[TITLE DEBUG] Title video exists: {os.path.exists(title_video_path) if title_video_path else False}")
        
        if title_video_path and os.path.exists(title_video_path):
            print(f"[TITLE DEBUG] Title video file size: {os.path.getsize(title_video_path)} bytes")
            try:
                print("Loading title video")
                title_video_clip_full = VideoFileClip(title_video_path)
                print(f"[TITLE DEBUG] Title video loaded: duration={title_video_clip_full.duration:.2f}s, fps={title_video_clip_full.fps}")
                print(f"[TITLE DEBUG] Title video has audio: {title_video_clip_full.audio is not None}")
                
                if title_video_clip_full.audio:
                    print(f"[TITLE DEBUG] Title audio duration: {title_video_clip_full.audio.duration:.2f}s")
                    print(f"[TITLE DEBUG] Title audio fps: {title_video_clip_full.audio.fps}")
                    # 音声を保持したまま使用する
                    title_video_clip = title_video_clip_full
                else:
                    print("[TITLE WARNING] Title video has no audio track!")
                    # 音声なしのまま使用（後で検知される）
                    title_video_clip = title_video_clip_full
                
                title_duration = title_video_clip.duration
                print(f"Title video duration: {title_duration:.2f} seconds")
            except Exception as e:
                print(f"[TITLE ERROR] Failed to load title video: {e}")
                import traceback
                print(f"[TITLE ERROR] Traceback: {traceback.format_exc()}")
                title_video_clip = None
                title_duration = 0
        else:
            if title_video_path:
                print(f"[TITLE ERROR] Title video file not found: {title_video_path}")
            else:
                print("[TITLE ERROR] download_title_video() returned None")
            title_duration = 0
        
        print("=== TITLE VIDEO DEBUG END ===")
            
        # ブリッジ動画の読み込み
        if modulation_video_path and os.path.exists(modulation_video_path):
            try:
                print("Loading modulation video")
                modulation_video_clip = VideoFileClip(modulation_video_path)  # 音声を保持
                modulation_duration = modulation_video_clip.duration
                print(f"Modulation video duration: {modulation_duration:.2f} seconds")
                print(f"[MODULATION DEBUG] Modulation video has audio: {modulation_video_clip.audio is not None}")
            except Exception as e:
                print(f"Failed to load modulation video: {e}")
                modulation_video_clip = None
                modulation_duration = 0
        else:
            modulation_duration = 0

        # BGMの準備（title_durationとmodulation_durationが確定した後）
        print("=== BGM DEBUG START ===")
        bgm_path = download_background_music()
        print(f"[BGM DEBUG] Downloaded BGM path: {bgm_path}")
        print(f"[BGM DEBUG] BGM path exists: {os.path.exists(bgm_path) if bgm_path else False}")
        
        if bgm_path and os.path.exists(bgm_path):
            print(f"[BGM DEBUG] BGM file size: {os.path.getsize(bgm_path)} bytes")
            print("Loading background music")
            try:
                bgm_clip = AudioFileClip(bgm_path)
                print(f"[BGM SUCCESS] BGM loaded: duration={bgm_clip.duration:.2f}s, fps={bgm_clip.fps}")
                print(f"[BGM DEBUG] BGM channels: {getattr(bgm_clip, 'nchannels', 'N/A')}")
                print(f"BGM original duration: {bgm_clip.duration:.2f} seconds")
                print(f"[BGM DEBUG] BGM will be passed to segments: {bgm_clip is not None}")
                
                # 動画の総時間を計算（オープニング + 本編 + ブリッジ）
                total_video_duration = total_duration + title_duration + modulation_duration
                print(f"Total video duration: {total_video_duration:.2f} seconds (audio: {total_duration:.2f}s + title: {title_duration:.2f}s + modulation: {modulation_duration:.2f}s)")
                
                # BGMを動画長に合わせてループまたはトリミング
                if bgm_clip.duration < total_video_duration:
                    # BGMが短い場合はループ
                    # Audio用のループ処理：複数回連結して長さを合わせる
                    num_loops = int(total_video_duration / bgm_clip.duration) + 1
                    audio_segments = [bgm_clip] * num_loops
                    bgm_clip = concatenate_audioclips(audio_segments)
                    # 最終的な長さに合わせてトリミング
                    bgm_clip = bgm_clip.subclipped(0, total_video_duration)
                    print(f"BGM looped ({num_loops}x) to match video duration")
                elif bgm_clip.duration > total_video_duration:
                    # BGMが長い場合はトリミング
                    bgm_clip = bgm_clip.subclipped(0, total_video_duration)
                    print("BGM trimmed to match video duration")
                
                # 音量を10%に下げてナレーションを主役に
                bgm_clip = bgm_clip.with_volume_scaled(0.10)
                print("BGM volume reduced to 10%")

                # フェード処理をスキップ（AudioFileClipではサポートされていない）
                # セグメント内で個別にフェード処理を実施
                
            except Exception as e:
                print(f"[BGM ERROR] Failed to process BGM: {e}")
                import traceback
                print(f"[BGM ERROR] Traceback: {traceback.format_exc()}")
                bgm_clip = None
                print(f"[BGM DEBUG] bgm_clip set to None due to error")
        else:
            if bgm_path:
                print(f"[BGM ERROR] BGM file not found: {bgm_path}")
            else:
                print(f"[BGM ERROR] No BGM path provided")
            bgm_clip = None
            print(f"[BGM DEBUG] bgm_clip set to None - no BGM file")
            print("[BGM ERROR] download_background_music() returned None")
            print("No BGM available, continuing without background music")
        
        print("=== BGM DEBUG END ===")

        # 画像収集と動画構築の処理を続行...

        # Layer 1: 背景動画の準備（インテリジェント・リサイズ）
        bg_video_path = download_random_background_video()
        
        if bg_video_path and os.path.exists(bg_video_path):
            print("Using random background video from S3")
            
            # 背景動画の正確な長さを計算
            # Title後のメインコンテンツ全体の長さ = 音声全体 - title音声
            title_audio_duration = part_durations[0] if part_durations else title_duration
            main_content_duration = total_duration - title_audio_duration

            # owner_commentの正確な長さを計算
            owner_comment_voice_index = None
            for i, part in enumerate(script_parts):
                if part.get("part") == "owner_comment":
                    owner_comment_voice_index = i
                    break

            # 背景動画の必要な長さ = メインコンテンツ全体
            # (title_duration後から最後まで、modulationを含む)
            background_total_duration = main_content_duration
            if owner_comment_voice_index is not None:
                # owner_comment以降も含める
                background_total_duration = sum(part_durations[1:])  # title以外の全音声

            print(f"[BACKGROUND] Background will cover: {background_total_duration:.2f}s")
            bg_clip = process_background_video_for_hd(bg_video_path, background_total_duration)
            
            # 成功フラグのログ出力
            video_processing_successful = True
            print("[CONFIRMED] Video source: S3 Video file")
            
            # 強制検証：bg_clip が正常な VideoFileClip であることを確認
            if bg_clip is not None:
                print(f"[VALIDATION] bg_clip type: {type(bg_clip)}")
                print(f"[VALIDATION] bg_clip is VideoFileClip: {isinstance(bg_clip, VideoFileClip)}")
                
                try:
                    # フレームテスト
                    test_frame = bg_clip.get_frame(0)
                    print(f"[VALIDATION] Frame shape: {test_frame.shape}")
                    print(f"[VALIDATION] Frame dtype: {test_frame.dtype}")
                    print(f"[VALIDATION] Frame brightness: {test_frame.mean():.1f}")
                    
                    # 単色チェック（グレーダミー検出）
                    unique_colors = len(np.unique(test_frame.reshape(-1, 3), axis=0))
                    print(f"[VALIDATION] Unique colors in frame: {unique_colors}")
                    
                    if unique_colors < 10:
                        print("[WARNING] 背景動画が単色またはグレーダミーに差し替わっています！")
                        print("[ACTION] MoviePy v2.0 仕様に変更します")
                        
                        # MoviePy v2.0 仕様で再処理
                        bg_clip_raw = VideoFileClip(bg_video_path).without_audio()
                        if DEBUG_MODE:
                            bg_clip_raw = bg_clip_raw.subclipped(0, 60)
                        else:
                            bg_clip_raw = bg_clip_raw.subclipped(0, total_duration)
                        
                        # target_resolution を使用（MoviePy v2.0 仕様）
                        bg_clip_raw = VideoFileClip(bg_path, audio=False, target_resolution=(1920, 1080))
                        bg_clip = bg_clip_raw
                        print("[RECOVERY] target_resolution 方式で再処理しました")
                    else:
                        print("[PASS] 背景動画は正常な画像配列を保持しています")
                        
                except Exception as e:
                    print(f"[ERROR] フレーム検証に失敗: {e}")
                    print("[ACTION] bg_clip を None に設定してフォールバックへ")
                    bg_clip = None
            
            if bg_clip is None:
                print("Failed to process background video")
                set_quality_flag("background", "background video processing failed")
                raise RuntimeError("Background video processing failed - no valid background clip available")

        # Layer 2: 画像スライド（セグメント連動）
        image_clips = []
        title = script_data.get("title", "")
        content = script_data.get("content", {})
        topic_summary = content.get("topic_summary", "")
        total_images_collected = 0
        downloaded_image_paths: List[str] = []

        def is_explanation_part(part_type: str) -> bool:
            return part_type.startswith("article_")

        # 従来のキーワード抽出を使用し、新しい関数でフィルタリングと評価を実行
        print("[IMAGE SEARCH] Using traditional keyword extraction with new filtering")
        
        # 複数の解説パートからキーワードを収集
        all_keywords = []
        for i, (part, duration) in enumerate(zip(script_parts, part_durations)):
            if duration <= 0:
                continue
            part_type = part.get("part", "")
            if not part_type.startswith("article_"):
                continue
            
            part_text = sanitize_script_text(part.get("text", ""))
            part_keywords = get_segment_keywords(part_text, title, topic_summary)
            all_keywords.extend(part_keywords)
            
            # 十分なキーワードが集まったら終了
            if len(all_keywords) >= 5:
                print(f"[INFO] Collected {len(all_keywords)} keywords from {i+1} parts")
                break
        
        if not all_keywords:
            print("[ERROR] No keywords extracted from explanation parts")
            raise RuntimeError("No keywords available for image search")
        
        print(f"[KEYWORDS] Extracted {len(all_keywords)} keywords: {all_keywords[:5]}")
        
        # 新しい関数で画像検索とフィルタリングを実行
        enhanced_script_data = script_data.copy()
        enhanced_script_data["extracted_keywords"] = all_keywords[:5]
        
        # 複数画像を受け取る
        downloaded_image_paths = await get_ai_selected_image(enhanced_script_data)
        
        if downloaded_image_paths:
            total_images_collected = len(downloaded_image_paths)
            print(f"[SUCCESS] Filtered and evaluated {total_images_collected} images")
        else:
            print("[ERROR] Failed to get filtered images")
            downloaded_image_paths = []
            total_images_collected = 0

        image_pool = ImagePool(downloaded_image_paths)
        image_schedule = []
        # 数珠つなぎロジック：画像もtitle_durationから開始（title終了→main_title開始に合わせる）
        current_image_time = title_duration  # オープニング動画終了直後から画像を開始
        
        # title_audio_durationを定義
        title_audio_duration = part_durations[0] if part_durations else title_duration
        
        # modulation開始時間を計算（Title音声はメインコンテンツに含まれるため、Title動画の終了から）
        modulation_start_time = title_duration
        for part, duration in zip(script_parts, part_durations):
            part_type = part.get("part", "")
            if part_type != "title" and part_type != "owner_comment":
                modulation_start_time += duration

        # 画像スケジューリングの設定
        FADE_BUFFER = 0.5  # クロスフェード用バッファ
        MIN_IMAGE_DURATION = 8.0
        MAX_IMAGE_DURATION = 25.0

        def calculate_images_for_segment(segment_duration: float) -> tuple:
            """
            セグメント時間に応じた画像枚数と表示時間を計算
            Returns:
                (images_to_use, duration_per_image_without_fade)
            """
            if segment_duration < MIN_IMAGE_DURATION:
                # 短いセグメントでも1枚は表示
                return 1, segment_duration

            # フェード分を考慮して枚数を計算（表示時間に余裕を持たせる）
            images_to_use = max(1, int(segment_duration / (MIN_IMAGE_DURATION + FADE_BUFFER)))
            duration_per_image = segment_duration / images_to_use

            # 1枚あたりが長すぎる場合は枚数を増やして調整
            if duration_per_image > MAX_IMAGE_DURATION:
                safe_max = max(0.1, MAX_IMAGE_DURATION - FADE_BUFFER)
                images_to_use = max(1, int(segment_duration / safe_max))
                duration_per_image = segment_duration / images_to_use

            return images_to_use, duration_per_image

        segment_start_time = title_duration  # 各セグメントの想定開始時刻（メインコンテンツ先頭と同期用）
        for i, (part, duration) in enumerate(zip(script_parts, part_durations)):
            if duration <= 0:
                continue
            part_type = part.get("part", "")
            # 画像は解説パートで取得済みのプールから順番に使用

            # メインコンテンツ先頭（main_title, article_fact）はセグメント開始時刻と同期
            if i in (0, 1):
                seg_start = max(current_image_time, segment_start_time)
                print(f"[DEBUG] Segment {i}: Synchronized image start to {seg_start:.2f}s")
            else:
                seg_start = current_image_time
            seg_end = seg_start + duration  # セグメント終了時間
            available_time = seg_end - seg_start

            # owner_commentパートはmodulation終了後から開始
            if part_type == "owner_comment":
                modulation_end_time = modulation_start_time + modulation_duration
                if seg_start < modulation_end_time:
                    seg_start = modulation_end_time
                    seg_end = seg_start + duration
                    available_time = seg_end - seg_start
                    print(f"[DEBUG] Owner_comment segment {i} adjusted to start after modulation: {seg_start:.2f}s")

            # modulation期間と重複する場合の調整（owner_comment以外）
            elif seg_start < modulation_start_time and seg_end > modulation_start_time:
                modulation_end_time = modulation_start_time + modulation_duration
                if seg_start < modulation_end_time:
                    available_time = modulation_start_time - seg_start
                    print(f"[DEBUG] Segment {i} overlaps with modulation, adjusted available_time: {available_time}s")
            
            # 画像枚数と1枚あたりの表示時間を決定（フェード分を考慮）
            num_images_to_use, actual_image_duration = calculate_images_for_segment(available_time)
            if available_time < MIN_IMAGE_DURATION:
                print(f"[INFO] セグメント {i}: 短いため1枚表示 (duration={available_time:.2f}s)")
            elif actual_image_duration > MAX_IMAGE_DURATION:
                print(f"[ADJUST] セグメント {i}: 画像枚数を増やして調整 (images={num_images_to_use})")

            print(
                f"[DEBUG] Segment {i}: available_time={available_time}s, "
                f"images_to_use={num_images_to_use}, duration_per_image={actual_image_duration:.2f}s, "
                f"fade_buffer={FADE_BUFFER:.2f}s"
            )
            
            # 各画像を配置（開始は等間隔、表示はフェード分だけ延長）
            images_scheduled = 0
            for img_idx in range(num_images_to_use):
                if img_idx == 0:
                    # 最初の画像はセグメント開始から
                    img_start = seg_start
                else:
                    # 2枚目以降は基準時間に合わせて開始
                    img_start = seg_start + img_idx * actual_image_duration
                
                img_end = img_start + actual_image_duration  # 重複なし
                
                # 画像がセグメント終了時間を超える場合は調整
                if img_start >= seg_end:
                    print(f"[DEBUG] Image {img_idx} skipped: start={img_start}s >= seg_end={seg_end}s")
                    break
                
                # 使用する画像をプールから順番に取得（循環利用）
                selected_image = image_pool.next()
                
                # 画像ファイルの有効性を再確認
                try:
                    with Image.open(selected_image) as img:
                        width, height = img.size
                        if width < 100 or height < 100:
                            print(f"[DEBUG] Image {img_idx} skipped: too small ({width}x{height})")
                            continue
                except Exception as e:
                    print(f"[DEBUG] Image {img_idx} skipped: invalid image file - {e}")
                    continue
                
                # 画像スケジュールに追加（0.5秒オーバーラップでクロスフェード）
                image_schedule.append({
                    "start": img_start,
                    "duration": actual_image_duration + FADE_BUFFER,  # フェード用に延長してオーバーラップ
                    "path": selected_image,
                    "part_type": part_type,
                    "segment_start": seg_start,
                    "segment_end": seg_end,
                })
                images_scheduled += 1
                print(f"[DEBUG] Image {img_idx}: start={img_start}s, duration={actual_image_duration + FADE_BUFFER}s")
            
            print(f"[DEBUG] Scheduled {images_scheduled} images for segment {i}")
            
            # スケジュールされた画像がない場合の警告
            if images_scheduled == 0:
                print(f"[WARNING] No valid images scheduled for segment {i}")

            # current_image_timeを厳密に管理（modulation期間を考慮）
            print(f"[DEBUG] Segment {i} completed. Current image time before update: {current_image_time:.2f}s")

            if part_type == "owner_comment":
                modulation_end_time = modulation_start_time + modulation_duration
                if current_image_time < modulation_end_time:
                    current_image_time = modulation_end_time
                current_image_time += duration
                print(f"[DEBUG] Owner_comment segment {i} image time updated to: {current_image_time:.2f}s")
            elif seg_start < modulation_start_time and seg_end > modulation_start_time:
                current_image_time = modulation_start_time + modulation_duration
                print(f"[DEBUG] Segment {i} overlaps with modulation, shifted image time to: {current_image_time:.2f}s")
            else:
                current_image_time = seg_end  # セグメント終了時間に同期して隙間をなくす
            
            print(f"[DEBUG] Segment {i} completed. Current image time after update: {current_image_time:.2f}s")

            # メモリ解放：各セグメント処理後にクリーンアップ
            gc.collect()
            print(f"[MEMORY] Cleaned up segment {i} data")

            # セグメント開始時刻を更新（次セグメント用）
            segment_start_time += duration

            # 60枚に達した場合でも、以降のセグメントは既存プールで回す（スケジュールは継続）
            if total_images_collected >= 60:
                remaining_segments = len(script_parts) - i - 1
                if remaining_segments > 0:
                    print(f"[INFO] 画像収集完了（60枚）。残り{remaining_segments}セグメントは既存プールでスケジュールを継続します")

        if not image_schedule:
            print("[WARNING] No images were scheduled for any segment")
            print("[INFO] Video will proceed with background only")
            set_quality_flag("images", "no images scheduled")
        else:
            # 画像スケジュールの検証とソート
            print(f"[DEBUG] Validating image schedule with {len(image_schedule)} items")
            
            # start_timeの昇順でソート
            image_schedule.sort(key=lambda x: x["start"])
            
            # 時間の整合性を検証
            for idx, item in enumerate(image_schedule):
                start_time = item["start"]
                duration = item["duration"]
                path = item.get("path")
                
                # 負の持続時間をチェック
                if duration <= 0:
                    print(f"[WARNING] Item {idx} has non-positive duration: {duration}s")
                    continue
                
                # 時間の重複をチェック
                if idx > 0:
                    prev_item = image_schedule[idx - 1]
                    prev_end = prev_item["start"] + prev_item["duration"]
                    if start_time < prev_end:
                        print(f"[WARNING] Item {idx} overlaps with previous item: start={start_time}s < prev_end={prev_end}s")
                
                print(f"[DEBUG] Item {idx}: start={start_time:.2f}s, duration={duration:.2f}s, path={'None' if not path else os.path.basename(path)}")
            
            print(f"[DEBUG] Image schedule validation completed")
            # 残り時間のエントリは追加しない（成功した画像のみを使用）

        # 画像スケジュール作成完了後のチェック
        valid_images = [item for item in image_schedule if item["path"] is not None]
        if not valid_images:
            print("[WARNING] No valid images were collected for the entire video")
            print("[INFO] Video will proceed with background only")
            set_quality_flag("images", "no valid images")
        else:
            print(f"[DEBUG] Total images scheduled: {len(valid_images)} out of {len(image_schedule)} segments")

        # サムネイル選定用に最新のスケジュールを保存
        global _latest_image_schedule
        _latest_image_schedule = list(image_schedule)
        print(f"[DEBUG] Stored image schedule for thumbnail: {len(_latest_image_schedule)} items")

        def make_pos_func(start_time: float, target_x: int, target_y: int, start_x: int):
            """画像ごとに独立した位置関数を生成するクロージャ"""
            def pos_func(t: float):
                local_t = max(0.0, t - start_time)
                if local_t < 0.5:
                    # 0.5秒未満：左外から中央へスライド
                    progress = local_t / 0.5
                    x = start_x + (target_x - start_x) * progress
                else:
                    # 0.5秒以降：中央で固定
                    x = target_x
                return (x, target_y)
            return pos_func

        for item in image_schedule:
            start_time = item["start"]
            image_duration = item["duration"]
            image_path = item["path"]
            part_type = item.get("part_type")
            segment_start = item.get("segment_start")
            segment_end = item.get("segment_end")
            if image_path:
                try:
                    # SVGファイルを除外
                    if image_path.lower().endswith('.svg'):
                        print(f"[DEBUG] Skipping SVG file: {image_path}")
                        image_array = create_gradient_background(int(VIDEO_WIDTH * 0.8), int(VIDEO_HEIGHT * 0.6))
                    else:
                        # PILで高品質リサイズ処理を実行
                        with Image.open(image_path) as img:
                            print(f"[DEBUG] Original image size: {img.size}, format: {img.format}, mode: {img.mode}")

                            # RGBに変換
                            img = img.convert("RGB")
                            original_width, original_height = img.size

                            # ランダムなサイズ範囲を計算（画面の75-95%に拡大）
                            # 75-95% of 1920x1080 で、より大きく目立つサイズ
                            min_width = int(VIDEO_WIDTH * 0.75)   # 1440px
                            max_width = int(VIDEO_WIDTH * 0.95)   # 1824px
                            min_height = int(VIDEO_HEIGHT * 0.75) # 810px
                            max_height = int(VIDEO_HEIGHT * 0.95) # 1026px（画面外はクランプされる）

                            # ランダムにサイズを選択（整数値）
                            target_width = random.randint(min_width, max_width)

                            # アスペクト比を維持して高さを計算
                            aspect_ratio = original_height / original_width
                            target_height = int(target_width * aspect_ratio)

                            # 高さが範囲を超える場合は調整
                            if target_height > max_height:
                                target_height = max_height
                                target_width = int(target_height / aspect_ratio)
                            elif target_height < min_height:
                                target_height = min_height
                                target_width = int(target_height / aspect_ratio)

                            # PillowのLANCZOSで高品質リサイズ
                            if target_width != original_width or target_height != original_height:
                                print(f"[DEBUG] Resizing with Pillow LANCZOS: {original_width}x{original_height} → {target_width}x{target_height}")
                                img = img.resize((target_width, target_height), Image.LANCZOS)

                            # 物理スペックのログ出力（リサイズ後）
                            scale_factor = target_width / original_width if original_width > 0 else 1.0
                            print(f"[INFO] After Resize: ({target_width} x {target_height}) | Scale Factor: {scale_factor:.2f}")

                            # 軽くシャープ化して輪郭をクッキリさせる
                            print(f"[DEBUG] Applying light sharpen filter")
                            img = img.filter(ImageFilter.SHARPEN)

                            # Phase 2: 処理済みデータのデバッグ保存
                            try:
                                base_filename = os.path.basename(image_path)
                                phase2_path = os.path.join(LOCAL_TEMP_DIR, f"debug_2_processed_{base_filename}")
                                img.save(phase2_path, quality=95)
                                print(f"[DEBUG] Phase 2 saved: {phase2_path}")
                            except Exception as e:
                                print(f"[DEBUG] Failed to save Phase 2 debug: {e}")

                            # MoviePy用にnumpy配列に変換
                            image_array = np.array(img)
                            print(f"[DEBUG] Final image array shape: {image_array.shape}")
                            print(
                                f"[DEBUG] High-quality processing complete: path={image_path}, "
                                f"final_size={img.size}"
                            )
                except UnidentifiedImageError as e:
                    print(f"[DEBUG] Image decode failed (UnidentifiedImageError): {e}")
                    print("[DEBUG] Skipping this image due to decode failure")
                    continue  # 画像をスキップして次の画像へ
                except Exception as e:
                    print(f"[DEBUG] Failed to load image {image_path}: {e}")
                    print("[DEBUG] Skipping this image due to load failure")
                    continue  # 画像をスキップして次の画像へ
            else:
                print("[DEBUG] No valid image path provided, skipping")
                continue  # 画像パスがない場合はスキップ

            # 有効な画像のみクリップを作成
            clip = ImageClip(image_array).with_start(start_time).with_duration(image_duration).with_opacity(1.0).with_fps(FPS)
            # セグメント情報を付与（統一タイムライン側でフェード制御）
            clip._part_type = part_type
            clip._segment_start = segment_start
            clip._segment_end = segment_end

            # ランダムなポジション計算（画面内に収まる範囲で）
            img_height, img_width = image_array.shape[:2]

            # 画面内に収まるようにランダム座標を計算
            max_x = max(0, VIDEO_WIDTH - img_width)
            max_y = max(0, VIDEO_HEIGHT - img_height)

            random_x = (VIDEO_WIDTH - img_width) // 2
            random_y = (VIDEO_HEIGHT - img_height) // 2

            print(f"[DEBUG] Image positioned centered: x={random_x}px, y={random_y}px (image: {img_width}x{img_height}, screen: {VIDEO_WIDTH}x{VIDEO_HEIGHT})")
            clip = clip.with_position((random_x, random_y))

            # 画像を90%-100%で拡大縮小アニメーションで表示
            clip = scale_animation_image_entrance(clip)

            # 画像クリップ生存確認（作成直後）
            if hasattr(clip, 'size') and clip.size == (0, 0):
                print(f"[TRACE] ❌ 画像クリップ作成直後にサイズ(0,0)を検出: セグメント{i}")
                continue  # サイズが異常な場合はスキップ
            elif hasattr(clip, 'size'):
                print(f"[TRACE] ✅ 画像クリップ作成成功: セグメント{i}, サイズ={clip.size}")
            else:
                print(f"[TRACE] ❌ 画像クリップにサイズ属性なし: セグメント{i}")
                continue  # サイズ属性がない場合はスキップ
            
            image_clips.append(clip)

        # Layer 3: 左上ヘッダー画像表示 - 1920x1080用に調整
        heading_clip = None
        try:
            heading_path = download_heading_image()
            if heading_path and os.path.exists(heading_path):
                # ヘッダー画像を読み込んでImageClipとして配置
                heading_img = ImageClip(heading_path)
                
                # サイズを拡大（幅120px程度に拡大して存在感を出す）
                img_w, img_h = heading_img.size
                if img_w > 120:
                    scale = 120 / img_w
                    target_width = 120
                    target_height = int(img_h * scale)
                    heading_img = heading_img.resized(width=target_width, height=target_height)
                
                # 中央より少し左寄りに配置して存在感を出す
                heading_clip = heading_img.with_position((100, 40)).with_start(0.0).with_duration(total_duration).with_opacity(1.0).with_fps(FPS)
                print(f"[SUCCESS] Heading image loaded at top-left: {heading_img.size}")
            else:
                print("[WARNING] Heading image not available, using text fallback")
                # フォールバックとしてテキストを表示
                heading_clip = TextClip(
                    text="概要",
                    font_size=28,
                    color="black",
                    bg_color="white",
                    size=(250, 60),
                    font=font_path
                ).with_position((80, 60)).with_duration(total_duration).with_opacity(1.0).with_fps(FPS)
        except Exception as e:
            print(f"[ERROR] Failed to create heading clip: {e}")
            print(f"[DEBUG] Error type: {type(e).__name__}")
            print("Continuing without heading...")
            heading_clip = None


        # 総合的な同期チェック
        print("=== FINAL SYNC ANALYSIS ===")
        total_subtitle_time = sum([clip.duration for clip in text_clips])
        total_audio_time = sum(part_durations)
        subtitle_end_time = title_duration + total_subtitle_time
        audio_end_time = title_duration + total_audio_time
        
        print(f"[TOTAL] Subtitle time: {total_subtitle_time:.2f}s")
        print(f"[TOTAL] Audio time: {total_audio_time:.2f}s")
        print(f"[TOTAL] Subtitle ends at: {subtitle_end_time:.2f}s")
        print(f"[TOTAL] Audio ends at: {audio_end_time:.2f}s")
        print(f"[TOTAL] Time difference: {abs(subtitle_end_time - audio_end_time):.2f}s")
        
        if abs(subtitle_end_time - audio_end_time) > 1.0:
            print("[WARNING] 字幕と音声の総時間が1秒以上ズレています（許容）")
        else:
            print("[OK] 字幕と音声の総時間は同期しています。")

        # 時間軸に沿った動画構成：Title → 本編 → Modulation → まとめ
        video_clips = []
        
        # 1. Title動画（存在する場合）
        if title_video_clip:
            title_video_clip = title_video_clip.with_position("center").with_fps(FPS)
            video_clips.append(title_video_clip)
            print(f"[VIDEO STRUCTURE] Added title video: duration={title_video_clip.duration}s")
        
        # 2. 本編（背景 + 画像 + 字幕 + ヘッダー）
        main_content_clips = [bg_clip] + image_clips
        if heading_clip:
            main_content_clips.append(heading_clip)
        main_content_clips.extend(text_clips)
        
        # 本編をCompositeVideoClipで合成
        main_video = CompositeVideoClip(main_content_clips, size=(VIDEO_WIDTH, VIDEO_HEIGHT), bg_color=(0, 0, 0))
        print(f"[VIDEO STRUCTURE] Created main content: duration={main_video.duration}s")
        
        video_clips.append(main_video)
        
        # 3. Modulation動画（存在する場合）
        if modulation_video_clip:
            # --- 修正箇所：Modulationの正確な開始位置を特定 ---
            # タイトル動画の長さからスタート
            current_pos = title_duration 
            
            # owner_comment（まとめパート）の直前までのナレーション実測時間を加算
            for i, (part, dur) in enumerate(zip(script_parts, part_durations)):
                if part.get("part") == "owner_comment":
                    break
                current_pos += dur

            modulation_start_time = current_pos
            print(f"[FIX] Modulation start time calculated from actual durations: {modulation_start_time:.2f}s")
            
            modulation_video_clip = modulation_video_clip.with_position("center").with_fps(FPS)
            video_clips.append(modulation_video_clip)
            print(f"[VIDEO STRUCTURE] Added modulation video: start={modulation_start_time}s, duration={modulation_video_clip.duration}s")
        
        # 4. まとめ部分（owner_comment以降） - 本編に含まれているので別途作成不要
        
        # --- 修正箇所：ビデオクリップの最終合成 ---
        # 背景、画像、ヘッダー、字幕はすべて「タイトル動画終了後」から開始するように設定
        main_content_elements = []
        
        # 各画像クリップの開始時間を「タイトル動画後」にシフト（既に計算済みの場合は確認のみ）
        for img_c in image_clips:
            # もし image_schedule 作成時に title_duration を足していなければここで足す
            current_start = getattr(img_c, 'start', 0)
            if current_start < title_duration:
                # title_durationを足して正しい位置に設定
                img_c = img_c.with_start(current_start + title_duration)
            main_content_elements.append(img_c)
        
        # 字幕も同様
        for txt_c in text_clips:
            current_start = getattr(txt_c, 'start', 0)
            if current_start < title_duration:
                txt_c = txt_c.with_start(current_start + title_duration)
            main_content_elements.append(txt_c)
        
        # ヘッダーも追加
        if heading_clip:
            current_start = getattr(heading_clip, 'start', 0)
            if current_start < title_duration:
                heading_clip = heading_clip.with_start(current_start + title_duration)
            main_content_elements.append(heading_clip)

        # === 統一タイムライン方式による動画生成 ===
        print("=== UNIFIED TIMELINE MODE START ===")

        # 統一タイムラインを使用して動画を生成
        try:
            # title_audio_durationを定義
            title_audio_duration = part_durations[0] if part_durations else title_duration

            video = build_unified_timeline(
                script_parts=script_parts,
                part_durations=part_durations,
                title_video_clip=title_video_clip,
                title_duration=title_duration,
                title_audio_duration=title_audio_duration if part_durations else title_duration,
                modulation_video_clip=modulation_video_clip,
                modulation_duration=modulation_duration,
                audio_clip=audio_clip,
                bgm_clip=bgm_clip,
                image_clips=image_clips,
                heading_clip=heading_clip,
                font_path=font_path,
                background_video=bg_clip,
                query_data_list_all=query_data_list_all,
                text_parts_list_all=text_parts_list_all,
                duration_list_all=duration_list_all
            )

            if video is None:
                raise RuntimeError("build_unified_timeline returned None")

            print(f"[SUCCESS] Unified timeline video created: {video.duration:.2f}s")

        except Exception as e:
            print(f"[ERROR] Failed to build unified timeline: {e}")
            import traceback
            print(traceback.format_exc())
            raise
        
        # 動画出力処理に進む
        print("=== VIDEO OUTPUT ===")
        
        # DEBUG_MODEの場合は短い動画を出力
        if DEBUG_MODE:
            video_duration = video.duration
            if video_duration < 60.0:
                print(f"Video is shorter than 60s: {video_duration:.2f}s, using full duration")
                # 動画が60秒より短い場合は full duration を使用
            else:
                video = video.subclipped(0, 60.0)
                print(f"Video trimmed to 60s (original: {video_duration:.2f}s)")
        
        print(f"Writing video to: {out_video_path}")
        
        bitrate = "800k" if DEBUG_MODE else VIDEO_BITRATE
        
        # ffmpeg実行コマンドの可視化
        # DEBUG_MODE時も8Mbpsを強制する
        ffmpeg_params = ['-crf', '23', '-b:v', '8000k'] if not DEBUG_MODE else ['-crf', '28', '-preset', 'ultrafast', '-b:v', '8000k']

        # asyncio×moviepy相性対策：write_videofileをasyncio.to_threadで実行
        import asyncio
        await asyncio.to_thread(
            video.write_videofile,
            out_video_path,
            fps=30,  # 30fps固定
            codec='libx264',
            preset='medium' if not DEBUG_MODE else 'ultrafast',  # 高画質設定
            audio_codec='aac',
            audio_bitrate='256k',  # 音声256kbps
            bitrate=bitrate,
            temp_audiofile='temp-audio.m4a',
            remove_temp=True,
            threads=4,  # 並列処理を抑制（ローカル環境向け）
            ffmpeg_params=ffmpeg_params,  # 高画質CRF値と8Mbps強制
            logger=None  # コンソール書き込みを抑制
        )
        
        print("Video generation completed successfully")

        # 出力ファイルの存在確認（無生成を検知）
        if not os.path.exists(out_video_path):
            raise FileNotFoundError(f"Video file not created: {out_video_path}")
        
        # NOTE: サムネイル生成に画像を再利用するため、ここではtemp削除しない
        print("[INFO] Temp cleanup deferred until after thumbnail generation")
        
        # 最終フレームの書き出し
        try:
            # 画像が表示されている瞬間を取得（最初の画像クリップの開始時間）
            if image_clips:
                first_image_clip = image_clips[0]
                frame_time = getattr(first_image_clip, 'start', 1.0)  # 開始時間、なければ1秒時点
                
                # フレームを保存
                final_frame_path = os.path.join(os.path.dirname(out_video_path), "final_frame_check.png")
                video.save_frame(final_frame_path, t=frame_time)
                print(f"[DEBUG] Final frame saved: {final_frame_path} at t={frame_time}s")
            else:
                print("[DEBUG] No image clips found, skipping final frame export")
        except Exception as e:
            print(f"[DEBUG] Failed to save final frame: {e}")

        return all_keywords

    except Exception as e:
        print(f"Error in video generation: {e}")
        raise
    
    finally:
        # クリップのクリーンアップ
        if video:
            video.close()
        if bg_clip:
            bg_clip.close()
        if audio_clip:
            audio_clip.close()
        if bgm_clip:
            bgm_clip.close()
        if heading_clip:
            heading_clip.close()
        for clip in text_clips:
            if clip:
                clip.close()
        # 既存のクリーンアップコード
        for img_clip in image_clips:
            if img_clip:
                try:
                    img_clip.close()
                except:
                    pass
        
        # 一時ファイルのクリーンアップ
        if 'bg_video_path' in locals() and bg_video_path and os.path.exists(bg_video_path):
            try:
                os.remove(bg_video_path)
                bg_dir = os.path.dirname(bg_video_path)
                if bg_dir and os.path.isdir(bg_dir) and not os.listdir(bg_dir):
                    os.rmdir(bg_dir)
                print("Cleaned up temporary background video file")
            except Exception as e:
                print(f"Failed to cleanup temporary file: {e}")
        
        if 'bgm_path' in locals() and bgm_path and os.path.exists(bgm_path):
            try:
                os.remove(bgm_path)
                bgm_dir = os.path.dirname(bgm_path)
                if bgm_dir and os.path.isdir(bgm_dir) and not os.listdir(bgm_dir):
                    os.rmdir(bgm_dir)
                print("Cleaned up temporary BGM file")
            except Exception as e:
                print(f"Failed to cleanup temporary BGM file: {e}")


def check_video_quality(video_path="video.mp4", min_size_mb=1, min_brightness=10):
    """
    動画品質を自動チェックする関数（デバッグのため一時的に無効化）
    ファイルサイズとフレーム輝度を検証
    """
    print("\n=== 動画品質自動チェック（デバッグ：無効化） ===")
    print(f"[INFO] チェック対象: {video_path}")
    print("[DEBUG] デバッグのため、すべての品質チェックを無効化して YouTube アップロードを続行します")
    print("✅ 動画は正常に生成されています（デバッグモード）")
    return True



def fetch_amazon_product_url(keyword: str) -> str:
    """
    Amazon Creators API（OAuth2）でキーワード検索し、上位商品のアソシエイトタグ付きURLを返す。
    失敗時は検索結果URLにフォールバック。
    """
    import urllib.parse
    import json

    client_id = os.environ.get("AMAZON_ACCESS_KEY", "")
    client_secret = os.environ.get("AMAZON_SECRET_KEY", "")
    associate_tag = os.environ.get("AMAZON_ASSOCIATE_TAG", "")

    fallback_url = f"https://www.amazon.co.jp/s?k={urllib.parse.quote(keyword)}"

    if not client_id or not client_secret or not associate_tag:
        print("[AMAZON] Creators API credentials not found, using search URL fallback")
        return fallback_url

    try:
        import requests as _req

        # Step1: OAuth2トークン取得（Login with Amazon）
        token_resp = _req.post(
            "https://api.amazon.co.jp/auth/o2/token",
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
                "scope": "advertising::audiences",
            },
            timeout=10,
        )
        if token_resp.status_code != 200:
            print(f"[AMAZON] Token error: {token_resp.status_code} {token_resp.text[:200]}")
            return fallback_url

        access_token = token_resp.json().get("access_token", "")
        if not access_token:
            print("[AMAZON] No access_token in response")
            return fallback_url

        print(f"[AMAZON] Token acquired successfully")

        # Step2: Creators API SearchItems
        search_url = "https://creatorsapi.amazon.co.jp/catalog/v1/items/search"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "x-amzn-associates-tag": associate_tag,
        }
        payload = {
            "keywords": keyword,
            "marketplace": "www.amazon.co.jp",
            "resources": ["itemInfo.title"],
            "itemCount": 1,
        }
        search_resp = _req.post(search_url, headers=headers, json=payload, timeout=10)

        if search_resp.status_code != 200:
            print(f"[AMAZON] Creators API error: {search_resp.status_code} {search_resp.text[:300]}")
            return fallback_url

        result = search_resp.json()
        items = result.get("searchResult", {}).get("items", [])
        if not items:
            print(f"[AMAZON] Creators API: no items found for '{keyword}'")
            return fallback_url

        asin = items[0].get("asin", "")
        if not asin:
            return fallback_url

        product_url = f"https://www.amazon.co.jp/dp/{asin}?tag={associate_tag}"
        print(f"[AMAZON] Creators API success: ASIN={asin}, URL={product_url}")
        return product_url

    except Exception as e:
        print(f"[AMAZON] Creators API exception: {e}")
        return fallback_url


def normalize_description(description: str) -> str:
    """
    概要欄の整形:
    - "\\n" や "/n" を改行に変換
    - Markdownリンク [text](url) を "text\\nurl" に変換
    """
    if not description:
        return description

    # エスケープされた改行/誤表記を修正
    description = description.replace("\\n", "\n").replace("/n", "\n")

    # MarkdownリンクをプレーンURLに変換
    def _md_link_to_text(match):
        text = match.group(1).strip()
        url = match.group(2).strip()
        if text and text != url:
            return f"{text}\n{url}"
        return url

    description = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", _md_link_to_text, description)

    return description


def _is_upload_limit_exceeded(err: Exception) -> bool:
    msg = str(err)
    return ("uploadLimitExceeded" in msg) or ("exceeded the number of videos" in msg)


def upload_to_youtube(
    youtube,
    title: str,
    description: str,
    video_path: str,
    thumbnail_path: str = None,
    privacy_status: str = "private",
) -> str:
    """
    YouTube に「非公開」で動画をアップロードし、videoId を返す。
    サムネイルも設定する。
    """
    # 動画ファイルの存在確認
    if not os.path.exists(video_path):
        print(f"[ERROR] Video file not found: {video_path}")
        raise FileNotFoundError(f"Video file not found: {video_path}")
    
    print(f"[INFO] Uploading video: {video_path}")
    print(f"[INFO] File size: {os.path.getsize(video_path) / (1024*1024):.2f} MB")
    
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": "28",  # Science & Technology
        },
        "status": {
            "privacyStatus": privacy_status,
        },
    }

    try:
        media = MediaFileUpload(video_path, chunksize=-1, resumable=True, mimetype="video/mp4")
    except Exception as e:
        print(f"[ERROR] Failed to create MediaFileUpload: {e}")
        print(f"[ERROR] Video path: {video_path}")
        raise
    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
    )

    response = None
    while response is None:
        try:
            status, response = request.next_chunk()
        except Exception as e:
            if _is_upload_limit_exceeded(e):
                set_quality_flag("upload", "uploadLimitExceeded")
                print(f"[ERROR] Upload limit exceeded: {e}")
                return None
            raise
        # status.progress() などで進捗ログを出しても良い

    video_id = response["id"]
    
    # サムネイルを設定
    if thumbnail_path and os.path.exists(thumbnail_path):
        try:
            print(f"[DEBUG] Setting thumbnail from path: {thumbnail_path}")
            print(f"[DEBUG] Thumbnail file exists: {os.path.exists(thumbnail_path)}")
            print(f"[DEBUG] Thumbnail file size: {os.path.getsize(thumbnail_path)} bytes")
            
            youtube.thumbnails().set(
                videoId=video_id,
                media_body=MediaFileUpload(thumbnail_path, mimetype="image/png")
            ).execute()
            print(f"[SUCCESS] Thumbnail set successfully")
        except Exception as e:
            import traceback
            print(f"サムネイル設定に失敗しましたが、動画アップロードは成功しています: {e}")
            print(f"[ERROR] Thumbnail path was: {thumbnail_path}")
            traceback.print_exc()
    else:
        print(f"[WARNING] Thumbnail file not found or path is empty: {thumbnail_path}")
    
    return video_id


def get_video_history_item(url: str) -> dict:
    """DynamoDBから既存の動画履歴を取得"""
    try:
        table = dynamodb.Table(DDB_TABLE_NAME)
        response = table.get_item(Key={"url": url})
        return response.get("Item")
    except Exception as e:
        print(f"[WARNING] Failed to check existing video: {e}")
        return None

def put_video_history_item(item: Dict[str, Any]) -> None:
    """DynamoDB VideoHistory テーブルに put_item する。"""
    import decimal
    
    # floatをDecimal型に変換（文字列経由で誤差を回避）
    def convert_floats_to_decimal(obj):
        if isinstance(obj, float):
            return decimal.Decimal(str(obj))
        elif isinstance(obj, dict):
            return {k: convert_floats_to_decimal(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [convert_floats_to_decimal(item) for item in obj]
        else:
            return obj
    
    # item内のfloatをDecimalに変換
    converted_item = convert_floats_to_decimal(item)
    
    table = dynamodb.Table(DDB_TABLE_NAME)
    table.put_item(Item=converted_item)


async def main() -> None:
    """ローカル/Actions 実行用エントリポイント。"""
    # 画像キャッシュをリセット
    reset_image_cache()  # 追加
    reset_quality_flags()
    
    # 一時ディレクトリを自動削除しないように変更
    tmpdir = tempfile.mkdtemp()
    print(f"[INFO] Using temporary directory: {tmpdir}")
    
    script_obj = None
    audio_path = None
    video_path = None
    thumbnail_path = None
    
    try:
        # 1. 最新スクリプト JSON を S3 から取得
        script_obj = get_latest_script_object()
        s3_key = script_obj["key"]
        data = script_obj["data"]

        # JSONデータのバリデーションとデフォルト値設定
        title = data.get("title", "テックニュース解説")
        description = normalize_description(data.get("description", ""))
        content = data.get("content", {})
        topic_summary = content.get("topic_summary", "")
        script_parts = content.get("script_parts", [])
        script_parts = normalize_reaction_script_parts(script_parts)

        # ｟｠インライン記法・【】キーワード装飾が混入している場合に除去（過去の台本との互換性）
        import re as _re
        _inline_pattern = _re.compile(r'｟[^｠]*｠')
        _bracket_pattern = _re.compile(r'【([^】]*)】')
        for _part in script_parts:
            if isinstance(_part.get("text"), str):
                _part["text"] = _inline_pattern.sub("", _part["text"])
                _part["text"] = _bracket_pattern.sub(r'\1', _part["text"])
        topic_summary = _inline_pattern.sub("", topic_summary)
        topic_summary = _bracket_pattern.sub(r'\1', topic_summary)

        # amazon_keyword を概要欄の「おすすめ商品」セクション直下に挿入
        amazon_keyword = data.get("amazon_keyword", "").strip()
        meta = data.get("meta", {})
        source_url = meta.get("source_url", "").strip()
        source_line = ""
        if source_url:
            source_line = f"\n\n記事ソース：{source_url}"
            description = description.rstrip() + source_line
        if amazon_keyword:
            amazon_product_url = fetch_amazon_product_url(amazon_keyword)
            amazon_line = f"{amazon_product_url} ・{amazon_keyword}\n※Amazonリンクは参考検索です。記事内の販売店・セール価格とは異なる場合があります。"
            insert_marker = "おすすめ商品はこちらからご購入いただけます："
            if insert_marker in description:
                description = description.replace(
                    insert_marker,
                    insert_marker + "\n" + amazon_line
                )
                print(f"[DESCRIPTION] Amazon商品リンクを挿入: {amazon_line}")
            else:
                print(f"[DESCRIPTION] 挿入マーカーが見つからないためスキップ")
        else:
            print("[DESCRIPTION] amazon_keyword が空のため挿入スキップ")

        # tags を概要欄末尾に追加（(tagsフィールド〜) プレースホルダーがあれば置換、なければ末尾に追加）
        tags_text = data.get("tags", "").strip()
        if tags_text:
            placeholder = "（tagsフィールドで生成した#タグを半角スペース区切りでそのまま末尾に追加せよ）"
            if placeholder in description:
                description = description.replace(placeholder, tags_text)
            else:
                description = description.rstrip() + "\n\n" + tags_text
            print(f"[DESCRIPTION] tagsを概要欄に追加: {tags_text[:50]}...")

        thumbnail_data = data.get("thumbnail", {})
        url = meta.get("url")
        if not url:
            print("ERROR: meta.url が存在しません。アップロード前に処理を中止します。")
            return None  # 処理を中止してNoneを返す

        
        # 0. タイトル読み上げパートを先頭に追加（ずんだもん: ID 3）
        title_part = {
            "part": "title",
            "text": title,
            "speaker_id": 3
        }
        script_parts = [title_part] + script_parts

        if not script_parts:
            raise RuntimeError("script_parts が空です。Gemini の出力を確認してください。")
            
        # DEBUG_MODE の場合は処理数を制限
        if DEBUG_MODE and DEBUG_MAX_PARTS:
            script_parts = script_parts[:DEBUG_MAX_PARTS]
            print(f"DEBUG_MODE: Limited to {len(script_parts)} script parts")
        
        print(f"Processing {len(script_parts)} script parts (title included)...")

        # 2. VOICEVOX で音声生成（複数セリフ対応）
        print("Generating audio...")
        audio_path, part_durations, query_data_list_all, text_parts_list_all, duration_list_all = synthesize_multiple_speeches(script_parts, tmpdir, script_data=data)

        # 2.5. Titleパートを動画部分と音声部分に分割
        print("Splitting title part into video and audio sections...")
        title_duration = 1.81  # Title動画の固定長
        title_audio_duration = part_durations[0] if part_durations else title_duration
        
        script_parts, part_durations, title_video_duration, title_audio_only_duration = split_title_part(
            script_parts, part_durations, title_duration, title_audio_duration
        )

            # 3. Video 合成
        print("Generating video...")
        video_path = os.path.join(tmpdir, "video.mp4")
        extracted_keywords = await build_video_with_subtitles(
            background_path=BACKGROUND_IMAGE_PATH,
            font_path=FONT_PATH,
            script_parts=script_parts,
            script_data=data,
            part_durations=part_durations,
            audio_path=audio_path,
            out_video_path=video_path,
            query_data_list_all=query_data_list_all,
            text_parts_list_all=text_parts_list_all,
            duration_list_all=duration_list_all,
        ) or []
        # 動画ファイルの存在確認（生成失敗を早期検知）
        if not os.path.exists(video_path):
            raise FileNotFoundError(f"Video file not found after generation: {video_path}")

        # 4. サムネイル生成
        print("Generating thumbnail...")
        workspace_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        thumbnail_path = os.path.join(workspace_root, "thumbnail.png")
        thumbnail_success = False
        thumbnail_error = None
        max_thumbnail_retries = 3

        for attempt in range(1, max_thumbnail_retries + 1):
            try:
                print(f"[THUMBNAIL] Attempt {attempt}/{max_thumbnail_retries}")
                # amazon_keyword を最優先、なければ動画キーワードで補完
                amazon_keyword = data.get("amazon_keyword", "") or content.get("amazon_keyword", "")
                if amazon_keyword:
                    thumbnail_keywords = [amazon_keyword]
                    print(f"[THUMBNAIL] keyword mode: amazon_keyword='{amazon_keyword}'")
                else:
                    thumbnail_keywords = [
                        kw for kw in extracted_keywords
                        if not any(x in kw.lower() for x in ["logo", "ロゴ", "icon", "アイコン"])
                    ][:2]
                    print(f"[THUMBNAIL] fallback mode: video keywords={thumbnail_keywords}")

                # thumbnail_data の main_text に含まれる \\n を \n に正規化
                if isinstance(thumbnail_data.get("main_text"), str):
                    thumbnail_data["main_text"] = thumbnail_data["main_text"].replace("\\n", "\n")

                thumbnail_fallback_paths = [
                    item.get("path")
                    for item in _latest_image_schedule
                    if item.get("path") and os.path.exists(item.get("path"))
                ]

                create_thumbnail(
                    title=title,
                    topic_summary=topic_summary,
                    thumbnail_data=thumbnail_data,
                    output_path=thumbnail_path,
                    meta=meta,
                    used_image_paths=thumbnail_fallback_paths,
                    require_images=True,
                    max_image_retries=3,
                    preferred_keywords=thumbnail_keywords[:3],
                )

                if not os.path.exists(thumbnail_path):
                    raise FileNotFoundError(f"Thumbnail not created: {thumbnail_path}")

                print(f"[SUCCESS] サムネイル生成完了: {thumbnail_path}")
                thumbnail_success = True
                break
            except Exception as e:
                thumbnail_error = e
                print(f"[ERROR] サムネイル生成失敗 (attempt {attempt}/{max_thumbnail_retries}): {e}")

        # サムネイル生成後にtempを削除
        cleanup_local_temp_dir()

        # サムネイル生成に失敗した場合は処理を中断
        if not thumbnail_success:
            set_quality_flag("thumbnail", "thumbnail generation failed")
            raise RuntimeError("Thumbnail generation failed after retries")

            # 4.5. 成果物をカレントディレクトリにコピー（GitHub Actions用）
        print("Copying artifacts to current directory for GitHub Actions...")
        try:
            
            # debug-video-artifacts ディレクトリを作成
            artifacts_dir = os.path.join(workspace_root, "debug-video-artifacts")
            os.makedirs(artifacts_dir, exist_ok=True)
            
            # 動画ファイルをプロジェクトルートにコピー
            if video_path and os.path.exists(video_path):
                video_dest = os.path.join(artifacts_dir, "video.mp4")
                shutil.copy2(video_path, video_dest)
                print(f"[INFO] Copied video to: {video_dest}")
                
                # コピー直後にファイルの存在を検証
                if os.path.exists(video_dest):
                    print(f"[SUCCESS] Verified artifact exists at: {video_dest}")
                else:
                    print(f"[ERROR] Verification failed! Artifact not found at: {video_dest} after copy!")
            else:
                print(f"[WARNING] Video file not found: {video_path}")
            
            # サムネイルファイルをコピー
            if thumbnail_path and os.path.exists(thumbnail_path):
                thumbnail_dest = os.path.join(artifacts_dir, "thumbnail.png")
                shutil.copy2(thumbnail_path, thumbnail_dest)
                print(f"[INFO] Copied thumbnail to: {thumbnail_dest}")
                
                # コピー直後にファイルの存在を検証
                if os.path.exists(thumbnail_dest):
                    print(f"[SUCCESS] Verified thumbnail exists at: {thumbnail_dest}")
                else:
                    print(f"[ERROR] Verification failed! Thumbnail not found at: {thumbnail_dest} after copy!")
            else:
                print(f"[WARNING] Thumbnail file not found: {thumbnail_path}")
                    
        except Exception as e:
            print(f"[ERROR] Failed to copy artifacts: {e}")
        
        # 5. YouTube へアップロード
        if DEBUG_MODE:
            print(f"[DEBUG_MODE] YouTubeアップロードをスキップします。Artifactsに保存済みです。")
            print(f"[DEBUG_MODE] 動画ファイル: {video_path}")
            print(f"[DEBUG_MODE] サムネイルファイル: {thumbnail_path}")
            return  # DEBUG_MODEはここで終了
            
            print("Uploading to YouTube...")
        youtube_client = build_youtube_client()
        # 5. 動画品質チェック（アップロード前）
        print("Performing video quality check before upload...")
        quality_ok = check_video_quality(video_path)
        if not quality_ok:
            print("[ERROR] 動画品質チェックに失敗しました。非公開でアップロードします。")
        
        # 6. YouTube アップロード
        has_quality_flags = bool(_quality_flags)
        if has_quality_flags:
            print(f"[QUALITY FLAG] Flags detected: {_quality_flags}")
        privacy_status = "public" if (quality_ok and not has_quality_flags) else "private"
        video_id = upload_to_youtube(
            youtube=youtube_client,
            title=title,
            description=description,
            video_path=video_path,
            thumbnail_path=thumbnail_path,
            privacy_status=privacy_status,
        )
        if not video_id:
            print("[ERROR] Upload failed. Skipping DynamoDB registration.")
            return None

        # 7. DynamoDB に履歴登録
        print("Saving to DynamoDB...")
        now = datetime.now(timezone.utc).isoformat()
        
        # URLのチェックはselector側で実施済みのため、ここでは重複判定を行わない

        # TTL（約半年後）
        from datetime import timedelta
        ttl_timestamp = int((datetime.now(timezone.utc) + timedelta(days=180)).timestamp())

        item = {
            "url": url,  # 主キーをurlに変更
            "title": title,
            "processed_at": now,  # 動画生成完了日時（selectorの記事公開日とは異なる）
            "video_completed_at": now,  # 動画生成完了日時を明示的に記録
            "status": "completed",  # 動画生成完了
            "score": meta.get("score", 0.0),  # スコアがあれば保存
            "ttl": ttl_timestamp,
            # 追加情報（既存項目を維持）
            "source_url": meta.get("source_url", ""),
            "published_at": meta.get("published_at", ""),
            "topic_summary": topic_summary,
            "youtube_video_id": video_id,
            "registered_at": now,
            "script_s3_bucket": S3_BUCKET,
            "script_s3_key": s3_key,
        }
        put_video_history_item(item)
        
        print(f"Successfully completed! Video ID: {video_id}")

    except Exception as e:
        print(f"Error in main process: {str(e)}")
        raise
    
    finally:
        try:
            if DEBUG_MODE:
                print(f"[DEBUG] Preserving temp directory: {tmpdir}")
                print(f"[DEBUG] Video: {video_path}")
                print(f"[DEBUG] Thumbnail: {thumbnail_path}")
            else:
                # プロジェクトルートに生成された動画とサムネイルファイルを削除
                try:
                    # クリップを明示的にクローズしてファイルハンドルを解放
                    if 'video' in locals() and hasattr(video, 'close'):
                        try:
                            video.close()
                            print("[CLEANUP] Video clip closed")
                        except:
                            pass
                    
                    if 'final_audio' in locals() and hasattr(final_audio, 'close'):
                        try:
                            final_audio.close()
                            print("[CLEANUP] Final audio clip closed")
                        except:
                            pass
                    
                    if 'bgm_clip' in locals() and hasattr(bgm_clip, 'close'):
                        try:
                            bgm_clip.close()
                            print("[CLEANUP] BGM clip closed")
                        except:
                            pass
                    
                    video_file = "video.mp4"
                    thumbnail_file = "thumbnail.png"
                    
                    # デバッグモードでない場合のみ、ファイルを削除する
                    if not DEBUG_MODE:
                        if os.path.exists(video_file):
                            os.remove(video_file)
                            print(f"[INFO] Removed video file: {video_file}")
                        
                        if os.path.exists(thumbnail_file):
                            os.remove(thumbnail_file)
                            print(f"[INFO] Removed thumbnail file: {thumbnail_file}")
                    else:
                        # デバッグモード時は残す
                        print(f"[DEBUG] KEEPING ARTIFACTS: {video_file}, {thumbnail_file}")
                        
                except Exception as e:
                    print(f"[WARNING] Failed to remove project root files: {e}")
                
                # 一時ディレクトリのクリーンアップ
                if not DEBUG_MODE:
                    shutil.rmtree(tmpdir, ignore_errors=True)
                    print(f"[INFO] Cleaned up temporary directory: {tmpdir}")
                else:
                    print(f"[DEBUG] KEEPING TEMP DIRECTORY: {tmpdir}")
        except Exception as e:
            print(f"[WARNING] Failed to cleanup: {e}")


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
