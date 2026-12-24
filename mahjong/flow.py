# Suzume Tsuk — Discord 日本麻將機器人
# Copyright (C) 2026  AFAlimru
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE.  See the GNU General Public License for more
# details.  You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""對局流程：討論串建立/清理、反應收集、輪到行動、單局/多局迴圈、和牌儀式、開局。"""
from __future__ import annotations
import asyncio
import json
import secrets
import time
from collections import Counter
import discord

from .config import WIND_LABELS
from .engine import (
    GameState, PlayerState, Tile, Suit, Meld, MeldType,
    new_game, is_complete, is_tenpai, get_tenpai_waits,
)
from .rules import (
    count_tiles, get_chi_options, get_ankan_options, has_kita, has_kita_drawn,
    get_shouminkan_options, parse_tile, all_discards,
    evaluate_win, hand_waits, tenpai_advice, tenpai_note_text,
    is_furiten, ai_should_ron, is_menzen, is_kyuushu_kyuuhai, wait_status,
)
from .render import (
    board_parts, board_status_text, river_parts, make_hand_panel, _board_info, _action_feed,
    _log_action, result_body, tenpai_text, _RESULT_LIMIT, dora_reveal_text, feed_text,
)
from .ui import (
    HandHelpButton, ScoreButton, MeldButton, ActionLogButton, AutoButton,
    make_hand_view, make_board_view, auto_flags, auto_marker,
)
from .state import (
    _games, _channel_games, _waiting, _room_owners, _room_configs, _user_game,
    _game_tasks, _lobbies, _threads, _input_queues, _input_thread, _thread_game,
    _action_logs, _bg_tasks, _auto_modes,
)
from . import settlement as st
from . import rulesets
from . import ai as ai_mod
try:                          # 作者私有的選用模組；缺檔時一律退回普通電腦、略過相關處理
    from . import ai_kan
except ImportError:
    ai_kan = None
try:
    from . import calib
except ImportError:
    calib = None
from . import db
from . import i18n
from . import tiles as T
from . import rooms
from . import spectate

# 0.7：bot 參考（run.py 啟動時設定）——DM 面板、語音配對需要拿 User 物件
BOT: discord.Client | None = None

# ── 0.7.2/0.7.3 殘留對局防護 ──
# 真人「有得選卻連續超時」幾回合就判定掛機：之後自動摸切（不等思考時間、不問鳴牌），可按鈕接回
AFK_TURNS = 2
# 拔北後這麼多秒內再按「拔北」視為連點、不算（避免一次拔兩張）
KITA_GUARD = 2.0
# 等待中的房間（開了沒人加入沒開打）超過這麼久就自動刪（秒）
WAITING_TTL = 3 * 3600
_room_sweeper_started = False


async def _delete_later(msg: discord.Message, delay: float) -> None:
    await asyncio.sleep(delay)
    try:
        await msg.delete()
    except Exception:
        pass


def _name_ref(p: PlayerState, is_dm: bool = False) -> str:
    """玩家稱呼：頻道對局真人用 @ 提及；DM 對局（私訊看不到別人的 @）與 AI 一律用名字。"""
    if p.is_bot or is_dm:
        return p.username
    return f"<@{p.user_id}>"


def _voice_uid(p: PlayerState) -> str | None:
    """音效用誰的語音包：真人＝他自己選的；電腦＝房主設的「電腦語音」（沒設就不出聲）；掛機＝None（不出聲）。"""
    if p.is_bot:
        from .sfx import AI
        return AI
    if getattr(p, "afk", False):
        return None
    return str(p.user_id)


_hard_mod = None          # 私有的 ai_hard 模組（None＝還沒試過）；匯入失敗記成 False
def _hard():
    """回傳私有的進階電腦模組；沒有這個檔（公開版）就回 None。結果快取。"""
    global _hard_mod
    if _hard_mod is None:
        try:
            from . import ai_hard
            _hard_mod = ai_hard
        except ImportError:
            _hard_mod = False
    return _hard_mod or None


def hard_available() -> bool:
    """這台機器有沒有私有的進階電腦模組；設定面板據此決定要不要放對應按鈕。"""
    return _hard() is not None


def bot_name(level: str | None, lang: str) -> str:
    """電腦玩家的顯示名：普通＝「電腦」（不編號，座位的風位就分得出來）；
    其他種類的電腦若有選用模組提供 bot_name 就用它；沒有模組或舊版沒這個函式就用普通名。"""
    if level == "hard":
        fn = getattr(_hard(), "bot_name", None)
        if fn is not None:
            return fn(lang)
    return i18n.t("bot.name", lang)


def _prepare_seating(gid: str, players_info: list[dict]) -> None:
    """開局前整理名單（就地改，之後每一手都沿用同一份順序）：
    電腦的名字依房間「電腦種類」重新套用（開房後才切換也對）；座位順序隨機洗牌——
    名單第 0 位＝東家（起家），所以起家是隨機的，不再固定是房主。
    引擎的 new_game 不洗牌（基準測試工具要固定座位）。"""
    cfg  = _room_configs.get(gid, {})
    name = bot_name(cfg.get("ai_level"), cfg.get("lang") or i18n.DEFAULT)
    for p in players_info:
        if p.get("is_bot"):
            p["username"] = name
    secrets.SystemRandom().shuffle(players_info)


def _ai_for(gid: str):
    """這局電腦用哪一套（房間設定 ai_level；沒有私有模組就一律普通電腦）。"""
    if _room_configs.get(gid, {}).get("ai_level") == "hard":
        return _hard() or ai_mod
    return ai_mod


def _ai_kan_enabled(gid: str, player) -> bool:
    """這位電腦會不會槓：只有私有的進階電腦才槓（普通電腦從不槓）。"""
    return bool(ai_kan is not None and _hard() is not None and player.is_bot
                and _room_configs.get(gid, {}).get("ai_level") == "hard")


async def _act_sound(gid: str, name: str, p: PlayerState, fallback: str | None = None) -> None:
    """動作音效（打牌、吃碰槓、立直、拔北）：排進播放佇列就回來、不等播完。
    在動作一決定、畫面開始更新**之前**呼叫——聲音和畫面同時出現，程式也不會停下來等聲音。
    （和牌儀式的唸役不走這裡：那邊是文字揭曉一個才唸一個。）"""
    try:
        from . import sfx
        await sfx.play(gid, name, _voice_uid(p), fallback=fallback)
    except Exception:
        pass


def _act_sound_together(gid: str, name: str, players) -> None:
    """幾位玩家「同時」發出同一個動作音效（雙榮一起喊「榮」）：混成一則排進佇列，不等播完。
    sfx.say_together 會等播完，所以丟進背景任務跑——它在第一次等待之前就已排好佇列，
    呼叫端再讓出一次事件迴圈就確定排進去了，之後畫面更新時聲音已在播。"""
    try:
        from . import sfx
        task = asyncio.ensure_future(sfx.say_together(gid, name, [_voice_uid(p) for p in players]))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
    except Exception:
        pass


async def _draw_sound(gid: str, name: str, p: PlayerState | None = None) -> None:
    """流局語音：p＝宣告者（九種九牌，用他的語音包），否則用桌面（房主）的包；
    包裡沒有這個流局的專屬檔就退回 ryuukyoku。"""
    try:
        from . import sfx
        if p is not None:
            await sfx.play(gid, name, _voice_uid(p), fallback="ryuukyoku")
        else:
            await sfx.play_table(gid, name, fallback="ryuukyoku")
    except Exception:
        pass


def _start_points(config: dict, is_sanma: bool) -> int:
    """這桌的起始點數：房間自訂的優先，否則依規則集（預設／天鳳／雀魂／M聯盟 25000（三麻 35000）、WRC 30000）。"""
    return config.get("start_points") or \
        rulesets.resolve({**config, "is_sanma": is_sanma}).for_mode(is_sanma)["start"]


def _is_renhou(p: PlayerState, any_call: bool) -> bool:
    """人和條件：閒家在自己第一次摸牌之前榮和（還沒打過牌）、且場上尚無任何鳴牌（含暗槓）。"""
    return (not p.is_dealer) and not p.discards and not any_call


def _is_nagashi(p: PlayerState) -> bool:
    """流局滿貫資格：牌河非空、沒有捨牌被鳴走，且全為么九牌（1/9/字牌）。"""
    if not p.discards or getattr(p, "discard_taken", False):
        return False
    return all(t.suit in (Suit.WIND, Suit.DRAGON) or t.value in (1, 9) for t in p.discards)


def _standings_lines(rows, lang: str) -> str:
    """最終順位文字（依語言）。"""
    medals = ["🥇", "🥈", "🥉", "4️⃣"]
    out = [f"# {i18n.t('standings.title', lang)}", ""]
    for r in rows:
        sign = "＋" if r.total_pt >= 0 else "－"
        out.append(
            f"{medals[r.rank - 1]} **{i18n.t('standings.rank', lang, rank=r.rank)}**　{r.username}"
            f"　{r.score} {i18n.t('score.point', lang)}　｜　"
            f"{i18n.t('standings.settle', lang)} {sign}{abs(r.total_pt):.1f}"
        )
    return "\n".join(out)


def _thread_langs(public, private: dict, lang: str = i18n.DEFAULT) -> list:
    """回傳 [(討論串, 語言)]：公開串用房間語言 lang，各私人串用該玩家語言。"""
    targets = [(public, lang)]
    for uid, pt in private.items():
        targets.append((pt, i18n.get_user_lang(uid)))
    return targets


_skin_cache: dict[str, str] = {}   # uid → 牌風偏好（省 DB 查詢；/mahjong skin 會清掉）


def _apply_skin(uid: str) -> None:
    """依玩家偏好設定當前渲染牌風（私人面板／牌河／出牌鈕用；公開畫面維持預設）。"""
    sk = _skin_cache.get(uid)
    if sk is None:
        sk = db.get_user_skin(uid) or "default"
        _skin_cache[uid] = sk
    T.set_skin(sk)


def _guild_category(guild, channel=None) -> discord.CategoryChannel | None:
    """對局頻道要開在哪個大廳類別：開房的頻道屬於哪個大廳就用它的，否則第一個大廳；
    沒建過大廳＝None（沿用討論串模式）。"""
    if guild is None:
        return None
    try:
        from . import hubs
        h = hubs.of_channel(guild.id, channel) or (hubs.all_hubs(guild.id) or [None])[0]
        cid = (h or {}).get("category_id")
        if cid:
            c = guild.get_channel(int(cid))
            if isinstance(c, discord.CategoryChannel):
                return c
    except Exception:
        pass
    return None


async def _player_member(guild, uid: str):
    """拿玩家的 Member（私人頻道 overwrites 用）：先查快取、再 fetch。"""
    m = guild.get_member(int(uid))
    if m is None:
        m = await guild.fetch_member(int(uid))
    return m


async def _player_dm(uid: str):
    """拿玩家的 DM 頻道（手牌面板走私訊用）。"""
    if BOT is None:
        raise RuntimeError("BOT 未設定")
    user = BOT.get_user(int(uid))
    if user is None:
        user = await BOT.fetch_user(int(uid))
    return user.dm_channel or await user.create_dm()


class MsgGroup:
    """一組連續的訊息（標頭＋每家一則…）。sync() 只編輯「內容真的變了」的那幾則，
    打一張牌通常只動一家＋標頭，省 Discord 的編輯額度。"""

    def __init__(self, msgs, texts=None):
        self.msgs = list(msgs)
        self.texts = list(texts) if texts else [None] * len(self.msgs)   # 各則上次送出的內容

    @classmethod
    async def send(cls, channel, texts, view=None) -> "MsgGroup":
        """依序把 texts 各發成一則（view 掛在最後一則）。"""
        msgs = []
        for i, tx in enumerate(texts):
            kw = {"view": view} if (view is not None and i == len(texts) - 1) else {}
            msgs.append(await channel.send(tx, **kw))
        return cls(msgs, texts)

    def edit_jobs(self, texts) -> list:
        """要編輯的協程清單（只含內容有變的）；成功才記下新內容，失敗下次會再試。"""
        jobs = []
        for i, (m, tx) in enumerate(zip(self.msgs, texts)):
            if m is None or self.texts[i] == tx:
                continue

            async def _one(i=i, m=m, tx=tx):
                try:
                    await m.edit(content=tx)
                    self.texts[i] = tx
                except Exception:
                    pass
            jobs.append(_one())
        return jobs

    async def sync(self, texts) -> None:
        await asyncio.gather(*self.edit_jobs(texts))

    async def delete(self) -> None:
        for m in self.msgs:
            if m is not None:
                try:
                    await m.delete()
                except Exception:
                    pass


async def setup_channels(gid: str, cat: discord.CategoryChannel, gs: GameState,
                         watch: bool = False) -> None:
    """0.7 類別模式：對局開在類別裡的文字頻道（公開聊天/牌桌＋每人私人頻道或 DM）。"""
    rlang = _room_configs.get(gid, {}).get("lang", i18n.DEFAULT)
    guild = cat.guild
    _tag = rooms.tag(gid)
    over_pub = {
        guild.me: discord.PermissionOverwrite(
            view_channel=True, send_messages=True, manage_channels=True,
            manage_messages=True),
    }
    if watch:   # 觀戰牌桌：唯讀（聊天請去語音／大廳）
        over_pub[guild.default_role] = discord.PermissionOverwrite(send_messages=False)
    public = await guild.create_text_channel(
        ("🀄" if watch else "💬") + f"雀月房-{_tag}",
        category=cat, overwrites=over_pub, reason="Suzume Tsuk 對局頻道")
    if watch:
        board_msg = await MsgGroup.send(public, board_parts(gs, rlang) + [board_status_text("")],
                                        view=make_board_view(gid, rlang))
    else:
        _ev = discord.ui.View(timeout=None)
        _ev.add_item(EndGameButton(gid, rlang))
        await public.send(i18n.t("thread.chat_hint", rlang), view=_ev)
        board_msg = None

    private: dict[str, discord.abc.Messageable] = {}
    hand_msg: dict[str, discord.Message] = {}
    river_msg: dict[str, discord.Message] = {}
    dm_uids = _room_configs.get(gid, {}).get("dm_uids", set())   # 這一場選了 DM 的玩家
    for p in gs.players:
        if p.is_bot:
            continue
        _lang = i18n.get_user_lang(p.user_id)
        pt = None
        if p.user_id in dm_uids:            # 大廳裡選了「📩 DM」：面板走私訊
            try:
                pt = await _player_dm(p.user_id)
            except Exception as e:
                print(f"[channels] {p.username} DM 失敗（{e}），改用私人頻道")
        if pt is None:
            member = await _player_member(guild, p.user_id)
            over = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                member: discord.PermissionOverwrite(view_channel=True, send_messages=True),
                guild.me: discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, manage_channels=True,
                    manage_messages=True),
            }
            pt = await guild.create_text_channel(
                f"🀫{i18n.t('thread.hand', _lang, name=p.username)}-{_tag}",
                category=cat, overwrites=over, reason="Suzume Tsuk 手牌頻道")
        private[p.user_id] = pt
        _apply_skin(p.user_id)
        river_msg[p.user_id] = await MsgGroup.send(pt, river_parts(gs, _lang))
        hm = await pt.send(make_hand_panel(p, i18n.t("panel.waiting_start", _lang), lang=_lang),
                           view=make_hand_view(gid, _lang))
        hand_msg[p.user_id] = hm

    _threads[gid] = {
        "public": public, "board_msg": board_msg, "is_channels": True,
        "private": private, "hand_msg": hand_msg, "river_msg": river_msg,
        "result_msg": None,
    }
    _thread_game[public.id] = gid
    for pt in private.values():
        _thread_game[pt.id] = gid


async def setup_threads(gid: str, channel: discord.TextChannel, gs: GameState,
                        watch: bool = False) -> None:
    """建立公開討論串 + 每位真人玩家的私人討論串。
    watch=True（觀戰）：公開串當牌桌；否則當聊天/和牌資訊串（牌桌資訊改用按鈕看）。
    0.7：伺服器若建過類別（/setup create），改走類別內文字頻道模式。"""
    cat = _guild_category(getattr(channel, "guild", None), channel)
    if cat is not None:
        await setup_channels(gid, cat, gs, watch=watch)
        return
    rlang = _room_configs.get(gid, {}).get("lang", i18n.DEFAULT)   # 公開牌桌顯示語言
    if watch:
        public = await channel.create_thread(
            name=f"🀄 {rooms.label(gid)}　{gs.round_label}",
            type=discord.ChannelType.public_thread,
        )
        board_msg = await MsgGroup.send(public, board_parts(gs, rlang) + [board_status_text("")],
                                        view=make_board_view(gid, rlang))
    else:
        public = await channel.create_thread(
            name=f"💬 {rooms.label(gid)}　{gs.round_label}",
            type=discord.ChannelType.public_thread,
        )
        _ev = discord.ui.View(timeout=None)
        _ev.add_item(EndGameButton(gid, rlang))
        await public.send(i18n.t("thread.chat_hint", rlang), view=_ev)
        board_msg = None

    private: dict[str, discord.Thread] = {}
    hand_msg: dict[str, discord.Message] = {}
    river_msg: dict[str, discord.Message] = {}
    for p in gs.players:
        if p.is_bot:
            continue
        try:
            _suffix = f" {rooms.tag(gid)}" if rooms.room_no(gid) else ""
            _lang = i18n.get_user_lang(p.user_id)
            pt = await channel.create_thread(
                name=f"🀫 {i18n.t('thread.hand', _lang, name=p.username)}{_suffix}",
                type=discord.ChannelType.private_thread,
                invitable=False,
            )
            try:
                await pt.add_user(discord.Object(id=int(p.user_id)))
            except Exception:
                pass
            private[p.user_id] = pt
            _apply_skin(p.user_id)
            # 牌河獨立一則訊息（放面板上方），手牌面板另一則——避免合併超過 2000 字上限
            river_msg[p.user_id] = await MsgGroup.send(pt, river_parts(gs, _lang))
            hm = await pt.send(make_hand_panel(p, i18n.t("panel.waiting_start", _lang), lang=_lang),
                               view=make_hand_view(gid, _lang))
            hand_msg[p.user_id] = hm
        except Exception as e:
            print(f"[threads] 建立 {p.username} 私人討論串失敗：{e}")

    _threads[gid] = {
        "public": public, "board_msg": board_msg,
        "private": private, "hand_msg": hand_msg, "river_msg": river_msg,
        "result_msg": None,   # 上一局和牌/流局訊息（換局時刪除）
    }
    # 討論串 → gid（讓指令能在討論串內使用）
    _thread_game[public.id] = gid
    for pt in private.values():
        _thread_game[pt.id] = gid


def _cleanup(gid: str, channel_id: str) -> None:
    try:                       # 比賽的桌被中途關掉＝這桌作廢，等主辦決定重打或不打
        from . import tournament
        tournament.on_cleanup(gid)
    except Exception as e:
        print(f"[tournament] 清理比賽桌失敗：{e!r}")
    spectate.finish(gid)       # 觀戰紀錄與頻道留到延遲播完才清（已結束過＝不動作）
    gs = _games.pop(gid, None)
    if gs:
        for p in gs.players:
            _user_game.pop(p.user_id, None)
            _input_queues.pop(p.user_id, None)
            _input_thread.pop(p.user_id, None)
    th = _threads.get(gid)
    if th:
        pub = th.get("public")
        if pub:
            _thread_game.pop(pub.id, None)
        for pt in th.get("private", {}).values():
            _thread_game.pop(pt.id, None)
        vc = th.get("voice")               # 語音房文字區（供 /end 用）的對照也要清
        if vc is not None:
            _thread_game.pop(vc.id, None)
    _waiting.pop(gid, None)
    _room_owners.pop(gid, None)
    _room_configs.pop(gid, None)
    _game_tasks.pop(gid, None)
    _action_logs.pop(gid, None)
    for _k in [k for k in _auto_modes if k[0] == gid]:   # 這場牌局的自動操作設定
        _auto_modes.pop(_k, None)
    _lobbies.pop(gid, None)
    _threads.pop(gid, None)
    rooms.unregister(gid)
    if _channel_games.get(channel_id) == gid:
        del _channel_games[channel_id]


async def _delete_announce(th: dict) -> None:
    """刪除主頻道的開局公告訊息。"""
    ann = th.get("announce")
    if ann is not None:
        try:
            await ann.delete()
        except Exception:
            pass


async def _archive_threads(th: dict) -> None:
    """對局結束後封存討論串，並刪除開局公告。"""
    await _delete_announce(th)
    threads = [th.get("public")] + list(th.get("private", {}).values())
    for t in threads:
        if t is None:
            continue
        try:
            await t.edit(archived=True, locked=True)
        except Exception:
            pass


def _deletable_surfaces(th: dict) -> list:
    """可刪除的對局面（討論串或文字頻道）；DM 頻道不可刪、直接略過。"""
    out = []
    for t in [th.get("public")] + list(th.get("private", {}).values()):
        if t is None or isinstance(t, discord.DMChannel):
            continue
        out.append(t)
    return out


async def _delete_threads(th: dict) -> int:
    """刪除對局的所有討論串／頻道與開局公告（用於 /end 強制結束）。回傳刪除失敗的數量。"""
    await _leave_voice_room(th)
    await _delete_announce(th)
    failed = 0
    for t in _deletable_surfaces(th):
        try:
            await t.delete()
        except Exception as e:
            failed += 1
            print(f"[threads] 刪除討論串/頻道失敗（{getattr(t, 'name', '?')}）：{e!r}"
                  f"　← 多半是機器人缺『管理討論串／管理頻道』權限")
    return failed


async def _delete_threads_later(th: dict, delay: float = 60.0) -> None:
    """對局自然結束後，保留一段時間讓大家看結果，再刪除討論串／頻道。"""
    await asyncio.sleep(delay)
    for t in _deletable_surfaces(th):
        try:
            await t.delete()
        except Exception:
            pass


def _schedule_delete_threads(th: dict, delay: float = 60.0) -> None:
    """排程延遲刪除討論串／頻道，並保留任務參考避免被 GC。"""
    task = asyncio.create_task(_delete_threads_later(th, delay))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


class RoomDeleteButton(discord.ui.Button):
    """對局結束訊息上的「立即刪除頻道」按鈕（不按也會自動刪）。"""
    def __init__(self, th: dict, lang: str):
        super().__init__(style=discord.ButtonStyle.danger,
                         label=i18n.t("room.delete_now", lang))
        self._th = th

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.response.defer()
        except Exception:
            pass
        for t in _deletable_surfaces(self._th):
            try:
                await t.delete()
            except Exception:
                pass


def save_surfaces(gid: str) -> None:
    """把這局建立的頻道／討論串、語音房、開局公告的 ID 存進房間設定（DB）。
    機器人重啟後記憶體裡沒有這些物件，「中斷→結束／繼續」時靠這份紀錄把舊的頻道收掉。"""
    th, config = _threads.get(gid), _room_configs.get(gid)
    if th is None or config is None:
        return
    ann = th.get("announce")
    config["surfaces"] = {
        "channels": [t.id for t in _deletable_surfaces(th)] + spectate.channel_ids(gid),
        "voice": th["voice"].id if th.get("voice") is not None else None,
        "announce": [ann.channel.id, ann.id] if ann is not None else None,
    }
    try:
        db.set_room_config(gid, config)
    except Exception as e:
        print(f"[surfaces] {gid} 保存頻道紀錄失敗：{e}")


async def purge_saved_surfaces(guild: discord.Guild | None, config: dict, voice: bool = True) -> None:
    """依 save_surfaces 的紀錄刪除舊的對局頻道（重啟後用）。voice＝連語音房一起刪（繼續對局時保留）。"""
    rec = (config or {}).get("surfaces") or {}
    if guild is None or not rec:
        return

    async def _get(cid):
        try:
            return guild.get_channel_or_thread(int(cid)) or await guild.fetch_channel(int(cid))
        except Exception:
            return None

    for cid in rec.get("channels") or []:
        ch = await _get(cid)
        if ch is not None:
            try:
                await ch.delete()
            except Exception as e:
                print(f"[surfaces] 刪除舊頻道 {cid} 失敗：{e!r}")
    ann = rec.get("announce")
    if ann:
        ch = await _get(ann[0])
        if ch is not None:
            try:
                await ch.get_partial_message(int(ann[1])).delete()
            except Exception:
                pass
    if voice and rec.get("voice"):
        vc = await _get(rec["voice"])
        if vc is not None:
            try:
                from . import sfx
                await sfx.leave(guild, vc)
            except Exception:
                pass
            try:
                await vc.delete()
            except Exception as e:
                print(f"[surfaces] 刪除舊語音房 {rec['voice']} 失敗：{e!r}")


async def _leave_voice_room(th: dict) -> None:
    """對局結束的語音收尾：離開語音＋（語音配對房）直接刪除語音頻道。"""
    vc = th.get("voice")
    if vc is None:
        return
    try:
        from . import sfx
        await sfx.leave(vc.guild, vc)
    except Exception:
        pass
    try:
        from . import voice as _voice
        await _voice.cleanup_room(vc)
    except Exception:
        pass


async def force_end(gid: str) -> int:
    """強制結束對局（房主本人或房主同意後）：關 DB、停迴圈、清大廳訊息、
    各對局面貼「房間已關閉」後全部刪除。回傳刪除失敗數。"""
    lang  = _room_configs.get(gid, {}).get("lang", i18n.DEFAULT)
    gs    = _games.get(gid)
    task  = _game_tasks.get(gid)
    th    = _threads.get(gid)
    lobby = _lobbies.get(gid)
    closed = i18n.t("msg.room_closed", lang)
    parent_cid = next((c for c, g in _channel_games.items() if g == gid), gid)
    if gs is not None:
        try:
            db.finish_game(gid, gs.to_dict())
        except Exception as e:
            print(f"[end] finish_game 失敗：{e}")
    if lobby is not None:
        try:
            lobby.stop()
        except Exception:
            pass
        lm = getattr(lobby, "lobby_message", None)
        if lm:
            try:
                await lm.delete()
            except Exception:
                pass
    if th:
        await _delete_announce(th)
    if task and not task.done():
        task.cancel()
    failed = 0
    if th:
        for t in [th.get("public")] + list(th.get("private", {}).values()):
            if t is None:
                continue
            try:
                await t.send(closed)
            except Exception:
                pass
        if not th.get("is_dm"):
            await asyncio.sleep(3)
            failed = await _delete_threads(th)
    await spectate.close(gid)
    _cleanup(gid, parent_cid)
    return failed


def list_rooms(guild_id: str | None = None) -> list[dict]:
    """列出目前所有對局／等待房（供後台偵測與清理）。guild_id 指定則只列該伺服器。
    回傳每筆：gid, room_no, status(playing/waiting), channel_id, humans(list), ai(int), age_s。"""
    now  = time.time()
    meta = rooms.all_meta()
    gids = set(_games) | set(_lobbies) | set(_waiting) | set(meta)
    out  = []
    for gid in gids:
        rm = meta.get(gid)
        if guild_id is not None and (rm is None or rm.guild_id != str(guild_id)):
            continue
        playing = gid in _games
        if playing:
            humans = [p.username for p in _games[gid].players if not p.is_bot]
            ai     = sum(1 for p in _games[gid].players if p.is_bot)
        else:
            wl     = _waiting.get(gid, [])
            humans = [w["username"] for w in wl if not w.get("is_bot")]
            ai     = sum(1 for w in wl if w.get("is_bot"))
        cid = rm.channel_id if rm else next((c for c, g in _channel_games.items() if g == gid), None)
        out.append({
            "gid": gid, "room_no": rm.room_no if rm else None,
            "status": "playing" if playing else "waiting",
            "channel_id": cid, "humans": humans, "ai": ai,
            "age_s": (now - rm.created_at) if rm else None,
        })
    out.sort(key=lambda r: (r["room_no"] is None, r["room_no"] or 0))
    return out


async def sweep_stale_rooms() -> int:
    """刪掉「等待中」超過 WAITING_TTL 沒開打的房（開了沒人加入就擺著的）。回傳刪除數。"""
    now  = time.time()
    meta = rooms.all_meta()
    stale = []
    for gid in list(_lobbies):
        if gid in _games:                       # 已開打＝不是等待
            continue
        rm  = meta.get(gid)
        age = (now - rm.created_at) if rm else WAITING_TTL + 1
        if age > WAITING_TTL:
            stale.append(gid)
    for gid in stale:
        try:
            await force_end(gid)
        except Exception as e:
            print(f"[sweep] 刪除逾時等待房 {gid} 失敗：{e!r}")
    if stale:
        print(f"[sweep] 清除 {len(stale)} 個逾時等待房（>{WAITING_TTL//3600} 小時）")
    return len(stale)


def start_room_sweeper(interval: float = 600.0) -> None:
    """啟動等待房清掃器（重複呼叫只會啟動一次）。由 on_ready 呼叫。"""
    global _room_sweeper_started
    if _room_sweeper_started:
        return
    _room_sweeper_started = True

    async def _loop():
        while True:
            await asyncio.sleep(interval)
            try:
                await sweep_stale_rooms()
            except Exception as e:
                print(f"[sweep] 房間清掃失敗：{e!r}")

    asyncio.create_task(_loop())


class _EndApproveButton(discord.ui.Button):
    def __init__(self, gid: str, lang: str):
        super().__init__(style=discord.ButtonStyle.danger,
                         label=i18n.t("end.approve", lang))
        self._gid = gid

    async def callback(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        if _room_owners.get(self._gid) != uid:
            await interaction.response.send_message(
                i18n.t("end.host_only", i18n.get_user_lang(uid)), ephemeral=True)
            return
        try:
            await interaction.response.defer()
        except Exception:
            pass
        try:
            await interaction.message.delete()
        except Exception:
            pass
        await force_end(self._gid)


class _EndDenyButton(discord.ui.Button):
    def __init__(self, gid: str, lang: str):
        super().__init__(style=discord.ButtonStyle.secondary,
                         label=i18n.t("end.deny", lang))
        self._gid = gid
        self._lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        if _room_owners.get(self._gid) != uid:
            await interaction.response.send_message(
                i18n.t("end.host_only", i18n.get_user_lang(uid)), ephemeral=True)
            return
        try:
            await interaction.response.edit_message(
                content=i18n.t("end.denied", self._lang), view=None)
        except Exception:
            pass


def end_request_view(gid: str, lang: str) -> discord.ui.View:
    """非房主請求結束時，附在請求訊息上的「同意結束／繼續打」按鈕（限房主）。"""
    v = discord.ui.View(timeout=180)
    v.add_item(_EndApproveButton(gid, lang))
    v.add_item(_EndDenyButton(gid, lang))
    return v


class AfkBackButton(discord.ui.Button):
    """被電腦代打時，本人按此接回座位（發在該玩家的私人手牌串）。"""
    def __init__(self, gid: str, uid: str, lang: str):
        super().__init__(style=discord.ButtonStyle.success, label=i18n.t("msg.back_btn", lang))
        self._gid = gid
        self._uid = str(uid)

    async def callback(self, interaction: discord.Interaction) -> None:
        ulang = i18n.get_user_lang(interaction.user.id, interaction.guild_id, interaction.channel)
        if str(interaction.user.id) != self._uid:
            await interaction.response.send_message(i18n.t("msg.back_not_yours", ulang), ephemeral=True)
            return
        gs = _games.get(self._gid)
        p  = next((pp for pp in gs.players if pp.user_id == self._uid), None) if gs else None
        if p is None or not getattr(p, "afk", False):
            await interaction.response.send_message(i18n.t("msg.back_not_afk", ulang), ephemeral=True)
            return
        p.afk = False
        p.afk_count = 0
        try:
            await interaction.response.edit_message(view=None)   # 拿掉按鈕
        except Exception:
            pass
        try:
            await interaction.followup.send(i18n.t("msg.back_ok", ulang), ephemeral=True)
        except Exception:
            pass
        pub = (_threads.get(self._gid) or {}).get("public")
        if pub is not None:
            try:
                await pub.send(i18n.t("msg.player_back",
                                      _room_configs.get(self._gid, {}).get("lang", i18n.DEFAULT),
                                      name=p.username))
            except Exception:
                pass


class EndGameButton(discord.ui.Button):
    """對局公開面上的「結束遊戲」按鈕：房主按＝直接結束；其他玩家按＝發房主同意請求。"""
    def __init__(self, gid: str, lang: str):
        super().__init__(style=discord.ButtonStyle.secondary,
                         label=i18n.t("end.btn", lang))
        self._gid = gid
        self._lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        gid  = self._gid
        uid  = str(interaction.user.id)
        lg   = i18n.get_user_lang(uid)
        gs   = _games.get(gid)
        if gs is None and gid not in _waiting:
            try:                         # 對局剛結束：這則訊息所在的語音房／頻道可能正在被刪
                await interaction.response.send_message(i18n.t("msg.no_game", lg), ephemeral=True)
            except discord.HTTPException:
                pass
            return
        if gs is not None:
            participants = {p.user_id for p in gs.players if not p.is_bot}
        else:
            participants = {w["user_id"] for w in _waiting.get(gid, []) if not w.get("is_bot")}
        if uid not in participants:
            await interaction.response.send_message(i18n.t("end.players_only", lg), ephemeral=True)
            return
        host = _room_owners.get(gid)
        if uid == host:
            try:
                await interaction.response.defer()
            except Exception:
                pass
            await force_end(gid)
            return
        await interaction.response.send_message(
            i18n.t("end.request", self._lang,
                   name=interaction.user.display_name, host=f"<@{host}>"),
            view=end_request_view(gid, self._lang))


async def _finish_channels(th: dict, lang: str = i18n.DEFAULT, delay: float = 300.0) -> None:
    """0.7 類別模式收尾：公開頻道＋每位玩家自己的手牌頻道都發「對局已結束」＋刪除按鈕（各用自己的語言），
    幾分鐘後自動刪全部頻道。玩家多半停在自己的手牌頻道，按鈕只放公開頻道會找不到。"""
    await _leave_voice_room(th)
    await _delete_announce(th)
    surfaces = [(th.get("public"), lang)] + [
        (pt, i18n.get_user_lang(uid)) for uid, pt in th.get("private", {}).items()
        if not isinstance(pt, discord.DMChannel)]
    for ch, lg in surfaces:
        if ch is None:
            continue
        try:
            v = discord.ui.View(timeout=None)
            v.add_item(RoomDeleteButton(th, lg))
            await ch.send(i18n.t("room.ended", lg, min=int(delay // 60)), view=v)
        except Exception:
            pass
    _schedule_delete_threads(th, delay)


#  0.2 討論串：打字輸入解析 + 反應收集 + 對局迴圈
# ═══════════════════════════════════════════════════════════════

def _hand_panel(gid: str, player, *args, lang: str = i18n.DEFAULT, **kw) -> str:
    """手牌面板文字；本人開了任何「⚙️ 自動」時，底下多一行小標記（例：🤖 自動：摸切／和牌）。"""
    txt = make_hand_panel(player, *args, lang=lang, **kw)
    mk = auto_marker(gid, player.user_id, lang)
    return f"{txt}\n{mk}" if mk else txt


def _kita_giri(player) -> str:
    """拔北是摸切還是手切：剛摸到的牌就是北（拔的是這張）＝摸切，否則拔手上的北＝手切。
    手上同時有北、剛摸的也是北時算摸切（兩張一樣，拔哪張結果相同）。"""
    d = player.drawn_tile
    return "action.tsumogiri" if (d is not None and d.suit == Suit.WIND and d.value == 4) else "action.tegiri"


def _parse_turn_input(raw, player, can_tsumo, can_riichi, kita_ok, ankan_opts):
    """解析玩家輪到時打的字 → (ok, (action, arg), err)。"""
    s = raw.strip()
    low = s.lower()
    if low in ("tsumo", "自摸", "zimo", "ツモ", "つも"):
        return (True, ("tsumo", None), "") if can_tsumo else (False, None, "msg.cant_tsumo")
    if low in ("!n", "n!", "拔北", "kita", "北抜き", "北抜"):
        return (True, ("kita", None), "") if kita_ok else (False, None, "msg.cant_kita")
    if low.startswith(("riichi", "reach")) or s.startswith(("立直", "リーチ")):
        rest = s
        for kw in ("riichi", "reach", "立直", "リーチ", "RIICHI", "Reach"):
            rest = rest.replace(kw, "")
        rest = rest.strip()
        if not can_riichi:
            return (False, None, "msg.cant_riichi")
        t = parse_tile(rest, player.hand, player.drawn_tile)
        if not t:
            return (False, None, "msg.riichi_need_tile")
        test = list(player.hand)
        dt = player.drawn_tile
        if t == dt:
            dt = None
        elif t in test:
            test.remove(t)
        if not is_tenpai(test + ([dt] if dt else [])):
            return (False, None, "msg.riichi_not_tenpai")
        return (True, ("riichi", t), "")
    if s.startswith(("暗槓", "暗槓")) or low.startswith("ankan"):
        rest = s
        for kw in ("暗槓", "暗槓", "ankan", "ANKAN"):
            rest = rest.replace(kw, "")
        rest = rest.strip()
        t = parse_tile(rest, player.hand, player.drawn_tile) if rest else (ankan_opts[0] if ankan_opts else None)
        if t and any(o.suit == t.suit and o.value == t.value for o in ankan_opts):
            return (True, ("ankan", t), "")
        return (False, None, "msg.cant_ankan")
    t = parse_tile(s, player.hand, player.drawn_tile)
    if t:
        return (True, ("discard", t), "")
    return (False, None, "msg.unknown_input")


async def collect_reactions_t(gs, gid, discard_tile, from_seat, thinking_time,
                              furiten_perm, furiten_temp, kan_ok=True, sancha_abort=True, kan_count=0,
                              multi_ron="double", any_call=False):
    """討論串版反應收集：在各玩家私人討論串貼提示、等打字。回傳 (choice, uid, extra) 或 None。
    kan_ok＝還能槓（場上未滿四槓）；kan_count＝目前槓數（進階電腦判斷大明槓用）；sancha_abort＝三家和算途中流局（關閉＝三家都和）；
    multi_ron＝一炮多響的處理（"double"／"triple"／"atamahane"，見 rulesets）；any_call＝本局是否已有人鳴牌（人和判斷用）。
    頭跳（atamahane）時回傳 ("ron", uid, 被略過的榮和者 uid 清單)，其餘情況 ron 的 extra 為 None。"""
    th        = _threads.get(gid, {})
    private   = th.get("private", {})
    next_seat = (from_seat + 1) % len(gs.players)
    from_name = gs.players[from_seat].username

    call_ok = gs.tiles_left > 0    # 河底牌（牌山摸完後的最後一張捨牌）只能榮和，不能吃碰槓
    results = []   # (priority, seat, choice, extra)
    candidates = []
    for p in gs.players:
        if p.seat == from_seat:
            continue
        if p.is_bot:
            if ai_should_ron(gs, p, discard_tile, furiten_perm, furiten_temp,
                             is_renhou=_is_renhou(p, any_call)):
                results.append((0, p.seat, "ron", None))
            elif call_ok and not p.riichi:      # 只在鳴了會變快、而且還有役可做時才碰／吃
                if kan_ok and _ai_kan_enabled(gs.game_id, p) and ai_kan.minkan_choice(gs, p, discard_tile, kan_count):
                    results.append((1, p.seat, "kan", None))   # 進階電腦的大明槓（優先序同碰）
                    continue
                chi_opts = (get_chi_options(p.hand, discard_tile)
                            if (p.seat == next_seat and not gs.is_sanma) else [])
                dec = _ai_for(gs.game_id).call_choice(gs, p, discard_tile, chi_opts)
                if dec:
                    kind, extra = dec
                    results.append((1 if kind == "pon" else 2, p.seat, kind, extra))
            continue
        if getattr(p, "afk", False):   # 掛機：不問鳴牌／榮和，直接放過
            continue
        ron_ok = (not is_furiten(p, furiten_perm, furiten_temp)) and \
                 evaluate_win(gs, p, discard_tile, is_tsumo=False, is_renhou=_is_renhou(p, any_call)) is not None
        auto = auto_flags(gid, p.user_id)
        if ron_ok and auto.get("win"):   # 自動和牌：直接榮和，不跳提示（結算和手動按榮和走同一條路）
            results.append((0, p.seat, "ron", None))
            continue
        actions, chi_opts = [], []
        if ron_ok:
            actions.append("ron")
        if call_ok and not p.riichi and not auto.get("nocall"):   # 立直後不能副露（碰／吃／槓），只能榮和；「不吃碰槓」同樣只留榮和
            if count_tiles(p.hand, discard_tile) >= 2:
                actions.append("pon")
            if kan_ok and count_tiles(p.hand, discard_tile) >= 3:
                actions.append("kan")
            if p.seat == next_seat and not gs.is_sanma:
                chi_opts = get_chi_options(p.hand, discard_tile)
                if chi_opts:
                    actions.append("chi")
        if actions:
            candidates.append((p, actions, chi_opts))

    async def ask(p, actions, chi_opts):
        pt = private.get(p.user_id)
        if not pt:
            return None
        uid = p.user_id
        lang_p = i18n.get_user_lang(uid)
        _apply_skin(uid)   # 提示的牌面依觀看者牌風
        fut = asyncio.get_event_loop().create_future()
        view = discord.ui.View(timeout=thinking_time + 5)

        def add_btn(label, style, choice, extra):
            b = discord.ui.Button(label=label, style=style)
            async def cb(inter):
                if str(inter.user.id) != uid:
                    await inter.response.send_message(
                        i18n.t("msg.not_your_reaction", i18n.get_user_lang(inter.user.id)), ephemeral=True)
                    return
                if not fut.done():
                    fut.set_result((choice, extra))
                try:                    # 按下立刻收掉按鈕、只留所選（不要等整個反應窗結束才消失）
                    await inter.response.edit_message(content=f"✅ {label}", view=None)
                except Exception:
                    pass
            b.callback = cb
            view.add_item(b)

        CIRC = "①②③④⑤"
        # 吃的候選組合：牌面寫在訊息裡（放大），不塞進按鈕
        chi_combos = []
        for t1, t2 in chi_opts:
            srt = sorted([t1, t2, discard_tile], key=lambda t: (t.suit, t.value))
            chi_combos.append(T.render(srt))

        # 順序：吃、碰、槓、榮和、跳過（依玩家語言）
        _chi = i18n.t("action.chi", lang_p)
        if "chi" in actions:
            for idx, (t1, t2) in enumerate(chi_opts):
                lbl = _chi if len(chi_opts) == 1 else f"{_chi}{CIRC[idx]}"
                add_btn(lbl, discord.ButtonStyle.success, "chi", (t1, t2))  # 綠
        if "pon" in actions:
            add_btn(i18n.t("action.pon", lang_p), discord.ButtonStyle.primary, "pon", None)   # 藍
        if "kan" in actions:
            add_btn(i18n.t("action.kan", lang_p), discord.ButtonStyle.primary, "kan", None)   # 藍
        if "ron" in actions:
            add_btn(i18n.t("action.ron", lang_p), discord.ButtonStyle.danger, "ron", None)    # 紅
        add_btn(i18n.t("action.skip", lang_p), discord.ButtonStyle.secondary, "skip", None)   # 灰

        def prompt_text(rem):
            _apply_skin(uid)   # 倒數/按鈕回呼可能在別的 context
            lines = [i18n.t("react.discarded", lang_p, who=from_name), f"# {T.of(discard_tile)}"]
            if len(chi_combos) == 1:
                lines.append(i18n.t("react.chi_combo", lang_p, combo=chi_combos[0]))
            else:
                for idx, cmb in enumerate(chi_combos):
                    lines.append(i18n.t("react.chi_combo_n", lang_p, circ=CIRC[idx], combo=cmb))
            lines.append(i18n.t("react.choose", lang_p, n=rem))
            return "\n".join(lines)

        try:
            prompt_msg = await pt.send(prompt_text(int(thinking_time)), view=view)
        except Exception:
            return None

        async def cd():                 # 倒數；一選定就停，免得蓋回選擇後的畫面
            rem = int(thinking_time)
            while rem > 0 and not fut.done():
                await asyncio.sleep(1)
                rem -= 1
                if fut.done():
                    break
                try:
                    await prompt_msg.edit(content=prompt_text(rem))
                except Exception:
                    pass

        cd_task = asyncio.create_task(cd())
        try:
            res = await asyncio.wait_for(fut, timeout=thinking_time)
        except asyncio.TimeoutError:
            res = ("skip", None)
        finally:
            cd_task.cancel()
        try:
            await prompt_msg.delete()
        except Exception:
            pass
        choice, extra = res
        if choice == "skip":
            return None
        pr = {"ron": 0, "pon": 1, "kan": 1, "chi": 2}.get(choice, 9)
        return (pr, p.seat, choice, extra)

    if candidates:
        human = await asyncio.gather(*[ask(p, a, c) for p, a, c in candidates])
        results.extend(r for r in human if r is not None)

    if not results:
        return None
    n = len(gs.players)
    rons = [r for r in results if r[2] == "ron"]
    rons.sort(key=lambda x: (x[1] - from_seat - 1) % n)   # 依頭跳排序（最近下家在前）
    # 頭跳（M聯盟／WRC）：一炮多響時只有離放銃者最近的下家和牌，其餘人被略過（結果以 extra 帶回，免得被當成「放過」）
    if len(rons) >= 2 and multi_ron == "atamahane":
        return ("ron", gs.players[rons[0][1]].user_id, [gs.players[r[1]].user_id for r in rons[1:]])
    # 三家和：同一張捨牌被三家同時榮和 → 途中流局（關閉途中流局或規則允許三響時＝三家都和，走下面多家榮和）
    if len(rons) >= 3 and sancha_abort and multi_ron != "triple":
        return ("sanchahou", None, None)
    # 雙榮（ダブロン）／三響：多家同時榮和，依頭跳排序回傳
    if len(rons) >= 2:
        return ("dblron", [gs.players[r[1]].user_id for r in rons], None)
    # 頭跳：同優先序時，取離捨牌者最近的下家（榮和＞碰槓＞吃）
    results.sort(key=lambda x: (x[0], (x[1] - from_seat - 1) % n))
    _, seat, choice, extra = results[0]
    return (choice, gs.players[seat].user_id, extra)


async def collect_chankan_t(gs, gid, kan_tile, kan_seat, thinking_time,
                            furiten_perm, furiten_temp):
    """討論串版搶槓（槍槓）窗口：可榮和此加槓牌者按「搶槓」。回傳搶槓者 user_id 或 None。"""
    th       = _threads.get(gid, {})
    private  = th.get("private", {})
    kan_name = gs.players[kan_seat].username
    results  = []        # seat
    candidates = []
    for p in gs.players:
        if p.seat == kan_seat:
            continue
        if is_furiten(p, furiten_perm, furiten_temp):
            continue
        if evaluate_win(gs, p, kan_tile, is_tsumo=False, is_chankan=True) is None:
            continue
        if p.is_bot:
            results.append(p.seat)       # AI 一律搶槓
        elif auto_flags(gid, p.user_id).get("win"):   # 自動和牌：自動搶槓
            results.append(p.seat)
        elif not getattr(p, "afk", False):   # 掛機的人不問
            candidates.append(p)

    async def ask(p):
        pt = private.get(p.user_id)
        if not pt:
            return None
        uid = p.user_id
        lang_p = i18n.get_user_lang(uid)
        _apply_skin(uid)
        fut = asyncio.get_event_loop().create_future()
        view = discord.ui.View(timeout=thinking_time + 5)

        def add_btn(label, style, choice):
            b = discord.ui.Button(label=label, style=style)
            async def cb(inter):
                if str(inter.user.id) != uid:
                    await inter.response.send_message(
                        i18n.t("msg.not_your_reaction", i18n.get_user_lang(inter.user.id)), ephemeral=True)
                    return
                if not fut.done():
                    fut.set_result(choice)
                try:                    # 按下立刻收掉按鈕、只留所選
                    await inter.response.edit_message(content=f"✅ {label}", view=None)
                except Exception:
                    pass
            b.callback = cb
            view.add_item(b)

        add_btn(i18n.t("react.chankan_btn", lang_p), discord.ButtonStyle.danger, "ron")
        add_btn(i18n.t("action.skip", lang_p), discord.ButtonStyle.secondary, "skip")

        def prompt_text(rem):
            return i18n.t("react.chankan", lang_p, name=kan_name, tile=kan_tile, n=rem)

        try:
            prompt_msg = await pt.send(prompt_text(int(thinking_time)), view=view)
        except Exception:
            return None

        async def cd():
            rem = int(thinking_time)
            while rem > 0 and not fut.done():
                await asyncio.sleep(1)
                rem -= 1
                if fut.done():
                    break
                try:
                    await prompt_msg.edit(content=prompt_text(rem))
                except Exception:
                    pass

        cd_task = asyncio.create_task(cd())
        try:
            res = await asyncio.wait_for(fut, timeout=thinking_time)
        except asyncio.TimeoutError:
            res = "skip"
        finally:
            cd_task.cancel()
        try:
            await prompt_msg.delete()
        except Exception:
            pass
        return p.seat if res == "ron" else None

    if candidates:
        human = await asyncio.gather(*[ask(p) for p in candidates])
        results.extend(s for s in human if s is not None)

    if not results:
        return None
    results.sort()
    return gs.players[results[0]].user_id


async def _warn(thread, text: str) -> None:
    try:
        w = await thread.send(f"❌ {text}")
        asyncio.create_task(_delete_later(w, 4))
    except Exception:
        pass


async def _ping_turn(thread, uid: str) -> None:
    """在玩家私人討論串 @ 一下提醒輪到他，隨即刪除（通知已送出）。"""
    try:
        m = await thread.send(i18n.t("ping.your_turn", i18n.get_user_lang(uid), mention=f"<@{uid}>"))
        await asyncio.sleep(0.6)
        await m.delete()
    except Exception:
        pass


async def wait_turn_action(gid, player, pt, hand_msg, thinking_time,
                           can_tsumo, can_riichi, kita_ok, ankan_opts,
                           prompt_base, tenpai_note, last_info="", board_info="",
                           riichi_locked=False, kakan_opts=None, kyuushu_ok=False,
                           banned: set = None):
    """輪到玩家：自摸/立直/暗槓/拔北用按鈕，出牌用打字。回傳 (action, arg) 或 None（逾時）。
    riichi_locked=True（已立直）：鎖手，打字無效，只能按自摸或逾時自動摸切。"""
    uid   = player.user_id
    lang  = i18n.get_user_lang(uid)
    _apply_skin(uid)   # 出牌鈕表情依玩家牌風
    # 面板用該玩家語言重算動態；場況已移到牌河訊息頂部（回合開始時刷新一次，牌山數即時）
    board_info = ""
    last_info  = _action_feed(gid, _games[gid], lang)
    rm = _threads.get(gid, {}).get("river_msg", {}).get(uid)
    if rm:
        try:
            await rm.sync(river_parts(_games[gid], lang))
        except Exception:
            pass
    fut   = asyncio.get_event_loop().create_future()
    banned = banned or set()   # 食替禁止的 (suit,value)：這一打不能出
    state = {"riichi": False, "open": False, "rem": int(thinking_time)}
    view  = discord.ui.View(timeout=float(thinking_time) + 10)

    def panel(rem):
        _apply_skin(uid)   # 按鈕回呼在別的 context，重設牌風
        remain = i18n.t("prompt.remain", lang, n=rem)
        if riichi_locked:
            extra = f"{i18n.t('prompt.riichi_locked', lang)}　{remain}"
        elif state["riichi"]:
            extra = i18n.t("prompt.riichi_declared", lang)
        else:
            extra = f"{prompt_base}　{remain}"
        return _hand_panel(gid, player, extra, tenpai_note, last_info, board_info, lang=lang)

    async def refresh(rem):
        try:
            await hand_msg.edit(content=panel(rem), view=view)
        except Exception:
            pass

    action_btns: list = []          # 立直宣言中要停用的動作鈕（拔北/暗槓/加槓/九種/自摸）
    tile_btns:   list = []          # (按鈕, 牌, 是否剛摸到)

    def _keeps_tenpai(tile):
        """打出這張後是否仍聽牌（立直宣言牌的合法性）。"""
        test = list(player.hand)
        d = player.drawn_tile
        if tile == d:
            d = None
        elif tile in test:
            test.remove(tile)
        return is_tenpai(test + ([d] if d else []))

    def _apply_riichi_ui():
        """依宣言狀態切換按鈕：宣言中只留可宣言的牌（綠），其餘停用；取消則全部恢復。"""
        declaring = state["riichi"]
        for b in action_btns:
            b.disabled = declaring
        for b, tl, prim in tile_btns:
            if declaring:
                ok = _keeps_tenpai(tl)
                b.disabled = not ok
                b.style = discord.ButtonStyle.success if ok else discord.ButtonStyle.secondary
            else:
                b.disabled = (int(tl.suit), tl.value) in banned
                b.style = discord.ButtonStyle.primary if prim else discord.ButtonStyle.secondary

    async def _lock_and_ack(inter):
        """這回合的動作已決定：所有按鈕立刻變灰（按下去馬上看得到反應，免得以為沒按到又按一次）。"""
        for c in view.children:
            c.disabled = True
        try:
            await inter.response.edit_message(view=view)
        except Exception:
            try:
                await inter.response.defer()
            except Exception:
                pass

    def add_btn(label, style, kind, row=3):
        b = discord.ui.Button(label=label, style=style, row=row)
        async def cb(inter):
            if str(inter.user.id) != uid:
                await inter.response.send_message(
                    i18n.t("msg.not_your_turn", i18n.get_user_lang(inter.user.id)), ephemeral=True)
                return
            if kind not in ("riichi", "riichi_open"):
                if (kind == ("kita", None) and asyncio.get_running_loop().time()
                        - getattr(player, "_kita_at", 0.0) < KITA_GUARD):
                    await inter.response.defer()
                    return                    # 剛拔過北：擋掉連點（面板剛換新時多按一下會變成拔兩張）
                if not fut.done():
                    await _lock_and_ack(inter)
                    fut.set_result(kind)
                else:
                    await inter.response.defer()
                return
            await inter.response.defer()
            if kind in ("riichi", "riichi_open"):
                if state["riichi"] and state["open"] == (kind == "riichi_open"):
                    state["riichi"] = False   # 同顆再按＝取消
                else:
                    state["riichi"] = True
                    state["open"]  = (kind == "riichi_open")
                _apply_riichi_ui()
                await refresh(state["rem"])
        b.callback = cb
        view.add_item(b)
        if kind not in ("riichi", "riichi_open"):
            action_btns.append(b)
        return b

    def add_tile_btn(tile, row, primary=False):
        """每張手牌一顆出牌鈕；立直宣言中則改為選擇立直宣言牌（需維持聽牌）。"""
        emoji = T.partial(tile)
        style = discord.ButtonStyle.primary if primary else discord.ButtonStyle.secondary
        b = discord.ui.Button(emoji=emoji, label=(None if emoji else tile.short),
                              style=style, row=row,
                              disabled=((int(tile.suit), tile.value) in banned))
        async def cb(inter, tile=tile):
            if str(inter.user.id) != uid:
                await inter.response.send_message(
                    i18n.t("msg.not_your_turn", i18n.get_user_lang(inter.user.id)), ephemeral=True)
                return
            if fut.done():
                await inter.response.defer()
                return
            if riichi_locked:
                await inter.response.defer()
                await _warn(pt, i18n.t("msg.riichi_locked_warn", lang))
                return
            if state["riichi"]:   # 立直宣言中：這張必須打了還聽牌
                if _keeps_tenpai(tile):
                    await _lock_and_ack(inter)
                    fut.set_result(("riichi_open" if state["open"] else "riichi", tile))
                else:
                    await inter.response.defer()
                    await _warn(pt, i18n.t("msg.riichi_not_tenpai", lang))
                return
            await _lock_and_ack(inter)
            fut.set_result(("discard", tile))
        b.callback = cb
        view.add_item(b)
        tile_btns.append((b, tile, primary))

    # ── 版面配置 ──────────────────────────────────────────────
    # 出牌鈕依花色分列：萬／條／餅／字各起一列（一列最多 5 顆，超過自動換列；
    # 花色太散導致超過 4 列時退回緊排）。動作鈕接在牌列下一列，資訊鈕再下一列
    # （版面放不下時本回合先不放資訊鈕，回合結束會恢復）。
    tile_rows: list[list] = []
    if not riichi_locked:
        _suit_key = {Suit.MAN: 0, Suit.SOU: 1, Suit.PIN: 2, Suit.WIND: 3, Suit.DRAGON: 3}
        _sh = sorted(player.hand, key=lambda x: (_suit_key[x.suit], x.suit, x.value))
        _groups: list[list] = []
        _prev = None
        for tl in _sh:
            k = _suit_key[tl.suit]
            if k != _prev:
                _groups.append([]); _prev = k
            _groups[-1].append(tl)
        for g in _groups:
            for i in range(0, len(g), 5):
                tile_rows.append(g[i:i + 5])
        d = player.drawn_tile
        if d is not None:   # 剛摸到的牌（藍色）放最後：接在末列或自成一列
            if tile_rows and len(tile_rows[-1]) < 5:
                tile_rows[-1].append(d)
            else:
                tile_rows.append([d])
        if len(tile_rows) > 4:   # 極端手牌（花色太散）：退回緊排
            _all = _sh + ([d] if d is not None else [])
            tile_rows = [_all[i:i + 5] for i in range(0, len(_all), 5)]

    has_actions = bool((riichi_locked and player.drawn_tile is not None) or kita_ok or
                       ankan_opts or kakan_opts or can_riichi or kyuushu_ok or can_tsumo)
    action_row = min(len(tile_rows), 4)
    info_row   = action_row + (1 if has_actions else 0)

    # 出牌鈕
    for r, row_tiles in enumerate(tile_rows):
        for tl in row_tiles:
            add_tile_btn(tl, row=r, primary=(tl is player.drawn_tile))

    # 動作鈕：摸切（立直後）、拔北、暗槓、加槓、立直、九種、自摸
    if riichi_locked and player.drawn_tile is not None:
        add_btn(i18n.t("action.tsumogiri", lang), discord.ButtonStyle.secondary,
                ("discard", player.drawn_tile), row=action_row)
    if kita_ok:   # 拔北：常駐整回合（回合本身有倒數），可直接打牌不理它
        add_btn(f"🀃 {i18n.t('action.kita', lang)}", discord.ButtonStyle.success, ("kita", None), row=action_row)
    if ankan_opts:
        add_btn(i18n.t("action.ankan", lang), discord.ButtonStyle.secondary, ("ankan", ankan_opts[0]), row=action_row)
    if kakan_opts:
        add_btn(i18n.t("action.kakan", lang), discord.ButtonStyle.secondary, ("kakan", kakan_opts[0]), row=action_row)
    if can_riichi:
        add_btn(i18n.t("action.riichi", lang), discord.ButtonStyle.success, "riichi", row=action_row)   # 綠：宣言/取消
        if _room_configs.get(gid, {}).get("open_riichi"):
            add_btn(i18n.t("action.riichi_open", lang), discord.ButtonStyle.success, "riichi_open", row=action_row)
    if kyuushu_ok:
        add_btn(i18n.t("action.kyuushu", lang), discord.ButtonStyle.secondary, ("kyuushu", None), row=action_row)
    if can_tsumo:
        add_btn(i18n.t("action.tsumo", lang), discord.ButtonStyle.danger, ("tsumo", None), row=action_row)   # 紅

    # 資訊鈕：看點數／副露／動態／說明（牌河已獨立成訊息；版面滿了本回合先略過）
    if info_row <= 4:
        for _ib in (ScoreButton(gid, lang), MeldButton(gid, lang),
                    ActionLogButton(gid, lang), HandHelpButton(lang), AutoButton(gid, lang)):
            _ib.row = info_row
            view.add_item(_ib)

    await refresh(int(thinking_time))

    q = asyncio.Queue()
    _input_queues[uid] = q
    _input_thread[uid] = pt.id

    async def countdown():
        rem = int(thinking_time)
        while rem > 0:
            await asyncio.sleep(1)
            rem -= 1
            state["rem"] = rem
            if not state["riichi"]:
                await refresh(rem)

    async def reader():
        while not fut.done():
            raw, msg = await q.get()
            try:
                await msg.delete()
            except Exception:
                pass
            if riichi_locked:
                # 立直後打字一律無效——例外：拔北（僅剛摸到北時）
                if kita_ok:
                    ok, val, _e = _parse_turn_input(raw, player, False, False, True, [])
                    if ok and isinstance(val, tuple) and val[0] == "kita":
                        if not fut.done():
                            fut.set_result(val)
                        return
                await _warn(pt, i18n.t("msg.riichi_locked_warn", lang))
                continue
            if state["riichi"]:
                t = parse_tile(raw, player.hand, player.drawn_tile)
                if not t:
                    await _warn(pt, i18n.t("msg.unknown_short", lang, raw=raw))
                    continue
                test = list(player.hand)
                dt = player.drawn_tile
                if t == dt:
                    dt = None
                elif t in test:
                    test.remove(t)
                if is_tenpai(test + ([dt] if dt else [])):
                    if not fut.done():
                        fut.set_result(("riichi", t))
                    return
                await _warn(pt, i18n.t("msg.riichi_not_tenpai", lang))
            else:
                ok, val, err = _parse_turn_input(raw, player, can_tsumo, can_riichi, kita_ok, ankan_opts)
                if ok:
                    if (isinstance(val, tuple) and val[0] == "discard" and val[1] is not None
                            and (int(val[1].suit), val[1].value) in banned):
                        await _warn(pt, i18n.t("msg.kuikae", lang))
                        continue
                    if not fut.done():
                        fut.set_result(val)
                    return
                await _warn(pt, i18n.t(err, lang, raw=raw))

    cd = asyncio.create_task(countdown())
    rd = asyncio.create_task(reader())
    try:
        result = await asyncio.wait_for(fut, timeout=float(thinking_time))
    except asyncio.TimeoutError:
        result = None
    finally:
        cd.cancel()
        rd.cancel()
        _input_queues.pop(uid, None)
        _input_thread.pop(uid, None)
        try:
            await hand_msg.edit(view=make_hand_view(gid, lang))   # 回合結束保留說明/看牌河
        except Exception:
            pass
    return result


async def play_hand_t(gid: str, channel: discord.TextChannel):
    """0.2：以討論串 + 打字輸入進行「一局」。回傳同 play_hand。"""
    gs            = _games[gid]
    config        = _room_configs.get(gid, {})
    rs            = rulesets.resolve(config)      # 這桌的規則集（立直需 1000 點等）
    abortive      = rs.abortive_for(gs.is_sanma)  # 這桌啟用的途中流局種類
    thinking_time = config.get("thinking_time", 25)
    th            = _threads[gid]
    board_msg     = th["board_msg"]
    private       = th["private"]
    hand_msg      = th["hand_msg"]
    river_msg     = th.get("river_msg", {})
    is_dm         = bool(th.get("is_dm"))   # DM 對局：稱呼一律用名字（私訊看不到別人的 @）
    _action_logs[gid] = []   # 每局開始清空動作記錄
    if calib is not None:
        calib.discard(gid)       # 私有模組：丟掉上一局沒結算的快照

    async def _edit(msg, after=None, **kw):
        try:
            await msg.edit(**kw)
            if after:
                after()
        except Exception:
            pass

    def _river_edits():
        """各家牌河訊息要改的內容（先依每個人的牌風算好文字，再一起送出）。
        每位玩家的牌河是一組訊息（標頭＋每家一則），只編輯內容有變的那幾則。"""
        out = []
        for p in gs.players:
            if p.is_bot:
                continue
            rm = river_msg.get(p.user_id)
            if rm:
                lang = i18n.get_user_lang(p.user_id)
                _apply_skin(p.user_id)
                out.extend(rm.edit_jobs(river_parts(gs, lang)))
        return out

    async def refresh_rivers():
        """把完整牌河同步到每位玩家面板上方的牌河訊息（各家同時改）。"""
        await asyncio.gather(*_river_edits())

    async def refresh_feeds():
        """把最新動態同步到每位玩家的手牌面板＋牌河，讓大家一直看得到（非自己回合也更新）。
        所有人的牌河與面板**同時**送出編輯，不再一個等一個。"""
        jobs = _river_edits()
        for p in gs.players:
            if p.is_bot:
                continue
            hm = hand_msg.get(p.user_id)
            if hm:
                lang = i18n.get_user_lang(p.user_id)
                _apply_skin(p.user_id)
                jobs.append(_edit(hm, content=_hand_panel(
                    gid, p, "", "", _action_feed(gid, gs, lang), lang=lang),
                    view=make_hand_view(gid, lang)))
        await asyncio.gather(*jobs)

    async def render_board(key="", log=True, **kw):
        if log and key:
            _log_action(gid, key, **kw)   # 真人對局沒有牌桌，動作改記在私人面板上方
            try:                          # 逐手牌譜落地（供回放：含各家手牌、牌山、寶牌）
                db.log_action(gid, gs.turn, {
                    "t": "move", "key": key,
                    "kw": {k: str(v) for k, v in kw.items()},
                    "hands": {p.seat: [str(t) for t in p.hand] for p in gs.players},
                    "wall": gs.tiles_left,
                    "dora": [str(t) for t in gs.dora_indicators[:gs.revealed_dora]]})
            except Exception:
                pass
            await refresh_feeds()         # 每筆動作即時更新所有玩家面板的動態
        T.set_skin(None)   # 公開牌桌一律預設牌風
        rlang = config.get("lang", i18n.DEFAULT)   # 觀戰牌桌用房間語言
        try:
            status = feed_text(key, rlang, **kw) if key else ""
        except Exception:
            status = ""
        spectate.record(gid, gs, status)   # 觀戰快照（沒有開放觀戰的局什麼都不做）
        if board_msg is None:   # 真人對局沒有公開牌桌（資訊改用按鈕看）
            return
        try:
            await board_msg.sync(board_parts(gs, rlang) + [board_status_text(status)])
        except Exception:
            pass

    async def render_hand(p, prompt="", tenpai_note=""):
        hm = hand_msg.get(p.user_id)
        if hm:
            lang = i18n.get_user_lang(p.user_id)
            _apply_skin(p.user_id)
            try:
                await hm.edit(content=_hand_panel(gid, p, prompt, tenpai_note,
                                                  _action_feed(gid, gs, lang), lang=lang),
                              view=make_hand_view(gid, lang))
            except Exception:
                pass

    furiten_perm = {p.seat: False for p in gs.players}
    temp_furiten = {p.seat: False for p in gs.players}
    ippatsu      = {p.seat: False for p in gs.players}
    double_rii   = {p.seat: False for p in gs.players}
    any_call     = False
    rinshan_next = False
    no_draw      = False
    last_call    = None       # 剛鳴牌待打的上下文 (call_key, 被鳴者, 被鳴的牌)：打出時合併成一句動態
    allow_kuikae = bool(config.get("kuikae", False))
    kuikae_ban: set = set()   # 食替禁止的 (suit,value)：鳴牌後那一打不能出（現物＋筋）
    kita_again   = False      # 剛拔北、還是同一人的回合：不再發「輪到你」與新的 @ 提醒
    kept_ping    = None       # 拔北前的 @ 提醒訊息（留到這回合真的結束才刪）
    kan_count    = 0          # 全局已宣告的槓數（四槓散了用）
    kan_seats    = set()      # 宣告過槓的座位（同一人四槓＝四槓子，不流局）
    pending_dora = 0          # 天鳳／雀魂式：明槓／加槓後要等打牌才翻的槓寶牌張數
    pao_map: dict[int, dict[str, int]] = {}   # 包牌：贏家座位 → {役滿名: 責任者座位}（每局重算）

    def _kan_dora(closed: bool) -> None:
        """槓成立時翻槓寶牌。暗槓一律立刻翻；大明槓／加槓在 rs.kan_dora == "tenhou" 時先記著，打牌後才翻
        （rs.kan_dora == "immediate" 全部立刻翻＝舊行為）。"""
        nonlocal pending_dora
        if closed or rs.kan_dora != "tenhou":
            gs.open_dora()
        else:
            pending_dora += 1

    def _flush_dora() -> None:
        """翻開記著的槓寶牌：這個人打牌之後（先翻再讓別家反應／榮和），或他在打牌前又宣告下一個槓之前。
        如果這手牌在打牌前就結束（嶺上開花、搶槓），就不會呼叫到＝沒翻。"""
        nonlocal pending_dora
        while pending_dora > 0:
            pending_dora -= 1
            gs.open_dora()

    def _note_pao(rp, from_seat: int) -> None:
        """碰／大明槓成立時登記包牌：第 3 組三元牌（大三元）、第 4 組風牌（大四喜）、第 4 個槓（四槓子，只限大明槓）
        由打出那張牌的人 from_seat 負責；只登記規則 rs.pao 有列的役滿。"""
        if not rs.pao:
            return
        m = rp.melds[-1]
        suit = m.tiles[0].suit
        sets = [x for x in rp.melds if x.meld_type != MeldType.CHI]
        if suit == Suit.DRAGON and "大三元" in rs.pao \
                and sum(1 for x in sets if x.tiles[0].suit == Suit.DRAGON) == 3:
            pao_map.setdefault(rp.seat, {})["大三元"] = from_seat
        elif suit == Suit.WIND and "大四喜" in rs.pao \
                and sum(1 for x in sets if x.tiles[0].suit == Suit.WIND) == 4:
            pao_map.setdefault(rp.seat, {})["大四喜"] = from_seat
        if m.meld_type == MeldType.KAN and "四槓子" in rs.pao \
                and sum(1 for x in sets if x.meld_type in (MeldType.KAN, MeldType.ANKAN)) == 4:
            pao_map.setdefault(rp.seat, {})["四槓子"] = from_seat

    def _pao(res, wseat: int, loser_seat: int | None = None):
        """和牌結果掛上包牌紀錄（loser_seat＝放銃者／被搶槓者，自摸不傳）；沒有包牌就原樣返回。"""
        if res is not None and rs.pao and pao_map.get(wseat):
            st.attach_pao(res, pao_map[wseat], rs.double_yakuman, loser_seat)
        return res

    def _update_warn(p):
        """更新聽牌警示標籤（振聽／無役／部分無役），面板上像【已立直】一樣顯眼（只有本人看得到）。"""
        no_yaku, furiten, ron_no, dead = wait_status(gs, p, furiten_perm, temp_furiten)
        tags = []
        if no_yaku:
            tags.append("label.noyaku_tag")
        elif dead:   # 部分待牌無役：點名是哪幾張
            tags.append(("label.part_noyaku_tag",
                         {"tiles": "".join(str(t) for t in dead)}))
        elif ron_no:
            tags.append("label.ron_noyaku_tag")
        if furiten:
            tags.append("label.furiten_tag")
        p.warn_tags = tags

    def _kan_room():
        """還能不能槓：場上未滿四槓，且牌山還有牌（海底牌、河底牌不可槓）。"""
        return kan_count < 4 and gs.tiles_left > 0

    def _undo_riichi_decl(p):
        """立直宣言牌被榮和：立直不成立（天鳳／雀魂式）——退還 1000、拿掉立直棒、不算立直。"""
        p.riichi = False
        p.open_riichi = False
        p.score += 1000
        gs.riichi_sticks = max(0, gs.riichi_sticks - 1)
        double_rii[p.seat] = False
        ippatsu[p.seat] = False

    async def do_ankan(player, kan_tile, disp):
        """宣告暗槓（真人與進階電腦共用）：整理手牌、翻新寶牌、更新槓數，下一圈摸嶺上牌。"""
        nonlocal any_call, kan_count, rinshan_next
        _flush_dora()     # 打牌前又槓：先翻上一個明槓／加槓記著的寶牌
        # 摸到的牌若不是槓牌 → 先併回手牌（否則會被嶺上摸覆蓋而憑空遺失）
        drawn_k = None
        if player.drawn_tile is not None and not (
                player.drawn_tile.suit == kan_tile.suit and player.drawn_tile.value == kan_tile.value):
            player.hand.append(player.drawn_tile)
        elif player.drawn_tile is not None:
            drawn_k = player.drawn_tile     # 摸到的就是槓牌：它是四張之一
        player.drawn_tile = None
        quad = [t for t in player.hand if t.suit == kan_tile.suit and t.value == kan_tile.value]
        if drawn_k is not None:
            quad.append(drawn_k)
        player.hand = [t for t in player.hand
                       if not (t.suit == kan_tile.suit and t.value == kan_tile.value)]
        if len(quad) == 4:      # 用實際的四張牌（保留紅五）；暗槓顯示頭尾蓋牌，紅牌排在中間兩格
            quad.sort(key=lambda t: not t.red)
            quad = [quad[2], quad[0], quad[1], quad[3]]
        else:
            quad = [Tile(kan_tile.suit, kan_tile.value)] * 4
        player.melds.append(Meld(MeldType.ANKAN, quad, -1, n_players=len(gs.players)))
        _kan_dora(True)   # 暗槓：立刻翻
        any_call = True
        kan_count += 1; kan_seats.add(player.seat)
        for s in ippatsu:
            ippatsu[s] = False
        rinshan_next = True
        await _act_sound(gid, "kan", player)
        await render_hand(player)
        await render_board("feed.ankan", name=disp, tile=kan_tile)

    async def do_kakan(player, kan_tile, disp):
        """宣告加槓＋搶槓窗口（真人與進階電腦共用）。被搶槓回傳 ("ron", ...)，否則完成加槓回傳 None。"""
        nonlocal any_call, kan_count, rinshan_next
        _flush_dora()     # 打牌前又槓：先翻上一個明槓／加槓記著的寶牌
        await _act_sound(gid, "kan", player)      # 宣告加槓的當下喊「槓」
        await render_board("feed.kakan_declare", name=disp, tile=kan_tile)
        robber = await collect_chankan_t(
            gs, gid, kan_tile, player.seat, min(thinking_time, 12),
            furiten_perm, temp_furiten,
        )
        if robber:
            rp = next(p for p in gs.players if p.user_id == robber)
            res = evaluate_win(
                gs, rp, kan_tile, is_tsumo=False, is_chankan=True,
                is_ippatsu=ippatsu[rp.seat], is_double_riichi=double_rii[rp.seat],
                open_ron_yakuman=(getattr(rp, "open_riichi", False) and not player.riichi),
            )
            if res:
                _pao(res, rp.seat, player.seat)
                hs = format_winning_hand(rp, kan_tile)
                await _act_sound(gid, "ron", rp)      # 宣告搶槓和牌的當下喊「榮」
                await render_board("feed.chankan", name=rp.username,
                                   loser=disp, tile=kan_tile)
                return ("ron", rp.seat, player.seat, res, hs)
        # 放過搶槓 → 同巡振聽（立直者永久）
        _wk = (int(kan_tile.suit), kan_tile.value)
        for _p in gs.players:
            if _p.seat != player.seat and _wk in hand_waits(_p):
                temp_furiten[_p.seat] = True
                if _p.riichi:
                    furiten_perm[_p.seat] = True
                _update_warn(_p)
        # 完成加槓：移除第 4 張、碰子升級為槓
        added_t = kan_tile      # 實際補上去的那張（可能是紅五）
        if player.drawn_tile and player.drawn_tile.suit == kan_tile.suit and player.drawn_tile.value == kan_tile.value:
            added_t = player.drawn_tile
            player.drawn_tile = None
        else:
            # 第 4 張在手牌：摸到的別張牌先併回手牌（否則被嶺上摸覆蓋而遺失）
            if player.drawn_tile is not None:
                player.hand.append(player.drawn_tile)
                player.drawn_tile = None
            for i, t in enumerate(player.hand):
                if t.suit == kan_tile.suit and t.value == kan_tile.value:
                    added_t = player.hand.pop(i); break
        for m in player.melds:
            if m.meld_type == MeldType.PON and m.tiles[0].suit == kan_tile.suit and m.tiles[0].value == kan_tile.value:
                m.meld_type = MeldType.KAN
                m.tiles = list(m.tiles[:3]) + [added_t]
                m.added = added_t       # 加槓補上的那張（顯示橫放；called 沿用原本碰的）
                break
        _kan_dora(False)  # 加槓：天鳳／雀魂式打牌後才翻
        any_call = True
        kan_count += 1; kan_seats.add(player.seat)
        for s in ippatsu:
            ippatsu[s] = False
        rinshan_next = True
        await render_hand(player)
        await render_board("feed.kakan", name=disp, tile=kan_tile)
        return None

    while True:
        if _games.get(gid) is not gs:
            return None
        player = gs.players[gs.current_seat]
        is_rinshan_draw = False
        rii_declared = False       # 這一巡是否剛宣告立直（宣言牌被榮和時要退棒）
        temp_furiten[player.seat] = False
        _update_warn(player)   # 同巡振聽解除等，重算警示標籤

        if no_draw:
            no_draw = False
            player.drawn_tile = None
        else:
            tile = gs.draw_tile()
            if tile is None:
                if kept_ping is not None:             # 拔北後牌山剛好摸完：收掉留著的 @ 提醒
                    try:
                        await kept_ping.delete()
                    except Exception:
                        pass
                tenpai_seats = [p.seat for p in gs.players if hand_waits(p)]
                nagashi = [p.seat for p in gs.players if _is_nagashi(p)] if rs.nagashi else []
                if nagashi:
                    return ("nagashi", nagashi, tenpai_seats)
                return ("draw", tenpai_seats)
            player.drawn_tile = tile
            is_rinshan_draw = rinshan_next
            rinshan_next = False
        ipp_start = ippatsu[player.seat]

        # ── AI ──────────────────────────────────────────────
        if player.is_bot:
            res = evaluate_win(
                gs, player, player.drawn_tile, is_tsumo=True, is_rinshan=is_rinshan_draw,
                is_tenhou=(player.is_dealer and not player.discards and not any_call),
                is_chiihou=((not player.is_dealer) and not player.discards and not any_call),
            ) if player.drawn_tile else None
            if res:
                _pao(res, player.seat)
                hs = format_winning_hand(player, player.drawn_tile)
                await _act_sound(gid, "tsumo", player)    # 宣告自摸的當下喊「自摸」（電腦語音）
                await render_board("feed.tsumo", name=f"🤖 {player.username}")
                return ("tsumo", player.seat, res, hs)
            # 立直後只能拔「剛摸到的北」
            if gs.is_sanma and (has_kita_drawn(player) if player.riichi else has_kita(player)):
                k_giri = _kita_giri(player)
                if player.drawn_tile is not None:
                    player.hand.append(player.drawn_tile); player.drawn_tile = None
                for i, t in enumerate(player.hand):
                    if t.suit == Suit.WIND and t.value == 4:
                        player.hand.pop(i); break
                player.kita += 1
                await _act_sound(gid, "kita", player)     # 音效和畫面同時（電腦語音）
                await render_board("feed.kita", name=f"🤖 {player.username}", n=player.kita, giri=k_giri)
                await asyncio.sleep(0.6)
                continue
            # 槓：只有進階電腦會槓（暗槓／加槓），槓完下一圈摸嶺上牌，和真人同一條路
            if gs.tiles_left > 0 and _ai_kan_enabled(gid, player):
                dec_k = ai_kan.self_kan_choice(gs, player, kan_count, kan_seats)
                if dec_k:
                    disp_k = f"🤖 {player.username}"
                    if dec_k[0] == "ankan":
                        await do_ankan(player, dec_k[1], disp_k)
                    else:
                        res_k = await do_kakan(player, dec_k[1], disp_k)
                        if res_k is not None:
                            return res_k
                    await asyncio.sleep(0.6)
                    continue
            drawn = player.drawn_tile
            if player.drawn_tile is not None:
                player.hand.append(player.drawn_tile); player.drawn_tile = None
            was_riichi = player.riichi
            ai_riichi  = False
            if was_riichi and drawn is not None:
                discard_tile = drawn                      # 立直後摸切
            else:
                _ban = ({ai_mod.idx(Tile(Suit(s), v)) for s, v in kuikae_ban}
                        if kuikae_ban else set())
                _hm = _hard() if config.get("ai_level") == "hard" else None
                if _hm is not None:   # 進階電腦算比較久，丟到執行緒算，不卡住其他對局（沒有私有模組就走普通）
                    discard_tile, ai_riichi = await asyncio.to_thread(_hm.choose_discard, gs, player, _ban)
                else:
                    discard_tile, ai_riichi = ai_mod.choose_discard(gs, player, _ban)
            if discard_tile is None:
                return ("draw", [p.seat for p in gs.players if hand_waits(p)])
            word = "feed.word_discard"
            if ai_riichi and rs.riichi_need_1000 and player.score < 1000:
                ai_riichi = False                         # 不足 1000 點不能立直（規則要求時）
            if ai_riichi:                                 # 電腦立直（同真人立直的記帳）
                rii_declared = True
                player.riichi = True
                player.riichi_idx = len(player.discards)   # 立直宣言牌（接下來 append 的那張）橫放
                player.open_riichi = False
                gs.riichi_sticks += 1
                player.score -= 1000
                double_rii[player.seat] = (not any_call) and (len(player.discards) == 0)
                ippatsu[player.seat] = True
                player.riichi_snap = {p.seat: len(all_discards(p)) for p in gs.players}
                word = "feed.word_riichi"
            player.hand.remove(discard_tile)
            player.discards.append(discard_tile)
            getattr(player, "discards_all", None) or setattr(player, "discards_all", [])
            player.discards_all.append(discard_tile)
            kuikae_ban = set()
            gs.pending_discard   = discard_tile
            gs.pending_from_seat = player.seat
            if ipp_start:
                ippatsu[player.seat] = False
            _flush_dora()     # 明槓／加槓的槓寶牌：打牌後、別家反應前翻開
            giri = "action.tsumogiri" if (drawn is not None and discard_tile == drawn) else "action.tegiri"
            nxt = _name_ref(gs.players[(player.seat + 1) % len(gs.players)], is_dm)
            if ai_riichi:                                 # 音效：電腦立直（接著打牌聲），和畫面同時
                await _act_sound(gid, "double_riichi" if double_rii[player.seat] else "riichi",
                                 player, fallback="riichi")
            await _act_sound(gid, "discard", player)
            # 立直後的摸切照一般打牌顯示「打出 X（摸切）」；「宣告立直」只出現在宣言牌那一張
            if last_call:   # 鳴牌後的打出：合併成「碰了…打出…」一句
                await render_board("feed.call_discard", name=f"🤖 {player.username}",
                                   call=last_call[0], loser=last_call[1], ctile=last_call[2],
                                   tile=discard_tile, giri=giri, nxt=nxt)
                last_call = None
            else:
                await render_board("feed.discard", name=f"🤖 {player.username}",
                                   word=word, tile=discard_tile, giri=giri, nxt=nxt)
            await asyncio.sleep(1.0)

        # ── Human（打字）────────────────────────────────────
        else:
            already_riichi = player.riichi
            lang_p = i18n.get_user_lang(player.user_id)
            can_tsumo  = bool(player.drawn_tile) and evaluate_win(
                gs, player, player.drawn_tile, is_tsumo=True, is_rinshan=is_rinshan_draw) is not None

            kyuushu_ok = False
            if already_riichi:
                # 立直後：鎖手，只能摸切或自摸，不可立直／暗槓／加槓
                # 例外：**剛摸到的北**可以拔（抽走後手牌組成不變，不影響聽牌）；
                #       立直前就在手裡的北不可拔。
                adv = []
                can_riichi  = False
                ankan_opts  = []
                kakan_opts  = []
                kita_ok     = gs.is_sanma and has_kita_drawn(player)
                tenpai_note = ""
                prompt_base = i18n.t("prompt.riichi_auto", lang_p)
                turn_time   = thinking_time if (can_tsumo or kita_ok) else 3
            else:
                adv = tenpai_advice(player)   # 14 張時：打哪張可進聽
                can_riichi = (is_menzen(player) and bool(adv)
                              and (not rs.riichi_need_1000 or player.score >= 1000))   # 立直需持有 1000 點
                # 槓：場上最多四槓（關閉途中流局時四槓後照打，但不能再槓）
                ankan_opts = (get_ankan_options(player.hand + ([player.drawn_tile] if player.drawn_tile else []))
                              if _kan_room() else [])
                kakan_opts = get_shouminkan_options(player) if _kan_room() else []   # 加槓：已碰且持有第 4 張
                kita_ok    = gs.is_sanma and has_kita(player)
                # 九種九牌：第一巡（未出牌、無人鳴牌）且 14 張含 9 種以上么九 → 可宣告途中流局
                kyuushu_ok = ("九種九牌" in abortive and len(player.discards) == 0 and not any_call
                              and player.drawn_tile is not None
                              and is_kyuushu_kyuuhai(player.hand + [player.drawn_tile]))
                # 進聽提示：打哪張可聽、聽哪些；並標註（無役）／（振聽）
                tenpai_note = tenpai_note_text(gs, player, adv, lang_p) if adv else ""
                prompt_base = i18n.t("prompt.discard", lang_p)
                turn_time   = thinking_time

            is_afk = getattr(player, "afk", False)   # 掛機中：直接摸切

            # ⚙️ 自動操作（本人在選單開的）：自動和牌 → 自動拔北 → 自動摸切；結果和手動按鈕走同一條路
            # 能自摸卻沒開自動和牌 → 一律照常問（不替他拔北／摸切掉這個和牌機會）
            auto_result = None
            _af = auto_flags(gid, player.user_id) if not is_afk else None
            if _af:
                if can_tsumo:
                    if _af.get("win"):
                        auto_result = ("tsumo", None)
                elif kita_ok and _af.get("kita"):
                    auto_result = ("kita", None)
                elif (_af.get("giri") and player.drawn_tile is not None
                        and (int(player.drawn_tile.suit), player.drawn_tile.value) not in kuikae_ban):
                    auto_result = ("discard", player.drawn_tile)   # 摸到的牌被食替禁止 → 退回照常提示

            _mention = player.username if is_dm else f"<@{player.user_id}>"
            _rel_wind = (player.seat - gs.dealer_seat) % len(gs.players)   # 自風相對莊家
            if not is_afk and auto_result is None and (not kita_again or kept_ping is None):
                await render_board("feed.your_turn", log=False,
                                   mention=_mention, wind=f"wind.{_rel_wind}")

            pt = private.get(player.user_id)
            hm = hand_msg.get(player.user_id)
            ping_msg = None
            if kita_again and kept_ping is not None:   # 拔北後同一回合：沿用原本的 @ 提醒，不重發
                ping_msg, kept_ping = kept_ping, None
            # 立直後是自動摸切，不必每巡 @；只有能自摸時才提醒；自動操作的動作也不 @
            elif pt and not is_afk and auto_result is None and (not already_riichi or can_tsumo):
                try:
                    ping_msg = await pt.send(
                        i18n.t("ping.your_turn", lang_p, mention=_mention))
                except Exception:
                    pass
            kita_again = False
            result = None
            if is_afk:
                pass                              # 掛機：不等、直接摸切
            elif auto_result is not None:
                result = auto_result              # 自動操作：不等輸入
                if auto_result[0] == "kita":
                    await asyncio.sleep(0.4)      # 連續自動拔北稍微隔開，面板編輯才不會擠在一起
            elif pt and hm:
                result = await wait_turn_action(
                    gid, player, pt, hm, turn_time,
                    can_tsumo, can_riichi, kita_ok, ankan_opts,
                    prompt_base, tenpai_note, _action_feed(gid, gs),
                    riichi_locked=already_riichi, kakan_opts=kakan_opts, kyuushu_ok=kyuushu_ok,
                    banned=kuikae_ban,
                )
            else:
                await render_hand(player, prompt_base, tenpai_note)
            if ping_msg:   # 出完牌（行動結束）才刪掉提醒；拔北後還是自己的回合 → 留著
                if isinstance(result, tuple) and result[0] == "kita":
                    kept_ping = ping_msg
                else:
                    try:
                        await ping_msg.delete()
                    except Exception:
                        pass

            timed = result is None
            # 掛機偵測：真人「有得選卻超時」連續 AFK_TURNS 回合 → 之後自動摸切
            # （立直鎖手的超時不算，那是正常自動打）
            if not player.is_bot and not is_afk:
                if timed and not already_riichi:
                    player.afk_count = getattr(player, "afk_count", 0) + 1
                elif not timed:
                    player.afk_count = 0
                if player.afk_count >= AFK_TURNS:
                    player.afk = True
                    lang_p = i18n.get_user_lang(player.user_id)
                    pub = th.get("public")
                    if pub is not None:          # 公開面：純通知（房間語言）
                        try:
                            await pub.send(i18n.t("msg.afk_takeover", config.get("lang", i18n.DEFAULT),
                                                  name=player.username))
                        except Exception:
                            pass
                    ppt = private.get(player.user_id)
                    if ppt is not None:          # 私人串：附「接回座位」按鈕
                        try:
                            _bv = discord.ui.View(timeout=None)
                            _bv.add_item(AfkBackButton(gid, player.user_id, lang_p))
                            await ppt.send(i18n.t("msg.afk_takeover", lang_p, name=player.username), view=_bv)
                        except Exception:
                            pass
            action, arg = ("discard", None) if timed else result

            # ── 九種九牌（途中流局）──
            if action == "kyuushu":
                await _draw_sound(gid, "九種九牌", player)
                await render_board("feed.kyuushu", name=player.username)
                return ("abort", "result.kyuushu")

            # ── Tsumo ──
            if action == "tsumo":
                res = evaluate_win(
                    gs, player, player.drawn_tile, is_tsumo=True, is_rinshan=is_rinshan_draw,
                    is_ippatsu=ippatsu[player.seat], is_double_riichi=double_rii[player.seat],
                    is_tenhou=(player.is_dealer and not player.discards and not any_call),
                    is_chiihou=((not player.is_dealer) and not player.discards and not any_call),
                )
                if res:
                    _pao(res, player.seat)
                    hs = format_winning_hand(player, player.drawn_tile)
                    await _act_sound(gid, "tsumo", player)    # 按下自摸的當下喊「自摸」
                    await render_board("feed.tsumo", name=player.username)
                    return ("tsumo", player.seat, res, hs)
                action = "discard"  # 萬一無效退回出牌

            # ── 拔北 ──
            if action == "kita":
                k_giri = _kita_giri(player)
                if player.drawn_tile is not None:
                    player.hand.append(player.drawn_tile); player.drawn_tile = None
                for i, t in enumerate(player.hand):
                    if t.suit == Suit.WIND and t.value == 4:
                        player.hand.pop(i); break
                player.kita += 1
                player._kita_at = asyncio.get_running_loop().time()
                kita_again = True                 # 補摸一張後還是自己的回合（面板直接刷新，不重新 @）
                await _act_sound(gid, "kita", player)
                await render_board("feed.kita", name=player.username, n=player.kita, giri=k_giri)
                continue

            # ── 暗槓 ──
            if action == "ankan" and ankan_opts:
                await do_ankan(player, arg, player.username)
                continue

            # ── 加槓（小明槓）+ 搶槓 ──
            if action == "kakan" and arg is not None:
                res_k = await do_kakan(player, arg, player.username)
                if res_k is not None:
                    return res_k
                continue

            # ── 出牌 / 立直 ──
            if timed or arg is None:
                discard_tile = player.drawn_tile if player.drawn_tile else player.hand[-1]
                if kuikae_ban and (int(discard_tile.suit), discard_tile.value) in kuikae_ban:
                    _alt = [t for t in player.hand if (int(t.suit), t.value) not in kuikae_ban]
                    if _alt:
                        discard_tile = _alt[-1]
            else:
                discard_tile = arg
            drawn = player.drawn_tile
            giri = "action.tsumogiri" if (drawn is not None and discard_tile == drawn) else "action.tegiri"

            rii_sound = None
            if action in ("riichi", "riichi_open") and not player.riichi:
                rii_declared = True
                player.riichi = True
                player.riichi_idx = len(player.discards)   # 立直宣言牌（接下來 append 的那張）橫放
                player.open_riichi = (action == "riichi_open")   # 開立直：亮手牌、2 飜
                gs.riichi_sticks += 1
                player.score -= 1000
                double_rii[player.seat] = (not any_call) and (len(player.discards) == 0)
                ippatsu[player.seat] = True
                # 記下立直當下各家捨牌數：之後別家打出、他沒榮和的牌對他是現物（電腦防守用）
                player.riichi_snap = {p.seat: len(all_discards(p)) for p in gs.players}
                word = "feed.word_riichi_open" if action == "riichi_open" else "feed.word_riichi"
                # 音效在下面跟打牌聲一起、畫面更新前播（開立直／兩立直有專屬語音，包裡沒錄就退回 riichi）
                rii_sound = ("open_riichi" if action == "riichi_open"
                             else "double_riichi" if double_rii[player.seat] else "riichi")
            elif timed and not already_riichi:   # 立直後自動摸切不算超時
                word = "feed.word_timeout"
            else:
                word = "feed.word_discard"

            if player.drawn_tile is not None:
                player.hand.append(player.drawn_tile); player.drawn_tile = None
            if discard_tile in player.hand:
                player.hand.remove(discard_tile)
            player.discards.append(discard_tile)
            getattr(player, "discards_all", None) or setattr(player, "discards_all", [])
            player.discards_all.append(discard_tile)
            if rii_sound and calib is not None:   # 真人剛宣告立直：私有模組記錄快照（局末結算；出錯不影響對局）
                calib.snapshot(gid, gs, player)
            kuikae_ban = set()
            # 先更新「上家打出」再發動態，反應窗口期間面板才會顯示這一張（而非上一張）
            gs.pending_discard   = discard_tile
            gs.pending_from_seat = player.seat
            if ipp_start:
                ippatsu[player.seat] = False
            _flush_dora()     # 明槓／加槓的槓寶牌：打牌後、別家反應前翻開

            post_note = ""
            if not player.riichi:
                ws = hand_waits(player)   # 含副露的聽牌判定
                if ws:
                    wtiles = [Tile(Suit(s), v) for s, v in sorted(ws)]
                    waits = T.render(wtiles)
                    post_note = i18n.t("feed.tenpai_note", lang_p, waits=waits)
            _update_warn(player)   # 打完牌重算警示（振聽／無役）
            if rii_sound:                         # 音效：立直宣言＋打牌聲，和畫面同時
                await _act_sound(gid, rii_sound, player, fallback="riichi")
            await _act_sound(gid, "discard", player)
            await render_hand(player, "", post_note)

            nxt = _name_ref(gs.players[(player.seat + 1) % len(gs.players)], is_dm)
            # 立直後的摸切照一般打牌顯示「打出 X（摸切）」；「宣告立直」只出現在宣言牌那一張
            if last_call:   # 鳴牌後的打出：合併成「碰了…打出…」一句
                await render_board("feed.call_discard", name=player.username,
                                   call=last_call[0], loser=last_call[1], ctile=last_call[2],
                                   tile=discard_tile, giri=giri, nxt=nxt)
                last_call = None
            else:
                await render_board("feed.discard", name=player.username, word=word,
                                   tile=discard_tile, giri=giri, nxt=nxt)

        gs.pending_discard   = discard_tile
        gs.pending_from_seat = player.seat

        # ── 反應（打字）──
        reaction = await collect_reactions_t(gs, gid, discard_tile, player.seat, thinking_time,
                                             furiten_perm, temp_furiten,
                                             kan_ok=_kan_room(), sancha_abort="三家和" in abortive,
                                             kan_count=kan_count, multi_ron=rs.multi_ron, any_call=any_call)
        wkey = (int(discard_tile.suit), discard_tile.value)

        def _mark_pass(p):          # 能榮和卻放過 → 同巡振聽（立直中＝永久振聽）
            temp_furiten[p.seat] = True
            if p.riichi:
                furiten_perm[p.seat] = True
            _update_warn(p)

        # 宣告榮和的人不是「放過」；三家和直接流局 → 都不標（否則結算前面板會先閃一下「振聽」）
        rkind = reaction[0] if reaction else None
        if rkind != "sanchahou":
            ron_uids = (set(reaction[1]) if rkind == "dblron" else
                        {reaction[1], *(reaction[2] or [])} if rkind == "ron" else set())   # 頭跳被略過的人不算放過
            for p in gs.players:
                if p.seat != player.seat and p.user_id not in ron_uids and wkey in hand_waits(p):
                    _mark_pass(p)

        if reaction:
            rtype, r_uid, extra = reaction
            if rtype == "sanchahou":
                await _draw_sound(gid, "三家和")
                await render_board("feed.sanchahou")
                return ("abort", "result.sanchahou")
            if rtype == "dblron":
                # 雙榮（或關閉途中流局時的三家都和）：r_uid 為依頭跳排序的 uid
                winners = []
                for uid in r_uid:
                    wp = next(p for p in gs.players if p.user_id == uid)
                    res = evaluate_win(gs, wp, discard_tile, is_tsumo=False,
                                       is_ippatsu=ippatsu[wp.seat], is_double_riichi=double_rii[wp.seat],
                                       open_ron_yakuman=(getattr(wp, "open_riichi", False)
                                                         and not (player.riichi and not rii_declared)),
                                       is_renhou=_is_renhou(wp, any_call))
                    if res:
                        winners.append((wp.seat, _pao(res, wp.seat, player.seat), format_winning_hand(wp, discard_tile)))
                if winners and rii_declared:
                    _undo_riichi_decl(player)         # 宣言牌被榮和：退還立直棒
                if len(winners) >= 2:
                    _act_sound_together(gid, "ron", [gs.players[w[0]] for w in winners])   # 雙榮：兩人一起喊「榮」
                    await asyncio.sleep(0)                # 讓背景任務先把混音排進佇列
                    await render_board("feed.tripleron" if len(winners) >= 3 else "feed.dblron", names="".join(
                        f"「{gs.players[w[0]].username}」" for w in winners))
                    return ("dblron", winners, player.seat)
                if len(winners) == 1:
                    wseat, res, hs = winners[0]
                    await _act_sound(gid, "ron", gs.players[wseat])
                    await render_board("feed.ron", name=gs.players[wseat].username,
                                       loser=player.username, tile=discard_tile)
                    return ("ron", wseat, player.seat, res, hs)
                bad = next(p for p in gs.players if p.user_id == r_uid[0])
                await render_board("feed.ron_invalid", name=bad.username)
                for uid in r_uid:  # 皆無效 → 視同放過
                    _mark_pass(next(p for p in gs.players if p.user_id == uid))
                reaction = None
            rp = next((p for p in gs.players if p.user_id == r_uid), None) if reaction else None
            from_name = player.username
            if rtype == "ron" and rp:
                res = evaluate_win(gs, rp, discard_tile, is_tsumo=False,
                                   is_ippatsu=ippatsu[rp.seat], is_double_riichi=double_rii[rp.seat],
                                   open_ron_yakuman=(getattr(rp, "open_riichi", False)
                                                     and not (player.riichi and not rii_declared)),
                                   is_renhou=_is_renhou(rp, any_call))
                if res:
                    if rii_declared:
                        _undo_riichi_decl(player)     # 宣言牌被榮和：退還立直棒
                    _pao(res, rp.seat, player.seat)
                    hs = format_winning_hand(rp, discard_tile)
                    await _act_sound(gid, "ron", rp)      # 宣告榮和的當下喊「榮」
                    await render_board("feed.ron", name=rp.username, loser=from_name, tile=discard_tile)
                    return ("ron", rp.seat, player.seat, res, hs)
                _mark_pass(rp)     # 榮和無效（例如無役）→ 視同放過
                await render_board("feed.ron_invalid", name=rp.username)
            elif rtype == "pon" and rp:
                removed, new_hand = [], []
                for t in rp.hand:
                    if t.suit == discard_tile.suit and t.value == discard_tile.value and len(removed) < 2:
                        removed.append(t)
                    else:
                        new_hand.append(t)
                rp.hand = new_hand
                rp.melds.append(Meld(MeldType.PON, [discard_tile] + removed, player.seat,
                                     called=discard_tile, n_players=len(gs.players)))
                _note_pao(rp, player.seat)     # 第 3 組三元牌／第 4 組風牌 → 打出的人包牌
                if player.discards and player.discards[-1] == discard_tile:
                    player.discards.pop()   # 被碰走 → 從牌河移除
                player.discard_taken = True
                gs.current_seat = rp.seat
                no_draw = True
                any_call = True
                for s in ippatsu:
                    ippatsu[s] = False
                await _act_sound(gid, "pon", rp)       # 喊「碰」和畫面同時
                await render_hand(rp)
                await render_board("feed.pon", name=rp.username, loser=from_name, tile=discard_tile)
                last_call = ("term.pon", from_name, discard_tile)
                if not allow_kuikae:
                    kuikae_ban = {(int(discard_tile.suit), discard_tile.value)}
                continue
            elif rtype == "chi" and rp and extra:
                t1, t2 = extra
                rp.hand.remove(t1); rp.hand.remove(t2)
                meld_tiles = sorted([t1, t2, discard_tile], key=lambda t: (t.suit, t.value))
                rp.melds.append(Meld(MeldType.CHI, meld_tiles, player.seat,
                                     called=discard_tile, n_players=len(gs.players)))
                if player.discards and player.discards[-1] == discard_tile:
                    player.discards.pop()   # 被吃走 → 從牌河移除
                player.discard_taken = True
                gs.current_seat = rp.seat
                no_draw = True
                any_call = True
                for s in ippatsu:
                    ippatsu[s] = False
                await _act_sound(gid, "chi", rp)       # 喊「吃」和畫面同時
                await render_hand(rp)
                await render_board("feed.chi", name=rp.username, loser=from_name, tile=discard_tile)
                last_call = ("term.chi", from_name, discard_tile)
                if not allow_kuikae:
                    kuikae_ban = {(int(discard_tile.suit), discard_tile.value)}
                    _vals = sorted(t.value for t in meld_tiles)
                    if _vals[2] - _vals[0] == 2 and _vals[1] - _vals[0] == 1:   # 順子才有筋食替
                        if discard_tile.value == _vals[0] and _vals[2] + 1 <= 9:
                            kuikae_ban.add((int(discard_tile.suit), _vals[2] + 1))
                        elif discard_tile.value == _vals[2] and _vals[0] - 1 >= 1:
                            kuikae_ban.add((int(discard_tile.suit), _vals[0] - 1))
                continue
            elif rtype == "kan" and rp:
                removed, new_hand = [], []
                for t in rp.hand:
                    if t.suit == discard_tile.suit and t.value == discard_tile.value and len(removed) < 3:
                        removed.append(t)
                    else:
                        new_hand.append(t)
                rp.hand = new_hand
                rp.melds.append(Meld(MeldType.KAN, [discard_tile] + removed, player.seat,
                                     called=discard_tile, n_players=len(gs.players)))
                _note_pao(rp, player.seat)     # 大三元／大四喜／四槓子（第 4 個槓）→ 打出的人包牌
                if player.discards and player.discards[-1] == discard_tile:
                    player.discards.pop()   # 被槓走 → 從牌河移除
                player.discard_taken = True
                _kan_dora(False)    # 大明槓：天鳳／雀魂式打牌後才翻
                gs.current_seat = rp.seat
                any_call = True
                kan_count += 1; kan_seats.add(rp.seat)
                for s in ippatsu:
                    ippatsu[s] = False
                rinshan_next = True
                await _act_sound(gid, "kan", rp)       # 喊「槓」和畫面同時
                await render_hand(rp)
                await render_board("feed.kan", name=rp.username, loser=from_name, tile=discard_tile)
                last_call = ("term.kan", from_name, discard_tile)
                continue

        # ── 途中流局檢查（一張牌捨出、無人鳴牌後；規則關閉途中流局則照打）──
        n = len(gs.players)
        # 四風連打：四人第一巡捨同一張風牌、其間無人鳴牌
        if "四風連打" in abortive and n == 4 and not any_call and all(len(p.discards) == 1 for p in gs.players):
            firsts = [p.discards[0] for p in gs.players]
            f0 = firsts[0]
            if f0.suit == Suit.WIND and all(d.suit == Suit.WIND and d.value == f0.value for d in firsts):
                await _draw_sound(gid, "四風連打")
                await render_board("feed.suufon", name=player.username)
                return ("abort", "result.suufon")
        # 四家立直：全員立直且最後一張立直宣言牌無人榮和
        if "四家立直" in abortive and all(p.riichi for p in gs.players):
            await _draw_sound(gid, "四家立直")
            await render_board("feed.suucha_riichi")
            return ("abort", "result.suucha_riichi")
        # 四槓散了：場上累計四槓且由兩人以上宣告（同一人四槓＝四槓子，不流局）
        if "四槓散了" in abortive and kan_count >= 4 and len(kan_seats) >= 2:
            await _draw_sound(gid, "四槓散了")
            await render_board("feed.suukaikan")
            return ("abort", "result.suukaikan")

        gs.current_seat = (gs.current_seat + 1) % len(gs.players)


async def match_loop_t(gid: str, channel: discord.TextChannel) -> None:
    """0.2：討論串版多局對戰。"""
    config       = _room_configs.get(gid, {})
    rs           = rulesets.resolve(config)       # 這桌的規則集（擊飛、結算馬點等）
    length       = config.get("length", "tonpuu")
    tobi         = rs.tobi
    players_info = _waiting.get(gid, [])
    channel_id   = str(channel.id) if channel is not None else gid   # 段位賽 DM 無頻道
    th           = _threads[gid]
    public       = th["public"]
    tsumo_ct  = Counter()   # 自摸次數
    ron_ct    = Counter()   # 榮和次數
    riichi_ct = Counter()   # 立直次數
    houju_ct  = Counter()   # 放銃次數
    houju_pts = Counter()   # 放銃失點
    gain_pts  = Counter()   # 累計獲得點數（每局正向點數變動之和）
    best_win  = {}          # uid -> (打點, 等級名)：本場最高和了
    shown_all_last = False
    end_wind = 1 if length == "tonpuu" else 2   # 1=東風戰 2=半莊

    try:
        while True:
            outcome = await play_hand_t(gid, channel)
            if outcome is None:
                if calib is not None:
                    calib.discard(gid)
                return
            if calib is not None:
                try:                              # 放銃率校正：把這局真人立直的待牌樣本寫進資料庫（背景執行緒，不卡對局）
                    await asyncio.to_thread(calib.flush, gid)
                except Exception:
                    pass
            gs = _games[gid]
            # 一局結束：先刪這局的牌河訊息與手牌面板（結算畫面不殘留舊牌桌），下一局會重發
            for _om in list(th.get("river_msg", {}).values()) + list(th.get("hand_msg", {}).values()):
                if _om:
                    try:
                        await _om.delete()   # 牌河是一組訊息（MsgGroup.delete 會逐則刪）
                    except Exception:
                        pass
            th.get("river_msg", {}).clear()
            th.get("hand_msg", {}).clear()
            tenpai = None
            header_key, header_kw = "", {}
            hand_str = ""
            draw_key = "result.draw_title"
            dbl_winners = None   # 雙榮：[(seat, result, hand_str), …]，否則 None

            # 本局立直者：須在 advance_*（會清除 riichi 旗標）之前統計
            riichi_uids = [p.user_id for p in gs.players if p.riichi]
            for uid in riichi_uids:
                riichi_ct[uid] += 1
            win_seats: list[int] = []   # 本局贏家座位（牌譜結算用）
            loser_seat = None           # 本局放銃者座位
            _pre = (gs.round_wind, gs.round_num, gs.dealer_seat)   # 結算前的場況：之後比對就知道莊家有沒有連莊（和了止め用）

            if outcome[0] == "tsumo":
                _, wseat, result, hand_str = outcome
                log = st.apply_tsumo(gs, wseat, result)
                header_key, header_kw = "result.tsumo", {"name": gs.players[wseat].username}
                tsumo_ct[gs.players[wseat].user_id] += 1
                win_seats = [wseat]
                st.advance_after_win(gs, wseat)
            elif outcome[0] == "ron":
                _, wseat, lseat, result, hand_str = outcome
                log = st.apply_ron(gs, wseat, lseat, result)
                header_key, header_kw = "result.ron", {
                    "name": gs.players[wseat].username, "loser": gs.players[lseat].username}
                ron_ct[gs.players[wseat].user_id] += 1
                houju_ct[gs.players[lseat].user_id] += 1
                houju_pts[gs.players[lseat].user_id] += max(0, -log.deltas.get(lseat, 0))
                win_seats, loser_seat = [wseat], lseat
                st.advance_after_win(gs, wseat)
            elif outcome[0] == "dblron":
                # 雙榮（ダブロン）：兩家同時榮和、放銃者分別支付
                _, dbl_winners, lseat = outcome
                log = st.apply_ron_multi(gs, [(s, r) for s, r, _ in dbl_winners], lseat)
                for s, _, _ in dbl_winners:
                    ron_ct[gs.players[s].user_id] += 1
                houju_ct[gs.players[lseat].user_id] += 1
                houju_pts[gs.players[lseat].user_id] += max(0, -log.deltas.get(lseat, 0))
                win_seats, loser_seat = [s for s, _, _ in dbl_winners], lseat
                # 莊家若在贏家中→連莊，否則輪莊
                dealer = gs.dealer_seat
                st.advance_after_win(gs, dealer if any(s == dealer for s, _, _ in dbl_winners)
                                     else dbl_winners[0][0])
            elif outcome[0] == "nagashi":
                _, nagashi_seats, tenpai = outcome
                log = st.apply_nagashi(gs, nagashi_seats)
                from .scoring import ScoreResult
                winner = gs.players[nagashi_seats[0]]
                pts = 12000 if winner.is_dealer else 8000
                result = ScoreResult(yaku=[("流局滿貫", 5)], han=5, fu=0,
                                     points=pts, name="流局滿貫", valid=True)
                names = "、".join(gs.players[s].username for s in nagashi_seats)
                header_key, header_kw = "result.nagashi", {"names": names}
                hand_str = "　".join(str(t) for t in winner.discards)
                for s in nagashi_seats:
                    tsumo_ct[gs.players[s].user_id] += 1
                win_seats = list(nagashi_seats)
                st.advance_after_draw(gs, tenpai)
            elif outcome[0] == "abort":
                # 途中流局（九種九牌／四風連打／四槓散了／四家立直／三家和）：
                # 莊家連莊、本場 +1，無點數移動、無聽牌罰符；立直棒留到下一局
                draw_key = outcome[1]
                log = st.SettleLog({p.seat: 0 for p in gs.players}, note=draw_key)
                result = None
                st.advance_abortive(gs)
            else:
                _, tenpai = outcome
                log = st.apply_ryuukyoku(gs, tenpai)
                result = None
                st.advance_after_draw(gs, tenpai)
            # 本局獲得點數（正向變動）累加
            for s, d in log.deltas.items():
                if d > 0:
                    gain_pts[gs.players[s].user_id] += d

            # 牌譜：每局結算事件（以 user_id 記錄，供和了率等進階數據與回放）
            try:
                def _detail(r):                          # 和了詳情（供回放和牌儀式）
                    return {"yaku": [[n, h] for n, h in (r.yaku or [])],
                            "yakuman": [n for n, *_ in (r.yakuman or [])],
                            "han": r.han, "fu": r.fu, "points": r.points, "name": r.name}
                if outcome[0] == "dblron":
                    win_points = {gs.players[s].user_id: r.points for s, r, _ in dbl_winners}
                    win_names  = {gs.players[s].user_id: r.name for s, r, _ in dbl_winners}
                    win_hands  = {gs.players[s].user_id: hs for s, _, hs in dbl_winners}
                    win_detail = {gs.players[s].user_id: _detail(r) for s, r, _ in dbl_winners}
                elif win_seats and result is not None and outcome[0] in ("tsumo", "ron"):
                    win_points = {gs.players[s].user_id: result.points for s in win_seats}
                    win_names  = {gs.players[s].user_id: result.name for s in win_seats}
                    win_hands  = {gs.players[s].user_id: hand_str for s in win_seats}
                    win_detail = {gs.players[s].user_id: _detail(result) for s in win_seats}
                else:
                    win_points, win_names, win_hands, win_detail = {}, {}, {}, {}
                for _uid, _pts in win_points.items():   # 累積本場最高和了
                    if _pts > best_win.get(_uid, (0,))[0]:
                        best_win[_uid] = (_pts, win_names.get(_uid, ""), win_hands.get(_uid, ""))
                _is_riichi = any(u in riichi_uids for u in win_detail)
                db.log_action(gid, gs.turn, {
                    "t": "settle",
                    "win": outcome[0],
                    "winners": [gs.players[s].user_id for s in win_seats],
                    "loser": gs.players[loser_seat].user_id if loser_seat is not None else None,
                    "riichi": riichi_uids,
                    "furo": [p.user_id for p in gs.players if p.melds],   # 本局有副露者
                    "wp": win_points,                                    # 和了打點（贏家）
                    "wh": win_hands,                                     # 和了牌型（贏家）
                    "wd": win_detail,                                    # 和了詳情（役/飜符/點，供回放儀式）
                    "dora": [str(t) for t in gs.dora_indicators[:gs.revealed_dora]],
                    "ura": ([str(t) for t in gs.ura_indicators[:gs.revealed_dora]] if _is_riichi else []),
                    "deltas": {gs.players[s].user_id: int(d) for s, d in log.deltas.items()},
                })
            except Exception as e:
                print(f"[gamelog] settle 記錄失敗：{e}")

            db.update_game_state(gid, "playing", gs.to_dict())

            # 一局結束：先把各家手牌面板刪掉，讓結果獨佔畫面（下一局再重建）
            for uid, hm in list(th.get("hand_msg", {}).items()):
                if hm:
                    try:
                        await hm.delete()
                    except Exception:
                        pass
                th["hand_msg"][uid] = None

            # 和牌：公開串與各私人串都做「逐一揭曉」的和牌儀式；流局則送結果文字
            # 公開串用房間語言（＝開房大廳的語言），各私人串用該玩家語言。每則 = (訊息, 完整文字, 語言)
            # 公開串訊息保留為紀錄、私人串訊息換局前刪除，故分開收集。
            private = th.get("private", {})
            pub_count = 1 if public is not None else 0   # DM 段位賽無公開串
            rlang = config.get("lang", i18n.DEFAULT)
            targets = ([(public, rlang)] if public is not None else []) + \
                      [(private[uid], i18n.get_user_lang(uid)) for uid in private]
            pub_pairs, priv_pairs = [], []
            # ⏭ 跳過：每位在場真人（非電腦、非掛機）按一次，全員按過就快轉儀式並結束倒數；沒有在場真人就不放鈕
            _humans = [p.user_id for p in gs.players if not p.is_bot]
            _voters = [p.user_id for p in gs.players if not p.is_bot and not getattr(p, "afk", False)]
            skip = ResultSkip(_humans, _voters) if _voters else None

            def _split(pairs):             # 依 targets 順序分回公開／私人
                for idx, c in enumerate(pairs):
                    if c[0] is not None:
                        (pub_pairs if idx < pub_count else priv_pairs).append(c)

            if dbl_winners is not None:
                # 雙榮：依序揭曉每位贏家（「榮」已在宣告雙榮時一起喊過；最後一位才附上合計分數表）
                for i, (seat, res, hs) in enumerate(dbl_winners):
                    hkw = {"name": gs.players[seat].username, "loser": gs.players[lseat].username}
                    vo = CeremonyVoice(gid, _voice_uid(gs.players[seat]))
                    try:
                        _split(await win_ceremony(targets, gs, "result.ron", hkw, hs, res, log,
                                                  show_log=(i == len(dbl_winners) - 1), voice=vo,
                                                  skip=skip))
                    except Exception as e:
                        print(f"[ceremony] 雙榮儀式失敗：{e!r}")
            elif result is not None:
                if outcome[0] == "nagashi":    # 流局滿貫：開場報「流局」（房主的包），役與階級由達成者唸
                    vo = CeremonyVoice(gid, _voice_uid(gs.players[win_seats[0]]) if win_seats else None,
                                       opener="ryuukyoku", table=True)
                else:    # 自摸／榮和：「自摸」「榮」已在宣告當下喊過，儀式只唸役與階級
                    vo = CeremonyVoice(gid, _voice_uid(gs.players[win_seats[0]]) if win_seats else None)
                try:
                    _split(await win_ceremony(targets, gs, header_key, header_kw, hand_str, result, log,
                                              voice=vo, skip=skip, tenpai=tenpai))
                except Exception as e:
                    print(f"[ceremony] 和牌儀式失敗：{e!r}")
            else:
                if outcome[0] != "abort":  # 荒牌流局（途中流局在宣告當下已播過）
                    await _draw_sound(gid, "ryuukyoku")
                async def _send_draw(pt, txt, lg):
                    try:
                        if skip is None:
                            return (await pt.send(txt), txt, lg)
                        v = skip.new_view(lg)
                        m = await pt.send(txt, view=v)
                        skip.bind(v, m)
                        return (m, txt, lg)
                    except Exception:
                        return None
                # 公開頻道與每位玩家的結果訊息同時送出（原本一個一個送，越後面的人比聲音晚越多）
                pub_job = (_send_draw(public, result_body("", "", None, log, gs, tenpai, rlang, draw_key), rlang)
                           if public is not None else asyncio.sleep(0))
                jobs = []
                for uid, pt in private.items():
                    lg = i18n.get_user_lang(uid)
                    jobs.append(_send_draw(pt, result_body("", "", None, log, gs, tenpai, lg, draw_key), lg))
                pub_res, *priv_res = await asyncio.gather(pub_job, *jobs)
                if pub_res:
                    pub_pairs.append(pub_res)
                priv_pairs.extend(x for x in priv_res if x)

            pairs = pub_pairs + priv_pairs
            _rdata = None                                    # 觀戰網站用的結構化結果（跟著最後一則文字一起給）
            try:
                _wins = (dbl_winners if dbl_winners is not None
                         else [(s, result, hand_str) for s in win_seats] if result is not None else [])
                _rdata = spectate.hand_result(gs, outcome[0], _wins, loser_seat, tenpai, log,
                                              note=draw_key if outcome[0] == "abort" else "")
            except Exception as e:
                print(f"[spectate] 整理結果失敗：{e!r}")
            for _i, (_m, _txt, _lg) in enumerate(pub_pairs):   # 觀戰：結果文字（即時頻道馬上貼，明牌頻道延遲貼）
                spectate.event(gid, _txt, _rdata if _i == len(pub_pairs) - 1 else None)
            result_msg = pub_pairs[0][0] if pub_pairs else None
            priv_msgs  = [p[0] for p in priv_pairs]

            # 全部顯示完 → 保留完整結果，倒數 5 秒；最後一局改顯示「結束對局」
            # 莊家連莊＝場況沒變（途中流局也不輪莊，但不算「和了／聽牌」，不給和了止め）
            _renchan = outcome[0] != "abort" and (gs.round_wind, gs.round_num, gs.dealer_seat) == _pre
            over = st.is_game_over(gs, length, tobi, rs=rs, start_points=config.get("start_points"),
                                   renchan=_renchan)
            if not any((not p.is_bot) and not getattr(p, "afk", False)
                       for p in gs.players):                 # 沒有真人在玩了（都掛機）→ 結束
                over = True
                for tch, lg in _thread_langs(public, th.get("private", {}), config.get("lang", i18n.DEFAULT)):
                    if tch is not None:
                        try:
                            await tch.send(i18n.t("msg.afk_end", lg))
                        except Exception:
                            pass
            await _result_countdown(pairs, 5, "countdown.end" if over else "countdown.next_hand", skip=skip)
            if over:
                break

            # 換下一局：公開串保留每局結果（不刪），只清掉各私人串的結果副本
            for m in priv_msgs:
                if m:
                    try:
                        await m.delete()
                    except Exception:
                        pass

            # 本局結束、最終局開打前秀「ALL LAST」（gs 已輪莊到下一局的局數）
            # 四人東風＝東4 前（東3 結束）、三人東風＝東3 前（東2 結束）、半莊則為南場對應局
            # 公開串 + 各私人手牌串都秀，玩家在自己的討論串也看得到
            if (not shown_all_last and gs.round_wind == end_wind
                    and gs.round_num == len(gs.players)):
                shown_all_last = True
                banners = []
                for tch, lg in _thread_langs(public, th.get("private", {}), config.get("lang", i18n.DEFAULT)):
                    if tch is None:
                        continue
                    try:
                        banners.append(await tch.send(f"# 🏁 {i18n.t('result.all_last', lg)}"))
                    except Exception:
                        pass
                await asyncio.sleep(2.5)
                for b in banners:
                    try:
                        await b.delete()
                    except Exception:
                        pass

            for _k in [k for k in _auto_modes if k[0] == gid]:   # ⚙️ 自動操作每局重置（面板標記由 auto_marker 即時算，下一局的新面板就不會再有）
                _auto_modes.pop(_k, None)
            new_gs = deal_next_hand(gid, players_info, gs)
            _games[gid] = new_gs
            spectate.new_hand(gid)
            spectate.record(gid, new_gs, "")
            try:                                          # 每局牌山落地（供日後完整重現手牌）
                db.log_action(gid, new_gs.turn,
                              {"t": "handstart", "wall": new_gs.wall_seed,
                               "method": new_gs.wall_method, "rng": new_gs.wall_rng_seed})
            except Exception:
                pass
            if th.get("board_msg"):
                try:
                    await th["board_msg"].sync(
                        board_parts(new_gs, config.get("lang", i18n.DEFAULT)) + [board_status_text("")])
                except Exception:
                    pass
            for p in new_gs.players:
                if p.is_bot:
                    continue
                pt = th["private"].get(p.user_id)
                if not pt:
                    continue
                try:
                    _lang = i18n.get_user_lang(p.user_id)
                    _apply_skin(p.user_id)
                    # 換局：先刪上一局的牌河訊息與手牌面板，再發新的一組（牌河在上）
                    for _om in (th.get("river_msg", {}).get(p.user_id),
                                th["hand_msg"].get(p.user_id)):
                        if _om:
                            try:
                                await _om.delete()
                            except Exception:
                                pass
                    th.setdefault("river_msg", {})[p.user_id] = await MsgGroup.send(
                        pt, river_parts(new_gs, _lang))
                    th["hand_msg"][p.user_id] = await pt.send(
                        make_hand_panel(p, lang=_lang),
                        view=make_hand_view(gid, _lang))
                except Exception:
                    pass
            await asyncio.sleep(1)

        gs = _games[gid]
        rows = st.final_standings(gs, start_points=config.get("start_points"),
                                  length=config.get("length", "hanchan"),
                                  ruleset=config.get("ruleset", "mixed"), rs=rs)
        # 最終順位：公開串用母本、各私人手牌串用該玩家語言（確保自己討論串也看得到）
        for tch, lg in _thread_langs(public, th.get("private", {}), config.get("lang", i18n.DEFAULT)):
            if tch is None:
                continue
            try:
                await tch.send(_standings_lines(rows, lg))
            except Exception as e:
                print(f"[standings] 發送最終順位失敗：{e}")
        spectate.event(gid, _standings_lines(rows, config.get("lang", i18n.DEFAULT)), spectate.standings_result(rows))
        spectate.finish(gid, gs)
        try:                                          # 比賽的桌：記錄這局的精算結果
            from . import tournament
            tournament.on_game_end(gid, gs)
        except Exception as e:
            print(f"[tournament] 記錄結果失敗：{e!r}")
        # 之後才寫資料庫與個人統計
        try:
            db.finish_game(gid, gs.to_dict())
        except Exception as e:
            print(f"[db] finish_game 失敗：{e}")
        start_pts = _start_points(config, gs.is_sanma)
        mode = "sanma" if len(gs.players) == 3 else "yonma"
        rank_of = {p.user_id: i + 1 for i, p in enumerate(sorted(gs.players, key=lambda p: -p.score))}
        for p in gs.players:
            if p.is_bot:
                continue
            try:
                db.add_game_record(
                    game_id=gid, user_id=p.user_id, username=p.username, mode=mode,
                    rank=rank_of[p.user_id], score=p.score, score_delta=p.score - start_pts,
                    tsumo=tsumo_ct[p.user_id], ron=ron_ct[p.user_id],
                    houju=houju_ct[p.user_id], houju_points=houju_pts[p.user_id],
                    riichi=riichi_ct[p.user_id], gain_points=gain_pts[p.user_id],
                )
            except Exception as e:
                print(f"[stats] add_game_record 失敗：{e}")

        # 任務：每日第一場對局 → 發活躍度；並更新最高和了
        for p in gs.players:
            if p.is_bot:
                continue
            try:
                db.reward_play(p.user_id, p.username)
                if p.user_id in best_win:
                    pts, nm, hand = best_win[p.user_id]
                    db.update_best_win(p.user_id, pts, nm, hand, p.username)
            except Exception as e:
                print(f"[task] reward/best_win 失敗：{e}")

        # 段位賽：更新段位／R，並把變化通知各玩家
        if config.get("ranked"):
            try:
                from . import rating as _rt
                results = [(p.user_id, rank_of[p.user_id]) for p in gs.players]
                names   = {p.user_id: p.username for p in gs.players}
                before  = {p.user_id: db.get_rating(p.user_id, mode)
                           for p in gs.players if not p.is_bot}
                updated = db.apply_ranked_game(mode, results, names)
                for uid, v in updated.items():
                    pt = th.get("private", {}).get(uid)
                    if not pt:
                        continue
                    lg = i18n.get_user_lang(uid)
                    b  = before.get(uid) or {}
                    dr = v["rate"] - b.get("rate", _rt.START_RATE)
                    try:
                        await pt.send(i18n.t(
                            "rank.result", lg, dan=_rt.dan_name(v["dan_idx"]),
                            pt=_rt.pt_text(v["dan_idx"], v["dan_pt"]), rate=v["rate"],
                            dr=(f"+{dr:.1f}" if dr >= 0 else f"{dr:.1f}")))
                    except Exception:
                        pass
            except Exception as e:
                print(f"[rank] 段位結算失敗：{e}")

        if th.get("is_dm"):
            pass   # 段位賽走 DM，不封存／刪除（DM 自然保留）
        elif th.get("is_channels"):
            # 0.7 類別模式：公開頻道發結束訊息＋刪除按鈕，數分鐘後自動刪
            await _finish_channels(th, config.get("lang", i18n.DEFAULT))
        elif th.get("board_msg") is not None:
            # 觀戰：保留約一分鐘讓大家看結果，再刪除討論串
            await _delete_announce(th)
            _schedule_delete_threads(th, 60)
        else:
            # 真人對局：封存（保留供回顧）
            await _archive_threads(th)
    finally:
        _cleanup(gid, channel_id)


# ═══════════════════════════════════════════════════════════════
#  Match loop（多局：東風戰／半莊）
# ═══════════════════════════════════════════════════════════════

def deal_next_hand(gid: str, players_info: list[dict], prev: GameState) -> GameState:
    """開新一局：重洗牌山、重新配牌，但保留分數、莊家、場風局數、本場、立直棒。"""
    gs = new_game(gid, players_info, prev.is_sanma, wall_method=prev.wall_method,
                  red_fives=prev.red_fives)       # 赤寶牌張數沿用上一局（舊存檔＝None＝預設）
    gs.round_wind    = prev.round_wind
    gs.round_num     = prev.round_num
    gs.honba         = prev.honba
    gs.riichi_sticks = prev.riichi_sticks
    gs.dealer_seat   = prev.dealer_seat
    for p, pp in zip(gs.players, prev.players):
        p.score     = pp.score
        p.is_dealer = (p.seat == prev.dealer_seat)
        p.afk_count = getattr(pp, "afk_count", 0)
        p.afk       = getattr(pp, "afk", False)   # 掛機狀態延續到下一局（按鈕接回才解除）
    gs.current_seat = prev.dealer_seat   # 莊家先摸
    return gs


def format_winning_hand(player: PlayerState, win_tile: Tile) -> str:
    """和牌手牌顯示：門前手牌＋副露，並以｜標出和牌張（表情自帶留白，牌之間不再補空格）。
    副露被叫的那張與和牌張前面帶橫放標記（tiles.SIDE_MARK），emojify_hand 時換成橫牌表情。"""
    hand_sorted = sorted(player.hand, key=lambda t: (t.suit, t.value))
    return T.win_hand(hand_sorted, player.melds, win_tile, player.seat)


class _SkipButton(discord.ui.Button):
    """結算畫面的「⏭ 跳過」鈕（標籤帶進度 n/總人數）。"""
    def __init__(self, skip: "ResultSkip", lang: str):
        super().__init__(label=skip.label(lang), style=discord.ButtonStyle.secondary)
        self.skip = skip

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.skip.press(interaction)


class ResultSkip:
    """一局結算（和牌儀式＋倒數）的跳過投票：humans＝本局所有真人（才能按），voters＝在場真人（非電腦、非掛機，才計票）。
    每位 voter 按一次；全員按過 → event 設起：和牌儀式直接快轉到最終畫面、倒數立刻結束。
    每局重建一個；雙榮的多段儀式與倒數共用同一個。"""
    def __init__(self, humans, voters):
        self.humans  = set(str(u) for u in humans)
        self.voters  = set(str(u) for u in voters)
        self.pressed: set = set()
        self.event   = asyncio.Event()
        self.closed  = False
        self.entries: list = []        # [{"view","btn","lang","msg"}]：每則附鈕的訊息
        self._cleared: set = set()     # 已另外把 view 收掉的訊息 id

    def label(self, lang: str) -> str:
        total = len(self.voters)
        if total <= 1:
            return i18n.t("btn.skip", lang)
        return i18n.t("btn.skip_n", lang, n=len(self.pressed & self.voters), total=total)

    def new_view(self, lang: str) -> discord.ui.View:
        v = discord.ui.View(timeout=None)
        b = _SkipButton(self, lang)
        v.add_item(b)
        self.entries.append({"view": v, "btn": b, "lang": lang, "msg": None})
        return v

    def bind(self, view, msg) -> None:
        """送出訊息後登記（之後更新進度、結束時收掉按鈕要用）。"""
        for e in self.entries:
            if e["view"] is view:
                e["msg"] = msg

    def final_kw(self, msg) -> dict:
        """倒數結束還原結果時順便收掉按鈕：回傳要加進 edit 的參數。"""
        if msg is not None:
            self._cleared.add(getattr(msg, "id", id(msg)))
        return {"view": None}

    async def press(self, inter: discord.Interaction) -> None:
        lang = i18n.get_user_lang(inter.user.id, inter.guild_id, inter.channel)
        uid  = str(inter.user.id)
        if uid not in self.humans:
            await inter.response.send_message(i18n.t("skip.players_only", lang), ephemeral=True)
            return
        if self.closed or self.event.is_set():
            await inter.response.defer()
            return
        if uid not in self.voters:                 # 掛機中的人不計票
            await inter.response.send_message(i18n.t("skip.afk", lang), ephemeral=True)
            return
        if uid in self.pressed:
            await inter.response.send_message(
                i18n.t("skip.already", lang, n=len(self.pressed & self.voters), total=len(self.voters)),
                ephemeral=True)
            return
        self.pressed.add(uid)
        if self.pressed >= self.voters:
            # 最後一票：先回應互動、再設事件（結算那邊接著會編輯／收掉按鈕，順序反了按鈕會被這次回應蓋回來）
            try:
                await inter.response.defer()
            except Exception:
                pass
            self.event.set()
            return
        for e in self.entries:                      # 所有訊息上的進度一起更新
            e["btn"].label = self.label(e["lang"])
        mine = getattr(inter.message, "id", None)
        mine_view = next((e["view"] for e in self.entries
                          if e["msg"] is not None and getattr(e["msg"], "id", None) == mine), None)
        others = [e for e in self.entries
                  if e["msg"] is not None and getattr(e["msg"], "id", None) != mine]
        try:
            await inter.response.edit_message(view=mine_view)
        except Exception:
            try:
                await inter.response.defer()
            except Exception:
                pass

        async def _upd(e):
            try:
                await e["msg"].edit(view=e["view"])
            except Exception:
                pass
        await asyncio.gather(*[_upd(e) for e in others])

    async def close(self) -> None:
        """結算結束：之後的按壓無效，並把還掛著按鈕的訊息收乾淨。"""
        self.closed = True

        async def _rm(e):
            try:
                await e["msg"].edit(view=None)
            except Exception:
                pass
        await asyncio.gather(*[_rm(e) for e in self.entries
                               if e["msg"] is not None
                               and getattr(e["msg"], "id", id(e["msg"])) not in self._cleared])


class CeremonyVoice:
    """和牌儀式的語音：揭曉到哪就唸到哪（標題＝自摸／榮和、每個役名、最後的打點階級），唸完才揭曉下一個。
    uid＝和牌者（用他的語音包；電腦＝房主的電腦語音；掛機／沒選＝不出聲，儀式照原本節奏走）。
    opener＝標題時播的音（目前只有流局滿貫的「流局」；自摸／榮和改在宣告當下就喊）；
    table＝開場音用房主的包。"""
    def __init__(self, gid: str, uid, opener: str | None = None, table: bool = False):
        self.gid, self.uid, self.opener, self.table = gid, uid, opener, table

    async def open(self) -> None:
        from . import sfx
        try:
            if self.opener and self.table:
                await sfx.say_table(self.gid, self.opener)
            elif self.opener:
                await sfx.say(self.gid, self.opener, self.uid)
        except Exception:
            pass

    async def say(self, name: str) -> None:
        from . import sfx
        try:
            await sfx.say(self.gid, name, self.uid)
        except Exception:
            pass


async def win_ceremony(targets: list, gs: GameState, header_key: str, header_kw: dict,
                       hand_str: str, result, log: "st.SettleLog", show_log: bool = True,
                       voice: CeremonyVoice | None = None, skip: "ResultSkip | None" = None,
                       tenpai=None) -> list:
    """和牌儀式：所有頻道（targets＝[(頻道, 語言), …]）**一起**逐步揭曉——標題 → 寶牌與手牌 → 一個一個役 → 等級與點數。
    有語音時每一步在文字出現後才播對應的音，等它唸完才揭曉下一個，文字和語音對得上；沒語音就照固定節奏。
    show_log=False 時不附最終分數表（雙榮時只在最後一位附上合計）。
    tenpai＝聽牌者座位（流局滿貫用）：最終畫面在點數和分數表之間列出各家的手牌與待牌。
    skip＝「⏭ 跳過」投票：全員按過（event 設起）後，剩下的步驟不再等待、不再播語音，直接顯示最終畫面
    （已經在播的語音讓它唸完，但不再等它）。
    回傳 [(訊息, 完整文字, 語言), …]，順序同 targets（發送失敗的訊息為 None）。"""
    loop = asyncio.get_running_loop()
    names = [n for n, *_ in (result.yaku or [])] + [n for n, *_ in (result.yakuman or [])]
    is_riichi = any("立直" in (n or "") for n in names)
    head = {lg: f"# 🎉 {i18n.t(header_key, lg, **header_kw)}" for _, lg in targets}
    top  = {lg: f"{head[lg]}\n{dora_reveal_text(gs, is_riichi, lg)}\n## {T.emojify_hand(hand_str)}"
            for _, lg in targets}

    def _fast() -> bool:                                   # 已按跳過 → 快轉
        return skip is not None and skip.event.is_set()

    async def _nap(secs: float) -> None:                   # 可被跳過打斷的等待
        if secs <= 0:
            return
        if skip is None:
            await asyncio.sleep(secs)
            return
        try:
            await asyncio.wait_for(skip.event.wait(), secs)
        except asyncio.TimeoutError:
            pass

    async def _play(sound) -> None:                        # 播語音並等它唸完；中途按跳過就不再等（語音在背景唸完）
        if skip is None:
            await sound()
            return
        task = asyncio.ensure_future(sound())
        waiter = asyncio.ensure_future(skip.event.wait())
        try:
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            task.cancel()
            raise
        finally:
            waiter.cancel()
        if not task.done():
            _bg_tasks.add(task)
            task.add_done_callback(_bg_tasks.discard)

    async def beat(edit, sound, wait: float, essential: bool = False) -> None:
        """一步：先把所有訊息改好（文字真的出現了），再播對應的音並等它唸完；整步至少 wait 秒。
        不能邊改邊播：Discord 編輯同一則訊息太頻繁會被限速延後，聲音就會跑在文字前面。
        快轉中：非必要的中間步驟整步略過；essential（送標題、最終畫面）照做但不播音、不等待。"""
        if _fast() and not essential:
            return
        t0 = loop.time()
        await edit()
        if _fast():
            return
        if sound is not None:
            await _play(sound)
        rest = wait - (loop.time() - t0)
        if rest > 0:
            await _nap(rest)

    async def _edit_all(build) -> None:
        async def one(m, lg):
            if m is not None:
                try:
                    await m.edit(content=build(lg))
                except Exception:
                    pass
        await asyncio.gather(*[one(m, lg) for m, lg in msgs])

    msgs: list = []

    async def _send_heads() -> None:                       # ① 只放自摸／榮和標題
        async def one(ch, lg):
            try:
                if skip is None:
                    return await ch.send(head[lg])
                v = skip.new_view(lg)
                m = await ch.send(head[lg], view=v)
                skip.bind(v, m)
                return m
            except Exception:
                return None
        sent = await asyncio.gather(*[one(ch, lg) for ch, lg in targets])
        msgs.extend(zip(sent, [lg for _, lg in targets]))

    await beat(_send_heads, voice.open if voice else None, 1.0, essential=True)
    await beat(lambda: _edit_all(lambda lg: top[lg]), None, 1.0)   # ② 寶牌／裏寶牌＋手牌

    if result.yakuman:
        items = [(n, None) for n, _ in result.yakuman]
    else:
        items = [(n, h) for n, h in result.yaku]
    langs = list(dict.fromkeys(lg for _, lg in targets))   # 同語言的頻道共用同一份文字
    shown = {lg: [] for lg in langs}
    for name, han in items:                                # ③ 一個一個役（唸一個揭曉一個）
        for lg in langs:
            disp = i18n.yaku(name, lg)
            shown[lg].append(f"・**{disp}**" if han is None else f"・{disp}　{han}飜")
        # 0 飜的懸賞（立直沒中裏寶牌）照樣列出，但不唸
        await beat(lambda: _edit_all(lambda lg: top[lg] + "\n" + "\n".join(shown[lg])),
                   (lambda n=name: voice.say(n)) if voice and han != 0 else None, 0.9)

    await _nap(0.4)
    bodies = {}
    for lg in langs:                                       # ④ 等級與點數（滿貫以上唸階級）
        pts = i18n.t("win.points", lg, n=result.points)
        if result.yakuman:
            score_line = f"## ✨ {i18n.yaku(result.name, lg)}　{pts}"
        else:
            nm = f"　{i18n.yaku(result.name, lg)}" if result.name else ""
            score_line = f"## {i18n.t('win.han_fu', lg, han=result.han, fu=result.fu)}{nm}　{pts}"
        body = top[lg] + "\n" + "\n".join(shown[lg]) + f"\n\n{score_line}"
        for _n, _seat, _b in (getattr(result, "pao", None) or []):    # 包牌：誰負責支付
            body += "\n" + i18n.t("result.pao", lg, name=gs.players[_seat].username)
        tail = "\n\n" + log.describe(gs) if show_log else ""
        if tenpai is not None:
            body += "\n\n" + tenpai_text(gs, tenpai, lg, _RESULT_LIMIT - len(body) - len(tail) - 2)
        bodies[lg] = body + tail
    from . import sfx
    tier = sfx.tier_sound(getattr(result, "name", "") or "")
    await beat(lambda: _edit_all(lambda lg: bodies[lg]),
               (lambda: voice.say(tier)) if (voice and tier) else None, 0.0, essential=True)
    return [(m, bodies[lg], lg) for m, lg in msgs]


async def _result_countdown(pairs: list, secs: int = 5,
                            tail_key: str = "countdown.next_hand",
                            skip: "ResultSkip | None" = None) -> None:
    """一局結果全部顯示完後，保留完整結果並於尾端倒數（每則訊息依其語言）。
    pairs：[(訊息, 完整文字, 語言), ...]；tail_key：倒數後動作的翻譯鍵；
    skip：全員按過「⏭ 跳過」就立刻結束倒數；結束時一併收掉按鈕。"""
    for n in range(secs, 0, -1):
        if skip is not None and skip.event.is_set():
            break
        for m, base, lg in pairs:
            if not m:
                continue
            try:
                line = i18n.t("countdown.line", lg, n=n, tail=i18n.t(tail_key, lg))
                await m.edit(content=f"{base}\n\n{line}")
            except Exception:
                pass
        if skip is None:
            await asyncio.sleep(1)
        else:
            try:
                await asyncio.wait_for(skip.event.wait(), 1)
            except asyncio.TimeoutError:
                pass
    # 倒數結束後還原為乾淨結果（保留下來的公開紀錄不會殘留倒數字樣）
    for m, base, lg in pairs:
        if m:
            try:
                await m.edit(content=base, **(skip.final_kw(m) if skip is not None else {}))
            except Exception:
                pass
    if skip is not None:
        await skip.close()


# ═══════════════════════════════════════════════════════════════
#  Launch game
# ═══════════════════════════════════════════════════════════════

async def launch_game(gid: str, channel: discord.TextChannel) -> None:
    config       = _room_configs[gid]
    is_sanma     = config["is_sanma"]
    players_info = _waiting[gid]
    _prepare_seating(gid, players_info)

    start_pts = _start_points(config, is_sanma)
    gs = new_game(gid, players_info, is_sanma, start_points=start_pts,
                  wall_method=config.get("wall", "riichi_city"),
                  red_fives=rulesets.resolve(config).for_mode(is_sanma)["red"])
    _games[gid] = gs
    for p in gs.players:
        _user_game[p.user_id] = gid

    db.create_game(gid, str(channel.guild.id), str(channel.id), gs.wall_seed,
                   room_no=rooms.room_no(gid))
    db.update_game_state(gid, "playing", gs.to_dict())
    # 牌譜：開局事件（名單／模式／起始點數），供日後重算與重播
    try:
        db.log_action(gid, 0, {
            "t": "gamestart",
            "mode": "sanma" if is_sanma else "yonma",
            "start": start_pts,
            "players": {p.user_id: {"seat": p.seat, "name": p.username, "bot": p.is_bot}
                        for p in gs.players},
            "wall": gs.wall_seed,                         # 第一局牌山（供日後完整重現手牌）
            "method": gs.wall_method, "rng": gs.wall_rng_seed,
        })
    except Exception as e:
        print(f"[gamelog] gamestart 記錄失敗：{e}")
    try:
        db.set_room_config(gid, config)   # 保存設定，供重連回復對局
    except Exception as e:
        print(f"[launch] 保存房間設定失敗：{e}")
    rooms.set_status(gid, "playing")

    # 0.2：建立公開討論串 + 每位真人的私人討論串（觀戰模式才用牌桌）
    try:
        await setup_threads(gid, channel, gs, watch=config.get("open_hand", False))
    except Exception as e:
        await channel.send(f"❌ 建立討論串失敗：{e}\n（需確認 bot 有「建立公開／私人討論串、管理討論串」權限）")
        _cleanup(gid, str(channel.id))
        return

    spectate.register(gid, channel, gs, config)     # 觀戰：開始記快照（有人要看才建頻道）
    _watch = spectate.watch_view(gid, config.get("lang", i18n.DEFAULT))
    _kw = {"view": _watch} if _watch is not None else {}
    if _threads[gid].get("is_channels"):
        announce = await channel.send(
            f"🀄 {rooms.label(gid)} 遊戲開始！牌桌頻道 {_threads[gid]['public'].mention}，"
            f"真人玩家請到自己的手牌頻道（或私訊）出牌。", **_kw
        )
    else:
        announce = await channel.send(
            f"🀄 {rooms.label(gid)} 遊戲開始！牌桌在討論串 {_threads[gid]['public'].mention}，"
            f"真人玩家請到自己的私人討論串出牌（直接打字）。", **_kw
        )
    _threads[gid]["announce"] = announce
    save_surfaces(gid)
    _game_tasks[gid] = asyncio.create_task(match_loop_t(gid, channel))


# ═══════════════════════════════════════════════════════════════
#  段位賽（DM 制、跨伺服器匹配）
# ═══════════════════════════════════════════════════════════════

def _match_roster(gs: GameState, mode: str, lang: str, ranked: bool = False) -> str:
    """對戰表：開局時列出每位玩家的風位、名字、段位（像遊戲的「勝負」開場畫面）。
    標題附場別描述：段位賽＝人數（三人／四人）；友人場＝人數＋戰長（東＝東風／南＝半莊）。"""
    from . import rating
    m_short = i18n.t("mode.short.sanma" if gs.is_sanma else "mode.short.yonma", lang)
    if ranked:
        game = m_short
    else:
        cfg = _room_configs.get(gs.game_id, {})
        l_short = i18n.t("len.short.hanchan" if cfg.get("length") == "hanchan"
                         else "len.short.tonpuu", lang)
        game = m_short + l_short
    title_key = "match.roster_title_rank" if ranked else "match.roster_title_casual"
    lines = [i18n.t(title_key, lang, game=game)]
    for p in sorted(gs.players, key=lambda x: x.seat):
        wind = i18n.t(f"wind.{p.seat}", lang)
        if p.is_bot:
            dan = "🤖 AI"
        else:
            r = db.get_rating(p.user_id, mode)
            dan = rating.dan_name(r["dan_idx"]) if r else rating.dan_name(0)
        lines.append(i18n.t("match.roster_line", lang, wind=wind, name=p.username, dan=dan))
    return "\n".join(lines)


async def setup_dms(gid: str, gs: GameState, users: dict,
                    greeting: str = "rank.matched", mode: str = None,
                    ranked: bool = False) -> None:
    """DM 對局：以每位玩家的 DM 作為私人手牌通道（無公開串）。users: {uid: discord.User}。
    greeting：開場白翻譯鍵（段位賽＝rank.matched；DM 打電腦＝dm.start）。
    mode：給定時，開局先送「對戰表」（各家風位／名字／段位）。ranked：對戰表標題段位賽／友人場。"""
    private: dict[str, discord.abc.Messageable] = {}
    hand_msg: dict[str, discord.Message] = {}
    river_msg: dict[str, discord.Message] = {}
    for p in gs.players:
        if p.is_bot:
            continue
        _lang = i18n.get_user_lang(p.user_id)
        user  = users.get(p.user_id)
        dm    = (user.dm_channel or await user.create_dm()) if user else None
        if dm is None:
            raise RuntimeError(f"無法建立 {p.username} 的 DM 頻道")
        await dm.send(i18n.t(greeting, _lang))
        if mode:
            await dm.send(_match_roster(gs, mode, _lang, ranked))
        _apply_skin(p.user_id)
        river_msg[p.user_id] = await MsgGroup.send(dm, river_parts(gs, _lang))
        hm = await dm.send(make_hand_panel(p, i18n.t("panel.waiting_start", _lang), lang=_lang),
                           view=make_hand_view(gid, _lang))
        private[p.user_id]  = dm
        hand_msg[p.user_id] = hm
    _threads[gid] = {"public": None, "board_msg": None, "is_dm": True,
                     "private": private, "hand_msg": hand_msg, "river_msg": river_msg,
                     "result_msg": None}


async def launch_dm_game(gid: str, user) -> None:
    """DM 休閒對局（跟電腦打）：玩家一人＋AI 補滿，全程走 DM（同段位賽的 DM 制，不計段位）。
    呼叫前 _waiting[gid]（含 AI）、_room_configs[gid]、_room_owners[gid] 需已就緒。"""
    config = _room_configs.get(gid, {})
    info   = _waiting.get(gid, [])
    _prepare_seating(gid, info)
    start_pts = _start_points(config, config.get("is_sanma", False))
    gs = new_game(gid, info, config.get("is_sanma", False), start_points=start_pts,
                  wall_method=config.get("wall", "riichi_city"),
                  red_fives=rulesets.resolve(config).for_mode(config.get("is_sanma", False))["red"])
    _games[gid] = gs
    for p in gs.players:
        if not p.is_bot:
            _user_game[p.user_id] = gid
    rooms.register(gid, "dm", "dm")
    try:
        db.create_game(gid, "dm", "dm", gs.wall_seed, room_no=rooms.room_no(gid))
        db.update_game_state(gid, "playing", gs.to_dict())
        db.set_room_config(gid, config)
        db.log_action(gid, 0, {
            "t": "gamestart", "mode": "sanma" if gs.is_sanma else "yonma",
            "start": start_pts,
            "players": {p.user_id: {"seat": p.seat, "name": p.username, "bot": p.is_bot}
                        for p in gs.players},
            "wall": gs.wall_seed, "method": gs.wall_method, "rng": gs.wall_rng_seed,
        })
    except Exception as e:
        print(f"[dm] launch DB 失敗：{e}")
    try:
        await setup_dms(gid, gs, {str(user.id): user}, greeting="dm.start",
                        mode="sanma" if gs.is_sanma else "yonma")
    except Exception as e:
        print(f"[dm] setup_dms 失敗：{e}")
        _cleanup(gid, gid)
        return
    rooms.set_status(gid, "playing")
    _game_tasks[gid] = asyncio.create_task(match_loop_t(gid, None))


async def launch_match_game(players: list[dict], mode: str, ranked: bool = True) -> None:
    """配對成功 → 開一場全真人 DM 對局。ranked=True 段位賽（計段位）／False 休閒隨機匹配。
    players: [{"uid","name","user","lang"}]。"""
    import uuid
    is_sanma = (mode == "sanma")
    gid  = str(uuid.uuid4())[:8]
    info = [{"user_id": p["uid"], "username": p["name"], "is_bot": False} for p in players]
    _waiting[gid]      = info
    _room_configs[gid] = {
        "is_sanma": is_sanma, "thinking_time": 30, "max_players": len(players),
        "length": "hanchan", "tobi": True, "ruleset": "tenhou", "start_points": None,
        "kuikae": False, "open_riichi": False,   # 匹配局：禁食替、無開立直
        "abortive": True,                        # 匹配局：有途中流局（天鳳規則）
        "wall": "tenhou" if ranked else "riichi_city",   # 段位賽固定天鳳牌山
        "lang": i18n.DEFAULT, "ranked": ranked, "open_hand": False, "spectate": False,
    }
    _prepare_seating(gid, info)
    start_pts = _start_points(_room_configs[gid], is_sanma)
    gs = new_game(gid, info, is_sanma, start_points=start_pts, wall_method=_room_configs[gid]["wall"],
                  red_fives=rulesets.resolve(_room_configs[gid]).for_mode(is_sanma)["red"])
    _games[gid] = gs
    for p in gs.players:
        _user_game[p.user_id] = gid
    rooms.register(gid, "dm", "dm")
    try:
        db.create_game(gid, "dm", "dm", gs.wall_seed, room_no=rooms.room_no(gid))
        db.update_game_state(gid, "playing", gs.to_dict())
        db.set_room_config(gid, _room_configs[gid])
        db.log_action(gid, 0, {
            "t": "gamestart", "mode": mode, "start": start_pts,
            "players": {p.user_id: {"seat": p.seat, "name": p.username, "bot": p.is_bot}
                        for p in gs.players},
            "wall": gs.wall_seed, "method": gs.wall_method, "rng": gs.wall_rng_seed,
        })
    except Exception as e:
        print(f"[match] launch DB 失敗：{e}")
    users = {p["uid"]: p["user"] for p in players}
    greeting = "rank.matched" if ranked else "match.matched"
    try:
        await setup_dms(gid, gs, users, greeting=greeting, mode=mode, ranked=ranked)
    except Exception as e:
        print(f"[match] setup_dms 失敗：{e}")
        for p in players:           # 失敗 → 通知並清掉狀態
            try:
                await p["user"].send(i18n.t("rank.dm_fail", p.get("lang", i18n.DEFAULT)))
            except Exception:
                pass
        _cleanup(gid, gid)
        return
    rooms.set_status(gid, "playing")
    _game_tasks[gid] = asyncio.create_task(match_loop_t(gid, None))


async def launch_ranked_game(players: list[dict], mode: str) -> None:
    """段位賽（計段位）。"""
    await launch_match_game(players, mode, ranked=True)


# ═══════════════════════════════════════════════════════════════
#  重連回復：機器人重啟後，把中斷的對局交給玩家決定繼續／結束
# ═══════════════════════════════════════════════════════════════

_recovery_done = False


async def recover_interrupted_games(bot) -> None:
    """啟動後掃描 DB 中仍進行中的對局（記憶體已無對應任務 → 已中斷），
    在原頻道貼出「繼續／結束」提示。每個行程只跑一次。"""
    global _recovery_done
    if _recovery_done:
        return
    _recovery_done = True
    try:
        games = db.get_unfinished_games()
    except Exception as e:
        print(f"[recover] 讀取未完成對局失敗：{e}")
        return
    for g in games:
        gid = g["game_id"]
        if gid in _games:                      # 仍在記憶體中（短暫重連）→ 不算中斷
            continue
        if g.get("channel_id") == "dm":        # 段位賽 DM 局：跨伺服器無法重建 → 直接結束
            try:
                db.finish_game(gid, g["game_data"])
            except Exception:
                pass
            continue
        try:
            cid = int(g["channel_id"])
            ch = bot.get_channel(cid) or await bot.fetch_channel(cid)
        except Exception:
            ch = None
        if ch is None:
            continue
        try:
            snap = GameState.from_dict(g["game_data"])
        except Exception as e:
            print(f"[recover] {gid} 還原狀態失敗：{e}")
            continue
        human_ids = [p.user_id for p in snap.players if not p.is_bot]
        if not human_ids:                      # 全 AI 局，無人可決定 → 直接結束
            try:
                db.finish_game(gid, g["game_data"])
            except Exception:
                pass
            continue
        try:
            rooms.register_existing(gid, g.get("guild_id"), g["channel_id"], g.get("room_no"))
        except Exception:
            pass
        try:
            db.mark_interrupted(gid)
        except Exception:
            pass
        mentions = " ".join(f"<@{u}>" for u in human_ids)
        try:
            await ch.send(
                f"⚠️ {rooms.label(gid)} 因機器人重新啟動而中斷。{mentions}\n"
                f"要從**目前比分繼續**（中斷的那一手作廢、重新發牌續打），"
                f"還是直接**結束並結算目前順位**？",
                view=RecoveryView(gid, human_ids),
            )
        except Exception as e:
            print(f"[recover] {gid} 發送提示失敗：{e}")


class RecoveryView(discord.ui.View):
    """中斷對局的「繼續／結束」選擇。"""

    def __init__(self, gid: str, human_ids: list[str]):
        super().__init__(timeout=None)
        self.gid = gid
        self.human_ids = {str(u) for u in human_ids}

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) not in self.human_ids:
            await interaction.response.send_message("只有這局的玩家可以操作。", ephemeral=True)
            return False
        return True

    def _lock(self):
        for c in self.children:
            c.disabled = True

    @discord.ui.button(label="繼續對局", style=discord.ButtonStyle.success, emoji="▶️")
    async def cont(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.gid in _games:
            await interaction.response.send_message("這局已經在進行中了。", ephemeral=True)
            return
        self._lock()
        await interaction.response.edit_message(view=self)
        try:
            await resume_game(self.gid, interaction.channel)
        except Exception as e:
            print(f"[recover] resume_game 失敗：{e}")
            try:
                await interaction.followup.send(f"❌ 無法繼續對局：{e}", ephemeral=True)
            except Exception:
                pass

    @discord.ui.button(label="結束對局", style=discord.ButtonStyle.danger, emoji="🏁")
    async def end(self, interaction: discord.Interaction, button: discord.ui.Button):
        self._lock()
        await interaction.response.edit_message(view=self)
        try:
            await finalize_interrupted(self.gid, interaction.channel)
        except Exception as e:
            print(f"[recover] finalize 失敗：{e}")


def _players_info_from(gs: GameState) -> list[dict]:
    return [{"user_id": p.user_id, "username": p.username, "is_bot": p.is_bot}
            for p in gs.players]


async def resume_game(gid: str, channel: discord.TextChannel) -> None:
    """從 DB 快照接續對局：保留比分、莊家、場局、本場，重新發下一手並重建討論串。"""
    g = db.get_game(gid)
    if not g or g["state"] == "finished":
        return
    snap = GameState.from_dict(g["game_data"])
    config = {}
    try:
        config = json.loads(g.get("room_config") or "{}")
    except Exception:
        pass
    length = config.get("length", "tonpuu")
    _rs = rulesets.resolve({**config, "is_sanma": snap.is_sanma})
    tobi = _rs.tobi

    # 若快照已達結束條件，改為直接結算
    if st.is_game_over(snap, length, tobi, rs=_rs, start_points=config.get("start_points")):
        await finalize_interrupted(gid, channel)
        return

    players_info = _players_info_from(snap)
    await purge_saved_surfaces(getattr(channel, "guild", None), config, voice=False)
    _room_configs[gid] = config
    _waiting[gid] = players_info
    try:
        rooms.register_existing(gid, g.get("guild_id"), g["channel_id"], g.get("room_no"),
                                status="playing")
    except Exception:
        pass

    gs = deal_next_hand(gid, players_info, snap)   # 中斷那手作廢，發下一手（比分照舊）
    _games[gid] = gs
    for p in gs.players:
        _user_game[p.user_id] = gid
    _channel_games[str(channel.id)] = gid
    db.update_game_state(gid, "playing", gs.to_dict())

    try:
        await setup_threads(gid, channel, gs, watch=config.get("open_hand", False))
    except Exception as e:
        await channel.send(f"❌ 重建討論串失敗：{e}")
        _cleanup(gid, str(channel.id))
        return

    spectate.register(gid, channel, gs, config)
    _watch = spectate.watch_view(gid, config.get("lang", i18n.DEFAULT))
    announce = await channel.send(
        f"🀄 {rooms.label(gid)} 已從中斷處接續！牌桌在 {_threads[gid]['public'].mention}，"
        f"真人玩家請到自己的私人討論串出牌。", **({"view": _watch} if _watch is not None else {})
    )
    _threads[gid]["announce"] = announce
    rec = config.get("surfaces") or {}
    if rec.get("voice") and getattr(channel, "guild", None) is not None:   # 語音房還在就重新綁上（音效）
        vc = channel.guild.get_channel(int(rec["voice"]))
        if vc is not None:
            _threads[gid]["voice"] = vc
    save_surfaces(gid)
    _game_tasks[gid] = asyncio.create_task(match_loop_t(gid, channel))


async def finalize_interrupted(gid: str, channel: discord.TextChannel) -> None:
    """直接結束中斷對局：以目前比分結算並公布最終順位。"""
    g = db.get_game(gid)
    if not g or g["state"] == "finished":
        return
    gs = GameState.from_dict(g["game_data"])
    config = {}
    try:
        config = json.loads(g.get("room_config") or "{}")
    except Exception:
        pass
    rows = st.final_standings(gs, start_points=config.get("start_points"),
                              length=config.get("length", "hanchan"),
                              ruleset=config.get("ruleset", "mixed"),
                              rs=rulesets.resolve({**config, "is_sanma": gs.is_sanma}))
    medals = ["🥇", "🥈", "🥉", "4️⃣"]
    lines = ["# 🏁 最終順位（對局中斷結算）", ""]
    for r in rows:
        sign = "＋" if r.total_pt >= 0 else "－"
        lines.append(f"{medals[r.rank - 1]} **第 {r.rank} 位**　{r.username}"
                     f"　{r.score} 點　｜　精算 {sign}{abs(r.total_pt):.1f}")
    try:
        await channel.send("\n".join(lines))
    except Exception as e:
        print(f"[recover] 發送最終順位失敗：{e}")
    try:
        db.finish_game(gid, gs.to_dict())
    except Exception as e:
        print(f"[recover] finish_game 失敗：{e}")
    try:                                          # 比賽的桌：中斷結算也算這桌的結果
        from . import tournament
        tournament.on_game_end(gid, gs)
    except Exception as e:
        print(f"[tournament] 記錄結果失敗：{e!r}")
    await purge_saved_surfaces(getattr(channel, "guild", None), config, voice=True)
    rooms.unregister(gid)


# ═══════════════════════════════════════════════════════════════
#  Lobby View  (with AI button)
# ═══════════════════════════════════════════════════════════════
