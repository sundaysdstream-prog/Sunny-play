import os
import discord
from discord.ext import commands
from discord import app_commands
import yt_dlp
import asyncio
import random
import re
from difflib import SequenceMatcher
from urllib.parse import urlparse, unquote

import requests
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
MUSIC_REQUEST_CHANNEL_ID = int(os.getenv("MUSIC_REQUEST_CHANNEL_ID", "0") or 0)

ALLOWED_ROLE_IDS = [
    1508740727763370074,
]

intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

queues = {}
current_songs = {}
loop_modes = {}
autoplay_modes = {}
playback_locks = {}

ydl_opts = {
    "format": "bestaudio/best",
    "quiet": True,
    "extract_flat": "in_playlist",
    "ignoreerrors": True,
    "default_search": "ytsearch1",
}

metadata_only_domains = (
    "open.spotify.com",
    "spotify.link",
    "music.apple.com",
    "geo.music.apple.com",
    "www.joox.com",
    "joox.com",
    "www.shazam.com",
    "shazam.com",
)

ffmpeg_opts = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}


def has_allowed_role(ctx):
    return any(role.id in ALLOWED_ROLE_IDS for role in ctx.author.roles)


def clean_url(text):
    return text.strip().replace("*", "").replace("<", "").replace(">", "")


def get_guild_queue(guild_id):
    if guild_id not in queues:
        queues[guild_id] = []
    return queues[guild_id]


def format_time(seconds):
    seconds = int(seconds or 0)
    minutes = seconds // 60
    seconds = seconds % 60
    return f"{minutes}:{seconds:02d}"


def get_wait_time(guild_id):
    total = 0

    if current_songs.get(guild_id):
        total += current_songs[guild_id].get("duration", 0)

    for song in get_guild_queue(guild_id):
        total += song.get("duration", 0)

    return total


def is_url(text):
    return text.startswith("http://") or text.startswith("https://")


def get_domain(text):
    try:
        return urlparse(text).netloc.lower().replace("www.", "")
    except Exception:
        return ""


def is_metadata_only_link(text):
    domain = get_domain(text)
    return any(domain == item.replace("www.", "") or domain.endswith("." + item.replace("www.", "")) for item in metadata_only_domains)


def guess_search_from_url(url):
    """Fallback สำหรับลิงก์แอปเพลงที่ดึงเสียงตรงไม่ได้ เช่น Apple/JOOX/Shazam บางลิงก์"""
    parsed = urlparse(url)
    path = unquote(parsed.path)
    parts = [p for p in path.split("/") if p]

    # ตัดคำที่เป็นรหัส/id ออก เหลือ slug ชื่อเพลงหรือศิลปินถ้ามี
    useful_parts = []
    for part in parts:
        if part.lower() in {"track", "album", "playlist", "song", "artist", "th", "us"}:
            continue
        if re.fullmatch(r"[A-Za-z0-9_-]{16,}", part):
            continue
        if re.fullmatch(r"\d+", part):
            continue
        useful_parts.append(part)

    text = " ".join(useful_parts)
    text = re.sub(r"[-_]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def get_spotify_oembed_title(url):
    """ดึงชื่อจาก Spotify โดยไม่ต้องใช้ API key แล้วเอาไปค้น YouTube"""
    try:
        res = requests.get(
            "https://open.spotify.com/oembed",
            params={"url": url},
            timeout=8,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        if res.status_code != 200:
            return None

        data = res.json()
        title = data.get("title")
        if not title:
            return None

        # Spotify มักคืนค่าแบบ "Song - Artist" ใช้ค้น YouTube ได้ดี
        return title.strip()
    except Exception:
        return None


def normalize_query(query):
    query = clean_url(query)

    if not is_url(query):
        return f"ytsearch1:{query} audio", query

    domain = get_domain(query)

    # ลิงก์ Spotify ส่วนมากดึงเสียงตรงไม่ได้ ให้ดึง metadata แล้วค้น YouTube แทน
    if "spotify.com" in domain or domain == "spotify.link":
        title = get_spotify_oembed_title(query)
        if title:
            return f"ytsearch1:{title} audio", query

    # ลิงก์ metadata-only อื่น ๆ ถ้ามี slug ชื่อเพลงใน URL ให้ค้น YouTube แทน
    if is_metadata_only_link(query):
        guessed = guess_search_from_url(query)
        if guessed:
            return f"ytsearch1:{guessed} audio", query

    # ลิงก์ YouTube / SoundCloud / TikTok / Facebook / Instagram / direct file ให้ yt-dlp จัดการตรง ๆ
    return query, query


def build_song_from_entry(entry, group_id):
    if entry is None:
        return None

    video_id = entry.get("id")
    title = entry.get("title") or "ไม่ทราบชื่อเพลง"

    webpage_url = entry.get("webpage_url") or entry.get("original_url")
    raw_url = entry.get("url")

    # extract_flat ของ YouTube มักให้ id มา ให้แปลงเป็น URL เต็ม ไม่งั้นเล่นพัง
    if video_id and (not webpage_url) and (raw_url is None or not str(raw_url).startswith("http")):
        video_url = f"https://www.youtube.com/watch?v={video_id}"
    else:
        video_url = webpage_url or raw_url

    if not video_url:
        return None

    return {
        "title": title,
        "url": video_url,
        "duration": entry.get("duration", 0),
        "group_id": group_id,
    }




def normalize_match_text(text):
    text = (text or "").lower().strip()
    text = re.sub(r"[^\w\sก-๙]", " ", text, flags=re.UNICODE)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def looks_like_gibberish(text):
    """กรองข้อความมั่วแบบพื้นฐาน โดยไม่บล็อกชื่อเพลงสั้น ๆ มากเกินไป"""
    text = normalize_match_text(text)
    compact = text.replace(" ", "")

    if len(compact) < 2:
        return True

    # ตัวอักษรเดิมซ้ำยาว ๆ เช่น aaaaaaaa / 55555555
    if re.fullmatch(r"(.)\1{4,}", compact, flags=re.UNICODE):
        return True

    # ไม่มีตัวอักษรเลย มีแต่ตัวเลขหรือสัญลักษณ์
    if not re.search(r"[A-Za-zก-๙]", compact):
        return True

    # ข้อความยาวมากแต่ไม่มีเว้นวรรคและมีความหลากหลายตัวอักษรต่ำ
    if len(compact) >= 12 and " " not in text:
        unique_ratio = len(set(compact)) / max(len(compact), 1)
        if unique_ratio < 0.25:
            return True

    return False


def search_result_matches_query(query, song):
    """ytsearch มักคืนผลลัพธ์แม้พิมพ์มั่ว จึงต้องตรวจว่าชื่อผลลัพธ์ใกล้กับคำค้นจริง"""
    if is_url(query):
        return True

    q = normalize_match_text(query)
    title = normalize_match_text(song.get("title", ""))
    if not q or not title:
        return False

    q_tokens = {t for t in q.split() if len(t) >= 2}
    title_tokens = {t for t in title.split() if len(t) >= 2}
    overlap = len(q_tokens & title_tokens) / max(len(q_tokens), 1)
    similarity = SequenceMatcher(None, q, title).ratio()

    # ชื่อเพลง 1 คำ ต้องตรงอยู่ใน title; หลายคำใช้ overlap หรือความคล้ายรวม
    if len(q_tokens) <= 1:
        return q in title or similarity >= 0.55
    return overlap >= 0.34 or similarity >= 0.42


def get_song_info(query):
    search_query, group_id = normalize_query(query)

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(search_query, download=False)

    songs = []

    if info is None:
        return songs

    if "entries" in info:
        for entry in info.get("entries", []):
            song = build_song_from_entry(entry, group_id)
            if song:
                songs.append(song)
    else:
        song = build_song_from_entry(info, group_id)
        if song:
            songs.append(song)

    # ลิงก์ที่ดึงได้ถือว่าผ่าน แต่ข้อความค้นหาต้องสัมพันธ์กับชื่อผลลัพธ์
    if not is_url(clean_url(query)):
        songs = [song for song in songs if search_result_matches_query(query, song)]

    return songs


def get_audio_url(url):
    url = clean_url(url)

    opts = {
        "format": "bestaudio/best",
        "quiet": True,
        "noplaylist": True,
    }

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        return info["url"]


def get_related_song(song_title):
    search_query = f"ytsearch5:{song_title} related music"

    opts = {
        "quiet": True,
        "extract_flat": True,
        "ignoreerrors": True,
    }

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(search_query, download=False)

    if info is None or "entries" not in info:
        return None

    entries = [entry for entry in info["entries"] if entry]

    if len(entries) == 0:
        return None

    entry = random.choice(entries)

    video_id = entry.get("id")
    title = entry.get("title") or "เพลง AutoPlay"

    if video_id:
        video_url = f"https://www.youtube.com/watch?v={video_id}"
    else:
        video_url = entry.get("url") or entry.get("webpage_url")

    if not video_url:
        return None

    return {
        "title": title,
        "url": video_url,
        "duration": entry.get("duration", 0),
        "group_id": "autoplay"
    }


class MusicControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _check_role(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("❌ ใช้ปุ่มนี้ในเซิร์ฟเวอร์เท่านั้นครับ", ephemeral=True)
            return False

        if not any(role.id in ALLOWED_ROLE_IDS for role in interaction.user.roles):
            await interaction.response.send_message("❌ คุณไม่มียศที่ใช้ปุ่มนี้ได้ครับ", ephemeral=True)
            return False

        return True

    @discord.ui.button(label="พัก", emoji="⏸️", style=discord.ButtonStyle.secondary, custom_id="music_pause")
    async def pause_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return

        vc = interaction.guild.voice_client
        if vc and vc.is_playing():
            vc.pause()
            await interaction.response.send_message("⏸️ พักเพลงแล้ว", ephemeral=True)
        else:
            await interaction.response.send_message("❌ ตอนนี้ไม่มีเพลงที่กำลังเล่นอยู่", ephemeral=True)

    @discord.ui.button(label="เล่นต่อ", emoji="▶️", style=discord.ButtonStyle.success, custom_id="music_resume")
    async def resume_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return

        vc = interaction.guild.voice_client
        if vc and vc.is_paused():
            vc.resume()
            await interaction.response.send_message("▶️ เล่นต่อแล้ว", ephemeral=True)
        else:
            await interaction.response.send_message("❌ เพลงไม่ได้ถูกพักอยู่ครับ", ephemeral=True)

    @discord.ui.button(label="ข้าม", emoji="⏭️", style=discord.ButtonStyle.primary, custom_id="music_skip")
    async def skip_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return

        vc = interaction.guild.voice_client
        if vc:
            vc.stop()
            await interaction.response.send_message("⏭️ ข้ามเพลงแล้ว", ephemeral=True)
        else:
            await interaction.response.send_message("❌ บอทยังไม่ได้อยู่ในห้องเสียง", ephemeral=True)

    @discord.ui.button(label="วนเพลง", emoji="🔁", style=discord.ButtonStyle.secondary, custom_id="music_loop")
    async def loop_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return

        guild_id = interaction.guild.id
        loop_modes[guild_id] = not loop_modes.get(guild_id, False)
        state = "เปิด" if loop_modes[guild_id] else "ปิด"
        await interaction.response.send_message(f"🔁 {state} Loop แล้ว", ephemeral=True)

    @discord.ui.button(label="หยุด", emoji="⏹️", style=discord.ButtonStyle.danger, custom_id="music_stop")
    async def stop_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return

        guild_id = interaction.guild.id
        get_guild_queue(guild_id).clear()
        current_songs[guild_id] = None
        loop_modes[guild_id] = False
        autoplay_modes[guild_id] = False

        vc = interaction.guild.voice_client
        if vc:
            vc.stop()
            await vc.disconnect()

        await interaction.response.send_message("⏹️ หยุดเพลง ล้างคิว และออกจากห้องแล้ว", ephemeral=True)


class InteractionContextProxy:
    def __init__(self, interaction: discord.Interaction):
        self.interaction = interaction
        self.guild = interaction.guild
        self.author = interaction.user
        self.channel = interaction.channel

    @property
    def voice_client(self):
        return self.guild.voice_client if self.guild else None

    async def send(self, *args, **kwargs):
        # คำขอจากปุ่ม/Modal ต้องไม่ส่ง Embed หรือสถานะลงห้องสาธารณะ
        # ผลการขอเพลงจะตอบผ่าน interaction แบบ ephemeral ใน SongRequestModal เท่านั้น
        return None


async def add_music_request_from_interaction(interaction: discord.Interaction, query: str):
    """เพิ่มเพลงจาก Modal และคืนผลให้ผู้กดแบบ ephemeral เท่านั้น"""
    requester = interaction.user
    query = clean_url(query)

    if not interaction.guild or not isinstance(requester, discord.Member):
        return False, "❌ ใช้งานได้เฉพาะในเซิร์ฟเวอร์ครับ"

    if not any(role.id in ALLOWED_ROLE_IDS for role in requester.roles):
        return False, "❌ คุณไม่มียศที่สามารถขอเพลงได้ครับ"

    if not requester.voice:
        return False, "❌ เข้าห้องเสียงก่อนขอเพลงครับ"

    if not is_url(query) and looks_like_gibberish(query):
        return False, "❌ ไม่พบเพลง กรุณาใส่ชื่อเพลง + ศิลปิน หรือลิงก์เพลง"

    try:
        songs = await asyncio.to_thread(get_song_info, query)
    except Exception as exc:
        print("Music search error:", exc)
        return False, "❌ ค้นหาเพลงไม่ได้ กรุณาลองชื่อเพลง + ศิลปิน หรือลิงก์ YouTube"

    if not songs:
        return False, "❌ ไม่พบเพลงที่ตรงกับคำค้นนี้ครับ"

    guild_id = interaction.guild.id
    queue = get_guild_queue(guild_id)
    voice_channel = requester.voice.channel
    vc = interaction.guild.voice_client

    try:
        if vc is None:
            vc = await voice_channel.connect()
        elif vc.channel != voice_channel:
            await vc.move_to(voice_channel)
    except Exception as exc:
        print("Voice connect error:", exc)
        return False, "❌ บอทเข้าห้องเสียงไม่ได้ กรุณาตรวจสิทธิ์ Connect และ Speak"

    for song in songs:
        song["requester"] = requester.display_name
        song["requester_id"] = requester.id

    was_busy = vc.is_playing() or vc.is_paused()
    position = len(queue) + 1 if was_busy else 1
    queue.extend(songs)

    if not was_busy:
        ctx = InteractionContextProxy(interaction)
        await play_next(ctx, announce=False)

    first = songs[0]
    extra = f"\n➕ เพิ่มทั้งหมด {len(songs)} เพลง" if len(songs) > 1 else ""
    return True, (
        "✅ **เพิ่มเพลงเข้าคิวแล้ว**\n"
        f"🎵 **{first['title']}**\n"
        f"📌 ลำดับคิว: {position}{extra}"
    )


class SongRequestModal(discord.ui.Modal, title="ขอเพลง"):
    song_query = discord.ui.TextInput(
        label="ชื่อเพลงหรือลิงก์",
        placeholder="เช่น joji glimpse of us หรือ https://youtu.be/...",
        required=True,
        max_length=500,
    )

    async def on_submit(self, interaction: discord.Interaction):
        # รายละเอียดเพลงส่งทาง DM; สถานะการทำงานเห็นเฉพาะผู้กด
        await interaction.response.defer(ephemeral=True, thinking=True)
        success, message = await add_music_request_from_interaction(
            interaction, str(self.song_query)
        )
        sent = await send_private_message(interaction.user, content=message)
        if sent:
            status = "✅ ส่งรายละเอียดการขอเพลงไปที่ DM แล้วครับ" if success else "⚠️ ส่งรายละเอียดข้อผิดพลาดไปที่ DM แล้วครับ"
        else:
            status = "❌ ส่ง DM ไม่ได้ กรุณาเปิดรับข้อความส่วนตัวจากสมาชิกในเซิร์ฟเวอร์"
        await interaction.edit_original_response(content=status)


class MusicPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _check_role(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("❌ ใช้ปุ่มนี้ในเซิร์ฟเวอร์เท่านั้นครับ", ephemeral=True)
            return False
        if not any(role.id in ALLOWED_ROLE_IDS for role in interaction.user.roles):
            await interaction.response.send_message("❌ คุณไม่มียศที่ใช้ปุ่มนี้ได้ครับ", ephemeral=True)
            return False
        return True

    async def _send_ephemeral(self, interaction: discord.Interaction, message: str):
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    @discord.ui.button(label="เข้าห้อง", emoji="🎧", style=discord.ButtonStyle.success, custom_id="panel_join", row=0)
    async def join_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return
        if not isinstance(interaction.user, discord.Member) or not interaction.user.voice:
            await interaction.response.send_message("❌ เข้าห้องเสียงก่อนครับ", ephemeral=True)
            return
        channel = interaction.user.voice.channel
        vc = interaction.guild.voice_client
        if vc is None:
            await channel.connect()
        else:
            await vc.move_to(channel)
        await interaction.response.send_message(f"✅ เข้าห้อง {channel.name} แล้ว", ephemeral=True)

    @discord.ui.button(label="ขอเพลง", emoji="🎵", style=discord.ButtonStyle.primary, custom_id="panel_request_song", row=0)
    async def request_song_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return
        if not isinstance(interaction.user, discord.Member) or not interaction.user.voice:
            await interaction.response.send_message("❌ เข้าห้องเสียงก่อนครับ", ephemeral=True)
            return
        await interaction.response.send_modal(SongRequestModal())

    @discord.ui.button(label="พัก/เล่นต่อ", emoji="⏯️", style=discord.ButtonStyle.secondary, custom_id="panel_pause_resume", row=0)
    async def pause_resume_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return
        vc = interaction.guild.voice_client
        if not vc:
            await interaction.response.send_message("❌ บอทยังไม่ได้อยู่ในห้องเสียง", ephemeral=True)
            return
        if vc.is_playing():
            vc.pause()
            await interaction.response.send_message("⏸️ พักเพลงแล้ว", ephemeral=True)
        elif vc.is_paused():
            vc.resume()
            await interaction.response.send_message("▶️ เล่นต่อแล้ว", ephemeral=True)
        else:
            await interaction.response.send_message("❌ ตอนนี้ไม่มีเพลงที่กำลังเล่นอยู่", ephemeral=True)

    @discord.ui.button(label="ข้าม", emoji="⏭️", style=discord.ButtonStyle.secondary, custom_id="panel_skip", row=0)
    async def skip_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return
        vc = interaction.guild.voice_client
        if vc:
            vc.stop()
            await interaction.response.send_message("⏭️ ข้ามเพลงแล้ว", ephemeral=True)
        else:
            await interaction.response.send_message("❌ บอทยังไม่ได้อยู่ในห้องเสียง", ephemeral=True)

    @discord.ui.button(label="หยุด", emoji="⏹️", style=discord.ButtonStyle.danger, custom_id="panel_stop", row=0)
    async def stop_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return
        guild_id = interaction.guild.id
        get_guild_queue(guild_id).clear()
        current_songs[guild_id] = None
        loop_modes[guild_id] = False
        autoplay_modes[guild_id] = False
        vc = interaction.guild.voice_client
        if vc:
            vc.stop()
        await interaction.response.send_message("⏹️ หยุดเพลงและล้างคิวแล้ว", ephemeral=True)

    @discord.ui.button(label="วนเพลง", emoji="🔁", style=discord.ButtonStyle.secondary, custom_id="panel_loop", row=1)
    async def loop_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return
        guild_id = interaction.guild.id
        loop_modes[guild_id] = not loop_modes.get(guild_id, False)
        state = "เปิด" if loop_modes[guild_id] else "ปิด"
        await interaction.response.send_message(f"🔁 {state} Loop แล้ว", ephemeral=True)

    @discord.ui.button(label="AutoPlay", emoji="🤖", style=discord.ButtonStyle.success, custom_id="panel_autoplay", row=1)
    async def autoplay_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return
        guild_id = interaction.guild.id
        autoplay_modes[guild_id] = not autoplay_modes.get(guild_id, False)
        state = "เปิด" if autoplay_modes[guild_id] else "ปิด"
        await interaction.response.send_message(f"🤖 {state} AutoPlay แล้ว", ephemeral=True)

    @discord.ui.button(label="สุ่มคิว", emoji="🎲", style=discord.ButtonStyle.secondary, custom_id="panel_random", row=1)
    async def random_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return
        queue = get_guild_queue(interaction.guild.id)
        if not queue:
            await interaction.response.send_message("❌ ไม่มีเพลงในคิว", ephemeral=True)
            return
        random.shuffle(queue)
        await interaction.response.send_message("🎲 สุ่มคิวเพลงแล้ว", ephemeral=True)

    @discord.ui.button(label="ข้ามชุด", emoji="⏩", style=discord.ButtonStyle.secondary, custom_id="panel_skipall", row=1)
    async def skipall_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return
        guild_id = interaction.guild.id
        queue = get_guild_queue(guild_id)
        current = current_songs.get(guild_id)
        if current is None:
            await interaction.response.send_message("❌ ตอนนี้ไม่มีเพลงที่กำลังเล่นอยู่", ephemeral=True)
            return
        current_group = current.get("group_id")
        queue[:] = [song for song in queue if song.get("group_id") != current_group]
        loop_modes[guild_id] = False
        vc = interaction.guild.voice_client
        if vc:
            vc.stop()
        await interaction.response.send_message("⏩ ข้าม Playlist/ชุดเพลงปัจจุบันแล้ว", ephemeral=True)

    @discord.ui.button(label="คิวเพลง", emoji="📜", style=discord.ButtonStyle.primary, custom_id="panel_queue", row=1)
    async def queue_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        queue = get_guild_queue(interaction.guild.id)
        current = current_songs.get(interaction.guild.id)
        lines = []
        if current:
            lines.append(f"🎧 กำลังเล่น: {current.get('title', 'ไม่ทราบชื่อเพลง')}")
        for i, song in enumerate(queue[:15], start=1):
            lines.append(f"{i}. {song['title']} - {format_time(song.get('duration', 0))}")
        if len(queue) > 15:
            lines.append(f"...และอีก {len(queue) - 15} เพลง")
        if not lines:
            lines.append("ตอนนี้ยังไม่มีเพลงในคิว")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @discord.ui.button(label="เพลงปัจจุบัน", emoji="💿", style=discord.ButtonStyle.secondary, custom_id="panel_nowplaying", row=2)
    async def nowplaying_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        current = current_songs.get(interaction.guild.id)
        if not current:
            await interaction.response.send_message("📭 ตอนนี้ไม่มีเพลงที่กำลังเล่น", ephemeral=True)
            return
        loop_state = "ON" if loop_modes.get(interaction.guild.id, False) else "OFF"
        autoplay_state = "ON" if autoplay_modes.get(interaction.guild.id, False) else "OFF"
        await interaction.response.send_message(
            f"💿 **{current.get('title', 'ไม่ทราบชื่อเพลง')}**\n"
            f"⏱️ {format_time(current.get('duration', 0))}\n"
            f"🙋 {current.get('requester', 'ไม่ทราบคนส่ง')}\n"
            f"🔁 Loop: {loop_state} | 🤖 AutoPlay: {autoplay_state}",
            ephemeral=True,
        )

    @discord.ui.button(label="ล้างคิว", emoji="🧹", style=discord.ButtonStyle.danger, custom_id="panel_clearqueue", row=2)
    async def clearqueue_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return
        get_guild_queue(interaction.guild.id).clear()
        await interaction.response.send_message("🧹 ล้างคิวเพลงแล้ว แต่เพลงปัจจุบันยังเล่นต่อ", ephemeral=True)

    @discord.ui.button(label="ออกห้อง", emoji="🚪", style=discord.ButtonStyle.danger, custom_id="panel_leave", row=2)
    async def leave_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_role(interaction):
            return
        guild_id = interaction.guild.id
        get_guild_queue(guild_id).clear()
        current_songs[guild_id] = None
        loop_modes[guild_id] = False
        autoplay_modes[guild_id] = False
        vc = interaction.guild.voice_client
        if vc:
            vc.stop()
            await vc.disconnect()
        await interaction.response.send_message("🚪 ออกจากห้องและล้างคิวแล้ว", ephemeral=True)

    @discord.ui.button(label="วิธีใช้", emoji="❔", style=discord.ButtonStyle.secondary, custom_id="panel_help", row=2)
    async def help_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        text = (
            "🎛️ **แผงควบคุมเพลง**\n"
            "🎧 เข้าห้อง = ให้บอทเข้าห้องเสียงคุณ\n"
            "🎵 ขอเพลง = เปิดกล่องให้ใส่ชื่อเพลง/ลิงก์\n"
            "⏯️ พัก/เล่นต่อ, ⏭️ ข้าม, ⏹️ หยุด\n"
            "🔁 วนเพลง, 🤖 AutoPlay, 🎲 สุ่มคิว\n"
            "📜 คิวเพลง, 💿 เพลงปัจจุบัน, 🧹 ล้างคิว"
        )
        await interaction.response.send_message(text, ephemeral=True)


async def send_private_message(user, content=None, embed=None):
    """ส่งข้อความส่วนตัวให้ผู้ขอเพลงเท่านั้น"""
    try:
        await user.send(content=content, embed=embed)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def add_music_request(ctx, query: str, requester=None, silent_search=False):
    """คำสั่ง !play: ลบข้อความคำสั่งและส่งผลทาง DM เท่านั้น"""
    requester = requester or ctx.author
    query = clean_url(query)

    if not is_url(query) and looks_like_gibberish(query):
        await send_private_message(
            requester,
            "❌ ไม่พบเพลงจากข้อความนี้ครับ กรุณาพิมพ์ชื่อเพลง + ศิลปิน หรือส่งลิงก์เพลง",
        )
        return False

    if not has_allowed_role(ctx):
        await send_private_message(requester, "❌ คุณไม่มียศที่สามารถเปิดเพลงได้ครับ")
        return False

    if not requester.voice:
        await send_private_message(requester, "❌ เข้าห้องเสียงก่อนนะครับ")
        return False

    guild_id = ctx.guild.id
    queue = get_guild_queue(guild_id)
    voice_channel = requester.voice.channel

    try:
        if ctx.voice_client is None:
            await voice_channel.connect()
        elif ctx.voice_client.channel != voice_channel:
            await ctx.voice_client.move_to(voice_channel)
    except Exception as exc:
        print("Voice connect error:", exc)
        await send_private_message(requester, "❌ บอทเข้าห้องเสียงไม่ได้ กรุณาตรวจสิทธิ์ Connect และ Speak")
        return False

    if not silent_search:
        await send_private_message(requester, "🔎 กำลังค้นหาเพลง...")

    try:
        songs = await asyncio.to_thread(get_song_info, query)
    except Exception as exc:
        print("Music search error:", exc)
        await send_private_message(
            requester,
            "❌ โหลดเพลงไม่ได้ครับ ลองพิมพ์ชื่อเพลง + ศิลปิน หรือลิงก์ YouTube",
        )
        return False

    if not songs:
        await send_private_message(
            requester,
            "❌ ไม่พบเพลงที่ตรงกับข้อความนี้ครับ กรุณาพิมพ์ชื่อเพลง + ศิลปิน หรือส่งลิงก์เพลง",
        )
        return False

    for song in songs:
        song["requester"] = requester.display_name
        song["requester_id"] = requester.id

    vc = ctx.voice_client
    was_busy = vc.is_playing() or vc.is_paused()
    position = len(queue) + 1 if was_busy else 1
    queue.extend(songs)

    first = songs[0]
    embed = discord.Embed(
        title="✅ เพิ่มเพลงเข้าคิวแล้ว",
        description=f"**{first['title']}**",
        color=0x57F287,
    )
    embed.add_field(name="📌 ลำดับคิว", value=str(position), inline=True)
    embed.add_field(name="⏱️ ความยาว", value=format_time(first.get("duration", 0)), inline=True)
    if len(songs) > 1:
        embed.add_field(name="➕ จำนวนเพลง", value=str(len(songs)), inline=True)
    embed.set_footer(text=f"ขอโดย {requester.display_name}")
    await send_private_message(requester, embed=embed)

    if not was_busy:
        await play_next(ctx, announce=False)

    return True


async def play_next(ctx, announce=False):
    guild_id = ctx.guild.id
    lock = playback_locks.setdefault(guild_id, asyncio.Lock())

    async with lock:
        queue = get_guild_queue(guild_id)
        vc = ctx.voice_client

        if vc is None or not vc.is_connected():
            return

        # ป้องกัน play_next ถูกเรียกซ้อนจากคำสั่งและ callback พร้อมกัน
        if vc.is_playing() or vc.is_paused():
            return

        while True:
            if loop_modes.get(guild_id, False) and current_songs.get(guild_id):
                song = current_songs[guild_id]
            else:
                if len(queue) == 0:
                    if autoplay_modes.get(guild_id, False):
                        current = current_songs.get(guild_id)
                        if current:
                            new_song = await asyncio.to_thread(get_related_song, current["title"])
                            if new_song:
                                queue.append(new_song)

                    if len(queue) == 0:
                        current_songs[guild_id] = None
                        return

                song = queue.pop(0)
                current_songs[guild_id] = song

            try:
                audio_url = await asyncio.to_thread(get_audio_url, song["url"])
                source = discord.FFmpegPCMAudio(audio_url, **ffmpeg_opts)
                break
            except Exception as exc:
                print("Audio extraction error:", exc)
                # ข้ามเพลงเสียโดยไม่เรียก play_next ซ้อนภายใน lock
                loop_modes[guild_id] = False
                if len(queue) == 0:
                    current_songs[guild_id] = None
                    return

        def after_play(error):
            if error:
                print("Player error:", error)
            bot.loop.call_soon_threadsafe(
                lambda: asyncio.create_task(play_next(ctx, announce=announce))
            )

        # ตรวจอีกครั้งก่อนเริ่ม เพื่อกัน race condition ช่วงดึง URL
        if vc.is_playing() or vc.is_paused():
            queue.insert(0, song)
            return

        try:
            vc.play(source, after=after_play)
        except discord.ClientException as exc:
            # ถ้ามีเสียงเริ่มเล่นจากอีก task ไปแล้ว ให้คืนเพลงเข้าหน้าคิว
            if "Already playing audio" in str(exc):
                queue.insert(0, song)
                return
            raise

    if announce:
        embed = discord.Embed(
            title="🎵 กำลังเล่นเพลง",
            description=f"**{song['title']}**",
            color=0x5865F2
        )
        embed.add_field(
            name="⏱️ ความยาวเพลง",
            value=format_time(song["duration"]),
            inline=True
        )
        requester_name = song.get("requester") or ctx.author.name
        embed.add_field(name="🙋 คนส่งเพลง", value=requester_name, inline=True)
        embed.set_footer(text=f"เปิดโดย {requester_name}")
        await send_private_message(ctx.author, embed=embed)


@bot.event
async def on_ready():
    bot.add_view(MusicControlView())
    bot.add_view(MusicPanelView())
    if not getattr(bot, "slash_commands_synced", False):
        try:
            await bot.tree.sync()
            bot.slash_commands_synced = True
            print("Slash commands synced")
        except Exception as exc:
            print("Slash command sync error:", exc)
    print(f"Logged in as {bot.user}")


@bot.event
async def on_message(message):
    if message.author.bot or message.guild is None:
        return

    is_request_channel = (
        MUSIC_REQUEST_CHANNEL_ID
        and message.channel.id == MUSIC_REQUEST_CHANNEL_ID
    )

    # สำคัญ: ต้องประมวลผลคำสั่งก่อนลบ ไม่เช่นนั้น !panel จะถูกลบแต่ไม่ทำงาน
    if message.content.startswith(bot.command_prefix):
        ctx = await bot.get_context(message)

        if ctx.valid:
            await bot.process_commands(message)

            try:
                await message.delete()
            except discord.Forbidden:
                await message.channel.send(
                    "⚠️ บอทไม่มีสิทธิ์ลบข้อความ กรุณาเปิด Manage Messages",
                    delete_after=8,
                )
            except discord.HTTPException:
                pass
            return

    # ห้องขอเพลง: ข้อความทั่วไปทั้งหมดถูกลบ เหลือเฉพาะแผงปุ่มของบอท
    if is_request_channel:
        try:
            await message.delete()
        except discord.Forbidden:
            await message.channel.send(
                "⚠️ บอทไม่มีสิทธิ์ลบข้อความ กรุณาเปิด Manage Messages",
                delete_after=8,
            )
        except discord.HTTPException:
            pass
        return

    await bot.process_commands(message)


@bot.command()
async def play(ctx, *, query: str):
    await add_music_request(ctx, query, requester=ctx.author, silent_search=False)


@bot.command()
async def autoplay(ctx, mode=None):
    if not has_allowed_role(ctx):
        await send_private_message(ctx.author, "❌ คุณไม่มียศที่ใช้คำสั่งนี้ได้ครับ")
        return

    guild_id = ctx.guild.id

    if mode is None:
        state = autoplay_modes.get(guild_id, False)
        await send_private_message(ctx.author, f"🎵 AutoPlay ตอนนี้: {'ON' if state else 'OFF'}")
        return

    if mode.lower() == "on":
        autoplay_modes[guild_id] = True
        await send_private_message(ctx.author, "✅ เปิด AutoPlay แล้ว เพลงจะเล่นต่อเองเมื่อคิวหมด")

    elif mode.lower() == "off":
        autoplay_modes[guild_id] = False
        await send_private_message(ctx.author, "❌ ปิด AutoPlay แล้ว")

    else:
        await send_private_message(ctx.author, "ใช้คำสั่ง `!autoplay on` หรือ `!autoplay off`")


@bot.command()
async def queue(ctx):
    queue = get_guild_queue(ctx.guild.id)

    if len(queue) == 0:
        await send_private_message(ctx.author, "📭 ตอนนี้ไม่มีเพลงในคิว")
        return

    text = ""

    for i, song in enumerate(queue, start=1):
        text += f"{i}. {song['title']} - {format_time(song['duration'])}\n"

        if i >= 15:
            text += "\nแสดงแค่ 15 เพลงแรก"
            break

    embed = discord.Embed(
        title="📜 คิวเพลง",
        description=text,
        color=0x5865F2
    )

    await send_private_message(ctx.author, embed=embed)


@bot.command()
async def pause(ctx):
    if not has_allowed_role(ctx):
        await send_private_message(ctx.author, "❌ คุณไม่มียศที่ใช้คำสั่งนี้ได้ครับ")
        return

    if ctx.voice_client and ctx.voice_client.is_playing():
        ctx.voice_client.pause()
        await send_private_message(ctx.author, "⏸️ พักเพลงแล้ว")
    else:
        await send_private_message(ctx.author, "❌ ตอนนี้ไม่มีเพลงที่กำลังเล่นอยู่")


@bot.command()
async def resume(ctx):
    if not has_allowed_role(ctx):
        await send_private_message(ctx.author, "❌ คุณไม่มียศที่ใช้คำสั่งนี้ได้ครับ")
        return

    if ctx.voice_client and ctx.voice_client.is_paused():
        ctx.voice_client.resume()
        await send_private_message(ctx.author, "▶️ เล่นต่อแล้ว")
    else:
        await send_private_message(ctx.author, "❌ เพลงไม่ได้ถูกพักอยู่ครับ")


@bot.command()
async def loop(ctx):
    if not has_allowed_role(ctx):
        await send_private_message(ctx.author, "❌ คุณไม่มียศที่ใช้คำสั่งนี้ได้ครับ")
        return

    guild_id = ctx.guild.id
    loop_modes[guild_id] = not loop_modes.get(guild_id, False)

    if loop_modes[guild_id]:
        await send_private_message(ctx.author, "🔁 เปิด Loop เพลงปัจจุบันแล้ว")
    else:
        await send_private_message(ctx.author, "⏹️ ปิด Loop แล้ว")


@bot.command()
async def skip(ctx, amount: int = 1):
    if not has_allowed_role(ctx):
        await send_private_message(ctx.author, "❌ คุณไม่มียศที่ใช้คำสั่งนี้ได้ครับ")
        return

    queue = get_guild_queue(ctx.guild.id)
    amount = max(1, amount)

    for _ in range(min(amount - 1, len(queue))):
        queue.pop(0)

    if ctx.voice_client:
        ctx.voice_client.stop()

    await send_private_message(ctx.author, f"⏭️ ข้าม {amount} เพลง")


@bot.command()
async def skipall(ctx):
    if not has_allowed_role(ctx):
        await send_private_message(ctx.author, "❌ คุณไม่มียศที่ใช้คำสั่งนี้ได้ครับ")
        return

    guild_id = ctx.guild.id
    queue = get_guild_queue(guild_id)
    current = current_songs.get(guild_id)

    if current is None:
        await send_private_message(ctx.author, "❌ ตอนนี้ไม่มีเพลงที่กำลังเล่นอยู่")
        return

    current_group = current.get("group_id")

    queue[:] = [
        song for song in queue
        if song.get("group_id") != current_group
    ]

    loop_modes[guild_id] = False

    if ctx.voice_client:
        ctx.voice_client.stop()

    await send_private_message(ctx.author, "⏭️ ข้าม Playlist/ชุดเพลงปัจจุบันแล้ว")


@bot.command(name="random")
async def randomsong(ctx):
    if not has_allowed_role(ctx):
        await send_private_message(ctx.author, "❌ คุณไม่มียศที่ใช้คำสั่งนี้ได้ครับ")
        return

    guild_id = ctx.guild.id
    queue = get_guild_queue(guild_id)

    if len(queue) == 0:
        await send_private_message(ctx.author, "❌ ไม่มีเพลงในคิว")
        return

    random.shuffle(queue)

    if ctx.voice_client:
        ctx.voice_client.stop()

    await send_private_message(ctx.author, "🎲 สุ่มเพลงในคิวแล้ว")


@bot.command()
async def stop(ctx):
    if not has_allowed_role(ctx):
        await send_private_message(ctx.author, "❌ คุณไม่มียศที่ใช้คำสั่งนี้ได้ครับ")
        return

    guild_id = ctx.guild.id

    get_guild_queue(guild_id).clear()
    current_songs[guild_id] = None
    loop_modes[guild_id] = False
    autoplay_modes[guild_id] = False

    if ctx.voice_client:
        ctx.voice_client.stop()
        await ctx.voice_client.disconnect()
        await send_private_message(ctx.author, "⏹️ หยุดเพลง ล้างคิว และออกจากห้องแล้ว")
    else:
        await send_private_message(ctx.author, "❌ บอทยังไม่ได้อยู่ในห้องเสียง")


@bot.command(name="panel")
async def panel(ctx):
    if not has_allowed_role(ctx):
        await send_private_message(ctx.author, "❌ คุณไม่มียศที่ใช้คำสั่งนี้ได้ครับ")
        return

    embed = discord.Embed(
        title="🎛️ Sunny Music Control Panel",
        description=(
            "แผงวงจรควบคุมเพลงแบบปุ่มกดครบชุด\n"
            "คนใช้สามารถกดขอเพลง/เข้าห้อง/ข้าม/หยุด/ดูคิวได้จากแผงนี้เลย\n\n"
            "ห้องขอเพลงใช้ปุ่ม 🎵 ขอเพลง เท่านั้น ข้อความที่สมาชิกพิมพ์จะถูกลบอัตโนมัติ"
        ),
        color=0xFFAA00
    )
    embed.add_field(name="🎧 เข้าห้อง", value="ให้บอทเข้าห้องเสียงของคุณ", inline=True)
    embed.add_field(name="🎵 ขอเพลง", value="กดแล้วใส่ชื่อเพลง/ลิงก์ในกล่อง", inline=True)
    embed.add_field(name="⏯️ ควบคุม", value="พัก/เล่นต่อ/ข้าม/หยุด", inline=True)
    embed.add_field(name="🔁 ระบบเล่น", value="Loop / AutoPlay / Random / Skip Playlist", inline=True)
    embed.add_field(name="📜 สถานะ", value="ดูคิวและเพลงปัจจุบัน", inline=True)
    embed.add_field(name="🧹 จัดการ", value="ล้างคิวหรือออกจากห้อง", inline=True)
    embed.set_footer(text="Sunny Play Music")

    await ctx.send(embed=embed, view=MusicPanelView())


@bot.command()
async def help(ctx):
    embed = discord.Embed(
        title="🎵 Sunny Play Music",
        description="บอทเพลงรองรับ YouTube / SoundCloud / TikTok / IG / Facebook และ fallback จาก Spotify/Apple/JOOX ไปค้น YouTube",
        color=0x5865F2
    )

    embed.add_field(
        name="▶️ !play <ชื่อเพลง / ศิลปิน / ลิงก์เพลง>",
        value="ผลการขอเพลงจะส่งทาง DM ให้ผู้ขอเท่านั้น และไม่มีปุ่มใต้เพลง",
        inline=False
    )

    embed.add_field(name="💬 ห้องขอเพลง", value="ตั้ง MUSIC_REQUEST_CHANNEL_ID แล้วใช้ปุ่ม 🎵 ขอเพลง เท่านั้น ข้อความอื่นในห้องจะถูกลบ", inline=False)
    embed.add_field(name="🎛️ !panel", value="ส่งแผงปุ่มควบคุมเพลงแบบในรูป", inline=False)
    embed.add_field(name="🎛️ ปุ่มควบคุม", value="พัก / เล่นต่อ / ข้าม / วนเพลง / หยุด", inline=False)
    embed.add_field(name="🎵 !autoplay on", value="เปิดเล่นเพลงต่ออัตโนมัติเมื่อคิวหมด", inline=False)
    embed.add_field(name="🎵 !autoplay off", value="ปิด AutoPlay", inline=False)
    embed.add_field(name="📜 !queue", value="ดูคิวเพลง", inline=False)
    embed.add_field(name="⏸️ !pause", value="พักเพลง", inline=False)
    embed.add_field(name="▶️ !resume", value="เล่นต่อ", inline=False)
    embed.add_field(name="🔁 !loop", value="เปิด/ปิดวนเพลงปัจจุบัน", inline=False)
    embed.add_field(name="⏭️ !skip / !skip <จำนวน>", value="ข้ามเพลง", inline=False)
    embed.add_field(name="⏭️ !skipall", value="ข้าม Playlist/ชุดเพลงปัจจุบัน", inline=False)
    embed.add_field(name="🎲 !random", value="สุ่มเพลงในคิวและเล่นทันที", inline=False)
    embed.add_field(name="⏹️ !stop", value="หยุดเพลง ล้างคิว และออกจากห้องเสียง", inline=False)

    await send_private_message(ctx.author, embed=embed)



# Slash commands ตอบแบบ Ephemeral; DM ใช้เฉพาะรายละเอียดเพลง

def _slash_allowed(interaction: discord.Interaction):
    return interaction.guild and isinstance(interaction.user, discord.Member) and any(role.id in ALLOWED_ROLE_IDS for role in interaction.user.roles)

async def _slash_check(interaction: discord.Interaction):
    if not _slash_allowed(interaction):
        await interaction.response.send_message("❌ คุณไม่มียศที่ใช้คำสั่งนี้ได้ครับ", ephemeral=True)
        return False
    return True

@bot.tree.command(name="play", description="ขอเพลงและรับรายละเอียดทาง DM")
@app_commands.describe(query="ชื่อเพลง ศิลปิน หรือลิงก์")
async def slash_play(interaction: discord.Interaction, query: str):
    if not await _slash_check(interaction): return
    await interaction.response.defer(ephemeral=True, thinking=True)
    success, message = await add_music_request_from_interaction(interaction, query)
    sent = await send_private_message(interaction.user, content=message)
    status = ("✅ ส่งรายละเอียดการขอเพลงไปที่ DM แล้วครับ" if success else "⚠️ ส่งรายละเอียดข้อผิดพลาดไปที่ DM แล้วครับ") if sent else "❌ ส่ง DM ไม่ได้ กรุณาเปิดรับข้อความส่วนตัว"
    await interaction.edit_original_response(content=status)

@bot.tree.command(name="pause", description="พักเพลง")
async def slash_pause(interaction: discord.Interaction):
    if not await _slash_check(interaction): return
    vc=interaction.guild.voice_client
    if vc and vc.is_playing(): vc.pause(); msg="⏸️ พักเพลงแล้ว"
    else: msg="❌ ตอนนี้ไม่มีเพลงที่กำลังเล่นอยู่"
    await interaction.response.send_message(msg, ephemeral=True)

@bot.tree.command(name="resume", description="เล่นเพลงต่อ")
async def slash_resume(interaction: discord.Interaction):
    if not await _slash_check(interaction): return
    vc=interaction.guild.voice_client
    if vc and vc.is_paused(): vc.resume(); msg="▶️ เล่นต่อแล้ว"
    else: msg="❌ เพลงไม่ได้ถูกพักอยู่ครับ"
    await interaction.response.send_message(msg, ephemeral=True)

@bot.tree.command(name="skip", description="ข้ามเพลง")
@app_commands.describe(amount="จำนวนเพลง")
async def slash_skip(interaction: discord.Interaction, amount: app_commands.Range[int,1,50]=1):
    if not await _slash_check(interaction): return
    q=get_guild_queue(interaction.guild.id)
    for _ in range(min(amount-1,len(q))): q.pop(0)
    vc=interaction.guild.voice_client
    if vc: vc.stop(); msg=f"⏭️ ข้าม {amount} เพลงแล้ว"
    else: msg="❌ บอทยังไม่ได้อยู่ในห้องเสียง"
    await interaction.response.send_message(msg, ephemeral=True)

@bot.tree.command(name="stop", description="หยุดเพลง ล้างคิว และออกจากห้อง")
async def slash_stop(interaction: discord.Interaction):
    if not await _slash_check(interaction): return
    gid=interaction.guild.id
    get_guild_queue(gid).clear(); current_songs[gid]=None; loop_modes[gid]=False; autoplay_modes[gid]=False
    vc=interaction.guild.voice_client
    if vc: vc.stop(); await vc.disconnect(); msg="⏹️ หยุดเพลง ล้างคิว และออกจากห้องแล้ว"
    else: msg="❌ บอทยังไม่ได้อยู่ในห้องเสียง"
    await interaction.response.send_message(msg, ephemeral=True)

@bot.tree.command(name="loop", description="เปิดหรือปิด Loop")
async def slash_loop(interaction: discord.Interaction):
    if not await _slash_check(interaction): return
    gid=interaction.guild.id; loop_modes[gid]=not loop_modes.get(gid,False)
    await interaction.response.send_message(f"🔁 {'เปิด' if loop_modes[gid] else 'ปิด'} Loop แล้ว", ephemeral=True)

@bot.tree.command(name="autoplay", description="ตั้งค่า AutoPlay")
@app_commands.choices(mode=[app_commands.Choice(name="เปิด",value="on"),app_commands.Choice(name="ปิด",value="off"),app_commands.Choice(name="ดูสถานะ",value="status")])
async def slash_autoplay(interaction: discord.Interaction, mode: app_commands.Choice[str]):
    if not await _slash_check(interaction): return
    gid=interaction.guild.id
    if mode.value=="on": autoplay_modes[gid]=True; msg="🤖 เปิด AutoPlay แล้ว"
    elif mode.value=="off": autoplay_modes[gid]=False; msg="🤖 ปิด AutoPlay แล้ว"
    else: msg=f"🤖 AutoPlay ตอนนี้: {'ON' if autoplay_modes.get(gid,False) else 'OFF'}"
    await interaction.response.send_message(msg, ephemeral=True)

@bot.tree.command(name="queue", description="ดูคิวเพลง")
async def slash_queue(interaction: discord.Interaction):
    q=get_guild_queue(interaction.guild.id); current=current_songs.get(interaction.guild.id); lines=[]
    if current: lines.append(f"🎧 กำลังเล่น: {current.get('title','ไม่ทราบชื่อเพลง')}")
    for i,song in enumerate(q[:15],1): lines.append(f"{i}. {song['title']} - {format_time(song.get('duration',0))}")
    if len(q)>15: lines.append(f"...และอีก {len(q)-15} เพลง")
    if not lines: lines.append("📭 ตอนนี้ยังไม่มีเพลงในคิว")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)

@bot.tree.command(name="nowplaying", description="ดูเพลงปัจจุบัน")
async def slash_nowplaying(interaction: discord.Interaction):
    current=current_songs.get(interaction.guild.id)
    if not current: await interaction.response.send_message("📭 ตอนนี้ไม่มีเพลงที่กำลังเล่น",ephemeral=True); return
    msg=f"💿 **{current.get('title','ไม่ทราบชื่อเพลง')}**\n⏱️ {format_time(current.get('duration',0))}\n🙋 {current.get('requester','ไม่ทราบคนส่ง')}"
    await interaction.response.send_message(msg, ephemeral=True)

@bot.tree.command(name="clearqueue", description="ล้างคิวโดยไม่หยุดเพลงปัจจุบัน")
async def slash_clearqueue(interaction: discord.Interaction):
    if not await _slash_check(interaction): return
    get_guild_queue(interaction.guild.id).clear()
    await interaction.response.send_message("🧹 ล้างคิวเพลงแล้ว แต่เพลงปัจจุบันยังเล่นต่อ",ephemeral=True)

@bot.tree.command(name="leave", description="ออกจากห้องเสียง")
async def slash_leave(interaction: discord.Interaction):
    if not await _slash_check(interaction): return
    gid=interaction.guild.id; get_guild_queue(gid).clear(); current_songs[gid]=None; loop_modes[gid]=False; autoplay_modes[gid]=False
    vc=interaction.guild.voice_client
    if vc: vc.stop(); await vc.disconnect(); msg="🚪 ออกจากห้องและล้างคิวแล้ว"
    else: msg="❌ บอทยังไม่ได้อยู่ในห้องเสียง"
    await interaction.response.send_message(msg,ephemeral=True)

@bot.tree.command(name="randomqueue", description="สุ่มคิวเพลง")
async def slash_randomqueue(interaction: discord.Interaction):
    if not await _slash_check(interaction): return
    q=get_guild_queue(interaction.guild.id)
    if q: random.shuffle(q); msg="🎲 สุ่มคิวเพลงแล้ว"
    else: msg="❌ ไม่มีเพลงในคิว"
    await interaction.response.send_message(msg,ephemeral=True)

if TOKEN is None:
    print("ไม่พบ DISCORD_TOKEN ในไฟล์ .env")
else:
    bot.run(TOKEN)
