import queue
import socket
import ssl
import threading
import time
import json
import os
import random
import math
import re
import urllib.parse
from datetime import datetime, timezone, timedelta
from flask import Flask

import storage
import zugzwang_store
from sudoku_bot import SudokuBot

try:
    import requests
except ImportError:
    requests = None

try:
    from youtubesearchpython import VideosSearch
except ImportError:
    VideosSearch = None

# ============================================================
# CONFIGURATION
# ============================================================
SERVER = os.environ.get("IRC_SERVER", "irc.hybridirc.com")
PORT = int(os.environ.get("IRC_PORT", "6697"))          # SSL port
CHANNELS = ["#ChatWithWorld", "#Games", "#CWWHelp", "#global", "#NetCafe"]   # ChiefOper + MrLogger
ALL_BOT_CHANNELS = ["#global", "#ChatWithWorld", "#NetCafe", "#Games"]       # MagicalFairy + Zugzwang
# NickServ password shared by [ChiefOper], [MrLogger], [Magical-Fairy] and Zugzwang
PA_NICKSERV_PASS = os.environ.get("PA_NICKSERV_PASS", "PAheyhey123").strip()
YT_CHANNELS = ["#Games", "#ChatWithWorld", "#global", "#NetCafe"]   # where the YouTube bot lives
YT_NICKSERV_PASS = os.environ.get("YT_NICKSERV_PASS", "heyhey123").strip()
DEFAULT_ADMIN = "Antonio"

# Optional NickServ password. This deployment runs UNREGISTERED bots, so
# leave NICKSERV_PASS unset in the environment and the IDENTIFY step is
# skipped automatically (no password is ever hardcoded here).
NICKSERV_PASS = os.environ.get("NICKSERV_PASS", "").strip()

COMMAND_COOLDOWN = 10  # seconds between .yt searches

# ---------------- MagicalFairy star game settings ----------------
# All game tuning lives here. For quick testing you can shorten these via
# environment variables (and remove them again for production).
FAIRY_GAME_CHANNELS = ["#global", "#NetCafe"]   # the star game runs here - separate star, timer and scores per channel
FAIRY_MIN_MINUTES = float(os.environ.get("FAIRY_MIN_MINUTES", "40"))   # min gap between stars
FAIRY_MAX_MINUTES = float(os.environ.get("FAIRY_MAX_MINUTES", "60"))   # max gap between stars
FAIRY_CATCH_SECONDS = float(os.environ.get("FAIRY_CATCH_SECONDS", "60"))  # catch window
FAIRY_UNCATCHABLE_CHANCE = float(os.environ.get("FAIRY_UNCATCHABLE_CHANCE", "0.10"))  # 10%
FAIRY_LEADERBOARD_SIZE = 10
FAIRY_REWARD = 1                      # stars per successful catch
FAIRY_NOTICE_COOLDOWN = 10            # seconds between "no star"/"protected star" replies (anti-spam)
FAIRY_CMD_COOLDOWN = 5                # seconds per user between !topstar / !mystars / !starstats
FAIRY_STAR = "🌟"                      # the official reward emoji

# Nicks allowed to use the admin commands of MrLogger (!alluser) and MagicalFairy
# (!stargame, !fminmin, !fmaxmin, !fcsec). Matched by nickname, case-insensitive.
ADMIN_NICKS = {"antonio", "starboy", "sasha", "juggu", "antoniox"}

# Line ChiefOper sends as a NOTICE to users who join #ChatWithWorld, #Games and #global
WEB_CLIENT_MSG = ("Visit https://worldofantonio.vercel.app and try out our web-based IRC client"
                  "—connect, chat, and experience IRC right from your browser!")
WEB_CLIENT_CHANNELS = ("#chatwithworld", "#games", "#global")

# ============================================================
# SHARED HELPERS
# ============================================================
PINK, RED, BLUE, GREEN, YELLOW = "13", "04", "12", "09", "08"   # mIRC colour numbers
IST = timezone(timedelta(hours=5, minutes=30))                    # Indian Standard Time


def fx(text, color=None, bold=False):
    """mIRC formatting: optional colour and/or bold around text."""
    out = text
    if color:
        out = f"\x03{color}{out}\x03"
    if bold:
        out = f"\x02{out}\x02"
    return out


def norm_cmd(message):
    """Let '.' work like '!' for bot commands: '.seen bob' -> '!seen bob'."""
    if len(message) > 1 and message[0] == "." and message[1] not in ". \t":
        return "!" + message[1:]
    return message


def format_ago(seconds):
    """14h 41m 23s  /  3d 2h 5m  /  2w 3d 4h  /  1mo 2w 3d  (three units, largest first)."""
    remaining = max(0, int(seconds))
    values = []
    for name, size in (("mo", 30 * 86400), ("w", 7 * 86400), ("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        values.append((name, remaining // size))
        remaining %= size
    start = next((i for i, (_, v) in enumerate(values) if v), len(values) - 1)
    return " ".join(f"{v}{n}" for n, v in values[start:start + 3])


def format_ist(dt_utc):
    """Indian time, 12-hour clock, with weekday and month name: Fri, 04 Dec 2026 10:25:06 PM IST"""
    local = dt_utc.astimezone(IST)
    hour12 = local.hour % 12 or 12
    ampm = "AM" if local.hour < 12 else "PM"
    return f"{local:%a, %d %b %Y} {hour12}:{local:%M:%S} {ampm} IST"


# ============================================================
# WEB SERVER (for Render health checks / keep-alive)
# ============================================================
app = Flask(__name__)


@app.route('/')
def health_check():
    return "Bots are active and running 24/7.", 200


def run_http_server():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)


# ============================================================
# BASE IRC BOT ENGINE
# ------------------------------------------------------------
# Hardened connection behaviour shared by all bots:
#   - SSL/TLS socket with SNI (ssl.create_default_context)
#   - IRCv3 CAP LS 302 negotiation, closed with CAP END
#   - NICK / USER registration
#   - MODE <nick> +B sent right after numeric 001 (declares bot status)
#   - Optional NickServ IDENTIFY (only if NICKSERV_PASS is actually set)
#   - Correct PING/PONG handling (payload preserved exactly)
#   - 300s socket timeout to detect dead/silent connections
#   - Auto-reconnect loop with exponential backoff (resets after a
#     successful registration so a long-lived bot never gets stuck on a
#     huge delay after one bad connection)
# ============================================================
class IRCBot:
    """
    One IRC connection. Everything the bot says goes into an outgoing queue that only the
    connection thread writes to the socket, paced a little between lines. That keeps the
    TLS stream single-writer (animation, timer and game threads never touch the socket) and
    stops long answers or effects from tripping the server's flood limit.
    """
    JOIN_GRACE_SECONDS = 6      # ignore chat lines this long after joining a channel (history replay)
    STALE_SECONDS = 5           # a tagged line older than the connection by this much is a replay

    def __init__(self, nickname, realname, channels=None, send_delay=0.3):
        self.nickname = nickname
        self.realname = realname
        self.admin = DEFAULT_ADMIN
        self.channels = channels if channels is not None else list(CHANNELS)
        self.send_delay = send_delay  # minimum gap between two lines we send (at least 0.5s is used)
        self.only_admin_mode = False
        self.functional_mode = True
        self.animations_enabled = True
        self.running = False
        self.irc = None
        self._registered = False
        self._cap_ended = False
        self.nickserv_pass = NICKSERV_PASS   # a bot can override this with its own password
        self._outbox = queue.Queue(maxsize=600)
        self._next_send_at = 0.0
        self._generation = 0
        self._connected_at = 0.0
        self._clock_skew = 0.0
        self._join_grace = {}
        self._server_caps = set()

    # ---------------- low level I/O ----------------
    def _send_now(self, msg):
        """Write one line immediately. Only the connection thread calls this."""
        if self.irc is None:
            return
        try:
            self.irc.sendall((msg + "\r\n").encode("utf-8", errors="replace"))
            print(f"[{self.nickname}] >>> {re.sub(r'(IDENTIFY )\S+', r'\1********', msg)}")
        except Exception as e:
            print(f"[{self.nickname}] Send error: {e}")
            self.running = False

    def send(self, msg):
        """Queue a line to be sent (safe to call from any thread)."""
        if self.irc is None or not self.running:
            return
        try:
            self._outbox.put_nowait(msg)
        except queue.Full:
            print(f"[{self.nickname}] Outgoing queue full - dropped: {msg[:60]}")

    def privmsg(self, target, msg):
        if not msg:
            return
        self.send(f"PRIVMSG {target} :{msg}")

    def _flush_outbox(self):
        """Send at most one queued line, no faster than one per send_delay."""
        now = time.monotonic()
        if now < self._next_send_at:
            return
        try:
            msg = self._outbox.get_nowait()
        except queue.Empty:
            return
        self._send_now(msg)
        self._next_send_at = time.monotonic() + max(self.send_delay or 0, 0.5)

    def _clear_outbox(self):
        while True:
            try:
                self._outbox.get_nowait()
            except queue.Empty:
                return

    def is_admin(self, prefix):
        nick = prefix.split('!')[0].lstrip(':')
        return nick.lower() == self.admin.lower()

    # ---------------- connection lifecycle ----------------
    def _create_socket(self):
        raw_socket = socket.create_connection((SERVER, PORT), timeout=30)
        if os.environ.get("IRC_SSL", "1") == "0":      # plain connection (used for local testing)
            return raw_socket
        context = ssl.create_default_context()
        # Some IRC networks (hybridirc included) drop connections abruptly
        # instead of sending a proper TLS close_notify. Without this option,
        # OpenSSL 3.x/Python 3.11+ raises SSLEOFError ("TLS connection was
        # non-properly terminated") for what is really just a normal
        # disconnect. This makes recv() return b"" instead, which the loop
        # below already treats as a clean disconnect -> triggers reconnect.
        if hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
            context.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
        wrapped = context.wrap_socket(raw_socket, server_hostname=SERVER)
        return wrapped

    def idle_prevention(self, generation):
        while self.running and self._generation == generation:
            for _ in range(180):                     # sleep in small steps so old threads exit quickly
                if not self.running or self._generation != generation:
                    return
                time.sleep(1)
            self.send(f"PING :{SERVER}")

    @staticmethod
    def _split_tags(line):
        """IRCv3 message tags: '@time=...;x=y :nick PRIVMSG ...' -> ({'time': ...}, ':nick PRIVMSG ...')."""
        if not line.startswith("@"):
            return {}, line
        tag_part, _, rest = line.partition(" ")
        tags = {}
        for item in tag_part[1:].split(";"):
            key, _, value = item.partition("=")
            tags[key] = value
        return tags, rest

    @staticmethod
    def _tag_time(tags):
        value = tags.get("time")
        if not value:
            return None
        try:
            return datetime.strptime(value.replace("Z", "")[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            return None

    def _is_replay(self, parts, tags):
        """
        True for chat lines that are history the server plays back after we (re)join,
        so a reconnect never runs old commands again.
        """
        if len(parts) < 2 or parts[1] not in ("PRIVMSG", "NOTICE", "JOIN", "PART", "QUIT", "NICK", "KICK"):
            return False
        sent_at = self._tag_time(tags)
        if sent_at is not None and sent_at - self._clock_skew < self._connected_at - self.STALE_SECONDS:
            return True
        if parts[1] in ("PRIVMSG", "NOTICE") and len(parts) > 2:
            until = self._join_grace.get(parts[2].lower())
            if until is not None and time.monotonic() < until:
                return True
        return False

    def connect_once(self):
        print(f"[{self.nickname}] Connecting to {SERVER}:{PORT} (SSL)...")
        self.running = True
        self._registered = False
        self._cap_ended = False
        self._server_caps = set()
        self._join_grace = {}
        self._clock_skew = 0.0
        self._clear_outbox()                 # nothing queued before a disconnect is sent after it
        self._next_send_at = 0.0
        self._generation += 1
        generation = self._generation
        self._connected_at = time.time()

        self.irc = self._create_socket()
        self.irc.settimeout(0.1)             # short, so the loop can also send queued lines
        print(f"[{self.nickname}] TLS connection established.")

        # IRCv3 capability negotiation begins immediately upon socket creation
        self._send_now("CAP LS 302")
        self._send_now(f"NICK {self.nickname}")
        self._send_now(f"USER {self.nickname} 0 * :{self.realname}")

        threading.Thread(target=self.idle_prevention, args=(generation,), daemon=True).start()

        buffer = ""
        last_data = time.monotonic()
        while self.running:
            try:
                data = self.irc.recv(4096)
            except socket.timeout:
                data = None
            except Exception as e:
                print(f"[{self.nickname}] recv() error: {type(e).__name__}: {e}")
                break

            if data is None:
                if time.monotonic() - last_data > 300:
                    print(f"[{self.nickname}] No data in 300s - assuming dead connection.")
                    break
            elif not data:
                print(f"[{self.nickname}] Connection closed by remote host.")
                break
            else:
                last_data = time.monotonic()
                buffer += data.decode("utf-8", errors="replace")
                while "\r\n" in buffer:
                    raw_line, buffer = buffer.split("\r\n", 1)
                    if not raw_line:
                        continue
                    print(f"[{self.nickname}] <<< {raw_line}")
                    tags, line = self._split_tags(raw_line)
                    parts = line.split(' ')
                    if len(parts) > 1 and parts[1] == "001":
                        sent_at = self._tag_time(tags)
                        if sent_at is not None:
                            self._clock_skew = sent_at - time.time()     # server clock vs ours
                    self._track_join(parts)
                    self._handle_protocol_line(line)
                    if self._is_replay(parts, tags):
                        continue
                    try:
                        self.handle_message(line)
                    except Exception as err:
                        print(f"[{self.nickname}] Exception in handle_message: {err}")

            self._flush_outbox()

        self.running = False
        try:
            if self.irc:
                self.irc.close()
        except Exception:
            pass

    def _track_join(self, parts):
        """After we join a channel, ignore its chat lines for a few seconds (server history playback)."""
        if len(parts) < 3:
            return
        if parts[1] == "JOIN":
            nick = parts[0].split('!')[0].lstrip(':')
            if nick.lower() == self.nickname.lower():
                self._join_grace[parts[2].lstrip(':').lower()] = time.monotonic() + self.JOIN_GRACE_SECONDS
        elif parts[1] == "366" and len(parts) > 3:      # end of the names list
            self._join_grace[parts[3].lower()] = time.monotonic() + self.JOIN_GRACE_SECONDS

    def _handle_protocol_line(self, line):
        parts = line.split(' ')

        # PING keepalive - reply with the exact same payload
        if line.startswith("PING"):
            payload = line[5:] if len(line) > 5 else ""
            self._send_now(f"PONG {payload}")
            return

        if len(parts) < 2:
            return

        # Capability negotiation: ask for server-time (it lets us recognise replayed history), then finish.
        if parts[1] == "CAP" and not self._cap_ended:
            sub = parts[3].upper() if len(parts) > 3 else ""
            if sub == "LS":
                more = len(parts) > 4 and parts[4] == "*"
                caps_text = " ".join(parts[5:] if more else parts[4:]).lstrip(":")
                self._server_caps.update(c.split("=")[0] for c in caps_text.split())
                if not more:
                    if "server-time" in self._server_caps:
                        self._send_now("CAP REQ :server-time")
                    else:
                        self._send_now("CAP END")
                        self._cap_ended = True
            else:                                   # ACK / NAK / anything else: we are done negotiating
                self._send_now("CAP END")
                self._cap_ended = True
            return

        # Welcome numeric -> registration complete
        if parts[1] == "001" and not self._registered:
            self._registered = True
            print(f"[{self.nickname}] Registered with IRC server.")
            # Declare the client as a bot
            self._send_now(f"MODE {self.nickname} +B")
            # Optional NickServ auth - only fires if a password is configured.
            if self.nickserv_pass:
                self._send_now(f"PRIVMSG NickServ :IDENTIFY {self.nickserv_pass}")
                time.sleep(1)
            for chan in self.channels:
                self.send(f"JOIN {chan}")
            return

    def handle_message(self, line):
        """Override in subclasses."""
        pass

    def run_forever(self):
        """Auto-reconnect loop with exponential backoff."""
        backoff = 5
        max_backoff = 300
        while True:
            try:
                self.connect_once()
            except Exception as e:
                print(f"[{self.nickname}] Fatal error in connection loop: {e}")
            was_registered = self._registered
            self.running = False
            self._registered = False
            wait = 5 if was_registered else backoff
            print(f"[{self.nickname}] Disconnected. Reconnecting in {wait}s...")
            time.sleep(wait)
            backoff = 5 if was_registered else min(backoff * 2, max_backoff)


# ============================================================
# TEXT LAB - local, offline text-effect engine used by ChiefOper
# No network calls, no downloaded fonts - everything below is
# generated/mapped locally.
# ============================================================
class TextLab:

    # ---- 5x5 dot-matrix glyphs used as the base for all ASCII-art fonts ----
    _GLYPHS = {
        'A': [".###.", "#...#", "#####", "#...#", "#...#"],
        'B': ["####.", "#...#", "####.", "#...#", "####."],
        'C': [".####", "#....", "#....", "#....", ".####"],
        'D': ["####.", "#...#", "#...#", "#...#", "####."],
        'E': ["#####", "#....", "###..", "#....", "#####"],
        'F': ["#####", "#....", "###..", "#....", "#...."],
        'G': [".####", "#....", "#..##", "#...#", ".####"],
        'H': ["#...#", "#...#", "#####", "#...#", "#...#"],
        'I': ["#####", "..#..", "..#..", "..#..", "#####"],
        'J': ["..###", "...#.", "...#.", "#..#.", ".##.."],
        'K': ["#..#.", "#.#..", "##...", "#.#..", "#..#."],
        'L': ["#....", "#....", "#....", "#....", "#####"],
        'M': ["#...#", "##.##", "#.#.#", "#...#", "#...#"],
        'N': ["#...#", "##..#", "#.#.#", "#..##", "#...#"],
        'O': [".###.", "#...#", "#...#", "#...#", ".###."],
        'P': ["####.", "#...#", "####.", "#....", "#...."],
        'Q': [".###.", "#...#", "#.#.#", "#..#.", ".##.#"],
        'R': ["####.", "#...#", "####.", "#..#.", "#...#"],
        'S': [".####", "#....", ".###.", "....#", "####."],
        'T': ["#####", "..#..", "..#..", "..#..", "..#.."],
        'U': ["#...#", "#...#", "#...#", "#...#", ".###."],
        'V': ["#...#", "#...#", "#...#", ".#.#.", "..#.."],
        'W': ["#...#", "#...#", "#.#.#", "##.##", "#...#"],
        'X': ["#...#", ".#.#.", "..#..", ".#.#.", "#...#"],
        'Y': ["#...#", ".#.#.", "..#..", "..#..", "..#.."],
        'Z': ["#####", "...#.", "..#..", ".#...", "#####"],
        '0': [".###.", "#...#", "#.#.#", "#...#", ".###."],
        '1': ["..#..", ".##..", "..#..", "..#..", "#####"],
        '2': [".###.", "#...#", "...#.", "..#..", "#####"],
        '3': ["####.", "....#", "..##.", "....#", "####."],
        '4': ["#..#.", "#..#.", "#####", "...#.", "...#."],
        '5': ["#####", "#....", "####.", "....#", "####."],
        '6': [".###.", "#....", "####.", "#...#", ".###."],
        '7': ["#####", "....#", "...#.", "..#..", "..#.."],
        '8': [".###.", "#...#", ".###.", "#...#", ".###."],
        '9': [".###.", "#...#", ".####", "....#", ".###."],
        ' ': [".....", ".....", ".....", ".....", "....."],
        '!': ["..#..", "..#..", "..#..", ".....", "..#.."],
        '?': [".###.", "#...#", "..##.", ".....", "..#.."],
        '.': [".....", ".....", ".....", ".....", "..#.."],
        ',': [".....", ".....", ".....", "..#..", ".#..."],
        "'": ["..#..", "..#..", ".....", ".....", "....."],
        '-': [".....", ".....", "#####", ".....", "....."],
        ':': [".....", "..#..", ".....", "..#..", "....."],
    }
    ASCII_MAX_LEN = 10

    @classmethod
    def _glyph(cls, ch):
        return cls._GLYPHS.get(ch.upper(), cls._GLYPHS[' '])

    @classmethod
    def _clip(cls, text, limit):
        text = text.strip()
        return text[:limit] if len(text) > limit else text

    # ---- ASCII / FIGlet-style fonts (§1) ----
    ASCII_FONTS = ("block", "banner", "small", "shadow", "digital", "bubble", "slant", "gothic")

    @classmethod
    def render_ascii(cls, font, text):
        text = cls._clip(text, cls.ASCII_MAX_LEN)
        if not text:
            return []
        font = font.lower()
        if font == "block":
            return cls._ascii_fill(text, "█")
        if font == "banner":
            return cls._ascii_banner(text)
        if font == "small":
            return cls._ascii_small(text)
        if font == "shadow":
            return cls._ascii_shadow(text)
        if font == "digital":
            return cls._ascii_digital(text)
        if font == "bubble":
            return cls._ascii_fill(text, "o")
        if font == "slant":
            return cls._ascii_slant(text)
        if font == "gothic":
            return cls._ascii_fill(text, "▓")
        return None

    @classmethod
    def _ascii_fill(cls, text, fillchar):
        rows = ["", "", "", "", ""]
        for ch in text:
            g = cls._glyph(ch)
            for r in range(5):
                rows[r] += g[r].replace("#", fillchar).replace(".", " ") + " "
        return [row.rstrip() for row in rows]

    @classmethod
    def _ascii_banner(cls, text):
        rows = cls._ascii_fill(text, "█")
        width = max(len(r) for r in rows) if rows else 0
        border = "=" * (width + 4)
        out = [border]
        for r in rows:
            out.append("| " + r.ljust(width) + " |")
        out.append(border)
        return out

    @classmethod
    def _ascii_small(cls, text):
        rows = ["", "", ""]
        for ch in text:
            g = cls._glyph(ch)
            for i, r in enumerate((0, 2, 4)):
                rows[i] += g[r].replace("#", "▪").replace(".", " ") + " "
        return [row.rstrip() for row in rows]

    @classmethod
    def _ascii_shadow(cls, text):
        rows = ["", "", "", "", "", ""]
        for ch in text:
            g = cls._glyph(ch)
            width = len(g[0])
            cell = [[" "] * (width + 1) for _ in range(6)]
            for r in range(5):
                for c in range(width):
                    if g[r][c] == "#":
                        cell[r + 1][c + 1] = "░"  # shadow, offset down-right
            for r in range(5):
                for c in range(width):
                    if g[r][c] == "#":
                        cell[r][c] = "█"           # main glyph on top
            for r in range(6):
                rows[r] += "".join(cell[r]) + " "
        return [row.rstrip() for row in rows]

    @classmethod
    def _ascii_digital(cls, text):
        rows = ["", "", "", "", ""]
        for ch in text:
            g = cls._glyph(ch)
            for r in range(5):
                fill = "█" if r % 2 == 0 else "▄"
                rows[r] += g[r].replace("#", fill).replace(".", " ") + " "
        return [row.rstrip() for row in rows]

    @classmethod
    def _ascii_slant(cls, text):
        rows = ["", "", "", "", ""]
        for ch in text:
            g = cls._glyph(ch)
            for r in range(5):
                rows[r] += g[r].replace("#", "█").replace(".", " ") + " "
        out = []
        for r in range(5):
            pad = " " * (4 - r)
            out.append(pad + rows[r])
        return out

    # ---- Unicode font converter (§2) ----
    _SMALLCAPS = {
        'a': 'ᴀ', 'b': 'ʙ', 'c': 'ᴄ', 'd': 'ᴅ', 'e': 'ᴇ', 'f': 'ꜰ', 'g': 'ɢ',
        'h': 'ʜ', 'i': 'ɪ', 'j': 'ᴊ', 'k': 'ᴋ', 'l': 'ʟ', 'm': 'ᴍ', 'n': 'ɴ',
        'o': 'ᴏ', 'p': 'ᴘ', 'q': 'ǫ', 'r': 'ʀ', 's': 's', 't': 'ᴛ', 'u': 'ᴜ',
        'v': 'ᴠ', 'w': 'ᴡ', 'x': 'x', 'y': 'ʏ', 'z': 'ᴢ',
    }
    _UPSIDE = {
        'a': 'ɐ', 'b': 'q', 'c': 'ɔ', 'd': 'p', 'e': 'ǝ', 'f': 'ɟ', 'g': 'ƃ',
        'h': 'ɥ', 'i': 'ı', 'j': 'ɾ', 'k': 'ʞ', 'l': 'l', 'm': 'ɯ', 'n': 'u',
        'o': 'o', 'p': 'd', 'q': 'b', 'r': 'ɹ', 's': 's', 't': 'ʇ', 'u': 'n',
        'v': 'ʌ', 'w': 'ʍ', 'x': 'x', 'y': 'ʎ', 'z': 'z',
        '1': 'Ɩ', '2': 'ᄅ', '3': 'Ɛ', '4': 'ㄣ', '5': 'ϛ', '6': '9', '7': 'ㄥ',
        '8': '8', '9': '6', '0': '0', '.': '˙', ',': "'", "'": ',', '?': '¿',
        '!': '¡',
    }
    _MIRROR = {'b': 'd', 'd': 'b', 'p': 'q', 'q': 'p', 's': 'ƨ', 'S': 'Ƨ',
               'z': 'ƹ', 'Z': 'Ƹ', 'e': 'ɘ', 'E': 'Ǝ', '3': 'Ɛ', 'k': 'ʞ'}

    @staticmethod
    def _map_range(offset_upper, offset_lower, offset_digit=None, exceptions=None):
        exceptions = exceptions or {}
        mapping = {}
        for i in range(26):
            mapping[chr(ord('A') + i)] = exceptions.get(chr(ord('A') + i), chr(offset_upper + i))
            mapping[chr(ord('a') + i)] = exceptions.get(chr(ord('a') + i), chr(offset_lower + i))
        if offset_digit is not None:
            for i in range(10):
                mapping[chr(ord('0') + i)] = chr(offset_digit + i)
        return mapping

    _BOLD = None
    _ITALIC = None
    _SCRIPT = None
    _GOTHIC_MAP = None
    _MONO = None

    @classmethod
    def _init_math_fonts(cls):
        if cls._BOLD is not None:
            return
        cls._BOLD = cls._map_range(0x1D400, 0x1D41A, 0x1D7CE)
        cls._ITALIC = cls._map_range(0x1D434, 0x1D44E, exceptions={'h': 'ℎ'})
        cls._SCRIPT = cls._map_range(
            0x1D49C, 0x1D4B6,
            exceptions={'B': 'ℬ', 'E': 'ℰ', 'F': 'ℱ', 'H': 'ℋ', 'I': 'ℐ',
                        'L': 'ℒ', 'M': 'ℳ', 'R': 'ℛ',
                        'e': 'ℯ', 'g': 'ℊ', 'o': 'ℴ'})
        cls._GOTHIC_MAP = cls._map_range(
            0x1D504, 0x1D51E,
            exceptions={'C': 'ℭ', 'H': 'ℌ', 'I': 'ℑ', 'R': 'ℜ', 'Z': 'ℨ'})
        cls._MONO = cls._map_range(0x1D670, 0x1D68A, 0x1D7F6)

    _CIRCLED = {}
    for _i in range(26):
        _CIRCLED[chr(ord('A') + _i)] = chr(0x24B6 + _i)
        _CIRCLED[chr(ord('a') + _i)] = chr(0x24D0 + _i)
    _CIRCLED['0'] = '⓪'
    for _i in range(1, 10):
        _CIRCLED[str(_i)] = chr(0x2460 + _i - 1)

    _SQUARED = {}
    for _i in range(26):
        _SQUARED[chr(ord('A') + _i)] = chr(0x1F130 + _i)
        _SQUARED[chr(ord('a') + _i)] = chr(0x1F130 + _i)  # no lowercase squared set exists

    FONT_STYLES = ("smallcaps", "bubble", "circled", "squared", "wide", "monospace",
                   "gothic", "bold", "italic", "script", "upside", "mirror")
    FONT_MAX_LEN = 200

    @classmethod
    def render_font(cls, style, text):
        cls._init_math_fonts()
        text = cls._clip(text, cls.FONT_MAX_LEN)
        style = style.lower()
        if style == "smallcaps":
            return "".join(cls._SMALLCAPS.get(c.lower(), c) for c in text)
        if style in ("bubble", "circled"):
            return "".join(cls._CIRCLED.get(c, c) for c in text)
        if style == "squared":
            return "".join(cls._SQUARED.get(c, c) for c in text)
        if style == "wide":
            return "".join(chr(ord(c) + 0xFEE0) if 0x21 <= ord(c) <= 0x7E else c for c in text)
        if style == "monospace":
            return "".join(cls._MONO.get(c, c) for c in text)
        if style == "gothic":
            return "".join(cls._GOTHIC_MAP.get(c, c) for c in text)
        if style == "bold":
            return "".join(cls._BOLD.get(c, c) for c in text)
        if style == "italic":
            return "".join(cls._ITALIC.get(c, c) for c in text)
        if style == "script":
            return "".join(cls._SCRIPT.get(c, c) for c in text)
        if style == "upside":
            return "".join(cls._UPSIDE.get(c.lower(), c) for c in text)[::-1]
        if style == "mirror":
            return "".join(cls._MIRROR.get(c, c) for c in text)[::-1]
        return None

    # ---- Glitch / Zalgo (§3, §4) ----
    _COMBINING_UP = ["\u030d", "\u030e", "\u0304", "\u0305", "\u033f", "\u0311",
                      "\u0306", "\u0310", "\u0352", "\u0357"]
    _COMBINING_MID = ["\u0315", "\u031b", "\u0340", "\u0341", "\u0358", "\u0321",
                       "\u0322", "\u0327", "\u0328"]
    _COMBINING_DOWN = ["\u0316", "\u0317", "\u0318", "\u0319", "\u031c", "\u031d",
                        "\u031e", "\u031f", "\u0320", "\u0324"]

    @classmethod
    def glitch(cls, text, max_marks_per_char=2, max_len=120):
        text = cls._clip(text, max_len)
        out = []
        pool = cls._COMBINING_UP + cls._COMBINING_MID + cls._COMBINING_DOWN
        for ch in text:
            out.append(ch)
            if ch.isspace():
                continue
            n = random.randint(0, max_marks_per_char)
            out.extend(random.choice(pool) for _ in range(n))
        return "".join(out)

    @classmethod
    def zalgo(cls, text, intensity="medium", max_len=60):
        text = cls._clip(text, max_len)
        levels = {"low": (1, 2), "medium": (3, 5), "high": (6, 10)}
        lo, hi = levels.get(intensity.lower(), levels["medium"])
        out = []
        for ch in text:
            out.append(ch)
            if ch.isspace():
                continue
            n = random.randint(lo, hi)
            for _ in range(n):
                pool = random.choice([cls._COMBINING_UP, cls._COMBINING_MID, cls._COMBINING_DOWN])
                out.append(random.choice(pool))
        result = "".join(out)
        return result[:500]  # hard safety cap on final length

    # ---- Text box (§6) ----
    BOX_STYLES = {
        "single": ("┌", "┐", "└", "┘", "─", "│"),
        "double": ("╔", "╗", "╚", "╝", "═", "║"),
        "rounded": ("╭", "╮", "╰", "╯", "─", "│"),
        "heavy": ("┏", "┓", "┗", "┛", "━", "┃"),
    }

    @classmethod
    def box(cls, text, style="single"):
        style = style.lower()
        if style not in cls.BOX_STYLES:
            return None
        text = cls._clip(text, 60)
        tl, tr, bl, br, h, v = cls.BOX_STYLES[style]
        inner = f" {text} "
        top = f"{tl}{h * len(inner)}{tr}"
        mid = f"{v}{inner}{v}"
        bottom = f"{bl}{h * len(inner)}{br}"
        return [top, mid, bottom]

    # ---- Wave text (§7) ----
    @classmethod
    def wave(cls, text, height=3, max_len=24):
        text = cls._clip(text, max_len)
        if not text:
            return []
        rows = [[" "] * len(text) for _ in range(height)]
        mid = (height - 1) / 2
        for i, ch in enumerate(text):
            offset = math.sin(i * 0.9)
            row = round(mid + offset * mid)
            row = max(0, min(height - 1, row))
            rows[row][i] = ch
        return ["".join(r) for r in rows]

    # ---- Gradient / rainbow colours (§8) ----
    _RAINBOW = ["04", "07", "08", "09", "11", "12", "13"]
    _GRADIENT = ["04", "05", "07", "08", "09", "03", "10", "11", "12", "02", "06", "13"]

    @classmethod
    def color_cycle(cls, text, palette):
        out = ""
        for i, ch in enumerate(text):
            if ch.isspace():
                out += ch
            else:
                out += f"\x03{palette[i % len(palette)]}{ch}"
        return out + "\x03"

    @classmethod
    def gradient(cls, text):
        return cls.color_cycle(cls._clip(text, 200), cls._GRADIENT)

    @classmethod
    def rainbow2(cls, text):
        # different pattern from !rainbow: colours shift every 2 characters
        text = cls._clip(text, 200)
        out = ""
        palette = cls._RAINBOW
        for i, ch in enumerate(text):
            if ch.isspace():
                out += ch
            else:
                out += f"\x03{palette[(i // 2) % len(palette)]}{ch}"
        return out + "\x03"

    # ---- Matrix (§12) ----
    @classmethod
    def matrix(cls, text, max_len=20):
        text = cls._clip(text, max_len).upper()
        if not text:
            return []
        width = max(len(text) * 2, 10)
        noise_lines = ["".join(random.choice("01") + " " for _ in range(width // 2)).rstrip()
                       for _ in range(3)]
        spaced = " ".join(text)
        return noise_lines + [spaced]

    # ---- Fire / Neon (§16, §17) ----
    @classmethod
    def fire(cls, text, max_len=20):
        text = cls._clip(text, max_len)
        if not text:
            return []
        width = len(text) + 4
        top = "".join(random.choice("*'^") for _ in range(width))
        mid = f"(( {text.upper()} ))"
        bottom = "".join(random.choice(".,_") for _ in range(width))
        return [top, mid, bottom]

    @classmethod
    def neon(cls, text, max_len=40):
        text = cls._clip(text, max_len)
        palette = ["13", "06", "02", "11"]
        glow = cls.color_cycle(text.upper(), palette)
        return f"\x0313▓▒░\x03 {glow} \x0313░▒▓\x03"

    # ---- Terminal / hacker (§18) ----
    @classmethod
    def terminal_frames(cls, text, max_len=40):
        text = cls._clip(text, max_len)
        return [
            "> initializing...",
            "> loading " + "█" * 10,
            "> decrypting...",
            "> ACCESS GRANTED",
            f"> {text}",
        ]

    # ---- Explode / implode (§13, §14) ----
    EXPLODE_MAX_LEN = 12

    @classmethod
    def explode_lines(cls, text):
        text = cls._clip(text, cls.EXPLODE_MAX_LEN)
        return list(text)

    @classmethod
    def implode_frames(cls, text):
        text = cls._clip(text, cls.EXPLODE_MAX_LEN)
        if not text:
            return []
        frames = []
        for gap in (6, 3, 1, 0):
            frames.append((" " * gap).join(text))
        return frames

    # ---- Scramble (§15) ----
    SCRAMBLE_MAX_LEN = 15

    @classmethod
    def scramble_frames(cls, text):
        text = cls._clip(text, cls.SCRAMBLE_MAX_LEN)
        letters = list(text)
        frames = []
        for _ in range(3):
            shuffled = letters[:]
            random.shuffle(shuffled)
            frames.append("".join(shuffled))
        frames.append(text)
        return frames

    # ---- Typewriter / loading / bar (§9, §10, §11) ----
    TYPE_MAX_LEN = 20
    LOADING_MAX_LEN = 40

    @classmethod
    def typewriter_frames(cls, text):
        text = cls._clip(text, cls.TYPE_MAX_LEN)
        return [text[:i] for i in range(1, len(text) + 1)]

    @classmethod
    def loading_frames(cls, label):
        label = cls._clip(label, cls.LOADING_MAX_LEN)
        frames = []
        for pct in range(0, 101, 20):
            filled = pct // 10
            bar = "█" * filled + "░" * (10 - filled)
            prefix = f"{label}: " if label else ""
            frames.append(f"{prefix}[{bar}] {pct}%")
        return frames

    @classmethod
    def progress_bar(cls, pct, label=None):
        pct = max(0, min(100, pct))
        filled = round(pct / 100 * 20)
        bar = "█" * filled + "░" * (20 - filled)
        if label:
            return f"{label}: [{bar}] {pct}%"
        return f"[{bar}] {pct}%"

    # ---- Unified transform dispatcher (§19) ----
    @classmethod
    def transform(cls, style, text):
        style = style.lower()
        if style in cls.FONT_STYLES:
            return cls.render_font(style, text)
        if style == "glitch":
            return cls.glitch(text)
        if style.startswith("zalgo"):
            parts = style.split("-", 1)
            intensity = parts[1] if len(parts) > 1 else "medium"
            return cls.zalgo(text, intensity)
        return None

    TRANSFORM_STYLES = FONT_STYLES + ("glitch", "zalgo-low", "zalgo-medium", "zalgo-high")


# ---------------- safe calculator for !calc ----------------
import ast
import operator

_CALC_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_CALC_FUNCS = {
    "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos, "tan": math.tan, "log": math.log, "log10": math.log10,
    "abs": abs, "round": round, "floor": math.floor, "ceil": math.ceil, "pow": pow, "factorial": math.factorial,
}
_CALC_NAMES = {"pi": math.pi, "e": math.e}


def safe_calc(expression):
    """Evaluate plain arithmetic (+ - * / // % ** ^, brackets, pi, e, sqrt, sin, cos, tan, log, abs, round...)."""
    expression = expression.strip().replace("^", "**")
    if len(expression) > 120:
        raise ValueError("expression is too long")

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.Name) and node.id.lower() in _CALC_NAMES:
            return _CALC_NAMES[node.id.lower()]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = ev(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        if isinstance(node, ast.BinOp) and type(node.op) in _CALC_OPS:
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 1000:
                raise ValueError("that power is too large")
            return _CALC_OPS[type(node.op)](left, right)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id.lower() in _CALC_FUNCS and not node.keywords:
            args = [ev(a) for a in node.args]
            if node.func.id.lower() == "factorial" and (not args or args[0] > 500):
                raise ValueError("that number is too large")
            return _CALC_FUNCS[node.func.id.lower()](*args)
        raise ValueError("only normal arithmetic is allowed")

    result = ev(ast.parse(expression, mode="eval"))
    if isinstance(result, float) and result.is_integer() and abs(result) < 1e15:
        return int(result)
    return round(result, 10) if isinstance(result, float) else result


# ---------------- ChiefOper help screens (pink commands, bold headings) ----------------
def _cmds(*names):
    return " · ".join(fx(n, PINK) for n in names)


def _bullet(cmd, desc):
    return f"• {fx(cmd, PINK)} – {desc}"


def usercmd_lines():
    b = lambda t: fx(t, None, True)
    return [
        b("🤖 ChiefOper Commands"),
        b("🎭 Actions"),
        _cmds("!slap", "!hug", "!cookie", "!greet", "!roast", "!compliment"),
        b("🎉 Fun"),
        _cmds("!joke", "!fact", "!bio", "!profile"),
        b("✨ Stylizers"),
        _cmds("!mock", "!vapor", "!flip", "!reverse", "!rot13", "!morse", "!binary", "!decode"),
        b("📝 Formatting"),
        _cmds("!rainbow", "!bold", "!underline", "!spoiler"),
        b("🔤 TextLab"),
        _cmds("!ascii", "!font", "!glitch", "!zalgo", "!mirror", "!upside", "!box", "!wave"),
        f"📖 Type {fx('!texthelp', PINK)} to see the full list of TextLab commands.",
        b("🛠️ Utilities"),
        _bullet("!calc", "Calculator"),
        _bullet("!stats", "View statistics"),
        _bullet("!unit", "Unit conversion"),
        _bullet("!timezones", "Time zone information"),
        _bullet("!urlencode", "Encode URLs"),
        _bullet("!urldecode", "Decode URLs"),
        _bullet("!note", "Save a note"),
        _bullet("!read", "Read saved notes"),
        _bullet("!reminder <min> <msg>", "Set a reminder"),
        b("📩 Logger & Mail"),
        _bullet("!seen <nick>", "Check when a user was last seen"),
        _bullet(".tell <nick> <msg>", "Send an offline message"),
        b("🛒 Shop"),
        _bullet("!shop", "Browse the shop"),
        b("🎮 Games & FAQs"),
        _bullet("!faquno", "UNO help and information"),
        _bullet("!faqsudoku", "Sudoku help and information"),
    ]


def texthelp_lines():
    b = lambda t: fx(t, None, True)
    p = lambda t: fx(t, PINK)
    names = lambda items: ", ".join(p(i) for i in items)
    bar_cmd = '!bar <pct> ["label"]'
    return [
        b("🔤 TextLab Commands"),
        b("ASCII Art"),
        f"• {p('!ascii [font] <text>')} – Convert text into ASCII art.",
        f"   • Fonts: {names(TextLab.ASCII_FONTS)}",
        b("Font Styles"),
        f"• {p('!font <style> <text>')} – Change text appearance.",
        f"   • Styles: {names(TextLab.FONT_STYLES)}",
        b("Text Effects"),
        f"• {p('!glitch <text>')} – Apply a glitch effect.",
        f"• {p('!zalgo [low|medium|high] <text>')} – Add a Zalgo effect.",
        f"• {p('!mirror <text>')} – Mirror your text.",
        f"• {p('!upside <text>')} – Flip your text upside down.",
        f"• {p('!wave <text>')} – Apply a wave effect.",
        f"• {p('!gradient <text>')} – Apply a gradient effect.",
        f"• {p('!rainbow2 <text>')} – Add rainbow colors.",
        b("Text Containers"),
        f"• {p('!box [single|double|rounded|heavy] <text>')} – Put text inside a decorative box.",
        b("Animations & Progress"),
        f"• {p('!type <text>')} – Display a typing effect.",
        f"• {p('!loading <text>')} – Show a loading animation.",
        f"• {p(bar_cmd)} – Generate a progress bar.",
        b("Advanced Effects"),
        f"• {p('!matrix <text>')} – Apply a Matrix-style effect.",
        f"• {p('!explode <text>')} – Explode text into pieces.",
        f"• {p('!implode <text>')} – Bring text together.",
        f"• {p('!scramble <text>')} – Scramble text.",
        f"• {p('!firetxt <text>')} – Add a fire effect.",
        f"• {p('!neon <text>')} – Add a neon effect.",
        f"• {p('!terminal <text>')} – Apply a terminal-style effect.",
        b("Universal Transformer"),
        f"• {p('!transform <style> <text>')} – Transform text using a selected style.",
        f"   • Styles: {names(TextLab.TRANSFORM_STYLES)}",
    ]


def netcafe_rules_lines():
    b = lambda t: fx(t, None, True)
    return [
        b("--- #Netcafe Rules ---"),
        f"1. {b('Respect Everyone:')} Treat everyone with respect. Harassment, hate speech, and abusive behavior are strictly prohibited.",
        f"2. {b('Complaints:')} Provide valid evidence when submitting a complaint.",
        f"3. {b('Admin Support:')} Contact the admins for any administrative assistance or support.",
        f"4. {b('Commands:')} Always use {fx('!usercmd-', PINK)} for all commands.",
    ]


def netcafe_welcome_lines(nick):
    excited = fx("We're excited to have you here!", BLUE)
    rules = fx("rules & help", None, True)
    explore = fx("explore commands", None, True)
    return [
        f"👋 {fx('Welcome', BLUE)}, {nick}, to #netcafe ! 🎉 {excited} "
        f"📜 Type {fx('!netcafehelp', PINK)} for {rules}. "
        f"🤖 Type {fx('!usercmd-', PINK)} to {explore}. Enjoy your stay! ✨"
    ]


# ============================================================
# BOT 1: CHIEFOPER
# ============================================================
class ChiefOper(IRCBot):
    def __init__(self):
        super().__init__("[ChiefOper]", "ChiefOper")
        self.nickserv_pass = PA_NICKSERV_PASS
        self.data_file = "chief_data.json"
        self.lock = threading.Lock()
        self.user_data = self.load_data()

    def load_data(self):
        with self.lock:
            if os.path.exists(self.data_file):
                try:
                    with open(self.data_file, 'r') as f:
                        data = json.load(f)
                        data.setdefault("bios", {})
                        data.setdefault("points", {})
                        data.setdefault("notes", {})
                        return data
                except Exception:
                    return {"bios": {}, "points": {}, "notes": {}}
            return {"bios": {}, "points": {}, "notes": {}}

    @property
    def use_link(self):
        """Whether the web-client line is added to the welcome message (default: on)."""
        return bool(self.user_data.get("settings", {}).get("uselink", True))

    def set_use_link(self, on):
        self.user_data.setdefault("settings", {})["uselink"] = bool(on)
        self.save_data()

    def save_data(self):
        with self.lock:
            try:
                with open(self.data_file, 'w') as f:
                    json.dump(self.user_data, f, indent=2)
            except Exception as e:
                print(f"Error saving data: {e}")

    def handle_message(self, line):
        parts = line.split(' ')
        if len(parts) < 2:
            return

        if parts[1] == "JOIN":
            sender_nick = parts[0].split('!')[0].lstrip(':')
            target_chan = parts[2].lstrip(':') if len(parts) > 2 else ""
            # IRC channel names are case-insensitive on the wire - the server
            # may echo JOIN back with different casing than CHANNELS uses
            # (e.g. "#chatwithworld" vs "#ChatWithWorld"), so compare lower().
            chan_lower = target_chan.lower()

            if sender_nick != self.nickname:
                if chan_lower == "#chatwithworld":
                    self.privmsg(
                        target_chan,
                        f"👋 Welcome {sender_nick} to #ChatWithWorld! Say .helpcww for the "
                        f"rules or !usercmd- to see everything I can do."
                    )
                elif chan_lower == "#games":
                    self.privmsg(target_chan, f"🎮 Hey {sender_nick}! Welcome to #Games. Have fun!")
                elif chan_lower == "#cwwhelp":
                    self.privmsg(target_chan, f"❓ Welcome {sender_nick} to #CWWHelp! Ask your questions here or use .helpcww.")
                elif chan_lower == "#global":
                    self.privmsg(
                        target_chan,
                        f"👋 Welcome {sender_nick} to #global ! Say !globalhelp for the "
                        f"rules or !usercmd- to see everything I can do."
                    )
                elif chan_lower == "#netcafe":
                    for welcome_line in netcafe_welcome_lines(sender_nick):
                        self.privmsg(target_chan, welcome_line)

                if chan_lower in WEB_CLIENT_CHANNELS and self.use_link:
                    # sent privately to the joining user as a NOTICE (like /notice username ...)
                    self.send(f"NOTICE {sender_nick} :{WEB_CLIENT_MSG}")

        if parts[1] == "PRIVMSG" and len(parts) >= 4:
            sender_prefix = parts[0]
            sender_nick = sender_prefix.split('!')[0].lstrip(':')
            target = parts[2]

            message = " ".join(parts[3:])
            if message.startswith(':'):
                message = message[1:]
            message = norm_cmd(message)      # '.' works like '!' for every command

            if target == self.nickname:
                target = sender_nick

            if message == "!admison":
                self.admin = sender_nick
                self.privmsg(target, f"Admin successfully claimed by: {self.admin}")
                return

            # !uselink on/off - admins only (works in a channel or in PM)
            if message.split()[:1] and message.split()[0].lower() == "!uselink":
                if sender_nick.lower() in ADMIN_NICKS:
                    args = message.split()
                    choice = args[1].lower() if len(args) > 1 else ""
                    if choice in ("on", "off"):
                        self.set_use_link(choice == "on")
                        self.privmsg(target, f"Web client link message is now {choice.upper()}")
                    else:
                        state = "ON" if self.use_link else "OFF"
                        self.privmsg(target, f"Web client link message is {state}. Use: !uselink on/off")
                return

            if self.only_admin_mode and not self.is_admin(sender_prefix):
                return

            if self.is_admin(sender_prefix):
                if message == "!onlyadm-":
                    self.only_admin_mode = not self.only_admin_mode
                    self.privmsg(target, f"Admin-Only Lock: {'ENABLED' if self.only_admin_mode else 'DISABLED'}")
                elif message.startswith("!pm ") or message.startswith("!passmsg "):
                    args = message.split(maxsplit=2)
                    if len(args) > 2:
                        self.privmsg(args[1], args[2])
                elif message == "!functionalmodeon":
                    self.functional_mode = True
                    self.privmsg(target, "Functional Mode [ON]")
                elif message == "!functionalmodeoff":
                    self.functional_mode = False
                    self.privmsg(target, "Functional Mode [OFF]")
                elif message == "!animson":
                    self.animations_enabled = True
                    self.privmsg(target, "TextLab animations [ON]")
                elif message == "!animsoff":
                    self.animations_enabled = False
                    self.privmsg(target, "TextLab animations [OFF] (effects will send a single static line instead)")

            if message == "!helpcww" and target.lower() != "#global":
                rules = [
                    "--- #ChatWithWorld Rules ---",
                    "1. Respect everyone. No harassment or hate speech.",
                    "2. Use #Games channel for bot fun-commands.",
                    "3. Use #CWWHelp for admin support.",
                    "4. Use !usercmd- for all commands.",
                ]
                for r in rules:
                    self.privmsg(target, r)

            elif message == "!globalhelp":
                global_rules = [
                    "--- #global Rules ---",
                    "1. Respect everyone. No harassment or hate speech.",
                    "2. Use the existing #Games channel for bot fun-commands.",
                    "3. Use #globalhelp for admin support.",
                    "4. Use !usercmd- for all commands.",
                ]
                for r in global_rules:
                    self.privmsg(target, r)

            elif message == "!netcafehelp":
                for rule_line in netcafe_rules_lines():
                    self.privmsg(target, rule_line)

            elif message in ["!usercmd", "!usercmd-"]:
                for help_line in usercmd_lines():
                    self.privmsg(target, help_line)

            if self.functional_mode:
                self.process_user_commands(sender_nick, target, message)

    # ------------------------------------------------------------
    def process_user_commands(self, sender, target, msg):
        cmd_parts = msg.split()
        if not cmd_parts:
            return
        cmd = cmd_parts[0].lower()
        args = cmd_parts[1:]
        text_arg = " ".join(args)

        actions = {
            "!slap": "slaps {0} with a wet fish!",
            "!hug": "hugs {0} tightly!",
            "!cookie": "hands {0} a giant cookie!",
            "!greet": "says: Hello {0}, welcome!",
            "!roast": "tells {0} their code has more bugs than a tropical rainforest!",
            "!compliment": "tells {0} they look sharp today!",
        }

        if cmd in actions:
            victim = args[0] if args else sender
            self.send(f"PRIVMSG {target} :\x01ACTION {actions[cmd].format(victim)}\x01")

        elif cmd == "!reminder":
            if len(args) >= 2 and args[0].isdigit():
                minutes = int(args[0])
                rem_text = " ".join(args[1:])

                def send_rem():
                    self.privmsg(target, f"🔔 REMINDER for {sender}: {rem_text}")

                threading.Timer(minutes * 60, send_rem).start()
                self.privmsg(target, f"Okay {sender}, I'll remind you in {minutes} minute(s).")

        elif cmd == "!joke":
            jokes = [
                "Why do programmers prefer dark mode? Because light attracts bugs.",
                "A SQL query walks into a bar, walks up to two tables and asks, 'Can I join you?'",
                "There are 10 types of people in the world: those who understand binary, and those who don't.",
            ]
            self.privmsg(target, random.choice(jokes))

        elif cmd == "!fact":
            facts = [
                "Honey is the only food that doesn't spoil.",
                "An octopus has three hearts.",
                "The programming language Python was named after Monty Python.",
            ]
            self.privmsg(target, random.choice(facts))

        elif cmd == "!bio":
            if args:
                self.user_data["bios"][sender] = text_arg
                self.save_data()
                self.privmsg(target, f"Bio saved for {sender}.")

        elif cmd == "!profile":
            user = args[0] if args else sender
            bio = self.user_data["bios"].get(user, "No bio set.")
            pts = self.user_data["points"].get(user, 0)
            self.privmsg(target, f"Profile [{user}]: Rep: {pts} | Bio: {bio}")

        elif cmd == "!mock":
            if text_arg:
                mocked = "".join(c.upper() if i % 2 == 0 else c.lower() for i, c in enumerate(text_arg))
                self.privmsg(target, mocked)

        elif cmd == "!vapor":
            if text_arg:
                vapor = "".join(chr(ord(c) + 0xFEE0) if 0x21 <= ord(c) <= 0x7E else c for c in text_arg)
                self.privmsg(target, vapor)

        elif cmd == "!flip":
            if text_arg:
                normal = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!?,."
                flipped = "ɐqɔpǝɟƃɥıɾʞlɯudodbɹsʇnʌʍxʎz∀qƆpƎℲפHIſʞ˥WNOԀQƆS┴∩ΛMX⅄Z0Ɩᄅᙠㄣϛ9ㄥ86¡¿'˙"
                # NOTE: kept identical to the original implementation
                trans_table = str.maketrans(normal, flipped[:len(normal)])
                flipped_text = text_arg.translate(trans_table)[::-1]
                self.privmsg(target, f"(╯°□°)╯︵ {flipped_text}")

        elif cmd == "!reverse":
            if text_arg:
                self.privmsg(target, text_arg[::-1])

        elif cmd == "!rot13":
            if text_arg:
                normal = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
                rot = "nopqrstuvwxyzabcdefghijklmNOPQRSTUVWXYZABCDEFGHIJKLM"
                self.privmsg(target, text_arg.translate(str.maketrans(normal, rot)))

        elif cmd == "!binary":
            if text_arg:
                binary_str = " ".join(format(ord(c), '08b') for c in text_arg)
                self.privmsg(target, binary_str)

        elif cmd == "!decode":
            if text_arg:
                try:
                    decoded = "".join(chr(int(b, 2)) for b in args)
                    self.privmsg(target, f"Decoded: {decoded}")
                except Exception:
                    self.privmsg(target, "Invalid binary format. Provide space-separated 8-bit strings.")

        elif cmd == "!morse":
            if text_arg:
                morse_code = {
                    'A': '.-', 'B': '-...', 'C': '-.-.', 'D': '-..', 'E': '.', 'F': '..-.',
                    'G': '--.', 'H': '....', 'I': '..', 'J': '.---', 'K': '-.-', 'L': '.-..',
                    'M': '--', 'N': '-.', 'O': '---', 'P': '.--.', 'Q': '--.-', 'R': '.-.',
                    'S': '...', 'T': '-', 'U': '..-', 'V': '...-', 'W': '.--', 'X': '-..-',
                    'Y': '-.--', 'Z': '--..', '1': '.----', '2': '..---', '3': '...--',
                    '4': '....-', '5': '.....', '6': '-....', '7': '--...', '8': '---..',
                    '9': '----.', '0': '-----', ' ': '/',
                }
                m_str = " ".join(morse_code.get(c.upper(), c) for c in text_arg)
                self.privmsg(target, m_str)

        elif cmd == "!rainbow":
            if text_arg:
                self.privmsg(target, TextLab.color_cycle(TextLab._clip(text_arg, 200), TextLab._RAINBOW))

        elif cmd == "!bold":
            if text_arg:
                self.privmsg(target, f"\x02{text_arg}\x02")

        elif cmd == "!underline":
            if text_arg:
                self.privmsg(target, f"\x1f{text_arg}\x1f")

        elif cmd == "!spoiler":
            if text_arg:
                self.privmsg(target, f"\x031,1{text_arg}\x03")

        elif cmd == "!calc":
            if text_arg:
                try:
                    self.privmsg(target, f"🧮 Result: {safe_calc(text_arg)}")
                except Exception as e:
                    self.privmsg(target, f"Calculation error: {e}")

        elif cmd == "!stats":
            if text_arg:
                words = text_arg.split()
                vowels = sum(1 for c in text_arg.lower() if c in "aeiou")
                consonants = sum(1 for c in text_arg.lower() if c.isalpha() and c not in "aeiou")
                self.privmsg(target, f"📊 Stats: Characters: {len(text_arg)} | Words: {len(words)} | Vowels: {vowels} | Consonants: {consonants}")

        elif cmd == "!unit":
            if len(args) == 3:
                try:
                    val = float(args[0])
                    u_from, u_to = args[1].lower(), args[2].lower()

                    if u_from in ["c", "celsius"] and u_to in ["f", "fahrenheit"]:
                        res = (val * 9 / 5) + 32
                        self.privmsg(target, f"🌡️ {val}°C = {res:.2f}°F")
                    elif u_from in ["f", "fahrenheit"] and u_to in ["c", "celsius"]:
                        res = (val - 32) * 5 / 9
                        self.privmsg(target, f"🌡️ {val}°F = {res:.2f}°C")
                    elif u_from in ["km", "kilometers"] and u_to in ["mi", "miles"]:
                        self.privmsg(target, f"📏 {val} km = {val * 0.621371:.2f} miles")
                    elif u_from in ["mi", "miles"] and u_to in ["km", "kilometers"]:
                        self.privmsg(target, f"📏 {val} miles = {val * 1.60934:.2f} km")
                    elif u_from in ["kg", "kilograms"] and u_to in ["lbs", "pounds"]:
                        self.privmsg(target, f"⚖️ {val} kg = {val * 2.20462:.2f} lbs")
                    elif u_from in ["lbs", "pounds"] and u_to in ["kg", "kilograms"]:
                        self.privmsg(target, f"⚖️ {val} lbs = {val * 0.453592:.2f} kg")
                    else:
                        self.privmsg(target, "Supported conversions: c<->f, km<->mi, kg<->lbs")
                except ValueError:
                    self.privmsg(target, "Invalid number format for unit conversion.")

        elif cmd == "!timezones":
            now_utc = datetime.now(timezone.utc)
            est = now_utc + timedelta(hours=-5)
            cet = now_utc + timedelta(hours=1)
            jst = now_utc + timedelta(hours=9)
            fmt = "%H:%M:%S"
            self.privmsg(target, f"🕒 World Clock: UTC: {now_utc.strftime(fmt)} | EST: {est.strftime(fmt)} | CET: {cet.strftime(fmt)} | JST: {jst.strftime(fmt)}")

        elif cmd == "!urlencode":
            if text_arg:
                self.privmsg(target, urllib.parse.quote(text_arg))

        elif cmd == "!urldecode":
            if text_arg:
                self.privmsg(target, urllib.parse.unquote(text_arg))

        elif cmd == "!note":
            if len(args) >= 2:
                topic = args[0].lower()
                content = " ".join(args[1:])
                self.user_data["notes"][topic] = {
                    "content": content,
                    "author": sender,
                    "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                }
                self.save_data()
                self.privmsg(target, f"📌 Note saved under topic '{topic}'.")

        elif cmd == "!read":
            if args:
                topic = args[0].lower()
                note = self.user_data.get("notes", {}).get(topic)
                if note:
                    self.privmsg(target, f"📖 [{topic}] ({note['author']} on {note['date']}): {note['content']}")
                else:
                    self.privmsg(target, f"No note found for topic '{topic}'. Use !note <topic> <text> to add one.")

        # ---------------- TEXT LAB ----------------
        else:
            self.process_textlab_commands(sender, target, cmd, args, text_arg)

    # ------------------------------------------------------------
    def process_textlab_commands(self, sender, target, cmd, args, text_arg):
        if cmd == "!ascii":
            if not args:
                self.privmsg(target, f"Usage: !ascii [font] <text> | Fonts: {', '.join(TextLab.ASCII_FONTS)}")
                return
            font = args[0].lower()
            if font in TextLab.ASCII_FONTS and len(args) > 1:
                content = " ".join(args[1:])
            else:
                font = "block"
                content = text_arg
            lines = TextLab.render_ascii(font, content)
            if lines is None:
                self.privmsg(target, f"Unknown font '{font}'. Available fonts: {', '.join(TextLab.ASCII_FONTS)}")
                return
            for line in lines:
                self.privmsg(target, line)

        elif cmd == "!font":
            if len(args) < 2:
                self.privmsg(target, f"Usage: !font <style> <text> | Styles: {', '.join(TextLab.FONT_STYLES)}")
                return
            style, content = args[0], " ".join(args[1:])
            result = TextLab.render_font(style, content)
            if result is None:
                self.privmsg(target, f"Unknown style '{style}'. Available styles: {', '.join(TextLab.FONT_STYLES)}")
                return
            self.privmsg(target, result)

        elif cmd == "!glitch":
            if text_arg:
                self.privmsg(target, TextLab.glitch(text_arg))

        elif cmd == "!zalgo":
            if not args:
                return
            if args[0].lower() in ("low", "medium", "high") and len(args) > 1:
                intensity, content = args[0].lower(), " ".join(args[1:])
            else:
                intensity, content = "medium", text_arg
            if content:
                self.privmsg(target, TextLab.zalgo(content, intensity))

        elif cmd == "!mirror":
            if text_arg:
                self.privmsg(target, TextLab.render_font("mirror", text_arg))

        elif cmd == "!upside":
            if text_arg:
                self.privmsg(target, TextLab.render_font("upside", text_arg))

        elif cmd == "!box":
            if not args:
                self.privmsg(target, "Usage: !box [single|double|rounded|heavy] <text>")
                return
            style = args[0].lower()
            if style in TextLab.BOX_STYLES and len(args) > 1:
                content = " ".join(args[1:])
            else:
                style, content = "single", text_arg
            lines = TextLab.box(content, style)
            if not lines:
                return
            for line in lines:
                self.privmsg(target, line)

        elif cmd == "!wave":
            if text_arg:
                for line in TextLab.wave(text_arg):
                    self.privmsg(target, line)

        elif cmd == "!gradient":
            if text_arg:
                self.privmsg(target, TextLab.gradient(text_arg))

        elif cmd == "!rainbow2":
            if text_arg:
                self.privmsg(target, TextLab.rainbow2(text_arg))

        elif cmd == "!type":
            if text_arg:
                if not self.animations_enabled:
                    self.privmsg(target, TextLab._clip(text_arg, TextLab.TYPE_MAX_LEN))
                    return

                def run_type():
                    for frame in TextLab.typewriter_frames(text_arg):
                        self.privmsg(target, frame)
                        time.sleep(0.5)

                threading.Thread(target=run_type, daemon=True).start()

        elif cmd == "!loading":
            if not self.animations_enabled:
                self.privmsg(target, f"[██████████] 100% {text_arg}".strip())
                return

            def run_loading():
                for frame in TextLab.loading_frames(text_arg):
                    self.privmsg(target, frame)
                    time.sleep(0.5)

            threading.Thread(target=run_loading, daemon=True).start()

        elif cmd == "!bar":
            if args:
                try:
                    pct = int(args[0])
                except ValueError:
                    self.privmsg(target, "Usage: !bar <percentage 0-100> [\"label\"]")
                    return
                label = None
                if len(args) > 1:
                    label = " ".join(args[1:]).strip('"')
                self.privmsg(target, TextLab.progress_bar(pct, label))

        elif cmd == "!matrix":
            if text_arg:
                for line in TextLab.matrix(text_arg):
                    self.privmsg(target, line)

        elif cmd == "!explode":
            if text_arg:
                for ch in TextLab.explode_lines(text_arg):
                    self.privmsg(target, ch)

        elif cmd == "!implode":
            if text_arg:
                if not self.animations_enabled:
                    self.privmsg(target, "".join(TextLab.explode_lines(text_arg)))
                    return

                def run_implode():
                    for frame in TextLab.implode_frames(text_arg):
                        self.privmsg(target, frame)
                        time.sleep(0.5)

                threading.Thread(target=run_implode, daemon=True).start()

        elif cmd == "!scramble":
            if text_arg:
                if not self.animations_enabled:
                    self.privmsg(target, TextLab._clip(text_arg, TextLab.SCRAMBLE_MAX_LEN))
                    return

                def run_scramble():
                    for frame in TextLab.scramble_frames(text_arg):
                        self.privmsg(target, frame)
                        time.sleep(0.5)

                threading.Thread(target=run_scramble, daemon=True).start()

        elif cmd == "!firetxt":
            if text_arg:
                for line in TextLab.fire(text_arg):
                    self.privmsg(target, line)

        elif cmd == "!neon":
            if text_arg:
                self.privmsg(target, TextLab.neon(text_arg))

        elif cmd == "!terminal":
            if text_arg:
                if not self.animations_enabled:
                    self.privmsg(target, f"> ACCESS GRANTED > {TextLab._clip(text_arg, TextLab.LOADING_MAX_LEN)}")
                    return

                def run_terminal():
                    for frame in TextLab.terminal_frames(text_arg):
                        self.privmsg(target, frame)
                        time.sleep(0.5)

                threading.Thread(target=run_terminal, daemon=True).start()

        elif cmd == "!transform":
            if len(args) < 2:
                self.privmsg(target, f"Usage: !transform <style> <text> | Styles: {', '.join(TextLab.TRANSFORM_STYLES)}")
                return
            style, content = args[0], " ".join(args[1:])
            result = TextLab.transform(style, content)
            if result is None:
                self.privmsg(target, f"Unknown style '{style}'. Available styles: {', '.join(TextLab.TRANSFORM_STYLES)}")
                return
            self.privmsg(target, result)

        elif cmd == "!texthelp":
            for help_line in texthelp_lines():
                self.privmsg(target, help_line)


# ============================================================
# BOT 2: MRLOGGER
# ------------------------------------------------------------
# - Remembers the last thing each person said in every channel it is in (!seen).
# - !seen inside #NetCafe shows all channels except #ChatWithWorld.
# - #chatindian is silent: it is logged quietly, but no command works there and
#   no mail or message is ever sent there.
# - Message logs keep a rolling 15 days (older entries are deleted as time passes).
# ============================================================
class MrLogger(IRCBot):
    SILENT_CHANNELS = ("#chatindian",)     # logged quietly, never answered
    ISOLATED_CHANNELS = ("#netcafe",)      # !seen there hides #ChatWithWorld
    NETCAFE_HIDDEN_CHANNELS = ("#chatwithworld",)   # never shown by !seen in #NetCafe
    RETENTION_DAYS = 15                    # rolling window for the message logs
    JOIN_WINDOW_DAYS = 30                  # join list kept for !alluser (tiny)
    MAX_MAIL_PER_PERSON = 20

    def __init__(self):
        super().__init__("[MrLogger]", "MrLogger", channels=list(CHANNELS) + ["#chatindian"])
        self.nickserv_pass = PA_NICKSERV_PASS
        self.log_file = "Logger_data.json"
        self.lock = threading.Lock()
        self.data = self.load_data()
        self._last_prune = 0.0
        self._prune_old()

    # ---------------- data ----------------
    def load_data(self):
        with self.lock:
            data = {"logs": {}, "mailbox": {}}
            if os.path.exists(self.log_file):
                try:
                    with open(self.log_file, 'r') as f:
                        data = json.load(f)
                except Exception:
                    data = {"logs": {}, "mailbox": {}}
            data.setdefault("logs", {})
            data.setdefault("mailbox", {})
            data.setdefault("joins", {})     # {channel: {nick_lower: [nick, last_seen_epoch]}}
            data.setdefault("chanlogs", {})  # {channel: {nick_lower: {"time", "phrase", "channel"}}}
            return data

    def save_data(self):
        with self.lock:
            try:
                with open(self.log_file, 'w') as f:
                    json.dump(self.data, f)
            except Exception as e:
                print(f"Error saving logs: {e}")

    def _prune_old(self):
        """Rolling retention: keep the last 15 days of messages, drop everything older."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        for nick in list(self.data["logs"]):
            if self.data["logs"][nick].get("time", "") < cutoff:
                del self.data["logs"][nick]
        for chan in list(self.data["chanlogs"]):
            users = self.data["chanlogs"][chan]
            for nick in list(users):
                if users[nick].get("time", "") < cutoff:
                    del users[nick]
            if not users:
                del self.data["chanlogs"][chan]
        self._prune_joins()
        self._last_prune = time.time()

    def _maybe_prune(self):
        if time.time() - self._last_prune > 3600:
            self._prune_old()
            self.save_data()

    def _note_presence(self, channel, nick):
        """Remember that `nick` was in `channel` just now (join, name list, or spoke)."""
        if not channel.startswith("#") or nick.lower() == self.nickname.lower():
            return
        users = self.data["joins"].setdefault(channel.lower(), {})
        users[nick.lower()] = [nick, time.time()]

    def _prune_joins(self):
        cutoff = time.time() - self.JOIN_WINDOW_DAYS * 86400
        for chan in list(self.data["joins"]):
            users = self.data["joins"][chan]
            for key in list(users):
                if users[key][1] < cutoff:
                    del users[key]
            if not users:
                del self.data["joins"][chan]

    def _is_silent(self, channel):
        return channel.lower() in self.SILENT_CHANNELS

    # ---------------- !alluser ----------------
    def _handle_alluser(self, sender_nick, target, message):
        """!alluser #channel (admins only): nicks seen joining that channel in the last 30 days."""
        if sender_nick.lower() not in ADMIN_NICKS:
            return
        reply_to = target if target.startswith("#") else sender_nick
        args = message.split()
        if len(args) != 2 or not args[1].startswith("#"):
            self.privmsg(reply_to, "Usage: !alluser #channel")
            return
        channel = args[1]
        self._prune_joins()
        users = self.data["joins"].get(channel.lower(), {})
        if not users:
            self.privmsg(reply_to, f"No joins recorded for {channel} in the last {self.JOIN_WINDOW_DAYS} days")
            return
        names = sorted((entry[0] for entry in users.values()), key=str.lower)
        self.privmsg(reply_to, f"Users who joined {channel} in the last {self.JOIN_WINDOW_DAYS} days ({len(names)}):")
        line = ""
        for name in names:
            piece = name if not line else f", {name}"
            if len((line + piece).encode("utf-8")) > 380:
                self.privmsg(reply_to, line)
                line = name
            else:
                line += piece
        if line:
            self.privmsg(reply_to, line)

    # ---------------- mail (.tell) ----------------
    def check_mailbox(self, nick, target):
        nick_low = nick.lower()
        messages = self.data["mailbox"].get(nick_low)
        if not messages:
            return
        for m in messages:
            if m.get("ts"):
                when = format_ist(datetime.fromtimestamp(m["ts"], timezone.utc))
            else:
                when = f"{m.get('time', '')} UTC"
            self.privmsg(target, f"✉️ {fx(nick, None, True)}, you have a new message!")
            self.privmsg(target, f"👤 From: {fx(m['from'], PINK, True)}  🕒 {when}")
            self.privmsg(target, f"💬 {m['msg']}")
        del self.data["mailbox"][nick_low]
        self.save_data()

    def _handle_tell(self, sender_nick, reply_to, cmd_message):
        args = cmd_message.split(maxsplit=2)
        if len(args) < 3:
            self.privmsg(reply_to, f"Use: {fx('!tell <nick> <message>', PINK)}")
            return
        recipient = args[1].lower()
        pending = self.data["mailbox"].setdefault(recipient, [])
        if len(pending) >= self.MAX_MAIL_PER_PERSON:
            self.privmsg(reply_to, f"📭 {args[1]} already has {len(pending)} waiting messages, try again later")
            return
        pending.append({
            "from": sender_nick,
            "msg": args[2][:300],
            "time": datetime.now(timezone.utc).strftime("%H:%M"),
            "ts": time.time(),
        })
        self.save_data()
        self.privmsg(reply_to, f"📨 Message saved for {fx(args[1], None, True)} - I'll deliver it the next time they are active")

    # ---------------- !seen ----------------
    @staticmethod
    def _entry_time(entry):
        return datetime.strptime(entry["time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)

    def _handle_seen(self, reply_to, asked_in, query_text):
        query = query_text.lower()
        in_netcafe = asked_in.lower() in self.ISOLATED_CHANNELS
        if in_netcafe:
            # In #NetCafe: show every channel MrLogger is in, except #ChatWithWorld
            entries = [users[query] for chan, users in self.data["chanlogs"].items()
                       if chan not in self.NETCAFE_HIDDEN_CHANNELS and query in users]
        else:
            entries = [users[query] for users in self.data["chanlogs"].values() if query in users]
            if not entries and query in self.data["logs"]:
                entries = [self.data["logs"][query]]          # older data saved before per-channel logs
        entries.sort(key=lambda e: e["time"], reverse=True)

        if not entries:
            if in_netcafe:
                self.privmsg(reply_to, f"🔍 I have no record of {fx(query_text, None, True)}")
            else:
                self.privmsg(reply_to, f"🔍 I have no record of {fx(query_text, None, True)}")
            return

        now = datetime.now(timezone.utc)
        first = entries[0]
        when = self._entry_time(first)
        ago = format_ago((now - when).total_seconds())
        where = first.get("channel") or "an unknown channel"
        self.privmsg(reply_to, f"👀 {fx(query_text, None, True)} was last seen {fx(ago, PINK, True)} ago")
        self.privmsg(reply_to, f"📍 {fx(where, BLUE, True)} 🕒 {format_ist(when)}")
        self.privmsg(reply_to, f"💬 \"{first['phrase'][:200]}\"")
        extras = entries[1:4]
        if extras:
            self.privmsg(reply_to, "🌐 Also seen in:")
            for entry in extras:
                other_ago = format_ago((now - self._entry_time(entry)).total_seconds())
                self.privmsg(
                    reply_to,
                    f"   • {fx(entry.get('channel', '?'), BLUE)} - {other_ago} ago: \"{entry['phrase'][:100]}\"",
                )

    # ---------------- IRC events ----------------
    def handle_message(self, line):
        parts = line.split(' ')
        if len(parts) < 2:
            return
        self._maybe_prune()

        if parts[1] == "JOIN":
            sender_nick = parts[0].split('!')[0].lstrip(':')
            target_chan = parts[2].lstrip(':') if len(parts) > 2 else CHANNELS[0]
            if sender_nick != self.nickname:
                if not self._is_silent(target_chan):
                    self.check_mailbox(sender_nick, target_chan if target_chan.startswith("#") else CHANNELS[0])
                self._note_presence(target_chan, sender_nick)
                self.save_data()

        # Name list sent when the bot joins a channel: everyone already inside counts as present now.
        if parts[1] == "353" and len(parts) >= 6:
            names = " ".join(parts[5:]).lstrip(':').split()
            for entry in names:
                self._note_presence(parts[4], entry.lstrip("@+%&~"))
            self.save_data()

        if parts[1] == "PRIVMSG" and len(parts) >= 4:
            sender_nick = parts[0].split('!')[0].lstrip(':')
            target = parts[2]
            message = " ".join(parts[3:])
            if message.startswith(':'):
                message = message[1:]
            silent = self._is_silent(target)

            if target.startswith("#"):
                self._note_presence(target, sender_nick)
                entry = {
                    "time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    "phrase": message,
                    "channel": target,
                }
                self.data["logs"][sender_nick.lower()] = entry
                self.data["chanlogs"].setdefault(target.lower(), {})[sender_nick.lower()] = dict(entry)
                self.save_data()

            if silent:
                return        # #chatindian: logged quietly, nothing is ever sent there

            if sender_nick != self.nickname:
                self.check_mailbox(sender_nick, target if target.startswith("#") else CHANNELS[0])

            cmd_message = norm_cmd(message)    # '.' works like '!' (the logged text stays as typed)
            words = cmd_message.split()
            if not words:
                return
            reply_to = target if target.startswith("#") else sender_nick
            command = words[0].lower()
            if command == "!alluser":
                self._handle_alluser(sender_nick, target, cmd_message)
            elif command == "!seen" and len(words) > 1:
                self._handle_seen(reply_to, target, words[1])
            elif command == "!tell":
                self._handle_tell(sender_nick, reply_to, cmd_message)


# ============================================================
# BOT 3: YOUTUBESEARCH
# ============================================================
class YoutubeSearch(IRCBot):
    def __init__(self):
        super().__init__(
            "[Youtube]",
            "Youtube",
            channels=list(YT_CHANNELS),
            send_delay=0.3,  # the answer is two lines: small gap keeps the server happy
        )
        self.nickserv_pass = YT_NICKSERV_PASS
        self.last_search = 0.0
        self.search_lock = threading.Lock()

    def _search_primary(self, query, result_holder):
        """Primary lookup via the youtube-search-python library."""
        if VideosSearch is None:
            return
        try:
            videos_search = VideosSearch(query, limit=1)
            results = videos_search.result()
            result_list = results.get("result") if results else None
            if result_list:
                first = result_list[0]
                title = first.get("title", "YouTube video")
                video_id = first.get("id")
                url = first.get("link") or (
                    f"https://www.youtube.com/watch?v={video_id}" if video_id else None
                )
                if url:
                    result_holder["data"] = (title, url)
        except Exception as exc:
            print(f"[{self.nickname}] youtube-search-python failed: {exc}")

    def _search_fallback(self, query, result_holder):
        """Fallback: scrape YouTube's search results page directly via requests."""
        if requests is None:
            return
        try:
            encoded_query = urllib.parse.quote(query)
            search_url = f"https://www.youtube.com/results?search_query={encoded_query}"
            resp = requests.get(
                search_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                timeout=8,
            )
            resp.raise_for_status()
            html = resp.text
            video_ids = re.findall(r"watch\?v=([a-zA-Z0-9_-]{11})", html)
            if video_ids:
                vid = video_ids[0]
                title_matches = re.findall(r'"title":\{"runs":\[\{"text":"([^"]+)"\}', html)
                title = title_matches[0] if title_matches else "YouTube Video"
                result_holder["data"] = (title, f"https://www.youtube.com/watch?v={vid}")
        except Exception as exc:
            print(f"[{self.nickname}] Fallback YouTube search error: {exc}")

    def youtube_search(self, query, timeout=15):
        """
        Looks up a YouTube video for `query`.
        Tries the youtube-search-python library first, then falls back to a
        direct HTML scrape via requests if that fails or returns nothing.
        Runs in a worker thread with a hard timeout so a hung request can
        never freeze the bot's IRC loop.
        """
        query = query.strip()
        if not query:
            return None

        result_holder = {}

        def _run():
            self._search_primary(query, result_holder)
            if "data" not in result_holder:
                self._search_fallback(query, result_holder)

        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        worker.join(timeout)

        if worker.is_alive():
            print(f"[{self.nickname}] YouTube search timed out.")
            return None

        return result_holder.get("data")

    def handle_message(self, line):
        parts = line.split(' ')
        if len(parts) < 4 or parts[1] != "PRIVMSG":
            return

        sender_nick = parts[0].split('!')[0].lstrip(':')
        target = parts[2]
        message = " ".join(parts[3:])
        if message.startswith(':'):
            message = message[1:]

        if target == self.nickname:
            target = sender_nick

        message = norm_cmd(message)          # '.yt' and '!yt' both work
        if not message.lower().startswith("!yt"):
            return
        if len(message) > 3 and not message[3].isspace():
            return

        query = message[3:].strip()
        if not query:
            self.privmsg(target, "Usage: !yt <search terms>  (or .yt)")
            return

        with self.search_lock:
            now = time.monotonic()
            if now - self.last_search < COMMAND_COOLDOWN:
                remaining = int(COMMAND_COOLDOWN - (now - self.last_search)) + 1
                self.privmsg(target, f"Please wait {remaining}s before another YouTube search.")
                return
            self.last_search = now

        print(f"[{self.nickname}] YouTube search requested by {sender_nick}: {query}")

        def do_search():
            result = self.youtube_search(query)
            if result is None:
                self.privmsg(target, "No YouTube results found.")
                return
            title, url = result
            if len(title) > 180:
                title = title[:177] + "..."
            self.privmsg(target, f"\x02:youtube: YOUTUBE | {title} \x02")
            self.privmsg(target, f"\x02{url} \x02")   # space before the closing bold keeps the link clickable

        threading.Thread(target=do_search, daemon=True).start()


# ============================================================
# BOT 5: MAGICALFAIRY  (star-catching game, separate game per channel)
# ------------------------------------------------------------
# - A single game thread owns the whole spawn -> catch/expire -> reschedule
#   cycle, so there can never be two stars or two timers, even if the IRC
#   connection drops and reconnects.
# - The active star is claimed under a lock, so only one user can win it.
# - Scores live in storage.py (SQLite); memory only holds the active star.
# - The next spawn time is saved in storage so a restart does not reset
#   the 40-60 minute wait.
# ============================================================
STAR_NAMES = [
    "Luna", "Nova", "Stardust", "Twinkle", "Aurora", "Celestia", "Comet", "Wish",
    "Sparkle", "Nebula", "Moonbeam", "Crystal Star", "Cosmic Pearl", "Phantom Star",
    "Golden Wish", "Dreamlight", "Eclipse", "Silverglow", "Starwhisper", "Mystic Flame",
    "Lumina", "Orion", "Vega", "Solstice", "Halo", "Glimmer", "Zenith", "Opal Star",
]


class FairyRoom:
    """
    The star game in ONE channel: its own star, timer and on/off switch.
    (Scores and the leaderboard are kept per channel in storage.py.)
    """

    def __init__(self, name):
        self.name = name
        self.key = name.lower()
        self.state_lock = threading.Lock()
        self.active = None                  # the one live star in this channel (or None)
        self.caught_event = threading.Event()
        self.in_channel = False             # True once the bot is really inside this channel
        self.enabled = True
        self.next_spawn = None
        self.name_bag = []
        self.last_name = None
        self.notice_times = {"none": 0.0, "protected": 0.0}


class MagicalFairy(IRCBot):
    ADMIN_COMMANDS = ("!stargame", "!fminmin", "!fmaxmin", "!fcsec")

    def __init__(self):
        super().__init__(
            "[Magical-Fairy]",
            "MagicalFairy",
            channels=list(ALL_BOT_CHANNELS),
            send_delay=0.4,  # small delay keeps multi-line announcements from flooding
        )
        self.nickserv_pass = PA_NICKSERV_PASS
        # One independent game per game channel (#global and #NetCafe)
        self.rooms = {name.lower(): FairyRoom(name) for name in FAIRY_GAME_CHANNELS}
        self._cmd_times = {}
        self._notice_lock = threading.Lock()
        self._game_started = False
        self._game_start_lock = threading.Lock()
        # Live timings, shared by all channels (admins: !fminmin / !fmaxmin / !fcsec)
        self.min_minutes = FAIRY_MIN_MINUTES
        self.max_minutes = FAIRY_MAX_MINUTES
        self.catch_seconds = FAIRY_CATCH_SECONDS

    # ---------------- formatting ----------------
    @staticmethod
    def _y(text):
        """Plain bold text (no colour)."""
        return f"\x02{text}\x02"

    def _say(self, room, lines):
        for line in lines:
            self.privmsg(room.name, self._y(line))

    # ---------------- start / settings ----------------
    def start_game(self):
        """Start one game loop per channel, once, no matter how many times this is called."""
        with self._game_start_lock:
            if self._game_started:
                return
            self._game_started = True
        try:
            storage.init_storage()
        except Exception as exc:
            print(f"[{self.nickname}] Storage init failed (will retry on use): {exc}")
        self._load_settings()
        for room in self.rooms.values():
            threading.Thread(target=self._game_loop, args=(room,), daemon=True).start()

    @staticmethod
    def _parse_number(text):
        try:
            value = float(text)
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None

    def _save_setting(self, key, value):
        try:
            storage.set_meta(key, value)
        except Exception as exc:
            print(f"[{self.nickname}] Could not save setting {key}: {exc}")

    def _load_settings(self):
        """Apply settings an admin saved earlier; otherwise the defaults stay (40 / 60 / 60)."""
        def read(key):
            try:
                return storage.get_meta(key)
            except Exception:
                return None

        low = self._parse_number(read("fairy_min_minutes"))
        high = self._parse_number(read("fairy_max_minutes"))
        secs = self._parse_number(read("fairy_catch_seconds"))
        new_min = low if low and low > 0 else self.min_minutes
        new_max = high if high and high > 0 else self.max_minutes
        if new_min <= new_max:
            self.min_minutes, self.max_minutes = new_min, new_max
        if secs and secs >= 5:
            self.catch_seconds = secs
        for room in self.rooms.values():
            flag = read(f"fairy_enabled:{room.key}")
            if flag is None and room.key == "#global":
                flag = read("fairy_enabled")          # setting saved before channels were separate
            if flag == "0":
                room.enabled = False

    def _random_interval_seconds(self):
        lo = min(self.min_minutes, self.max_minutes)
        hi = max(self.min_minutes, self.max_minutes)
        return random.uniform(lo, hi) * 60

    def _schedule_next(self, room):
        room.next_spawn = time.time() + self._random_interval_seconds()
        self._save_setting(f"next_spawn:{room.key}", f"{room.next_spawn:.0f}")
        mins = (room.next_spawn - time.time()) / 60
        print(f"[{self.nickname}] Next star in {room.name} in {mins:.1f} minutes.")

    def _load_next_spawn(self, room):
        saved = None
        try:
            saved = storage.get_meta(f"next_spawn:{room.key}")
            if saved is None and room.key == "#global":
                saved = storage.get_meta("next_spawn")    # saved before channels were separate
        except Exception as exc:
            print(f"[{self.nickname}] Could not read next spawn time: {exc}")
        value = self._parse_number(saved)
        now = time.time()
        if value is None:
            self._schedule_next(room)
        elif value < now:
            room.next_spawn = now + 30   # we were offline past the due time: spawn shortly after startup
        else:
            room.next_spawn = value

    def _set_enabled(self, room, on):
        room.enabled = on
        self._save_setting(f"fairy_enabled:{room.key}", "1" if on else "0")
        if on:
            self._schedule_next(room)          # resume: the next star comes after a fresh wait
        else:
            cancelled = False
            with room.state_lock:
                star = room.active
                if star is not None and not star["resolved"]:
                    star["resolved"] = True    # stop the current star quietly
                    room.active = None
                    cancelled = True
            if cancelled:
                room.caught_event.set()        # wakes the game thread; no vanish message

    # ---------------- game loop (one per channel) ----------------
    def _game_loop(self, room):
        self._load_next_spawn(room)
        while True:
            try:
                if not room.enabled:                    # paused by an admin: stay connected, no stars
                    time.sleep(5)
                    continue
                remaining = room.next_spawn - time.time()
                if remaining > 0:
                    time.sleep(min(remaining, 15))
                    continue
                if not (self.running and self._registered and room.in_channel):
                    time.sleep(5)
                    continue
                self._run_star_event(room)
            except Exception as exc:
                print(f"[{self.nickname}] Game loop error in {room.name}: {type(exc).__name__}: {exc}")
                time.sleep(30)

    def _pick_name(self, room):
        if not room.name_bag:
            bag = STAR_NAMES[:]
            random.shuffle(bag)
            if bag and bag[-1] == room.last_name:   # last item is popped first
                bag[0], bag[-1] = bag[-1], bag[0]
            room.name_bag = bag
        name = room.name_bag.pop()
        room.last_name = name
        return name

    def _run_star_event(self, room):
        name = self._pick_name(room)
        catchable = random.random() >= FAIRY_UNCATCHABLE_CHANCE
        star = {"name": name, "catchable": catchable, "resolved": False}
        with room.state_lock:
            room.caught_event.clear()
            room.active = star

        print(f"[{self.nickname}] Star '{name}' appeared in {room.name} (catchable={catchable}).")
        self._say(room, [
            f"{FAIRY_STAR} MAGICAL STAR HAS APPEARED! {FAIRY_STAR}",
            f"✨ A star named {name} has appeared in {room.name}",
            "🎯 Type !catch or !grab to catch it!",
            f"🏆 Reward: +{FAIRY_REWARD} {FAIRY_STAR} Star!",
            f"⏳ Hurry, the magic fades in {int(self.catch_seconds)} seconds!",
        ])

        caught = room.caught_event.wait(self.catch_seconds)

        expired = False
        if not caught:
            with room.state_lock:
                if not star["resolved"]:      # nobody claimed it in the meantime
                    star["resolved"] = True
                    expired = True
        with room.state_lock:
            room.active = None

        if expired:
            if catchable:
                self._say(room, [
                    f"{FAIRY_STAR} 💨 OH NO! {name} HAS VANISHED! 💨 {FAIRY_STAR}",
                    "⏳ Nobody managed to catch this magical star in time",
                    "🧚 MagicalFairy has whisked it away into another dimension",
                    "💫 Stay alert, the next star may be even rarer!",
                ])
            else:
                self._say(room, [
                    f"{FAIRY_STAR} 💨 OH NO! {name} has vanished into the magical universe! 💨 {FAIRY_STAR}",
                    "🧚 MagicalFairy reveals that this star was enchanted and could not be caught!",
                    "🍀 Better luck on the next appearance!",
                ])

        self._schedule_next(room)

    # ---------------- anti-spam helpers ----------------
    def _notice_ok(self, room, kind):
        with self._notice_lock:
            now = time.monotonic()
            if now - room.notice_times[kind] < FAIRY_NOTICE_COOLDOWN:
                return False
            room.notice_times[kind] = now
            return True

    def _cmd_ok(self, room, nick, cmd):
        key = (room.key, nick.lower(), cmd)
        with self._notice_lock:
            now = time.monotonic()
            if now - self._cmd_times.get(key, 0.0) < FAIRY_CMD_COOLDOWN:
                return False
            self._cmd_times[key] = now
            if len(self._cmd_times) > 500:   # keep memory bounded
                cutoff = now - 60
                self._cmd_times = {k: v for k, v in self._cmd_times.items() if v > cutoff}
            return True

    # ---------------- IRC events ----------------
    def handle_message(self, line):
        parts = line.split(' ')
        if len(parts) < 2:
            return

        if parts[1] == "001":
            for room in self.rooms.values():
                room.in_channel = False
            return

        if parts[1] == "JOIN":
            sender = parts[0].split('!')[0].lstrip(':')
            chan = parts[2].lstrip(':') if len(parts) > 2 else ""
            room = self.rooms.get(chan.lower())
            if room and sender.lower() == self.nickname.lower():
                room.in_channel = True
            return

        if parts[1] == "KICK" and len(parts) >= 4:
            room = self.rooms.get(parts[2].lower())
            if room and parts[3].lower() == self.nickname.lower():
                room.in_channel = False

                def rejoin(channel_name=room.name):
                    time.sleep(5)
                    self.send(f"JOIN {channel_name}")

                threading.Thread(target=rejoin, daemon=True).start()
            return

        if parts[1] != "PRIVMSG" or len(parts) < 4:
            return

        sender = parts[0].split('!')[0].lstrip(':')
        target = parts[2]
        message = " ".join(parts[3:])
        if message.startswith(':'):
            message = message[1:]
        message = norm_cmd(message.strip())      # '.' works like '!'
        if not message:
            return

        words = message.split()
        cmd = words[0].lower()
        room = self.rooms.get(target.lower())

        # Admin commands work in a game channel or in a private message to the bot.
        if cmd in self.ADMIN_COMMANDS:
            in_pm = target.lower() == self.nickname.lower()
            if sender.lower() in ADMIN_NICKS and (in_pm or room is not None):
                self._handle_admin(sender, sender if in_pm else target, message, room)
            return

        if room is None:
            return  # the game only lives in the game channels

        if cmd in ("!catch", "!grab"):
            self._handle_catch(sender, room)
        elif cmd == "!topstar":
            if self._cmd_ok(room, sender, cmd):
                self._handle_top(room)
        elif cmd == "!mystars":
            if self._cmd_ok(room, sender, cmd):
                self._handle_mystars(sender, room)
        elif cmd == "!starstats":
            if self._cmd_ok(room, sender, cmd):
                self._handle_starstats(sender, room, words[1] if len(words) > 1 else sender)

    # ---------------- admin commands ----------------
    def _handle_admin(self, sender, reply_to, message, room_context):
        parts = message.split()
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd == "!stargame":
            choice, chan_arg = None, None
            for arg in args:
                if arg.lower() in ("on", "off"):
                    choice = arg.lower()
                elif arg.startswith("#"):
                    chan_arg = arg.lower()
            if chan_arg:
                room = self.rooms.get(chan_arg)
                if room is None:
                    names = " and ".join(r.name for r in self.rooms.values())
                    self.privmsg(reply_to, f"The star game runs only in {names}")
                    return
                rooms = [room]
            elif room_context is not None:
                rooms = [room_context]
            else:
                rooms = list(self.rooms.values())     # private message without a channel: all of them

            if choice is None:
                status = " | ".join(f"{r.name} {'ON' if r.enabled else 'OFF'}" for r in rooms)
                self.privmsg(reply_to, f"Star game: {status}. Use: !stargame on/off [#channel]")
                return
            for room in rooms:
                self._set_enabled(room, choice == "on")
                if room.enabled:
                    mins = max(0, (room.next_spawn - time.time()) / 60)
                    self.privmsg(reply_to, f"Star game is now ON in {room.name} (next star in about {mins:.0f} minutes)")
                else:
                    self.privmsg(reply_to, f"Star game is now OFF in {room.name} (the bot stays connected)")
            return

        if cmd in ("!fminmin", "!fmaxmin"):
            is_min = cmd == "!fminmin"
            current = self.min_minutes if is_min else self.max_minutes
            value = self._parse_number(args[0] if args else None)
            if value is None:
                self.privmsg(reply_to, f"{cmd} is currently {current:g} minutes. Use: {cmd} <minutes>")
                return
            if not 0 < value <= 1440:
                self.privmsg(reply_to, "Minutes must be more than 0 and at most 1440")
                return
            if is_min and value > self.max_minutes:
                self.privmsg(reply_to, f"Minimum cannot be more than the maximum ({self.max_minutes:g} minutes)")
                return
            if not is_min and value < self.min_minutes:
                self.privmsg(reply_to, f"Maximum cannot be less than the minimum ({self.min_minutes:g} minutes)")
                return
            if is_min:
                self.min_minutes = value
                self._save_setting("fairy_min_minutes", f"{value:g}")
            else:
                self.max_minutes = value
                self._save_setting("fairy_max_minutes", f"{value:g}")
            label = "Minimum" if is_min else "Maximum"
            for room in self.rooms.values():
                if room.enabled:
                    self._schedule_next(room)      # apply right away to the next star
            self.privmsg(reply_to, f"{label} is now {value:g} minutes for every channel (next stars re-timed)")
            return

        if cmd == "!fcsec":
            value = self._parse_number(args[0] if args else None)
            if value is None:
                self.privmsg(reply_to, f"!fcsec is currently {self.catch_seconds:g} seconds. Use: !fcsec <seconds>")
                return
            if not 5 <= value <= 3600:
                self.privmsg(reply_to, "Seconds must be between 5 and 3600")
                return
            self.catch_seconds = value
            self._save_setting("fairy_catch_seconds", f"{value:g}")
            self.privmsg(reply_to, f"Catch time is now {value:g} seconds (from the next star)")

    # ---------------- player commands ----------------
    def _handle_catch(self, nick, room):
        outcome = None
        star_name = None
        total = None

        with room.state_lock:
            star = room.active
            if star is None or star["resolved"]:
                outcome = "none"
            elif not star["catchable"]:
                outcome = "protected"
                star_name = star["name"]
            else:
                # Claim the star first (atomic under the lock): nobody else can win it now.
                star["resolved"] = True
                room.active = None
                star_name = star["name"]
                try:
                    total = storage.add_user_star(nick.lower(), nick, FAIRY_REWARD, channel=room.key)
                    outcome = "caught"
                except Exception as exc:
                    # Could not save the reward: give the star back instead of losing it.
                    print(f"[{self.nickname}] Storage error while awarding star: {exc}")
                    star["resolved"] = False
                    room.active = star
                    outcome = "storage_error"

        if outcome == "caught":
            room.caught_event.set()
            self._say(room, [
                f"{FAIRY_STAR} 🎉 AMAZING! {nick} CAUGHT {FAIRY_STAR} {star_name}! 🎉 {FAIRY_STAR}",
                f"✨ The magical star belongs to {nick}",
                f"🏆 Reward: +{FAIRY_REWARD} {FAIRY_STAR} Star!",
                f"💖 Total stars collected by {nick}: {total} {FAIRY_STAR}",
                "🧚 MagicalFairy is proud of you!",
            ])
        elif outcome == "protected":
            try:
                storage.record_failed_attempt(nick.lower(), nick, channel=room.key)
            except Exception as exc:
                print(f"[{self.nickname}] Could not record failed attempt: {exc}")
            if self._notice_ok(room, "protected"):
                self._say(room, [
                    f"🧚 Oh no! {FAIRY_STAR} {star_name} is protected by ancient fairy magic!",
                    f"🍀 Your hands passed right through it, {nick}",
                    "💫 Keep trying your luck!",
                ])
        elif outcome == "none":
            if self._notice_ok(room, "none"):
                self._say(room, [
                    f"🧚 ✨ MagicalFairy giggles! There is no star to catch right now. {FAIRY_STAR}",
                    f"⏳ Keep an eye on {room.name} for the next magical star",
                ])
        elif outcome == "storage_error":
            if self._notice_ok(room, "none"):
                self._say(room, ["🧚 The star ledger is resting. Try catching it again in a moment!"])

    def _handle_top(self, room):
        try:
            top = storage.get_top_star_collectors(FAIRY_LEADERBOARD_SIZE, channel=room.key)
        except Exception as exc:
            print(f"[{self.nickname}] Leaderboard error: {exc}")
            self._say(room, ["🧚 The star ledger is resting. Try again in a moment!"])
            return

        if not top:
            self._say(room, [
                f"{FAIRY_STAR} 🏆 MAGICALFAIRY'S TOP {FAIRY_LEADERBOARD_SIZE} STAR COLLECTORS 🏆 {FAIRY_STAR}",
                "🧚 Nobody has caught a star yet. Be the first!",
            ])
            return

        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = [f"{FAIRY_STAR} 🏆 MAGICALFAIRY'S TOP {FAIRY_LEADERBOARD_SIZE} STAR COLLECTORS 🏆 {FAIRY_STAR}"]
        for i, row in enumerate(top, start=1):
            lines.append(f"{medals.get(i, '✨')} {i}. {row['nick']} — {row['stars']} {FAIRY_STAR}")
        lines.append("🧚 Keep catching stars and climb the leaderboard!")
        self._say(room, lines)

    def _handle_starstats(self, asker, room, nick):
        """!starstats <username>: how many stars that person has in this channel."""
        try:
            stats = storage.get_user_star_stats(nick.lower(), channel=room.key)
        except Exception as exc:
            print(f"[{self.nickname}] Stats error: {exc}")
            self._say(room, ["🧚 The star ledger is resting. Try again in a moment!"])
            return
        self._say(room, [f"🧚 {nick} has collected {stats['stars']} {FAIRY_STAR} in {room.name}"])

    def _handle_mystars(self, nick, room):
        try:
            stats = storage.get_user_star_stats(nick.lower(), channel=room.key)
        except Exception as exc:
            print(f"[{self.nickname}] Stats error: {exc}")
            self._say(room, ["🧚 The star ledger is resting. Try again in a moment!"])
            return

        stars = stats["stars"]
        if stars <= 0:
            status = "Star dreamer"
        elif stars < 10:
            status = "Star seeker"
        elif stars < 25:
            status = "Star collector"
        else:
            status = "Star master"

        lines = [
            f"{FAIRY_STAR} ✨ YOUR MAGICAL STAR COLLECTION ✨ {FAIRY_STAR}",
            f"🧚 Collector: {nick}",
            f"🏆 Total stars collected: {stars} {FAIRY_STAR}",
            f"🎯 Successful catches: {stats['catches']}",
        ]
        if stats["rank"]:
            lines.append(f"📈 Leaderboard rank: #{stats['rank']}")
        lines.append(f"🍀 Catching status: {status}")
        lines.append("💫 Keep going! More magical stars await you!")
        self._say(room, lines)


# ============================================================
# BOT 6: ZUGZWANG  (shop + money, works in #NetCafe only)
# ------------------------------------------------------------
# - Joins all the shared channels but only answers / earns in #NetCafe.
# - Everyone gets $3,000 the first time they join, then $1,000 for every
#   10 minutes they stay (the 10-minute clock restarts when they leave).
# - Data lives in its own SQLite file (zugzwang_store.py); people not seen
#   for 30 days are deleted.
# - Regular commands work in the channel only; private messages are for
#   admins (!grantdollar, !shopN <user>) and for Starboy (!superadmincmd).
# ============================================================
ZUG_CHANNEL = "#NetCafe"
ZUG_EXCLUDED = {
    "hybridirc", "[youtube]", "[chiefoper]", "drsudoku", "druno",
    "habibi", "[magical-fairy]", "[mrlogger]", "zugzwang",
}
ZUG_FIRST_JOIN_BONUS = 3000
ZUG_EARN_AMOUNT = 1000
ZUG_EARN_SECONDS = 600
ZUG_PRUNE_DAYS = 30
ZUG_COMMAND_COOLDOWN = 2.0       # seconds between commands per user (anti-spam)

ZUG_ITEMS = {
    1: {"key": "castle", "emoji": "🏰", "name": "Castle", "price": 10_000_000},
    2: {"key": "crown", "emoji": "👑", "name": "Crown", "price": 500_000},
    3: {"key": "bike", "emoji": "🏍️", "name": "Bike", "price": 25_000},
    4: {"key": "greet", "emoji": "✨", "name": "Custom Greet", "price": 3_000},
    5: {"key": "pookie", "emoji": "🎀", "name": "Pookie Bow", "price": 2_000},
    6: {"key": "bruno", "emoji": "🐶", "name": "Bruno (Dog)", "price": 5_000},
    7: {"key": "coco", "emoji": "🐩", "name": "Coco (Poodle)", "price": 7_000},
    8: {"key": "mimi", "emoji": "🐱", "name": "Mimi (Cat)", "price": 5_000},
}
ZUG_ITEM_BY_KEY = {item["key"]: item for item in ZUG_ITEMS.values()}
ZUG_ITEM_COMMANDS = {f"!{item['key']}": item["key"] for item in ZUG_ITEMS.values() if item["key"] != "greet"}

ZUG_REPLIES = {
    "bruno": ["Woof woof!", "Bark! Bark!", "Ruff ruff!", "WOOF!", "ARF ARF!", "Grrrr… Woof!"],
    "coco": ["Yip! Yip!", "Woof! Woof!", "Arf! Arf!", "Yap yap yap!", "Ruffff!"],
    "mimi": ["Meowww!", "Mew mew!", "Mrrp!", "Prrrrrr… 😻", "Hissss!", "MEEEEOW!", "Nyaa~"],
    "castle": [
        "🏰 Welcome to your castle, Your Majesty!",
        "🔔 Donggg! Donggg! The Royal has arrived!",
        "{user} has entered their castle!",
        "🏰 The castle doors open for their owner… {user}",
        "✨ Welcome home, Lord {user}!",
        "⚜️ All hail the owner of this castle!",
    ],
    "crown": [
        "👑 The Royal Crown shines!",
        "🔔 Make way for the Crown!",
        "💎 The Legendary Crown has arrived!",
        "✨ All hail the Crown Bearer!",
        "👑 The Crown of Majesty!",
    ],
    "bike": ["Vrooooom!", "Brrrrrrrr!", "Rrrrrrrr!", "Vroom Vroom!", "Nyooooooom!", "Brmmmmmm!", "Skrrrrrrt!"],
}


def zug_shop_lines():
    def row(num):
        item = ZUG_ITEMS[num]
        price = f"{item['price']:,}"
        return f"{num}.{item['emoji']} {fx(item['name'], None, True)} 💲 {fx(price, RED, True)}"

    lines = [fx("╭─── [OUR SHOP]  ───╮", PINK, True)]
    lines += [row(n) for n in (1, 2, 3, 4, 5)]
    lines.append(fx("────── 🐾 PET SHOP 🐾 ──────", PINK, True))
    lines += [row(n) for n in (6, 7, 8)]
    lines.append(fx("╰── ✨ HAPPY SHOPPING! ──╯", PINK, True))
    lines.append(f"🛒 Buy with {fx('!shop<number>', PINK)} - for example {fx('!shop3', PINK)}")
    return lines


def zug_superadmin_lines():
    b = lambda t: fx(t, None, True)
    c = lambda t: fx(t, PINK)
    return [
        b("🔐 SUPER ADMIN - every command of every bot"),
        "Every command also works with a dot instead of the ! (for example .seen)",
        b("🤖 [ChiefOper]") + " - users: " + _cmds("!usercmd-", "!texthelp", "!helpcww", "!globalhelp", "!netcafehelp"),
        "   fun/text: " + _cmds("!slap", "!hug", "!cookie", "!greet", "!roast", "!compliment", "!joke", "!fact", "!bio", "!profile",
                               "!mock", "!vapor", "!flip", "!reverse", "!rot13", "!morse", "!binary", "!decode"),
        "   tools: " + _cmds("!rainbow", "!bold", "!underline", "!spoiler", "!calc", "!stats", "!unit", "!timezones",
                            "!urlencode", "!urldecode", "!note", "!read", "!reminder") + " + TextLab (see !texthelp)",
        "   " + b("admin:") + " " + _cmds("!uselink on/off", "!onlyadm-", "!pm <target> <msg>", "!passmsg", "!functionalmodeon",
                                         "!functionalmodeoff", "!animson", "!animsoff"),
        b("📩 [MrLogger]") + " - " + _cmds("!seen <nick>", "!tell <nick> <msg>") + "   " + b("admin:") + " " + c("!alluser #channel"),
        b("▶️ [Youtube]") + " - " + c("!yt <search>"),
        b("🧚 [Magical-Fairy]") + " (#global, #NetCafe) - " + _cmds("!catch", "!grab", "!topstar", "!mystars", "!starstats <user>"),
        "   " + b("admin:") + " " + _cmds("!stargame on/off [#channel]", "!fminmin <min>", "!fmaxmin <min>", "!fcsec <sec>"),
        b("🧩 DrSudoku") + " (#Games, #global) - " + _cmds("!sudoku", "!easy", "!medium", "!hard", "!expert", "!master", "!extreme",
                                                          "!fill", "!su", "!spts", "!notation", "!faqsudoku", "!sgiveup"),
        "   " + b("admin:") + " " + _cmds("!setnotation <link>") + " and in PM " + _cmds("!call #channel", "!part #channel"),
        b("🛒 Zugzwang") + " (#NetCafe) - " + _cmds("!shop", "!shop<number>", "!bruno", "!coco", "!mimi", "!castle", "!crown",
                                                  "!pookie", "!bike", "!setgreet", "!greetme", "!whoisrich", "!balance [user]"),
        "   " + b("admin:") + " " + _cmds("!grantdollar <user> <amount>", "!shop<number> <user>") + "   " + b("Starboy only:") + " " + c("!superadmincmd"),
    ]


class Zugzwang(IRCBot):
    def __init__(self):
        super().__init__("Zugzwang", "Zugzwang", channels=list(ALL_BOT_CHANNELS), send_delay=0.4)
        self.nickserv_pass = PA_NICKSERV_PASS
        self.sessions = {}                 # nick_lower -> {"nick", "start", "awarded"} for people in #NetCafe now
        self.lock = threading.Lock()
        self.in_netcafe = False
        self._cooldowns = {}
        self._started = False
        self._start_lock = threading.Lock()

    # ---------------- helpers ----------------
    @staticmethod
    def _excluded(nick):
        return nick.lower() in ZUG_EXCLUDED

    @staticmethod
    def _bold(text):
        return fx(text, None, True)

    def _say(self, target, text):
        self.privmsg(target, text)

    def _cooldown_ok(self, nick):
        now = time.monotonic()
        key = nick.lower()
        if now - self._cooldowns.get(key, 0.0) < ZUG_COMMAND_COOLDOWN:
            return False
        self._cooldowns[key] = now
        if len(self._cooldowns) > 500:
            self._cooldowns = {k: v for k, v in self._cooldowns.items() if now - v < 60}
        return True

    def _announce_earn(self, nick, amount):
        amount_text = f"{amount:,}"
        msg = (
            f"{self._bold(nick)} earns 💲{fx(amount_text, RED, True)}💸! Use {fx('!shop', PINK)} or "
            f"{fx('!shop list', PINK)} to view available items and make a purchase."
        )
        self.send(f"NOTICE {nick} :{msg}")

    # ---------------- background work ----------------
    def start_background(self):
        """Open the database and start the 10-minute money clock (once)."""
        with self._start_lock:
            if self._started:
                return
            self._started = True
        try:
            zugzwang_store.init_store()
            zugzwang_store.prune(ZUG_PRUNE_DAYS)
        except Exception as exc:
            print(f"[{self.nickname}] Store start-up problem: {exc}")
        threading.Thread(target=self._tick_loop, daemon=True).start()

    def _tick_loop(self):
        last_prune = time.time()
        while True:
            time.sleep(15)
            try:
                self._tick()
                if time.time() - last_prune > 3600:
                    last_prune = time.time()
                    removed = zugzwang_store.prune(ZUG_PRUNE_DAYS)
                    if removed:
                        print(f"[{self.nickname}] Removed {removed} user(s) not seen for {ZUG_PRUNE_DAYS} days.")
            except Exception as exc:
                print(f"[{self.nickname}] Tick error: {type(exc).__name__}: {exc}")

    def _tick(self):
        """Pay $1,000 for every full 10 minutes a person has stayed in #NetCafe without leaving."""
        if not (self.running and self._registered and self.in_netcafe):
            return
        now = time.monotonic()
        due = []
        with self.lock:
            for sess in self.sessions.values():
                periods = int((now - sess["start"]) // ZUG_EARN_SECONDS)
                new = periods - sess["awarded"]
                if new > 0:
                    sess["awarded"] = periods
                    due.append((sess["nick"], new))
        for nick, count in due:
            amount = ZUG_EARN_AMOUNT * count
            try:
                zugzwang_store.add_balance(nick, amount)
            except Exception as exc:
                print(f"[{self.nickname}] Could not pay {nick}: {exc}")
                continue
            self._announce_earn(nick, amount)

    # ---------------- presence in #NetCafe ----------------
    def _start_session(self, nick, start=None):
        with self.lock:
            key = nick.lower()
            if key not in self.sessions:
                self.sessions[key] = {"nick": nick, "start": start or time.monotonic(), "awarded": 0}

    def _end_session(self, nick):
        with self.lock:
            removed = self.sessions.pop(nick.lower(), None)
        if removed:
            try:
                zugzwang_store.touch(nick)
            except Exception:
                pass

    def _on_join(self, nick):
        if self._excluded(nick) or nick.lower() == self.nickname.lower():
            return
        try:
            created = zugzwang_store.create_user(nick, ZUG_FIRST_JOIN_BONUS)
            zugzwang_store.touch(nick)
        except Exception as exc:
            print(f"[{self.nickname}] Store error on join: {exc}")
            return
        self._start_session(nick)
        if created:
            self._announce_earn(nick, ZUG_FIRST_JOIN_BONUS)
        else:
            self._show_greet(nick)

    def _on_names(self, names):
        """People already inside when the bot arrives: start their clock, give new ones the starter money quietly."""
        for entry in names:
            nick = entry.lstrip("@+%&~")
            if not nick or self._excluded(nick) or nick.lower() == self.nickname.lower():
                continue
            try:
                zugzwang_store.create_user(nick, ZUG_FIRST_JOIN_BONUS)
                zugzwang_store.touch(nick)
            except Exception as exc:
                print(f"[{self.nickname}] Store error on names: {exc}")
                continue
            self._start_session(nick)

    def _on_nick_change(self, old, new):
        with self.lock:
            session = self.sessions.pop(old.lower(), None)
        if session is None:
            return
        if self._excluded(new):
            return
        try:
            zugzwang_store.rename_user(old, new)
        except Exception:
            pass
        with self.lock:
            self.sessions[new.lower()] = {"nick": new, "start": session["start"], "awarded": session["awarded"]}

    def _show_greet(self, nick):
        try:
            if zugzwang_store.owns(nick, "greet"):
                greet = zugzwang_store.get_greet(nick)
                if greet:
                    self._say(ZUG_CHANNEL, fx(f"✨ {greet}", PINK, True))
                    return True
        except Exception as exc:
            print(f"[{self.nickname}] Greeting error: {exc}")
        return False

    # ---------------- IRC events ----------------
    def handle_message(self, line):
        parts = line.split(' ')
        if len(parts) < 2:
            return
        chan_key = ZUG_CHANNEL.lower()

        if parts[1] == "001":
            self.in_netcafe = False
            with self.lock:
                self.sessions.clear()          # the name list below restarts everyone's clock
            return

        sender = parts[0].split('!')[0].lstrip(':')

        if parts[1] == "JOIN" and len(parts) > 2:
            if parts[2].lstrip(':').lower() == chan_key:
                if sender.lower() == self.nickname.lower():
                    self.in_netcafe = True
                else:
                    self._on_join(sender)
            return

        if parts[1] == "353" and len(parts) >= 6:
            if parts[4].lower() == chan_key:
                self._on_names(" ".join(parts[5:]).lstrip(':').split())
            return

        if parts[1] == "PART" and len(parts) > 2:
            if parts[2].lstrip(':').lower() == chan_key:
                if sender.lower() == self.nickname.lower():
                    self.in_netcafe = False
                else:
                    self._end_session(sender)
            return

        if parts[1] == "QUIT":
            self._end_session(sender)
            return

        if parts[1] == "KICK" and len(parts) > 3:
            if parts[2].lower() == chan_key:
                if parts[3].lower() == self.nickname.lower():
                    self.in_netcafe = False
                else:
                    self._end_session(parts[3])
            return

        if parts[1] == "NICK" and len(parts) > 2:
            self._on_nick_change(sender, parts[2].lstrip(':'))
            return

        if parts[1] != "PRIVMSG" or len(parts) < 4:
            return

        target = parts[2]
        message = " ".join(parts[3:])
        if message.startswith(':'):
            message = message[1:]
        message = norm_cmd(message.strip())
        if not message or message[0] != "!":
            return
        if self._excluded(sender):
            return                               # bots get no features

        in_pm = target.lower() == self.nickname.lower()
        if not in_pm and target.lower() != chan_key:
            return                               # works in #NetCafe only
        reply_to = sender if in_pm else target
        try:
            self._handle_command(sender, reply_to, message, in_pm)
        except Exception as exc:
            print(f"[{self.nickname}] Command error: {type(exc).__name__}: {exc}")

    # ---------------- commands ----------------
    def _handle_command(self, sender, reply_to, message, in_pm):
        words = message.split()
        cmd = words[0].lower()
        args = words[1:]
        is_admin = sender.lower() in ADMIN_NICKS
        shop_match = re.match(r"^!shop(\d*)$", cmd)

        # ----- private messages: admins only -----
        if in_pm:
            if not is_admin:
                return
            if cmd == "!grantdollar":
                self._cmd_grant(sender, reply_to, args)
            elif shop_match and shop_match.group(1) or (cmd == "!shop" and args and args[0].isdigit()):
                self._cmd_shop_buy(sender, reply_to, cmd, args, is_admin)
            elif cmd == "!superadmincmd":
                self._cmd_superadmin(sender)
            return

        # ----- channel commands -----
        if cmd == "!superadmincmd":
            self._cmd_superadmin(sender)
            return
        if not self._cooldown_ok(sender):
            return

        if shop_match:
            number = shop_match.group(1)
            if not number and (not args or args[0].lower() == "list"):
                for shop_line in zug_shop_lines():
                    self._say(reply_to, shop_line)
            elif number or (args and args[0].isdigit()):
                self._cmd_shop_buy(sender, reply_to, cmd, args, is_admin)
            else:
                self._say(reply_to, f"Use {fx('!shop', PINK)} to see the shop or {fx('!shop<number>', PINK)} to buy")
        elif cmd in ZUG_ITEM_COMMANDS:
            self._cmd_item(sender, reply_to, ZUG_ITEM_COMMANDS[cmd])
        elif cmd == "!setgreet":
            self._cmd_setgreet(sender, reply_to, message)
        elif cmd == "!greetme":
            self._cmd_greetme(sender, reply_to)
        elif cmd == "!whoisrich":
            self._cmd_whoisrich(reply_to)
        elif cmd in ("!balance", "!bal"):
            self._cmd_balance(sender, reply_to, args)
        elif cmd == "!grantdollar" and is_admin:
            self._cmd_grant(sender, reply_to, args)

    def _cmd_shop_buy(self, sender, reply_to, cmd, args, is_admin):
        number_text = cmd[len("!shop"):]
        rest = list(args)
        if not number_text:
            number_text = rest.pop(0)
        try:
            item = ZUG_ITEMS[int(number_text)]
        except (ValueError, KeyError):
            self._say(reply_to, fx("❌ No such item. Use !shop to see the numbers (1-8).", RED, True))
            return
        price_text = f"{item['price']:,}"
        label = f"{item['emoji']} {item['name']}"

        # admin gift: !shop<number> <username> - works whether or not they can afford it
        if rest:
            if not is_admin:
                self._say(reply_to, fx("❌ Only admins can buy for someone else.", RED, True))
                return
            buyer = rest[0]
            if self._excluded(buyer):
                self._say(reply_to, fx(f"❌ {buyer} cannot use the shop.", RED, True))
                return
            status, balance = zugzwang_store.buy(buyer, item["key"], item["price"], free=True)
            if status == "owned":
                self._say(reply_to, fx(f"ℹ️ {buyer} already owns {label}.", BLUE, True))
            else:
                self._say(reply_to, fx(f"🎁 {sender} gave {label} to {buyer}!", RED, True))
            return

        status, balance = zugzwang_store.buy(sender, item["key"], item["price"])
        balance_text = f"{balance:,}"
        if status == "ok":
            self._say(reply_to, fx(f"🎉 {sender} bought {label} for 💲{price_text}! 💰 Balance: 💲{balance_text}", RED, True))
            if item["key"] == "greet":
                self._say(reply_to, f"✨ Set your greeting with {fx('!setgreet <text>', PINK)}")
        elif status == "owned":
            self._say(reply_to, fx(f"ℹ️ {sender}, you already own {label}.", BLUE, True))
        else:
            missing = f"{item['price'] - balance:,}"
            self._say(reply_to, fx(f"❌ {sender}, not enough money for {label}. You have 💲{balance_text} and need 💲{missing} more.", RED, True))

    def _cmd_item(self, sender, reply_to, key):
        item = ZUG_ITEM_BY_KEY[key]
        if not zugzwang_store.owns(sender, key):
            self._say(reply_to, fx(f"🔒 {sender}, you don't own {item['emoji']} {item['name']} yet. Use !shop to buy it.", RED, True))
            return
        if key == "pookie":
            self._say(reply_to, fx(f"🎀 {sender} looks adorable in little bow! 💕", RED, True))
            return
        line = random.choice(ZUG_REPLIES[key]).replace("{user}", sender)
        self._say(reply_to, fx(line, BLUE, True))

    def _cmd_setgreet(self, sender, reply_to, message):
        if not zugzwang_store.owns(sender, "greet"):
            self._say(reply_to, fx(f"🔒 {sender}, buy ✨ Custom Greet first with !shop4", RED, True))
            return
        text = message.split(maxsplit=1)[1] if len(message.split(maxsplit=1)) > 1 else ""
        text = re.sub(r"[\x00-\x1f]", "", text).strip()[:150]
        if not text:
            self._say(reply_to, f"Use: {fx('!setgreet <your greeting>', PINK)}")
            return
        zugzwang_store.set_greet(sender, text)
        self._say(reply_to, fx("✨ Greeting saved! Use !greetme to see it.", BLUE, True))

    def _cmd_greetme(self, sender, reply_to):
        if not zugzwang_store.owns(sender, "greet"):
            self._say(reply_to, fx(f"🔒 {sender}, buy ✨ Custom Greet first with !shop4", RED, True))
            return
        if not self._show_greet(sender):
            self._say(reply_to, f"Set your greeting first: {fx('!setgreet <your greeting>', PINK)}")

    def _cmd_whoisrich(self, reply_to):
        rows = zugzwang_store.richest(40)      # fetch extra, drop the bots, then keep exactly the top 10
        rows = [r for r in rows if not self._excluded(r["nick"])][:10]
        if not rows:
            self._say(reply_to, "Nobody has any money yet.")
            return
        entries = []
        for row in rows:
            amount_text = f"{row['balance']:,}"
            entries.append(f"{self._bold(row['nick'])}-💲{fx(amount_text, RED, True)}💸")
        line = ""
        for entry in entries:
            piece = entry if not line else f" | {entry}"
            if len((line + piece).encode("utf-8")) > 380:
                self._say(reply_to, line)
                line = entry
            else:
                line += piece
        if line:
            self._say(reply_to, line)
        self._say(reply_to, f"🪙 {self._bold(rows[0]['nick'])} is the {fx('richest', YELLOW, True)}! 💰")

    def _cmd_balance(self, sender, reply_to, args):
        """!balance shows your own money, !balance <username> shows that person's."""
        who = args[0] if args else sender
        if self._excluded(who):
            self._say(reply_to, fx(f"❌ {who} cannot use the shop.", RED, True))
            return
        user = zugzwang_store.get_user(who)
        if user is None and who.lower() != sender.lower():
            self._say(reply_to, f"🔍 I have no record of {self._bold(who)}")
            return
        balance = user["balance"] if user else 0
        shown = user["nick"] if user else who
        owned = zugzwang_store.owned_items(who)
        amount_text = f"{balance:,}"
        line = f"💰 {self._bold(shown)} has 💲{fx(amount_text, RED, True)}💸"
        if owned:
            names = ", ".join(f"{i['emoji']} {i['name']}" for i in ZUG_ITEMS.values() if i["key"] in owned)
            line += f" | Owns: {names}"
        self._say(reply_to, line)

    def _cmd_grant(self, sender, reply_to, args):
        if sender.lower() not in ADMIN_NICKS:
            return
        if len(args) != 2 or not args[1].isdigit() or int(args[1]) <= 0:
            self._say(reply_to, f"Use: {fx('!grantdollar <username> <amount>', PINK)}")
            return
        target_nick, amount = args[0], int(args[1])
        if amount > 1_000_000_000:
            self._say(reply_to, "That is too much. The most is 1,000,000,000 at a time.")
            return
        if self._excluded(target_nick):
            self._say(reply_to, fx(f"❌ {target_nick} cannot receive money.", RED, True))
            return
        balance = zugzwang_store.add_balance(target_nick, amount)
        amount_text, balance_text = f"{amount:,}", f"{balance:,}"
        self._say(reply_to, fx(f"💸 {sender} granted 💲{amount_text} to {target_nick}! New balance: 💲{balance_text}", RED, True))

    def _cmd_superadmin(self, sender):
        if sender.lower() != "starboy":
            return
        for admin_line in zug_superadmin_lines():
            self._say(sender, admin_line)       # always sent privately to Starboy


# ============================================================
# EXECUTION
# ============================================================
_bots_started = False
_bots_lock = threading.Lock()


def start_bots():
    """
    Starts all six IRC bots as background daemon threads, staggering
    their connections so they don't hit the server all at once.
    Idempotent - calling this more than once in the same process is a no-op.
    """
    global _bots_started
    with _bots_lock:
        if _bots_started:
            return
        _bots_started = True

        chief = ChiefOper()
        threading.Thread(target=chief.run_forever, daemon=True).start()

        def start_logger():
            time.sleep(5)
            logger_bot = MrLogger()
            threading.Thread(target=logger_bot.run_forever, daemon=True).start()

        threading.Thread(target=start_logger, daemon=True).start()

        def start_yt():
            time.sleep(10)
            yt_bot = YoutubeSearch()
            threading.Thread(target=yt_bot.run_forever, daemon=True).start()

        threading.Thread(target=start_yt, daemon=True).start()

        def start_fairy():
            time.sleep(20)
            fairy_bot = MagicalFairy()
            fairy_bot.start_game()
            threading.Thread(target=fairy_bot.run_forever, daemon=True).start()

        threading.Thread(target=start_fairy, daemon=True).start()

        def start_zugzwang():
            time.sleep(30)
            zug_bot = Zugzwang()
            zug_bot.start_background()
            threading.Thread(target=zug_bot.run_forever, daemon=True).start()

        threading.Thread(target=start_zugzwang, daemon=True).start()

        def start_sudoku():
            time.sleep(25)
            sudoku_bot = SudokuBot()
            threading.Thread(target=sudoku_bot.run, daemon=True).start()

        threading.Thread(target=start_sudoku, daemon=True).start()


# Start the IRC bots as soon as this module is imported - not just inside
# `if __name__ == "__main__"`. This matters because gunicorn (now in
# requirements.txt) imports this file and serves the `app` object directly;
# it never runs the __main__ block below, so the old placement would leave
# the bots never starting under `gunicorn app:app`.
#
# IMPORTANT if deploying with gunicorn: use exactly ONE worker, e.g.
#   gunicorn app:app --workers 1
# Each gunicorn worker is a separate process/interpreter - more than one
# worker would start duplicate copies of all the bots fighting over the
# same nicknames on the same channels.
if os.environ.get("BOTS_AUTOSTART", "1") != "0":
    start_bots()

if __name__ == "__main__":
    # Direct run (no gunicorn): serve the Flask health-check endpoint
    # ourselves. Under gunicorn, gunicorn serves `app` instead and this
    # block is never reached.
    run_http_server()
