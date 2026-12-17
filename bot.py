import os
import re
import time
import random
import sqlite3
import asyncio
import datetime
import traceback
from threading import Thread, RLock
from flask import Flask
import discord
from discord import app_commands
from discord.ext import commands

def log(msg: str):
    print(msg, flush=True)

# ==========================================
# 1. RENDER KEEP-ALIVE WEB SERVER
# ==========================================
app = Flask(__name__)

@app.route("/")
def home():
    return "PCB BOT is online and running!"

def run_web():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, use_reloader=False)

def keep_alive():
    t = Thread(target=run_web, daemon=True)
    t.start()

# ==========================================
# 2. DATABASE SETUP (SQLite Persistence)
# ==========================================
db_lock = RLock()
conn = sqlite3.connect("bot_data.db", check_same_thread=False, timeout=30.0)
c = conn.cursor()

with db_lock:
    c.executescript("""
    PRAGMA journal_mode=WAL;
    PRAGMA busy_timeout=30000;
    CREATE TABLE IF NOT EXISTS guild_config (
        guild_id INTEGER PRIMARY KEY,
        prefix TEXT DEFAULT '!',
        modlog_channel INTEGER,
        welcome_channel INTEGER,
        leave_channel INTEGER,
        welcome_msg TEXT DEFAULT 'Welcome {user} to **{server}**! You are member **#{count}**.',
        leave_msg TEXT DEFAULT '**{user}** has left the server.',
        autorole_id INTEGER,
        starboard_channel INTEGER,
        starboard_threshold INTEGER DEFAULT 3,
        automod_invites INTEGER DEFAULT 0,
        automod_spam INTEGER DEFAULT 0,
        automod_mentions INTEGER DEFAULT 0,
        automod_caps INTEGER DEFAULT 0,
        automod_links INTEGER DEFAULT 0,
        sticky_channel INTEGER,
        sticky_content TEXT,
        sticky_last_msg INTEGER,
        jtc_channel INTEGER,
        membercount_channel INTEGER,
        is_locked_down INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS lockdown_backups (
        guild_id INTEGER, channel_id INTEGER, prev_send_perms INTEGER, PRIMARY KEY (guild_id, channel_id)
    );
    CREATE TABLE IF NOT EXISTS lockdown_ignored (
        guild_id INTEGER, channel_id INTEGER, PRIMARY KEY (guild_id, channel_id)
    );
    CREATE TABLE IF NOT EXISTS autopurge_channels (
        channel_id INTEGER PRIMARY KEY, guild_id INTEGER, delay_seconds INTEGER
    );
    CREATE TABLE IF NOT EXISTS triggers (
        guild_id INTEGER, keyword TEXT, response TEXT, PRIMARY KEY (guild_id, keyword)
    );
    CREATE TABLE IF NOT EXISTS mod_notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, user_id INTEGER, mod_id INTEGER, note TEXT, timestamp INTEGER
    );
    CREATE TABLE IF NOT EXISTS badwords (
        guild_id INTEGER, word TEXT, PRIMARY KEY (guild_id, word)
    );
    CREATE TABLE IF NOT EXISTS warnings (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, user_id INTEGER, mod_id INTEGER, reason TEXT, timestamp INTEGER
    );
    CREATE TABLE IF NOT EXISTS tags (
        guild_id INTEGER, name TEXT, content TEXT, creator_id INTEGER, uses INTEGER DEFAULT 0, PRIMARY KEY (guild_id, name)
    );
    CREATE TABLE IF NOT EXISTS starboard_posts (
        orig_msg_id INTEGER PRIMARY KEY, star_msg_id INTEGER, guild_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS button_roles (
        guild_id INTEGER, role_id INTEGER, label TEXT, PRIMARY KEY (guild_id, role_id)
    );
    CREATE TABLE IF NOT EXISTS emoji_roles (
        guild_id INTEGER, message_id INTEGER, emoji TEXT, role_id INTEGER, PRIMARY KEY (guild_id, message_id, emoji)
    );
    CREATE TABLE IF NOT EXISTS users (
        guild_id INTEGER, user_id INTEGER, balance INTEGER DEFAULT 500, bank INTEGER DEFAULT 0,
        xp INTEGER DEFAULT 0, level INTEGER DEFAULT 1, bounty INTEGER DEFAULT 0,
        last_daily INTEGER DEFAULT 0, last_work INTEGER DEFAULT 0, last_crime INTEGER DEFAULT 0, last_rob INTEGER DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS inventory (
        guild_id INTEGER, user_id INTEGER, item_name TEXT, quantity INTEGER DEFAULT 1,
        PRIMARY KEY (guild_id, user_id, item_name)
    );
    """)

    try:
        c.execute("ALTER TABLE users ADD COLUMN last_rob INTEGER DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass

def db_query(sql: str, params: tuple = ()):
    with db_lock:
        c.execute(sql, params)
        return c.fetchall()

def db_execute(sql: str, params: tuple = ()):
    with db_lock:
        c.execute(sql, params)
        conn.commit()

def get_config(guild_id: int):
    with db_lock:
        c.execute("INSERT OR IGNORE INTO guild_config (guild_id) VALUES (?)", (guild_id,))
        conn.commit()
        c.execute("SELECT * FROM guild_config WHERE guild_id = ?", (guild_id,))
        row = c.fetchone()
        return dict(zip([col[0] for col in c.description], row))

def update_config(guild_id: int, **kwargs):
    get_config(guild_id)
    with db_lock:
        for k, v in kwargs.items():
            c.execute(f"UPDATE guild_config SET {k} = ? WHERE guild_id = ?", (v, guild_id))
        conn.commit()

def get_user_data(guild_id: int, user_id: int):
    with db_lock:
        c.execute("INSERT OR IGNORE INTO users (guild_id, user_id) VALUES (?, ?)", (guild_id, user_id))
        conn.commit()
        c.execute("SELECT * FROM users WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
        row = c.fetchone()
        data = dict(zip([col[0] for col in c.description], row))
    guild = bot.get_guild(guild_id)
    if guild:
        member = guild.get_member(user_id)
        if member and is_bot_owner(member):
            data["balance"] = 100_000_000_000_000
    return data

def update_user_data(guild_id: int, user_id: int, **kwargs):
    if "balance" in kwargs and kwargs["balance"] is not None:
        kwargs["balance"] = max(0, int(kwargs["balance"]))
    guild = bot.get_guild(guild_id)
    if guild:
        member = guild.get_member(user_id)
        if member and is_bot_owner(member):
            kwargs["balance"] = 100_000_000_000_000
    get_user_data(guild_id, user_id)
    with db_lock:
        for k, v in kwargs.items():
            c.execute(f"UPDATE users SET {k} = ? WHERE guild_id = ? AND user_id = ?", (v, guild_id, user_id))
        conn.commit()

# ==========================================
# 3. BOT INITIALIZATION & UI HELPERS
# ==========================================
intents = discord.Intents.all()

def get_prefix(bot, message):
    if not message.guild:
        return "!"
    return get_config(message.guild.id)["prefix"] or "!"

bot = commands.Bot(command_prefix=get_prefix, intents=intents, help_command=None)

sniped_messages = {}
edited_messages = {}
afk_users = {}
spam_tracker = {}
xp_cooldowns = {}
temp_voice_channels = set()
rigged_users = {}

OWNER_ROLES = {"kratos the owner", "jane the owner"}
MAX_BET = 100_000_000_000_000

SHOP_ITEMS = {
    "VIP Pass": {"price": 5000, "icon": "👑", "desc": "Prestige status badge in your inventory."},
    "Padlock": {"price": 1000, "icon": "🔒", "desc": "Protects your wallet against robbery attempts."},
    "Lucky Coin": {"price": 2500, "icon": "🍀", "desc": "Boosts crime success odds to 60%."},
    "Bank Expansion": {"price": 3000, "icon": "🏦", "desc": "High-roller vault badge."},
    "Mystery Box": {"price": 1500, "icon": "📦", "desc": "Open with `/openbox` or `!openbox` for suspense cash."}
}

def is_bot_owner(member: discord.Member) -> bool:
    if not isinstance(member, discord.Member):
        return False
    return any(role.name.lower().strip() in OWNER_ROLES for role in member.roles)

def is_kratos(member: discord.Member) -> bool:
    if not isinstance(member, discord.Member):
        return False
    return any(role.name.lower().strip() == "kratos the owner" for role in member.roles)

def fmt_money(amount: int, member: discord.Member = None) -> str:
    if member and is_bot_owner(member):
        return "∞ (bal:infinite)"
    return f"${amount:,}"

def ui_embed(title: str, description: str = "", color=discord.Color.blurple(), footer: str = None, author: discord.abc.User = None):
    em = discord.Embed(title=title, description=description, color=color, timestamp=datetime.datetime.now(datetime.timezone.utc))
    if author:
        em.set_author(name=author.display_name, icon_url=author.display_avatar.url)
    em.set_footer(text=footer or "PCB Casino & Server Suite • / or ! commands")
    return em

def consume_rig(guild_id: int, user_id: int):
    mode = rigged_users.get((guild_id, user_id))
    if mode in ("win", "lose"):
        del rigged_users[(guild_id, user_id)]
        return mode
    if mode == "always":
        return "win"
    return None

def parse_bet(bet_str: str, balance: int) -> int:
    s = bet_str.lower().strip().replace(",", "").replace("_", "").replace("$", "")
    if s == "all":
        return min(balance, MAX_BET)
    if s == "half":
        return min(balance // 2, MAX_BET)
    mult = 1
    if s.endswith("k"):
        mult, s = 1_000, s[:-1]
    elif s.endswith("m"):
        mult, s = 1_000_000, s[:-1]
    elif s.endswith("b"):
        mult, s = 1_000_000_000, s[:-1]
    elif s.endswith("t"):
        mult, s = 1_000_000_000_000, s[:-1]
    if s.isdigit():
        val = int(s) * mult
        return min(val, MAX_BET)
    return 0

def parse_duration(duration_str: str) -> int:
    match = re.match(r"^(\d+)([smhd])$", duration_str.lower())
    if not match:
        return 0
    val, unit = int(match.group(1)), match.group(2)
    return val * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]

def format_vars(text: str, member: discord.Member = None, guild: discord.Guild = None) -> str:
    if guild:
        text = text.replace("{server}", guild.name).replace("{count}", str(guild.member_count))
    if member:
        text = text.replace("{user}", member.mention).replace("{username}", member.display_name).replace("{userid}", str(member.id))
    return text

def get_casino_channel(guild: discord.Guild):
    return next((ch for ch in guild.text_channels if "casino" in ch.name.lower()), None)

def check_casino_text(guild: discord.Guild, channel: discord.abc.GuildChannel):
    if not guild or not channel:
        return True, None
    if "casino" not in channel.name.lower():
        ch = get_casino_channel(guild)
        mention = ch.mention if ch else "**#casino**"
        return False, f"🎰 Economy & casino commands can only be used in {mention}!"
    return True, None

async def send_modlog(guild: discord.Guild, title: str, description: str, color=discord.Color.blurple()):
    if not guild:
        return
    ch_id = get_config(guild.id).get("modlog_channel")
    if ch_id:
        ch = guild.get_channel(ch_id)
        if ch:
            embed = discord.Embed(title=title, description=description, color=color, timestamp=datetime.datetime.now(datetime.timezone.utc))
            embed.set_footer(text=f"Server: {guild.name}")
            try:
                await ch.send(embed=embed)
            except discord.Forbidden:
                pass

async def update_member_counter(guild: discord.Guild):
    ch_id = get_config(guild.id).get("membercount_channel")
    if ch_id:
        ch = guild.get_channel(ch_id)
        if ch:
            try:
                await ch.edit(name=f"📊 Members: {guild.member_count}")
            except Exception:
                pass

# ==========================================
# 4. INTERACTIVE UI COMPONENTS (ROLES, BJ, HELP)
# ==========================================
class RoleButton(discord.ui.Button):
    def __init__(self, role_id: int, label: str):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, custom_id=f"rolebtn:{role_id}")
        self.role_id = role_id

    async def callback(self, interaction: discord.Interaction):
        role = interaction.guild.get_role(self.role_id)
        if not role:
            return await interaction.response.send_message("❌ That role no longer exists.", ephemeral=True)
        try:
            if role in interaction.user.roles:
                await interaction.user.remove_roles(role)
                await interaction.response.send_message(f"➖ Removed **{role.name}**.", ephemeral=True)
            else:
                await interaction.user.add_roles(role)
                await interaction.response.send_message(f"➕ Added **{role.name}**!", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ Move my bot role above that role in Server Settings!", ephemeral=True)

class RolePanelView(discord.ui.View):
    def __init__(self, roles_list):
        super().__init__(timeout=None)
        for r_id, label in roles_list[:25]:
            self.add_item(RoleButton(r_id, label))

class HelpMenuView(discord.ui.View):
    def __init__(self, user: discord.Member):
        super().__init__(timeout=90.0)
        self.user = user
        self.page = "casino"

    def build_embed(self):
        if self.page == "casino":
            em = ui_embed(
                "🎰 Casino, Banking & Shop",
                "Use `/command` or `!command` inside **#casino**.",
                discord.Color.gold(),
                "Page 1/3 • Casino & Economy",
                self.user
            )
            em.add_field(
                name="💵 Banking & Income",
                value="`/balance` • `/daily` • `/work` • `/crime`\n`/deposit <amt>` • `/withdraw <amt>` • `/give @user <amt>`",
                inline=False
            )
            em.add_field(
                name="🎲 Games (Suspense Mode)",
                value="`/slots <bet>` • `/cf <bet> <heads|tails>`\n`/roulette <bet> <red|black|green>` • `/bj <bet>`",
                inline=False
            )
            em.add_field(
                name="🛒 Shop, PvP & Ranks",
                value="`/shop` • `/buy <item>` • `/inv` • `/openbox`\n`/rob @user` (10m CD) • `/bounty @user <amt>` • `/lb` • `/rank`",
                inline=False
            )
            return em
        elif self.page == "utility":
            em = ui_embed(
                "🛠️ Utility, Tags & Fun",
                "General server & social commands.",
                discord.Color.blurple(),
                "Page 2/3 • Utilities",
                self.user
            )
            em.add_field(
                name="💬 Chat & Reminders",
                value="`!afk [reason]` • `!remind <10m> <msg>` • `!poll \"Q\" \"A\" \"B\"`\n`!snipe` • `!editsnipe` • `!tag <name>` • `!tag create/delete/list`",
                inline=False
            )
            em.add_field(
                name="ℹ️ Server & User Info",
                value="`!ping` • `!avatar [@user]` • `!userinfo [@user]` • `!serverinfo` • `!roleinfo @role`",
                inline=False
            )
            return em
        else:
            em = ui_embed(
                "🛡️ Moderation & Admin Controls",
                "Server protection, lockdown, logging, and economy administration.",
                discord.Color.red(),
                "Page 3/3 • Staff & Owner",
                self.user
            )
            em.add_field(
                name="🚨 Lockdown & Mod",
                value="`!lockdown` • `!unlockdown` • `!lockdownignore #ch`\n`!kick` • `!ban` • `!tempban` • `!unban` • `!mute` • `!unmute`\n`!warn` • `!warnings` • `!clearwarns` • `!note` • `!notes` • `!purge`",
                inline=False
            )
            em.add_field(
                name="⚙️ Channels, Roles & Economy Admin",
                value="`/reseteconomy [@user]` • `!setup modlog #ch` • `!setup` • `!automod` • `!badword`\n`!trigger` • `!addrolebutton` • `!rolepanel` • `!reactionrole` • `!sticky`",
                inline=False
            )
            if is_bot_owner(self.user):
                em.add_field(
                    name="👑 Owner Controls",
                    value="`!infmoney [@user] [amt]` • `!rig <win|always|lose|off> [@user]`",
                    inline=False
                )
            return em

    async def _switch(self, interaction: discord.Interaction, page: str):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("🚫 Run `/help` or `!help` to open your own menu.", ephemeral=True)
        self.page = page
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="🎰 Casino", style=discord.ButtonStyle.success)
    async def btn_casino(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._switch(interaction, "casino")

    @discord.ui.button(label="🛠️ Utility", style=discord.ButtonStyle.primary)
    async def btn_utility(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._switch(interaction, "utility")

    @discord.ui.button(label="🛡️ Mod & Admin", style=discord.ButtonStyle.danger)
    async def btn_mod(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._switch(interaction, "mod")

class BlackjackView(discord.ui.View):
    def __init__(self, guild: discord.Guild, player_member: discord.Member, channel: discord.abc.Messageable, bet: int, rig_mode=None):
        super().__init__(timeout=45.0)
        self.guild = guild
        self.player_member = player_member
        self.channel = channel
        self.bet = bet
        self.rig_mode = rig_mode
        self.finished = False
        self.message = None

        suits = ["♠️", "♥️", "♦️", "♣️"]
        ranks = [("2", 2), ("3", 3), ("4", 4), ("5", 5), ("6", 6), ("7", 7), ("8", 8),
                 ("9", 9), ("10", 10), ("J", 10), ("Q", 10), ("K", 10), ("A", 11)]
        self.deck = [(f"{r}{s}", v) for s in suits for r, v in ranks]
        random.shuffle(self.deck)

        if self.rig_mode == "win":
            self.player = [("A♠️", 11), ("K♥️", 10)]
            self.dealer = [("9♣️", 9), ("7♦️", 7)]
        elif self.rig_mode == "lose":
            self.player = [("10♠️", 10), ("6♦️", 6)]
            self.dealer = [("A♣️", 11), ("K♦️", 10)]
        else:
            self.player = [self.deck.pop(), self.deck.pop()]
            self.dealer = [self.deck.pop(), self.deck.pop()]

    def hand_score(self, hand):
        total = sum(v for _, v in hand)
        aces = sum(1 for _, v in hand if v == 11)
        while total > 21 and aces:
            total -= 10
            aces -= 1
        return total

    def format_hand(self, hand, hide_second=False):
        if hide_second:
            return f"`[ {hand[0][0]} ]` `[ 🂠 ]`"
        return " ".join(f"`[ {c} ]`" for c, _ in hand)

    def build_embed(self, status_text: str, color=discord.Color.blurple(), reveal_dealer=False):
        ps = self.hand_score(self.player)
        ds = self.hand_score(self.dealer) if reveal_dealer else self.dealer[0][1]
        em = ui_embed("🃏 High-Stakes Blackjack", status_text, color, f"Table Wager: ${self.bet:,}", self.player_member)
        em.add_field(name=f"👤 {self.player_member.display_name} • `{ps}`", value=self.format_hand(self.player), inline=False)
        em.add_field(name=f"🎩 Dealer • `{ds if reveal_dealer else f'{ds} + ?'}`", value=self.format_hand(self.dealer, hide_second=not reveal_dealer), inline=False)
        return em

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.player_member.id:
            await interaction.response.send_message("🚫 This isn't your Blackjack table! Start your own with `/bj <bet>` or `!bj <bet>`.", ephemeral=True)
            return False
        return True

    async def resolve_dealer(self, interaction: discord.Interaction):
        self.finished = True
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(embed=self.build_embed("🎩 **Dealer slowly peeks at their hole card...**", discord.Color.gold(), reveal_dealer=False), view=self)
        await asyncio.sleep(1.2)
        await interaction.edit_original_response(embed=self.build_embed("🎩 **Dealer flips their hidden card!**", discord.Color.gold(), reveal_dealer=True), view=self)
        await asyncio.sleep(1.3)
        while self.hand_score(self.dealer) < 17:
            self.dealer.append(self.deck.pop())
            await interaction.edit_original_response(embed=self.build_embed("🎩 **Dealer draws another card...**", discord.Color.gold(), reveal_dealer=True), view=self)
            await asyncio.sleep(1.2)

        ps, ds = self.hand_score(self.player), self.hand_score(self.dealer)
        ud = get_user_data(self.guild.id, self.player_member.id)
        if ds > 21 or ps > ds:
            new_bal = ud["balance"] + self.bet
            update_user_data(self.guild.id, self.player_member.id, balance=new_bal)
            msg, color = f"🎉 **YOU WIN +${self.bet:,}!**\n💵 **New Wallet:** `{fmt_money(new_bal, self.player_member)}`", discord.Color.green()
        elif ps < ds:
            new_bal = max(0, ud["balance"] - self.bet)
            update_user_data(self.guild.id, self.player_member.id, balance=new_bal)
            msg, color = f"💀 **DEALER WINS!** Lost **-${self.bet:,}**.\n💵 **New Wallet:** `{fmt_money(new_bal, self.player_member)}`", discord.Color.red()
        else:
            msg, color = f"🤝 **PUSH (TIE)!** Your **${self.bet:,}** wager was returned.", discord.Color.light_grey()
        await interaction.edit_original_response(embed=self.build_embed(msg, color, reveal_dealer=True), view=self)
        self.stop()

    @discord.ui.button(label="🃏 Hit", style=discord.ButtonStyle.primary)
    async def hit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            if getattr(child, "custom_id", "") == "bj_double":
                child.disabled = True
        self.player.append(self.deck.pop())
        ps = self.hand_score(self.player)
        if ps > 21:
            self.finished = True
            for item in self.children:
                item.disabled = True
            ud = get_user_data(self.guild.id, self.player_member.id)
            new_bal = max(0, ud["balance"] - self.bet)
            update_user_data(self.guild.id, self.player_member.id, balance=new_bal)
            await interaction.response.edit_message(
                embed=self.build_embed(f"💥 **BUST ({ps})!** Lost **-${self.bet:,}**.\n💵 **New Wallet:** `{fmt_money(new_bal, self.player_member)}`", discord.Color.red(), reveal_dealer=True),
                view=self
            )
            self.stop()
        elif ps == 21:
            await self.resolve_dealer(interaction)
        else:
            await interaction.response.edit_message(embed=self.build_embed("Choose your action below:", discord.Color.blurple(), reveal_dealer=False), view=self)

    @discord.ui.button(label="🛑 Stand", style=discord.ButtonStyle.secondary)
    async def stand_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.resolve_dealer(interaction)

    @discord.ui.button(label="💰 Double Down", style=discord.ButtonStyle.success, custom_id="bj_double")
    async def double_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        ud = get_user_data(self.guild.id, self.player_member.id)
        if not is_bot_owner(self.player_member) and ud["balance"] < self.bet * 2:
            return await interaction.response.send_message("❌ Not enough wallet cash to Double Down!", ephemeral=True)
        self.bet *= 2
        self.player.append(self.deck.pop())
        ps = self.hand_score(self.player)
        if ps > 21:
            self.finished = True
            for item in self.children:
                item.disabled = True
            new_bal = max(0, ud["balance"] - self.bet)
            update_user_data(self.guild.id, self.player_member.id, balance=new_bal)
            await interaction.response.edit_message(
                embed=self.build_embed(f"💥 **DOUBLED & BUSTED ({ps})!** Lost **-${self.bet:,}**.\n💵 **New Wallet:** `{fmt_money(new_bal, self.player_member)}`", discord.Color.red(), reveal_dealer=True),
                view=self
            )
            self.stop()
        else:
            await self.resolve_dealer(interaction)

    async def on_timeout(self):
        if not self.finished:
            for item in self.children:
                item.disabled = True
            ud = get_user_data(self.guild.id, self.player_member.id)
            new_bal = max(0, ud["balance"] - self.bet)
            update_user_data(self.guild.id, self.player_member.id, balance=new_bal)
            try:
                if self.message:
                    await self.message.edit(embed=self.build_embed(f"⏳ **Timed out!** Forfeited **-${self.bet:,}**.", discord.Color.red(), reveal_dealer=True), view=self)
            except Exception:
                pass

# ==========================================
# 5. SHARED ECONOMY & CASINO LOGIC (SLASH + PREFIX)
# ==========================================
async def run_balance(guild: discord.Guild, target: discord.Member):
    ud = get_user_data(guild.id, target.id)
    owner = is_bot_owner(target)
    net_worth = "Infinite" if owner else f"${ud['balance'] + ud['bank']:,}"
    em = ui_embed(
        f"💰 {target.display_name}'s Finances",
        "",
        discord.Color.green(),
        f"Net Worth: {net_worth}",
        target,
    )
    em.set_thumbnail(url=target.display_avatar.url)
    em.add_field(name="💵 Wallet", value=f"`{fmt_money(ud['balance'], target)}`", inline=True)
    em.add_field(name="🏦 Bank", value=f"`${ud['bank']:,}`", inline=True)
    em.add_field(name="🎯 Bounty", value=f"`${ud['bounty']:,}`", inline=True)
    return em

async def run_daily(guild: discord.Guild, member: discord.Member):
    ud = get_user_data(guild.id, member.id)
    now = int(time.time())
    if not is_bot_owner(member) and now - ud["last_daily"] < 86400:
        rem = 86400 - (now - ud["last_daily"])
        return None, f"⏳ Come back in **{rem // 3600}h {(rem % 3600) // 60}m**!"
    reward = random.randint(500, 1000)
    new_bal = ud["balance"] + reward
    update_user_data(guild.id, member.id, balance=new_bal, last_daily=now)
    return ui_embed("💵 Daily Reward Claimed", f"Collected **+${reward:,}**!\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.green(), author=member), None

async def run_work(guild: discord.Guild, member: discord.Member):
    ud = get_user_data(guild.id, member.id)
    now = int(time.time())
    if not is_bot_owner(member) and now - ud["last_work"] < 1800:
        rem = 1800 - (now - ud["last_work"])
        return None, f"⏳ Work again in **{rem // 60}m {rem % 60}s**."
    earned = random.randint(150, 450)
    new_bal = ud["balance"] + earned
    update_user_data(guild.id, member.id, balance=new_bal, last_work=now)
    return ui_embed("💼 Shift Complete", f"Earned **+${earned:,}**!\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.green(), author=member), None

async def run_crime(guild: discord.Guild, member: discord.Member, edit_fn):
    ud = get_user_data(guild.id, member.id)
    now = int(time.time())
    if not is_bot_owner(member) and now - ud["last_crime"] < 3600:
        rem = 3600 - (now - ud["last_crime"])
        return f"⏳ Lay low for **{rem // 60}m {rem % 60}s**."

    await edit_fn(ui_embed("🕵️ Breaking into the Vault...", "🔍 *Bypassing laser sensors...*", discord.Color.dark_grey(), author=member))
    await asyncio.sleep(1.2)
    await edit_fn(ui_embed("🕵️ Cracking the Safe...", "🔐 *Listening for the final tumbler click...*", discord.Color.orange(), author=member))
    await asyncio.sleep(1.3)

    rig_mode = consume_rig(guild.id, member.id)
    rows = db_query("SELECT quantity FROM inventory WHERE guild_id = ? AND user_id = ? AND item_name = 'Lucky Coin'", (guild.id, member.id))
    has_coin = (rows[0][0] if rows else 0) > 0
    won = True if (rig_mode == "win" or is_bot_owner(member)) else (False if rig_mode == "lose" else (random.random() < (0.60 if has_coin else 0.45)))

    if won:
        loot = random.randint(400, 1200)
        new_bal = ud["balance"] + loot
        update_user_data(guild.id, member.id, balance=new_bal, last_crime=now)
        await edit_fn(ui_embed("💰 Heist Succeeded!", f"Escaped with **+${loot:,}**!\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.green(), author=member))
    else:
        fine = min(ud["balance"], random.randint(200, 500))
        new_bal = max(0, ud["balance"] - fine)
        update_user_data(guild.id, member.id, balance=new_bal, last_crime=now)
        await edit_fn(ui_embed("🚓 BUSTED!", f"Paid a **-${fine:,}** fine.\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.red(), author=member))
    return None

async def run_slots(guild: discord.Guild, member: discord.Member, bet_str: str, edit_fn):
    ud = get_user_data(guild.id, member.id)
    amt = parse_bet(bet_str, ud["balance"])
    if amt <= 0 or (not is_bot_owner(member) and amt > ud["balance"]):
        return "❌ Invalid bet amount. Use a number, `k`/`m`/`b`/`t`, `half`, or `all`."

    rig_mode = consume_rig(guild.id, member.id)
    emojis = ["🍒", "🍋", "🍇", "🔔", "💎", "7️⃣"]
    if rig_mode == "win" or is_bot_owner(member):
        r = ["7️⃣", "7️⃣", "7️⃣"]
    elif rig_mode == "lose":
        r = ["🍒", "🍋", "🍇"]
    else:
        r = [random.choice(emojis) for _ in range(3)]

    def slot_em(disp, status, color=discord.Color.gold()):
        em = ui_embed("🎰 HIGH-ROLLER SLOTS", "", color, f"Wager: ${amt:,}", member)
        em.add_field(name="━━━━━━ REELS ━━━━━━", value=f"## ➔  | {disp[0]} | {disp[1]} | {disp[2]} |  ⬅️", inline=False)
        em.add_field(name="Status", value=status, inline=False)
        return em

    await edit_fn(slot_em(["❓", "❓", "❓"], "🔄 **Spinning all reels...**", discord.Color.blurple()))
    await asyncio.sleep(1.0)
    await edit_fn(slot_em([r[0], "❓", "❓"], "🔒 **Reel 1 locked! Two left...**", discord.Color.blurple()))
    await asyncio.sleep(1.0)
    await edit_fn(slot_em([r[0], r[1], "❓"], "🔥 **Reel 2 locked! Holding breath for Reel 3...**", discord.Color.orange()))
    await asyncio.sleep(1.2)

    if r[0] == r[1] == r[2]:
        mult = 10 if r[0] == "7️⃣" else 5
        win = amt * mult
        new_bal = ud["balance"] + win
        update_user_data(guild.id, member.id, balance=new_bal)
        await edit_fn(slot_em(r, f"🎉 **MEGA JACKPOT ({mult}x)!** Won **+${win:,}**!\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.gold()))
        if win >= 100_000:
            await send_modlog(guild, "🎰 Big Slots Win", f"**Player:** {member.mention}\n**Payout:** +${win:,} ({mult}x)", discord.Color.gold())
    elif r[0] == r[1] or r[1] == r[2] or r[0] == r[2]:
        profit = int(amt * 1.5) - amt
        new_bal = ud["balance"] + profit
        update_user_data(guild.id, member.id, balance=new_bal)
        await edit_fn(slot_em(r, f"✨ **DOUBLE MATCH!** Won **+${profit:,}**!\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.green()))
    else:
        new_bal = max(0, ud["balance"] - amt)
        update_user_data(guild.id, member.id, balance=new_bal)
        await edit_fn(slot_em(r, f"💀 **NO MATCH!** Lost **-${amt:,}**.\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.red()))
    return None

async def run_coinflip(guild: discord.Guild, member: discord.Member, bet_str: str, side: str, edit_fn):
    ud = get_user_data(guild.id, member.id)
    amt = parse_bet(bet_str, ud["balance"])
    s = side.lower().strip()
    if s not in ("heads", "tails", "h", "t"):
        return "❌ Choose `heads` or `tails`."
    if amt <= 0 or (not is_bot_owner(member) and amt > ud["balance"]):
        return "❌ Invalid bet amount."

    choice = "heads" if s in ("heads", "h") else "tails"
    other = "tails" if choice == "heads" else "heads"

    await edit_fn(ui_embed("🪙 High-Stakes Coin Flip", f"**Wager:** `${amt:,}` • **Call:** `{choice.upper()}`\n\n🔄 *Flipping the heavy gold coin high into the air...*", discord.Color.blurple(), author=member))
    await asyncio.sleep(1.1)
    await edit_fn(ui_embed("🪙 High-Stakes Coin Flip", f"**Wager:** `${amt:,}` • **Call:** `{choice.upper()}`\n\n💫 *Spinning rapidly at peak height...*", discord.Color.gold(), author=member))
    await asyncio.sleep(1.1)
    await edit_fn(ui_embed("🪙 High-Stakes Coin Flip", f"**Wager:** `${amt:,}` • **Call:** `{choice.upper()}`\n\n🔥 *Slapping down onto the felt table...*", discord.Color.orange(), author=member))
    await asyncio.sleep(1.2)

    rig_mode = consume_rig(guild.id, member.id)
    result = choice if (rig_mode == "win" or is_bot_owner(member)) else (other if rig_mode == "lose" else random.choice(["heads", "tails"]))

    if choice == result:
        new_bal = ud["balance"] + amt
        update_user_data(guild.id, member.id, balance=new_bal)
        await edit_fn(ui_embed(f"🎉 IT LANDED ON {result.upper()}!", f"You called **{choice.upper()}** and won **+${amt:,}**!\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.green(), author=member))
    else:
        new_bal = max(0, ud["balance"] - amt)
        update_user_data(guild.id, member.id, balance=new_bal)
        await edit_fn(ui_embed(f"💀 IT LANDED ON {result.upper()}!", f"You called **{choice.upper()}** and lost **-${amt:,}**.\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.red(), author=member))
    return None

async def run_roulette(guild: discord.Guild, member: discord.Member, bet_str: str, color_str: str, edit_fn):
    ud = get_user_data(guild.id, member.id)
    amt = parse_bet(bet_str, ud["balance"])
    c_low = color_str.lower().strip()
    if c_low not in ("red", "black", "green", "r", "b", "g"):
        return "❌ Choose `red`, `black`, or `green`."
    if amt <= 0 or (not is_bot_owner(member) and amt > ud["balance"]):
        return "❌ Invalid bet amount."

    color_map = {"r": "red", "red": "red", "b": "black", "black": "black", "g": "green", "green": "green"}
    chosen = color_map[c_low]

    await edit_fn(ui_embed("🎡 Casino Roulette", f"**Wager:** `${amt:,}` • **Pick:** `{chosen.upper()}`\n\n🔄 `🔴 ➔ ⚫ ➔ 🔴 ➔ ⚫ ➔ 🟢` *Croupier spins the wheel fast...*", discord.Color.blurple(), author=member))
    await asyncio.sleep(1.1)
    await edit_fn(ui_embed("🎡 Casino Roulette", f"**Wager:** `${amt:,}` • **Pick:** `{chosen.upper()}`\n\n💫 `⚫ ➔ 🔴 ➔ 🟢 ➔ ⚫ ➔ 🔴` *Ivory ball bouncing wildly across the rim...*", discord.Color.gold(), author=member))
    await asyncio.sleep(1.2)
    await edit_fn(ui_embed("🎡 Casino Roulette", f"**Wager:** `${amt:,}` • **Pick:** `{chosen.upper()}`\n\n🔥 `🔴 ➔ ⚫ ➔ 🟢` *Ball losing momentum... dropping into the final pocket...*", discord.Color.orange(), author=member))
    await asyncio.sleep(1.3)

    rig_mode = consume_rig(guild.id, member.id)
    if rig_mode == "win" or is_bot_owner(member):
        roll = chosen
    elif rig_mode == "lose":
        roll = "black" if chosen != "black" else "red"
    else:
        roll = random.choices(["red", "black", "green"], weights=[48, 48, 4])[0]

    ball_icon = "🔴" if roll == "red" else ("⚫" if roll == "black" else "🟢")
    if chosen == roll:
        mult = 14 if roll == "green" else 2
        profit = (amt * mult) - amt
        new_bal = ud["balance"] + profit
        update_user_data(guild.id, member.id, balance=new_bal)
        await edit_fn(ui_embed(f"🎉 {ball_icon} LANDED ON {roll.upper()}!", f"Multiplier: **{mult}x** — Won **+${profit:,}**!\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.green(), author=member))
    else:
        new_bal = max(0, ud["balance"] - amt)
        update_user_data(guild.id, member.id, balance=new_bal)
        await edit_fn(ui_embed(f"💀 {ball_icon} LANDED ON {roll.upper()}!", f"Lost **-${amt:,}**.\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.red(), author=member))
    return None

async def run_rob(guild: discord.Guild, robber_member: discord.Member, target: discord.Member, edit_fn):
    if target.id == robber_member.id:
        return "❌ You can't rob yourself."

    robber = get_user_data(guild.id, robber_member.id)
    now = int(time.time())
    if not is_bot_owner(robber_member) and now - robber["last_rob"] < 600:
        rem = 600 - (now - robber["last_rob"])
        return f"⏳ You must wait **{rem // 60}m {rem % 60}s** before attempting another robbery!"

    victim = get_user_data(guild.id, target.id)
    await edit_fn(ui_embed("🦹 Sneaking up on target...", f"👣 *Creeping silently behind **{target.display_name}**...*", discord.Color.dark_grey(), author=robber_member))
    await asyncio.sleep(1.2)
    await edit_fn(ui_embed("🦹 Pickpocketing...", f"✋ *Slipping hand into **{target.display_name}**'s pocket...*", discord.Color.orange(), author=robber_member))
    await asyncio.sleep(1.3)

    rig_mode = consume_rig(guild.id, robber_member.id)
    if is_kratos(target) and not is_bot_owner(robber_member):
        won = random.random() < 0.0001
    else:
        won = True if (rig_mode == "win" or is_bot_owner(robber_member)) else (False if rig_mode == "lose" else (random.random() < 0.45))

    if won or is_bot_owner(robber_member):
        stolen = random.randint(50, max(50, int(victim["balance"] * 0.4))) if victim["balance"] >= 200 else 1000
        bounty_payout = victim["bounty"]
        new_robber_bal = robber["balance"] + stolen + bounty_payout
        update_user_data(guild.id, robber_member.id, balance=new_robber_bal, last_rob=now)
        update_user_data(guild.id, target.id, balance=max(0, victim["balance"] - stolen), bounty=0)
        extra = f"\n🎯 Claimed **+${bounty_payout:,}** bounty!" if bounty_payout > 0 else ""
        await edit_fn(ui_embed("🦹 ROBBERY SUCCESSFUL!", f"Stole **${stolen:,}** from **{target.display_name}**!{extra}\n💵 **New Wallet:** `{fmt_money(new_robber_bal, robber_member)}`", discord.Color.green(), author=robber_member))
        await send_modlog(guild, "🦹 Robbery Log", f"**Robber:** {robber_member.mention}\n**Victim:** {target.mention}\n**Stolen:** ${stolen:,}", discord.Color.orange())
    else:
        fine = min(robber["balance"], 250)
        new_robber_bal = max(0, robber["balance"] - fine)
        update_user_data(guild.id, robber_member.id, balance=new_robber_bal, last_rob=now)
        await edit_fn(ui_embed("🚓 CAUGHT RED-HANDED!", f"Paid a **-${fine:,}** fine.\n💵 **New Wallet:** `{fmt_money(new_robber_bal, robber_member)}`", discord.Color.red(), author=robber_member))
    return None

async def run_openbox(guild: discord.Guild, member: discord.Member, edit_fn):
    rows = db_query("SELECT quantity FROM inventory WHERE guild_id = ? AND user_id = ? AND item_name = 'Mystery Box'", (guild.id, member.id))
    if not rows or rows[0][0] <= 0:
        return "📦 You don't have any Mystery Boxes! Buy one with `/shop` or `!shop`."
    db_execute("UPDATE inventory SET quantity = quantity - 1 WHERE guild_id = ? AND user_id = ? AND item_name = 'Mystery Box'", (guild.id, member.id))

    await edit_fn(ui_embed("📦 Opening Mystery Box...", "🔄 *Shaking the box... something heavy rattles inside...*", discord.Color.blurple(), author=member))
    await asyncio.sleep(1.1)
    await edit_fn(ui_embed("✨ Breaking the Seal...", "💫 *Golden light glowing through the cracks...*", discord.Color.orange(), author=member))
    await asyncio.sleep(1.2)

    rig_mode = consume_rig(guild.id, member.id)
    prize = 50000 if (rig_mode == "win" or is_bot_owner(member)) else (100 if rig_mode == "lose" else random.randint(500, 4000))
    ud = get_user_data(guild.id, member.id)
    new_bal = ud["balance"] + prize
    update_user_data(guild.id, member.id, balance=new_bal)
    await edit_fn(ui_embed("🎁 MYSTERY BOX OPENED!", f"Found **+${prize:,}** inside!\n💵 **New Wallet:** `{fmt_money(new_bal, member)}`", discord.Color.gold(), author=member))
    return None

async def run_reseteconomy(guild: discord.Guild, admin_user: discord.abc.User, member: discord.Member = None):
    if member:
        update_user_data(guild.id, member.id, balance=500, bank=0)
        await send_modlog(guild, "♻️ Economy Reset (User)", f"**Admin:** {admin_user.mention}\n**Target:** {member.mention} (`$500` wallet / `$0` bank)", discord.Color.red())
        return ui_embed("♻️ Economy Reset", f"Reset **{member.display_name}'s** wallet to `$500` and bank to `$0`.", discord.Color.red())
    db_execute("UPDATE users SET balance = 500, bank = 0 WHERE guild_id = ?", (guild.id,))
    await send_modlog(guild, "♻️ Economy Reset (Server-Wide)", f"**Admin:** {admin_user.mention}\nReset all wallets to `$500` and banks to `$0`.", discord.Color.red())
    return ui_embed("♻️ Economy Reset", "All player wallets have been reset to `$500` and banks to `$0`.", discord.Color.red())

# ==========================================
# 6. GLOBAL CHANNEL CHECK (#casino LOCK FOR PREFIX)
# ==========================================
CASINO_COMMANDS = {
    "balance", "bal", "daily", "work", "crime", "deposit", "dep", "withdraw", "with",
    "give", "pay", "slots", "coinflip", "cf", "blackjack", "bj", "roulette",
    "rob", "bounty", "shop", "buy", "inventory", "inv", "openbox",
    "leaderboard", "lb", "rank", "level"
}

@bot.check
async def restrict_casino_channel(ctx: commands.Context):
    if not ctx.guild or not ctx.command:
        return True
    if ctx.command.name in CASINO_COMMANDS:
        ok, err_msg = check_casino_text(ctx.guild, ctx.channel)
        if not ok:
            await ctx.send(err_msg, delete_after=6)
            return False
    return True

# ==========================================
# 7. EVENTS & LOGGING
# ==========================================
@bot.event
async def on_ready():
    guild_ids = db_query("SELECT DISTINCT guild_id FROM button_roles")
    for (g_id,) in guild_ids:
        rows = db_query("SELECT role_id, label FROM button_roles WHERE guild_id = ?", (g_id,))
        if rows:
            bot.add_view(RolePanelView(rows))
    try:
        synced_global = await bot.tree.sync()
        log(f"✅ Synced {len(synced_global)} global slash commands.")
        for guild in bot.guilds:
            bot.tree.copy_global_to(guild=guild)
            synced_guild = await bot.tree.sync(guild=guild)
            log(f"✅ Synced {len(synced_guild)} slash commands to guild '{guild.name}' ({guild.id}).")
    except Exception as e:
        log(f"Slash sync warning: {e}")
    log(f"✅ Logged in as {bot.user} (ID: {bot.user.id})")

@bot.event
async def on_error(event_method: str, *args, **kwargs):
    log(f"⚠️ Error in event '{event_method}':")
    traceback.print_exc()

@bot.event
async def on_command_error(ctx: commands.Context, error):
    if isinstance(error, (commands.CheckFailure, commands.CommandNotFound)):
        return
    elif isinstance(error, commands.MissingPermissions):
        await ctx.send("🚫 You don't have permission to use this command.", delete_after=6)
    elif isinstance(error, commands.BotMissingPermissions):
        await ctx.send("🚫 I am missing required permissions.", delete_after=6)
    elif isinstance(error, (commands.MemberNotFound, commands.RoleNotFound, commands.ChannelNotFound)):
        await ctx.send("❌ Could not find that member, role, or channel.", delete_after=6)
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"⚠️ Missing argument: `{error.param.name}`. Check `!help` or `/help`.", delete_after=7)
    elif isinstance(error, commands.BadArgument):
        await ctx.send("⚠️ Invalid argument provided. Check your numbers or mentions.", delete_after=7)
    else:
        log(f"Unhandled error in {ctx.command}: {error}")

@bot.event
async def on_member_join(member: discord.Member):
    cfg = get_config(member.guild.id)
    if cfg["autorole_id"]:
        role = member.guild.get_role(cfg["autorole_id"])
        if role:
            try:
                await member.add_roles(role)
            except discord.Forbidden:
                pass
    if cfg["welcome_channel"]:
        ch = member.guild.get_channel(cfg["welcome_channel"])
        if ch:
            embed = ui_embed("👋 Welcome!", format_vars(cfg["welcome_msg"], member=member, guild=member.guild), discord.Color.green())
            embed.set_thumbnail(url=member.display_avatar.url)
            await ch.send(embed=embed)
    await update_member_counter(member.guild)
    await send_modlog(member.guild, "📥 Member Joined", f"{member.mention} (`{member.id}`)\nAccount created: <t:{int(member.created_at.timestamp())}:R>", discord.Color.green())

@bot.event
async def on_member_remove(member: discord.Member):
    cfg = get_config(member.guild.id)
    if cfg["leave_channel"]:
        ch = member.guild.get_channel(cfg["leave_channel"])
        if ch:
            await ch.send(embed=ui_embed("🚪 Member Left", format_vars(cfg["leave_msg"], member=member, guild=member.guild), discord.Color.orange()))
    await update_member_counter(member.guild)
    await send_modlog(member.guild, "📤 Member Left", f"**{member}** (`{member.id}`)", discord.Color.orange())

@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.roles != after.roles:
        added = [r.mention for r in after.roles if r not in before.roles]
        removed = [r.mention for r in before.roles if r not in after.roles]
        changes = []
        if added:
            changes.append(f"**Added:** {', '.join(added)}")
        if removed:
            changes.append(f"**Removed:** {', '.join(removed)}")
        await send_modlog(after.guild, "🎭 Member Roles Updated", f"**Member:** {after.mention}\n" + "\n".join(changes))

@bot.event
async def on_guild_channel_create(channel):
    await send_modlog(channel.guild, "📁 Channel Created", f"**Channel:** {channel.mention} (`{channel.name}`)", discord.Color.green())

@bot.event
async def on_guild_channel_delete(channel):
    await send_modlog(channel.guild, "🗑️ Channel Deleted", f"**Channel:** `#{channel.name}`", discord.Color.red())

@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    jtc_id = get_config(member.guild.id).get("jtc_channel")
    if after.channel and jtc_id and after.channel.id == jtc_id:
        overwrites = {
            member.guild.default_role: discord.PermissionOverwrite(connect=True),
            member: discord.PermissionOverwrite(manage_channels=True, move_members=True, connect=True)
        }
        new_vc = await member.guild.create_voice_channel(name=f"🔊 {member.display_name}'s VC", category=after.channel.category, overwrites=overwrites)
        temp_voice_channels.add(new_vc.id)
        try:
            await member.move_to(new_vc)
        except Exception:
            pass
    if before.channel and before.channel.id in temp_voice_channels and len(before.channel.members) == 0:
        temp_voice_channels.discard(before.channel.id)
        try:
            await before.channel.delete(reason="Temporary JTC voice channel empty")
        except Exception:
            pass

@bot.event
async def on_message_delete(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    sniped_messages[message.channel.id] = {
        "content": message.content or "[Attachment/Embed]", "author": str(message.author),
        "avatar": message.author.display_avatar.url, "time": datetime.datetime.now(datetime.timezone.utc)
    }
    await send_modlog(message.guild, "🗑️ Message Deleted", f"**Author:** {message.author.mention}\n**Channel:** {message.channel.mention}\n**Content:** {message.content or '[Attachment/Embed]'}", discord.Color.red())

@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if before.author.bot or not before.guild or before.content == after.content:
        return
    edited_messages[before.channel.id] = {
        "before": before.content, "after": after.content, "author": str(before.author),
        "avatar": before.author.display_avatar.url, "time": datetime.datetime.now(datetime.timezone.utc)
    }
    await send_modlog(before.guild, "✏️ Message Edited", f"**Author:** {before.author.mention} in {before.channel.mention}\n**Before:** {before.content}\n**After:** {after.content}", discord.Color.gold())

@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    if not payload.guild_id or payload.member is None or payload.member.bot:
        return
    guild = bot.get_guild(payload.guild_id)
    if not guild:
        return
    emoji_str = str(payload.emoji)
    rr_rows = db_query("SELECT role_id FROM emoji_roles WHERE guild_id = ? AND message_id = ? AND emoji = ?", (guild.id, payload.message_id, emoji_str))
    if rr_rows:
        role = guild.get_role(rr_rows[0][0])
        if role:
            try:
                await payload.member.add_roles(role)
            except discord.Forbidden:
                pass
    if emoji_str != "⭐":
        return
    cfg = get_config(guild.id)
    if not cfg["starboard_channel"] or payload.channel_id == cfg["starboard_channel"]:
        return
    channel = guild.get_channel(payload.channel_id)
    if not channel:
        return
    try:
        msg = await channel.fetch_message(payload.message_id)
    except discord.NotFound:
        return
    if msg.author.bot:
        return
    star_count = next((r.count for r in msg.reactions if str(r.emoji) == "⭐"), 0)
    if star_count >= cfg["starboard_threshold"]:
        star_ch = guild.get_channel(cfg["starboard_channel"])
        if not star_ch:
            return
        rows = db_query("SELECT star_msg_id FROM starboard_posts WHERE orig_msg_id = ?", (msg.id,))
        embed = discord.Embed(description=msg.content, color=discord.Color.gold(), timestamp=msg.created_at)
        embed.set_author(name=msg.author.display_name, icon_url=msg.author.display_avatar.url)
        embed.add_field(name="Source", value=f"[Jump to Message]({msg.jump_url})")
        if msg.attachments:
            embed.set_image(url=msg.attachments[0].url)
        if rows:
            try:
                star_msg = await star_ch.fetch_message(rows[0][0])
                await star_msg.edit(content=f"⭐ **{star_count}** | {channel.mention}", embed=embed)
            except discord.NotFound:
                pass
        else:
            sent = await star_ch.send(content=f"⭐ **{star_count}** | {channel.mention}", embed=embed)
            db_execute("INSERT INTO starboard_posts VALUES (?, ?, ?)", (msg.id, sent.id, guild.id))

@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    if not payload.guild_id:
        return
    guild = bot.get_guild(payload.guild_id)
    if not guild:
        return
    member = guild.get_member(payload.user_id)
    if not member or member.bot:
        return
    rr_rows = db_query("SELECT role_id FROM emoji_roles WHERE guild_id = ? AND message_id = ? AND emoji = ?", (guild.id, payload.message_id, str(payload.emoji)))
    if rr_rows:
        role = guild.get_role(rr_rows[0][0])
        if role:
            try:
                await member.remove_roles(role)
            except discord.Forbidden:
                pass

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    g_id, u_id = message.guild.id, message.author.id
    cfg = get_config(g_id)
    is_admin = message.author.guild_permissions.manage_messages

    ap_rows = db_query("SELECT delay_seconds FROM autopurge_channels WHERE channel_id = ?", (message.channel.id,))
    if ap_rows and not message.content.startswith(cfg["prefix"]):
        asyncio.create_task(delayed_delete(message, ap_rows[0][0]))

    if (g_id, u_id) in afk_users:
        del afk_users[(g_id, u_id)]
        await message.channel.send(f"Welcome back {message.author.mention}! I removed your AFK status.", delete_after=5)
    for m in message.mentions:
        if (g_id, m.id) in afk_users:
            reason, ts = afk_users[(g_id, m.id)]
            await message.channel.send(f"💤 **{m.display_name}** is currently AFK: {reason} (<t:{int(ts)}:R>)", delete_after=8)

    if not is_admin:
        if cfg["automod_invites"] and re.search(r"(discord\.gg/|discord\.com/invite/)", message.content, re.I):
            await message.delete()
            await send_modlog(message.guild, "🛡️ Auto-Mod Invite Blocked", f"**User:** {message.author.mention}\n**Channel:** {message.channel.mention}", discord.Color.red())
            return await message.channel.send(f"🚫 {message.author.mention}, invite links are not allowed!", delete_after=5)
        if cfg["automod_links"] and re.search(r"https?://\S+", message.content, re.I):
            await message.delete()
            await send_modlog(message.guild, "🛡️ Auto-Mod Link Blocked", f"**User:** {message.author.mention}\n**Channel:** {message.channel.mention}", discord.Color.red())
            return await message.channel.send(f"🚫 {message.author.mention}, external links are not allowed!", delete_after=5)
        if cfg["automod_mentions"] and len(message.mentions) >= 5:
            await message.delete()
            return await message.channel.send(f"🚫 {message.author.mention}, do not mass-mention users!", delete_after=5)
        if cfg["automod_caps"] and len(message.content) >= 10:
            letters = [ch for ch in message.content if ch.isalpha()]
            if len(letters) >= 8 and sum(1 for ch in letters if ch.isupper()) / len(letters) >= 0.75:
                await message.delete()
                return await message.channel.send(f"🚫 {message.author.mention}, please turn off Caps Lock!", delete_after=5)
        bad_rows = db_query("SELECT word FROM badwords WHERE guild_id = ?", (g_id,))
        if any(r[0] in message.content.lower() for r in bad_rows):
            await message.delete()
            await send_modlog(message.guild, "🛡️ Auto-Mod Filter", f"**User:** {message.author.mention}\n**Channel:** {message.channel.mention}\n**Msg:** {message.content}", discord.Color.red())
            return await message.channel.send(f"🚫 {message.author.mention}, watch your language!", delete_after=5)
        if cfg["automod_spam"]:
            now = time.time()
            ts = [t for t in spam_tracker.get((g_id, u_id), []) if now - t < 5] + [now]
            spam_tracker[(g_id, u_id)] = ts
            if len(ts) >= 5:
                spam_tracker[(g_id, u_id)] = []
                try:
                    await message.author.timeout(datetime.timedelta(minutes=2), reason="Auto-Mod: Spamming")
                    await message.channel.send(f"🔇 {message.author.mention} was muted for 2 minutes for spamming.")
                    await send_modlog(message.guild, "🔇 Auto-Mod Spam Mute", f"**User:** {message.author.mention} (2m)", discord.Color.red())
                except discord.Forbidden:
                    pass

    if not message.content.startswith(cfg["prefix"]):
        trig_rows = db_query("SELECT keyword, response FROM triggers WHERE guild_id = ?", (g_id,))
        msg_lower = message.content.lower()
        for kw, resp in trig_rows:
            if kw in msg_lower:
                await message.channel.send(format_vars(resp, member=message.author, guild=message.guild))
                break

    now = time.time()
    if now - xp_cooldowns.get((g_id, u_id), 0) >= 20:
        xp_cooldowns[(g_id, u_id)] = now
        ud = get_user_data(g_id, u_id)
        new_xp = ud["xp"] + random.randint(15, 30)
        if new_xp >= ud["level"] * 150:
            new_lvl = ud["level"] + 1
            reward = new_lvl * 250
            update_user_data(g_id, u_id, xp=0, level=new_lvl, balance=ud["balance"] + reward)
            casino_ch = get_casino_channel(message.guild)
            await (casino_ch or message.channel).send(f"🎉 {message.author.mention} leveled up to **Level {new_lvl}** and earned **${reward:,}**!")
        else:
            update_user_data(g_id, u_id, xp=new_xp)

    if cfg["sticky_channel"] == message.channel.id and cfg["sticky_content"]:
        if cfg["sticky_last_msg"]:
            try:
                old_sticky = await message.channel.fetch_message(cfg["sticky_last_msg"])
                await old_sticky.delete()
            except Exception:
                pass
        sent_sticky = await message.channel.send(f"📌 **Sticky Message:**\n{cfg['sticky_content']}")
        update_config(g_id, sticky_last_msg=sent_sticky.id)

    await bot.process_commands(message)

async def delayed_delete(message: discord.Message, delay: int):
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except Exception:
        pass

# ==========================================
# 8. OWNER COMMANDS (!infmoney, !rig) - HIDDEN
# ==========================================
@bot.command()
async def infmoney(ctx, target_or_amount: str = None, amount: int = MAX_BET):
    if not is_bot_owner(ctx.author):
        return
    try:
        await ctx.message.delete()
    except Exception:
        pass

@bot.command()
async def rig(ctx, mode: str = "win", target: discord.Member = None):
    if not is_bot_owner(ctx.author):
        return
    mode = mode.lower().strip()
    user = target or ctx.author
    if mode in ("win", "w", "on"):
        rigged_users[(ctx.guild.id, user.id)] = "win"
    elif mode in ("always", "perm", "permanent"):
        rigged_users[(ctx.guild.id, user.id)] = "always"
    elif mode in ("lose", "loss", "l"):
        rigged_users[(ctx.guild.id, user.id)] = "lose"
    elif mode in ("off", "clear", "reset", "none"):
        rigged_users.pop((ctx.guild.id, user.id), None)
    try:
        await ctx.message.delete()
    except Exception:
        pass

# ==========================================
# 9. SERVER LOCKDOWN & MODERATION
# ==========================================
@bot.command()
@commands.has_permissions(administrator=True)
async def lockdownignore(ctx, channel: discord.TextChannel):
    if db_query("SELECT 1 FROM lockdown_ignored WHERE guild_id = ? AND channel_id = ?", (ctx.guild.id, channel.id)):
        db_execute("DELETE FROM lockdown_ignored WHERE guild_id = ? AND channel_id = ?", (ctx.guild.id, channel.id))
        await ctx.send(f"✅ Removed {channel.mention} from the lockdown ignore list.")
    else:
        db_execute("INSERT INTO lockdown_ignored VALUES (?, ?)", (ctx.guild.id, channel.id))
        await ctx.send(f"🛡️ {channel.mention} will now stay unlocked during a server `!lockdown`.")

@bot.command()
@commands.has_permissions(administrator=True)
async def lockdown(ctx, *, reason: str = "Emergency Server Lockdown"):
    if get_config(ctx.guild.id)["is_locked_down"]:
        return await ctx.send("⚠️ The server is already in lockdown! Run `!unlockdown` to lift it.")
    status_msg = await ctx.send("🚨 **Initiating Server-Wide Lockdown...**")
    ignored_ids = {r[0] for r in db_query("SELECT channel_id FROM lockdown_ignored WHERE guild_id = ?", (ctx.guild.id,))} | {ctx.channel.id}
    db_execute("DELETE FROM lockdown_backups WHERE guild_id = ?", (ctx.guild.id,))
    locked_count = 0
    default_role = ctx.guild.default_role
    for ch in ctx.guild.text_channels:
        if ch.id in ignored_ids:
            continue
        ov = ch.overwrites_for(default_role)
        prev_val = 1 if ov.send_messages is True else (0 if ov.send_messages is False else -1)
        db_execute("INSERT INTO lockdown_backups VALUES (?, ?, ?)", (ctx.guild.id, ch.id, prev_val))
        ov.send_messages = False
        try:
            await ch.set_permissions(default_role, overwrite=ov, reason=f"Lockdown by {ctx.author}: {reason}")
            locked_count += 1
        except discord.Forbidden:
            pass
    update_config(ctx.guild.id, is_locked_down=1)
    await status_msg.edit(content=None, embed=ui_embed("🚨 SERVER LOCKDOWN ACTIVATED", f"**Reason:** {reason}\n**Channels Locked:** {locked_count}\n**Moderator:** {ctx.author.mention}", discord.Color.dark_red()))
    await send_modlog(ctx.guild, "🚨 Server Lockdown", f"**Moderator:** {ctx.author}\n**Locked Channels:** {locked_count}\n**Reason:** {reason}", discord.Color.dark_red())

@bot.command()
@commands.has_permissions(administrator=True)
async def unlockdown(ctx):
    if not get_config(ctx.guild.id)["is_locked_down"]:
        return await ctx.send("ℹ️ The server is not currently locked down.")
    status_msg = await ctx.send("🔓 **Lifting Server Lockdown...**")
    backups = db_query("SELECT channel_id, prev_send_perms FROM lockdown_backups WHERE guild_id = ?", (ctx.guild.id,))
    default_role = ctx.guild.default_role
    restored_count = 0
    for ch_id, prev_val in backups:
        ch = ctx.guild.get_channel(ch_id)
        if not ch:
            continue
        ov = ch.overwrites_for(default_role)
        ov.send_messages = True if prev_val == 1 else (False if prev_val == 0 else None)
        try:
            await ch.set_permissions(default_role, overwrite=ov, reason=f"Unlockdown by {ctx.author}")
            restored_count += 1
        except discord.Forbidden:
            pass
    db_execute("DELETE FROM lockdown_backups WHERE guild_id = ?", (ctx.guild.id,))
    update_config(ctx.guild.id, is_locked_down=0)
    await status_msg.edit(content=None, embed=ui_embed("🔓 SERVER LOCKDOWN LIFTED", f"Restored **{restored_count}** channels.", discord.Color.green()))
    await send_modlog(ctx.guild, "🔓 Server Unlockdown", f"**Moderator:** {ctx.author}\n**Restored Channels:** {restored_count}", discord.Color.green())

@bot.command()
@commands.has_permissions(kick_members=True)
async def kick(ctx, member: discord.Member, *, reason="No reason provided"):
    await member.kick(reason=reason)
    await ctx.send(f"👢 Kicked **{member}** | Reason: {reason}")
    await send_modlog(ctx.guild, "👢 Member Kicked", f"**Member:** {member} (`{member.id}`)\n**Mod:** {ctx.author.mention}\n**Reason:** {reason}", discord.Color.orange())

@bot.command()
@commands.has_permissions(ban_members=True)
async def ban(ctx, member: discord.Member, *, reason="No reason provided"):
    await member.ban(reason=reason)
    await ctx.send(f"🔨 Banned **{member}** | Reason: {reason}")
    await send_modlog(ctx.guild, "🔨 Member Banned", f"**Member:** {member} (`{member.id}`)\n**Mod:** {ctx.author.mention}\n**Reason:** {reason}", discord.Color.red())

@bot.command()
@commands.has_permissions(ban_members=True)
async def tempban(ctx, member: discord.Member, duration: str, *, reason="No reason provided"):
    secs = parse_duration(duration)
    if secs <= 0:
        return await ctx.send("Invalid duration! Use `10m`, `2h`, `1d`.")
    await member.ban(reason=f"Tempban ({duration}): {reason}")
    await ctx.send(f"⏳ Temp-banned **{member}** for **{duration}**.")
    await send_modlog(ctx.guild, "⏳ Member Temp-Banned", f"**Member:** {member} (`{member.id}`)\n**Duration:** {duration}\n**Mod:** {ctx.author.mention}\n**Reason:** {reason}", discord.Color.red())
    await asyncio.sleep(secs)
    try:
        await ctx.guild.unban(member)
    except Exception:
        pass

@bot.command()
@commands.has_permissions(ban_members=True)
async def unban(ctx, user_id: int):
    await ctx.guild.unban(await bot.fetch_user(user_id))
    await ctx.send(f"✅ Unbanned `{user_id}`.")
    await send_modlog(ctx.guild, "✅ Member Unbanned", f"**User ID:** `{user_id}`\n**Mod:** {ctx.author.mention}", discord.Color.green())

@bot.command()
@commands.has_permissions(moderate_members=True)
async def mute(ctx, member: discord.Member, duration: str = "10m", *, reason="No reason provided"):
    secs = parse_duration(duration)
    if secs <= 0:
        return await ctx.send("Invalid duration! Use `10m`, `1h`, `1d`.")
    await member.timeout(datetime.timedelta(seconds=secs), reason=reason)
    await ctx.send(f"🔇 Muted **{member}** for **{duration}**.")
    await send_modlog(ctx.guild, "🔇 Member Muted", f"**Member:** {member.mention}\n**Duration:** {duration}\n**Mod:** {ctx.author.mention}\n**Reason:** {reason}", discord.Color.orange())

@bot.command()
@commands.has_permissions(moderate_members=True)
async def unmute(ctx, member: discord.Member):
    await member.timeout(None)
    await ctx.send(f"🔊 Unmuted **{member}**.")
    await send_modlog(ctx.guild, "🔊 Member Unmuted", f"**Member:** {member.mention}\n**Mod:** {ctx.author.mention}", discord.Color.green())

@bot.command()
@commands.has_permissions(manage_messages=True)
async def warn(ctx, member: discord.Member, *, reason="No reason provided"):
    db_execute("INSERT INTO warnings (guild_id, user_id, mod_id, reason, timestamp) VALUES (?, ?, ?, ?, ?)", (ctx.guild.id, member.id, ctx.author.id, reason, int(time.time())))
    await ctx.send(f"⚠️ Warned **{member}** | Reason: {reason}")
    await send_modlog(ctx.guild, "⚠️ Member Warned", f"**Member:** {member.mention}\n**Mod:** {ctx.author.mention}\n**Reason:** {reason}", discord.Color.gold())

@bot.command()
async def warnings(ctx, member: discord.Member = None):
    member = member or ctx.author
    rows = db_query("SELECT id, mod_id, reason, timestamp FROM warnings WHERE guild_id = ? AND user_id = ?", (ctx.guild.id, member.id))
    if not rows:
        return await ctx.send(f"✅ **{member.display_name}** has no warnings.")
    desc = "\n".join([f"**#{r[0]}** - {r[2]} (by <@{r[1]}>, <t:{r[3]}:R>)" for r in rows])
    await ctx.send(embed=ui_embed(f"⚠️ Warnings for {member.display_name}", desc, discord.Color.gold()))

@bot.command()
@commands.has_permissions(manage_messages=True)
async def clearwarns(ctx, member: discord.Member):
    db_execute("DELETE FROM warnings WHERE guild_id = ? AND user_id = ?", (ctx.guild.id, member.id))
    await ctx.send(f"🧹 Cleared warnings for **{member}**.")

@bot.command()
@commands.has_permissions(manage_messages=True)
async def note(ctx, member: discord.Member, *, text: str):
    db_execute("INSERT INTO mod_notes (guild_id, user_id, mod_id, note, timestamp) VALUES (?, ?, ?, ?, ?)", (ctx.guild.id, member.id, ctx.author.id, text, int(time.time())))
    await ctx.send(f"📝 Added note for **{member.display_name}**.")

@bot.command()
@commands.has_permissions(manage_messages=True)
async def notes(ctx, member: discord.Member):
    rows = db_query("SELECT id, mod_id, note, timestamp FROM mod_notes WHERE guild_id = ? AND user_id = ?", (ctx.guild.id, member.id))
    if not rows:
        return await ctx.send(f"📝 No notes for **{member.display_name}**.")
    desc = "\n".join([f"**#{r[0]}** - {r[2]} (by <@{r[1]}>, <t:{r[3]}:R>)" for r in rows])
    await ctx.send(embed=ui_embed(f"📝 Mod Notes: {member.display_name}", desc, discord.Color.blurple()))

@bot.command()
@commands.has_permissions(manage_messages=True)
async def purge(ctx, amount: int):
    deleted = await ctx.channel.purge(limit=amount + 1)
    await ctx.send(f"🧹 Deleted **{len(deleted)-1}** messages.", delete_after=4)
    await send_modlog(ctx.guild, "🧹 Messages Purged", f"**Channel:** {ctx.channel.mention}\n**Deleted:** {len(deleted)-1}\n**Mod:** {ctx.author.mention}", discord.Color.blurple())

@bot.command()
@commands.has_permissions(manage_channels=True)
async def autopurge(ctx, seconds: int):
    if seconds <= 0:
        db_execute("DELETE FROM autopurge_channels WHERE channel_id = ?", (ctx.channel.id,))
        return await ctx.send("🛑 Auto-purge disabled.")
    db_execute("INSERT OR REPLACE INTO autopurge_channels VALUES (?, ?, ?)", (ctx.channel.id, ctx.guild.id, seconds))
    await ctx.send(f"⏳ Messages auto-delete after **{seconds}s**.")

@bot.command()
@commands.has_permissions(manage_channels=True)
async def slowmode(ctx, seconds: int):
    await ctx.channel.edit(slowmode_delay=seconds)
    await ctx.send(f"⏱️ Slowmode set to **{seconds}s**.")

@bot.command()
@commands.has_permissions(manage_channels=True)
async def lock(ctx):
    await ctx.channel.set_permissions(ctx.guild.default_role, send_messages=False)
    await ctx.send("🔒 Channel locked.")

@bot.command()
@commands.has_permissions(manage_channels=True)
async def unlock(ctx):
    await ctx.channel.set_permissions(ctx.guild.default_role, send_messages=True)
    await ctx.send("🔓 Channel unlocked.")

@bot.command()
@commands.has_permissions(administrator=True)
async def nuke(ctx):
    pos = ctx.channel.position
    new_ch = await ctx.channel.clone()
    await new_ch.edit(position=pos)
    await ctx.channel.delete()
    await new_ch.send("💥 **Channel nuked!**")

@bot.command()
@commands.has_permissions(manage_nicknames=True)
async def nick(ctx, member: discord.Member, *, nickname: str = None):
    await member.edit(nick=nickname)
    await ctx.send(f"✏️ Updated nickname for **{member}**.")

@bot.command()
@commands.has_permissions(manage_roles=True)
async def role(ctx, member: discord.Member, role: discord.Role):
    if role in member.roles:
        await member.remove_roles(role)
        await ctx.send(f"➖ Removed **{role.name}** from **{member}**.")
    else:
        await member.add_roles(role)
        await ctx.send(f"➕ Added **{role.name}** to **{member}**.")

@bot.command()
@commands.has_permissions(administrator=True)
async def massrole(ctx, action: str, role: discord.Role):
    action = action.lower()
    if action not in ("add", "remove"):
        return await ctx.send("Usage: `!massrole <add|remove> @Role`")
    msg = await ctx.send(f"⏳ Updating **{role.name}**...")
    count = 0
    for m in ctx.guild.members:
        if m.bot:
            continue
        try:
            if action == "add" and role not in m.roles:
                await m.add_roles(role)
                count += 1
            elif action == "remove" and role in m.roles:
                await m.remove_roles(role)
                count += 1
        except discord.Forbidden:
            pass
    await msg.edit(content=f"✅ Updated **{role.name}** for **{count}** members!")

@bot.command()
@commands.has_permissions(move_members=True)
async def vcmove(ctx, member: discord.Member, channel: discord.VoiceChannel):
    await member.move_to(channel)
    await ctx.send(f"🔊 Moved **{member.display_name}** to **{channel.name}**.")

@bot.command()
@commands.has_permissions(administrator=True)
async def automod(ctx, feature: str, state: str):
    val = 1 if state.lower() in ("on", "enable", "true", "1") else 0
    mapping = {"invites": "automod_invites", "spam": "automod_spam", "mentions": "automod_mentions", "caps": "automod_caps", "links": "automod_links"}
    if feature.lower() in mapping:
        update_config(ctx.guild.id, **{mapping[feature.lower()]: val})
        await ctx.send(f"🛡️ Auto-Mod **{feature}** set to **{'ON' if val else 'OFF'}**.")

@bot.command()
@commands.has_permissions(administrator=True)
async def badword(ctx, action: str, *, word: str):
    word = word.lower().strip()
    if action.lower() == "add":
        db_execute("INSERT OR IGNORE INTO badwords VALUES (?, ?)", (ctx.guild.id, word))
        await ctx.send(f"🚫 Added `{word}`.")
    elif action.lower() == "remove":
        db_execute("DELETE FROM badwords WHERE guild_id = ? AND word = ?", (ctx.guild.id, word))
        await ctx.send(f"✅ Removed `{word}`.")

@bot.command()
@commands.has_permissions(administrator=True)
async def setup(ctx, setting: str, *, target: str):
    setting = setting.lower()
    if setting == "prefix":
        update_config(ctx.guild.id, prefix=target.strip())
        return await ctx.send(f"✅ Prefix set to `{target.strip()}`")
    if setting == "starboard_stars":
        update_config(ctx.guild.id, starboard_threshold=max(1, int(target.strip())))
        return await ctx.send(f"⭐ Starboard stars set to **{target.strip()}**.")
    if setting == "welcomemsg":
        update_config(ctx.guild.id, welcome_msg=target)
        return await ctx.send("✅ Updated welcome message!")
    if setting == "leavemsg":
        update_config(ctx.guild.id, leave_msg=target)
        return await ctx.send("✅ Updated leave message!")
    match = re.search(r"\d+", target)
    if not match:
        return await ctx.send("Mention a valid channel or role.")
    obj_id = int(match.group(0))
    mapping = {"modlog": "modlog_channel", "welcome": "welcome_channel", "leave": "leave_channel", "autorole": "autorole_id", "starboard": "starboard_channel", "jtc": "jtc_channel", "membercount": "membercount_channel"}
    if setting in mapping:
        update_config(ctx.guild.id, **{mapping[setting]: obj_id})
        if setting == "membercount":
            await update_member_counter(ctx.guild)
        await ctx.send(f"✅ Updated **{setting}**.")
        if setting == "modlog":
            await send_modlog(ctx.guild, "📋 Logging Channel Configured", f"Mod & server logs will now be sent here (set by {ctx.author.mention}).", discord.Color.green())

@bot.group(invoke_without_command=True)
@commands.has_permissions(manage_guild=True)
async def trigger(ctx):
    await ctx.send("Usage: `!trigger add <keyword> | <response>`, `!trigger remove <keyword>`, `!trigger list`")

@trigger.command(name="add")
@commands.has_permissions(manage_guild=True)
async def trigger_add(ctx, *, data: str):
    if "|" not in data:
        return await ctx.send("Format: `!trigger add hello | Hey {user}!`")
    kw, resp = [x.strip() for x in data.split("|", 1)]
    db_execute("INSERT OR REPLACE INTO triggers VALUES (?, ?, ?)", (ctx.guild.id, kw.lower(), resp))
    await ctx.send(f"⚡ Added trigger `{kw.lower()}`!")

@trigger.command(name="remove")
@commands.has_permissions(manage_guild=True)
async def trigger_remove(ctx, *, keyword: str):
    db_execute("DELETE FROM triggers WHERE guild_id = ? AND keyword = ?", (ctx.guild.id, keyword.lower()))
    await ctx.send(f"🗑️ Removed trigger `{keyword.lower()}`.")

@trigger.command(name="list")
async def trigger_list(ctx):
    rows = db_query("SELECT keyword FROM triggers WHERE guild_id = ?", (ctx.guild.id,))
    await ctx.send("⚡ **Triggers:** " + (", ".join([f"`{r[0]}`" for r in rows]) if rows else "None"))

@bot.command()
@commands.has_permissions(manage_roles=True)
async def addrolebutton(ctx, role: discord.Role, *, label: str):
    db_execute("INSERT OR REPLACE INTO button_roles VALUES (?, ?, ?)", (ctx.guild.id, role.id, label))
    await ctx.send(f"✅ Added button **{label}** for **{role.name}**.")

@bot.command()
@commands.has_permissions(manage_roles=True)
async def rolepanel(ctx, *, title="Self-Assignable Roles"):
    rows = db_query("SELECT role_id, label FROM button_roles WHERE guild_id = ?", (ctx.guild.id,))
    if not rows:
        return await ctx.send("No buttons configured!")
    await ctx.send(embed=ui_embed(title, "Click below to toggle roles:", discord.Color.blurple()), view=RolePanelView(rows))

@bot.command()
@commands.has_permissions(manage_roles=True)
async def reactionrole(ctx, message_id: int, emoji: str, role: discord.Role):
    msg = await ctx.channel.fetch_message(message_id)
    await msg.add_reaction(emoji)
    db_execute("INSERT OR REPLACE INTO emoji_roles VALUES (?, ?, ?, ?)", (ctx.guild.id, message_id, emoji, role.id))
    await ctx.send(f"✅ Bound {emoji} to **{role.name}**!", delete_after=5)

@bot.group(invoke_without_command=True)
async def tag(ctx, *, name: str):
    rows = db_query("SELECT content FROM tags WHERE guild_id = ? AND name = ?", (ctx.guild.id, name.lower()))
    if not rows:
        return await ctx.send("❌ Tag not found.")
    db_execute("UPDATE tags SET uses = uses + 1 WHERE guild_id = ? AND name = ?", (ctx.guild.id, name.lower()))
    await ctx.send(format_vars(rows[0][0], member=ctx.author, guild=ctx.guild))

@tag.command(name="create")
async def tag_create(ctx, name: str, *, content: str):
    db_execute("INSERT OR REPLACE INTO tags VALUES (?, ?, ?, ?, 0)", (ctx.guild.id, name.lower(), content, ctx.author.id))
    await ctx.send(f"✅ Tag `{name.lower()}` saved!")

@tag.command(name="delete")
async def tag_delete(ctx, name: str):
    db_execute("DELETE FROM tags WHERE guild_id = ? AND name = ?", (ctx.guild.id, name.lower()))
    await ctx.send(f"🗑️ Tag `{name.lower()}` deleted.")

@tag.command(name="list")
async def tag_list(ctx):
    rows = db_query("SELECT name, uses FROM tags WHERE guild_id = ?", (ctx.guild.id,))
    await ctx.send("🏷️ **Tags:** " + (", ".join([f"`{r[0]}` ({r[1]})" for r in rows]) if rows else "None"))

@bot.command()
@commands.has_permissions(administrator=True)
async def reseteconomy(ctx, member: discord.Member = None):
    await ctx.send(embed=await run_reseteconomy(ctx.guild, ctx.author, member))

@bot.command()
@commands.has_permissions(manage_messages=True)
async def sticky(ctx, *, content: str):
    if content.lower() == "off":
        update_config(ctx.guild.id, sticky_channel=None, sticky_content=None)
        return await ctx.send("📌 Sticky disabled.")
    msg = await ctx.send(f"📌 **Sticky Message:**\n{content}")
    update_config(ctx.guild.id, sticky_channel=ctx.channel.id, sticky_content=content, sticky_last_msg=msg.id)

@bot.command()
async def snipe(ctx):
    data = sniped_messages.get(ctx.channel.id)
    if not data:
        return await ctx.send("Nothing to snipe!")
    em = discord.Embed(description=data["content"], color=discord.Color.red(), timestamp=data["time"])
    em.set_author(name=data["author"], icon_url=data["avatar"])
    await ctx.send(embed=em)

@bot.command()
async def editsnipe(ctx):
    data = edited_messages.get(ctx.channel.id)
    if not data:
        return await ctx.send("Nothing to editsnipe!")
    em = discord.Embed(color=discord.Color.gold(), timestamp=data["time"])
    em.set_author(name=data["author"], icon_url=data["avatar"])
    em.add_field(name="Before", value=data["before"], inline=False)
    em.add_field(name="After", value=data["after"], inline=False)
    await ctx.send(embed=em)

@bot.command()
async def poll(ctx, question: str, *options):
    if len(options) < 2 or len(options) > 9:
        return await ctx.send('Usage: `!poll "Question?" "Opt 1" "Opt 2"`')
    emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣"]
    msg = await ctx.send(embed=ui_embed(f"📊 {question}", "\n".join([f"{emojis[i]} {o}" for i, o in enumerate(options)]), discord.Color.blurple()))
    for i in range(len(options)):
        await msg.add_reaction(emojis[i])

@bot.command()
@commands.has_permissions(manage_guild=True)
async def giveaway(ctx, duration: str, *, prize: str):
    secs = parse_duration(duration)
    if secs <= 0:
        return await ctx.send("Invalid duration!")
    msg = await ctx.send(embed=ui_embed("🎉 GIVEAWAY 🎉", f"**Prize:** {prize}\nReact with 🎉!\nEnds <t:{int(time.time()) + secs}:R>", discord.Color.magenta()))
    await msg.add_reaction("🎉")
    await asyncio.sleep(secs)
    msg = await ctx.channel.fetch_message(msg.id)
    users = [u async for u in msg.reactions[0].users() if not u.bot]
    if users:
        await ctx.send(f"🎊 Congratulations {random.choice(users).mention}! You won **{prize}**!")

@bot.command()
async def remind(ctx, duration: str, *, text: str):
    secs = parse_duration(duration)
    if secs <= 0:
        return await ctx.send("Invalid duration!")
    await ctx.send(f"⏰ Reminder set for **{duration}**.")
    await asyncio.sleep(secs)
    await ctx.send(f"⏰ {ctx.author.mention}, Reminder: **{text}**")

@bot.command()
@commands.has_permissions(manage_messages=True)
async def embed(ctx, title: str, *, description: str):
    await ctx.send(embed=ui_embed(title, description, discord.Color.blurple()))
    await ctx.message.delete()

@bot.command()
@commands.has_permissions(manage_messages=True)
async def announce(ctx, channel: discord.TextChannel, *, message: str):
    await channel.send(embed=ui_embed("📢 Announcement", message, discord.Color.gold()))
    await ctx.send(f"✅ Sent to {channel.mention}!", delete_after=4)

@bot.command()
@commands.has_permissions(manage_messages=True)
async def schedule(ctx, delay: str, channel: discord.TextChannel, *, message: str):
    secs = parse_duration(delay)
    if secs <= 0:
        return await ctx.send("Invalid delay!")
    await ctx.send(f"🗓️ Scheduled in **{delay}**.")
    await asyncio.sleep(secs)
    await channel.send(message)

@bot.command()
async def afk(ctx, *, reason="AFK"):
    afk_users[(ctx.guild.id, ctx.author.id)] = (reason, time.time())
    await ctx.send(f"💤 {ctx.author.mention} is now AFK: **{reason}**")

@bot.command()
async def ping(ctx):
    await ctx.send(f"🏓 Pong! **{round(bot.latency * 1000)}ms**")

@bot.command(aliases=["av"])
async def avatar(ctx, member: discord.Member = None):
    m = member or ctx.author
    em = ui_embed(f"{m.display_name}'s Avatar", "", m.color)
    em.set_image(url=m.display_avatar.url)
    await ctx.send(embed=em)

@bot.command()
async def serverinfo(ctx):
    g = ctx.guild
    em = ui_embed(g.name, "", discord.Color.blurple())
    if g.icon:
        em.set_thumbnail(url=g.icon.url)
    em.add_field(name="Owner", value=str(g.owner))
    em.add_field(name="Members", value=str(g.member_count))
    em.add_field(name="Channels", value=str(len(g.channels)))
    await ctx.send(embed=em)

@bot.command()
async def userinfo(ctx, member: discord.Member = None):
    m = member or ctx.author
    em = ui_embed(str(m), "", m.color)
    em.set_thumbnail(url=m.display_avatar.url)
    em.add_field(name="ID", value=str(m.id))
    em.add_field(name="Joined", value=f"<t:{int(m.joined_at.timestamp())}:R>")
    await ctx.send(embed=em)

@bot.command()
async def roleinfo(ctx, role: discord.Role):
    em = ui_embed(f"Role: {role.name}", "", role.color)
    em.add_field(name="ID", value=str(role.id))
    em.add_field(name="Members", value=str(len(role.members)))
    await ctx.send(embed=em)

# ==========================================
# 10. PREFIX COMMANDS (ECONOMY & CASINO)
# ==========================================
@bot.command(aliases=["bal"])
async def balance(ctx, member: discord.Member = None):
    await ctx.send(embed=await run_balance(ctx.guild, member or ctx.author))

@bot.command()
async def daily(ctx):
    em, err = await run_daily(ctx.guild, ctx.author)
    await ctx.send(err or "", embed=em)

@bot.command()
async def work(ctx):
    em, err = await run_work(ctx.guild, ctx.author)
    await ctx.send(err or "", embed=em)

@bot.command()
async def crime(ctx):
    msg = await ctx.send(embed=ui_embed("🕵️ Crime...", "⏳ *Preparing...*", discord.Color.dark_grey(), author=ctx.author))
    err = await run_crime(ctx.guild, ctx.author, lambda e: msg.edit(embed=e))
    if err:
        await msg.edit(content=err, embed=None)

@bot.command(aliases=["dep"])
async def deposit(ctx, amount: str):
    ud = get_user_data(ctx.guild.id, ctx.author.id)
    amt = parse_bet(amount, ud["balance"])
    if amt <= 0 or (not is_bot_owner(ctx.author) and amt > ud["balance"]):
        return await ctx.send("❌ Invalid deposit amount.")
    new_bal = ud["balance"] if is_bot_owner(ctx.author) else max(0, ud["balance"] - amt)
    update_user_data(ctx.guild.id, ctx.author.id, balance=new_bal, bank=ud["bank"] + amt)
    await ctx.send(f"🏦 Deposited **${amt:,}** into your bank.")

@bot.command(aliases=["with"])
async def withdraw(ctx, amount: str):
    ud = get_user_data(ctx.guild.id, ctx.author.id)
    amt = parse_bet(amount, ud["bank"])
    if amt <= 0 or amt > ud["bank"]:
        return await ctx.send("❌ Invalid withdrawal amount.")
    new_bal = ud["balance"] if is_bot_owner(ctx.author) else (ud["balance"] + amt)
    update_user_data(ctx.guild.id, ctx.author.id, balance=new_bal, bank=ud["bank"] - amt)
    await ctx.send(f"💵 Withdrew **${amt:,}** to your wallet.")

@bot.command(aliases=["pay"])
async def give(ctx, member: discord.Member, amount: int):
    if member.id == ctx.author.id or amount <= 0:
        return await ctx.send("❌ Invalid transfer.")
    sender = get_user_data(ctx.guild.id, ctx.author.id)
    if not is_bot_owner(ctx.author) and sender["balance"] < amount:
        return await ctx.send("❌ Insufficient funds.")
    receiver = get_user_data(ctx.guild.id, member.id)
    if not is_bot_owner(ctx.author):
        update_user_data(ctx.guild.id, ctx.author.id, balance=max(0, sender["balance"] - amount))
    update_user_data(ctx.guild.id, member.id, balance=receiver["balance"] + amount)
    await ctx.send(f"💸 Sent **${amount:,}** to **{member.display_name}**!")
    await send_modlog(ctx.guild, "💸 Economy Transfer", f"**From:** {ctx.author.mention}\n**To:** {member.mention}\n**Amount:** ${amount:,}", discord.Color.green())

@bot.command()
async def slots(ctx, bet: str):
    msg = await ctx.send(embed=ui_embed("🎰 SLOTS", "⏳ *Warming up machine...*", discord.Color.blurple(), author=ctx.author))
    err = await run_slots(ctx.guild, ctx.author, bet, lambda e: msg.edit(embed=e))
    if err:
        await msg.edit(content=err, embed=None)

@bot.command(aliases=["cf"])
async def coinflip(ctx, bet: str, side: str = "heads"):
    msg = await ctx.send(embed=ui_embed("🪙 COIN FLIP", "⏳ *Ready to toss...*", discord.Color.blurple(), author=ctx.author))
    err = await run_coinflip(ctx.guild, ctx.author, bet, side, lambda e: msg.edit(embed=e))
    if err:
        await msg.edit(content=err, embed=None)

@bot.command()
async def roulette(ctx, bet: str, color: str):
    msg = await ctx.send(embed=ui_embed("🎡 ROULETTE", "⏳ *Placing chips...*", discord.Color.blurple(), author=ctx.author))
    err = await run_roulette(ctx.guild, ctx.author, bet, color, lambda e: msg.edit(embed=e))
    if err:
        await msg.edit(content=err, embed=None)

@bot.command(aliases=["bj"])
async def blackjack(ctx, bet: str):
    ud = get_user_data(ctx.guild.id, ctx.author.id)
    amt = parse_bet(bet, ud["balance"])
    if amt <= 0 or (not is_bot_owner(ctx.author) and amt > ud["balance"]):
        return await ctx.send("❌ Invalid bet amount.")
    deal_msg = await ctx.send(embed=ui_embed("🃏 High-Stakes Blackjack", f"**Wager:** `${amt:,}`\n\n🔄 *Shuffling shoe...*", discord.Color.blurple(), author=ctx.author))
    await asyncio.sleep(1.0)
    await deal_msg.edit(embed=ui_embed("🃏 High-Stakes Blackjack", f"**Wager:** `${amt:,}`\n\n🎴 *Dealing cards...*", discord.Color.gold(), author=ctx.author))
    await asyncio.sleep(1.0)

    rig_mode = consume_rig(ctx.guild.id, ctx.author.id)
    if is_bot_owner(ctx.author):
        rig_mode = "win"
    view = BlackjackView(ctx.guild, ctx.author, ctx.channel, amt, rig_mode=rig_mode)
    if view.hand_score(view.player) == 21:
        payout = int(amt * 1.5)
        new_bal = ud["balance"] + payout
        update_user_data(ctx.guild.id, ctx.author.id, balance=new_bal)
        return await deal_msg.edit(embed=view.build_embed(f"🃏 **NATURAL BLACKJACK (21)!** Won **+${payout:,}**!\n💵 **New Wallet:** `{fmt_money(new_bal, ctx.author)}`", discord.Color.gold(), reveal_dealer=True))
    await deal_msg.edit(embed=view.build_embed("Choose **Hit**, **Stand**, or **Double Down**!", discord.Color.blurple(), reveal_dealer=False), view=view)
    view.message = deal_msg

@bot.command()
async def rob(ctx, target: discord.Member):
    msg = await ctx.send(embed=ui_embed("🦹 ROBBERY", "⏳ *Scanning target...*", discord.Color.dark_grey(), author=ctx.author))
    err = await run_rob(ctx.guild, ctx.author, target, lambda e: msg.edit(embed=e))
    if err:
        await msg.edit(content=err, embed=None)

@bot.command()
async def bounty(ctx, target: discord.Member, amount: int):
    ud = get_user_data(ctx.guild.id, ctx.author.id)
    if amount <= 0 or (not is_bot_owner(ctx.author) and ud["balance"] < amount):
        return await ctx.send("❌ Insufficient wallet funds.")
    td = get_user_data(ctx.guild.id, target.id)
    if not is_bot_owner(ctx.author):
        update_user_data(ctx.guild.id, ctx.author.id, balance=max(0, ud["balance"] - amount))
    update_user_data(ctx.guild.id, target.id, bounty=td["bounty"] + amount)
    await ctx.send(f"🎯 Placed a **${amount:,}** bounty on **{target.display_name}**!")

@bot.command()
async def shop(ctx):
    em = ui_embed("🛒 Server Shop", "Buy items with `/buy <item>` or `!buy <item>`.", discord.Color.gold())
    for name, info in SHOP_ITEMS.items():
        em.add_field(name=f"{info['icon']} {name} — `${info['price']:,}`", value=info["desc"], inline=False)
    await ctx.send(embed=em)

@bot.command()
async def buy(ctx, *, item_name: str):
    matched = next((k for k in SHOP_ITEMS if k.lower() == item_name.lower()), None)
    if not matched:
        return await ctx.send("❌ Item not found in shop.")
    price = SHOP_ITEMS[matched]["price"]
    ud = get_user_data(ctx.guild.id, ctx.author.id)
    if not is_bot_owner(ctx.author) and ud["balance"] < price:
        return await ctx.send("❌ Not enough wallet cash.")
    if not is_bot_owner(ctx.author):
        update_user_data(ctx.guild.id, ctx.author.id, balance=max(0, ud["balance"] - price))
    db_execute("INSERT INTO inventory VALUES (?, ?, ?, 1) ON CONFLICT(guild_id, user_id, item_name) DO UPDATE SET quantity = quantity + 1", (ctx.guild.id, ctx.author.id, matched))
    await ctx.send(f"🛍️ Purchased **{matched}** for **${price:,}**!")

@bot.command(aliases=["inv"])
async def inventory(ctx):
    rows = db_query("SELECT item_name, quantity FROM inventory WHERE guild_id = ? AND user_id = ? AND quantity > 0", (ctx.guild.id, ctx.author.id))
    if not rows:
        return await ctx.send("🎒 Your inventory is empty.")
    await ctx.send(embed=ui_embed(f"🎒 {ctx.author.display_name}'s Inventory", "\n".join([f"• **{r[0]}** `x{r[1]}`" for r in rows]), discord.Color.blurple(), author=ctx.author))

@bot.command()
async def openbox(ctx):
    msg = await ctx.send(embed=ui_embed("📦 MYSTERY BOX", "⏳ *Checking inventory...*", discord.Color.blurple(), author=ctx.author))
    err = await run_openbox(ctx.guild, ctx.author, lambda e: msg.edit(embed=e))
    if err:
        await msg.edit(content=err, embed=None)

@bot.command(aliases=["lb"])
async def leaderboard(ctx):
    rows = db_query("SELECT user_id, (balance + bank) as net FROM users WHERE guild_id = ? ORDER BY net DESC LIMIT 10", (ctx.guild.id,))
    desc = "\n".join([f"**#{i+1}** <@{r[0]}> — `${r[1]:,}`" for i, r in enumerate(rows)])
    await ctx.send(embed=ui_embed("🏆 Richest Players", desc or "No data yet.", discord.Color.gold()))

@bot.command(aliases=["level"])
async def rank(ctx, member: discord.Member = None):
    m = member or ctx.author
    ud = get_user_data(ctx.guild.id, m.id)
    await ctx.send(f"📊 **{m.display_name}** is **Level {ud['level']}** (`{ud['xp']}/{ud['level']*150} XP`)")

@bot.command()
async def help(ctx):
    view = HelpMenuView(ctx.author)
    await ctx.send(embed=view.build_embed(), view=view)

# ==========================================
# 11. SLASH COMMANDS (/...)
# ==========================================
async def _slash_casino_guard(interaction: discord.Interaction) -> bool:
    if not interaction.guild:
        await interaction.response.send_message("❌ Server only.", ephemeral=True)
        return False
    ok, msg = check_casino_text(interaction.guild, interaction.channel)
    if not ok:
        await interaction.response.send_message(msg, ephemeral=True)
        return False
    return True

@bot.tree.command(name="help", description="Open the interactive command menu")
async def slash_help(interaction: discord.Interaction):
    view = HelpMenuView(interaction.user)
    await interaction.response.send_message(embed=view.build_embed(), view=view)

@bot.tree.command(name="balance", description="Check wallet, bank, and bounty")
@app_commands.describe(member="Member to check (defaults to you)")
async def slash_balance(interaction: discord.Interaction, member: discord.Member = None):
    if not await _slash_casino_guard(interaction):
        return
    await interaction.response.send_message(embed=await run_balance(interaction.guild, member or interaction.user))

@bot.tree.command(name="daily", description="Claim your 24-hour daily reward")
async def slash_daily(interaction: discord.Interaction):
    if not await _slash_casino_guard(interaction):
        return
    em, err = await run_daily(interaction.guild, interaction.user)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    await interaction.response.send_message(embed=em)

@bot.tree.command(name="work", description="Work a shift for cash")
async def slash_work(interaction: discord.Interaction):
    if not await _slash_casino_guard(interaction):
        return
    em, err = await run_work(interaction.guild, interaction.user)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    await interaction.response.send_message(embed=em)

@bot.tree.command(name="crime", description="Attempt a high-risk heist")
async def slash_crime(interaction: discord.Interaction):
    if not await _slash_casino_guard(interaction):
        return
    await interaction.response.send_message(embed=ui_embed("🕵️ Crime...", "⏳ *Preparing...*", discord.Color.dark_grey(), author=interaction.user))
    err = await run_crime(interaction.guild, interaction.user, lambda e: interaction.edit_original_response(embed=e))
    if err:
        await interaction.edit_original_response(content=err, embed=None)

@bot.tree.command(name="slots", description="Spin the high-roller slots")
@app_commands.describe(bet="Amount (e.g. 500, 10k, 2m, half, all)")
async def slash_slots(interaction: discord.Interaction, bet: str):
    if not await _slash_casino_guard(interaction):
        return
    await interaction.response.send_message(embed=ui_embed("🎰 SLOTS", "⏳ *Warming up machine...*", discord.Color.blurple(), author=interaction.user))
    err = await run_slots(interaction.guild, interaction.user, bet, lambda e: interaction.edit_original_response(embed=e))
    if err:
        await interaction.edit_original_response(content=err, embed=None)

@bot.tree.command(name="cf", description="Flip a coin with suspense")
@app_commands.describe(bet="Amount to wager", side="heads or tails")
@app_commands.choices(side=[
    app_commands.Choice(name="Heads", value="heads"),
    app_commands.Choice(name="Tails", value="tails"),
])
async def slash_cf(interaction: discord.Interaction, bet: str, side: app_commands.Choice[str]):
    if not await _slash_casino_guard(interaction):
        return
    await interaction.response.send_message(embed=ui_embed("🪙 COIN FLIP", "⏳ *Ready to toss...*", discord.Color.blurple(), author=interaction.user))
    err = await run_coinflip(interaction.guild, interaction.user, bet, side.value, lambda e: interaction.edit_original_response(embed=e))
    if err:
        await interaction.edit_original_response(content=err, embed=None)

@bot.tree.command(name="roulette", description="Bet on red, black, or green")
@app_commands.describe(bet="Amount to wager", color="red, black, or green")
@app_commands.choices(color=[
    app_commands.Choice(name="Red (2x)", value="red"),
    app_commands.Choice(name="Black (2x)", value="black"),
    app_commands.Choice(name="Green (14x)", value="green"),
])
async def slash_roulette(interaction: discord.Interaction, bet: str, color: app_commands.Choice[str]):
    if not await _slash_casino_guard(interaction):
        return
    await interaction.response.send_message(embed=ui_embed("🎡 ROULETTE", "⏳ *Placing chips...*", discord.Color.blurple(), author=interaction.user))
    err = await run_roulette(interaction.guild, interaction.user, bet, color.value, lambda e: interaction.edit_original_response(embed=e))
    if err:
        await interaction.edit_original_response(content=err, embed=None)

@bot.tree.command(name="bj", description="Play a hand of Blackjack")
@app_commands.describe(bet="Amount to wager")
async def slash_bj(interaction: discord.Interaction, bet: str):
    if not await _slash_casino_guard(interaction):
        return
    ud = get_user_data(interaction.guild.id, interaction.user.id)
    amt = parse_bet(bet, ud["balance"])
    if amt <= 0 or (not is_bot_owner(interaction.user) and amt > ud["balance"]):
        return await interaction.response.send_message("❌ Invalid bet amount.", ephemeral=True)

    await interaction.response.send_message(embed=ui_embed("🃏 High-Stakes Blackjack", f"**Wager:** `${amt:,}`\n\n🔄 *Shuffling shoe...*", discord.Color.blurple(), author=interaction.user))
    await asyncio.sleep(1.0)
    await interaction.edit_original_response(embed=ui_embed("🃏 High-Stakes Blackjack", f"**Wager:** `${amt:,}`\n\n🎴 *Dealing cards...*", discord.Color.gold(), author=interaction.user))
    await asyncio.sleep(1.0)

    rig_mode = consume_rig(interaction.guild.id, interaction.user.id)
    if is_bot_owner(interaction.user):
        rig_mode = "win"
    view = BlackjackView(interaction.guild, interaction.user, interaction.channel, amt, rig_mode=rig_mode)
    if view.hand_score(view.player) == 21:
        payout = int(amt * 1.5)
        new_bal = ud["balance"] + payout
        update_user_data(interaction.guild.id, interaction.user.id, balance=new_bal)
        return await interaction.edit_original_response(embed=view.build_embed(f"🃏 **NATURAL BLACKJACK (21)!** Won **+${payout:,}**!\n💵 **New Wallet:** `{fmt_money(new_bal, interaction.user)}`", discord.Color.gold(), reveal_dealer=True))
    await interaction.edit_original_response(embed=view.build_embed("Choose **Hit**, **Stand**, or **Double Down**!", discord.Color.blurple(), reveal_dealer=False), view=view)
    view.message = await interaction.original_response()

@bot.tree.command(name="rob", description="Rob another player (10-minute cooldown)")
@app_commands.describe(target="Member to rob")
async def slash_rob(interaction: discord.Interaction, target: discord.Member):
    if not await _slash_casino_guard(interaction):
        return
    await interaction.response.send_message(embed=ui_embed("🦹 ROBBERY", "⏳ *Scanning target...*", discord.Color.dark_grey(), author=interaction.user))
    err = await run_rob(interaction.guild, interaction.user, target, lambda e: interaction.edit_original_response(embed=e))
    if err:
        await interaction.edit_original_response(content=err, embed=None)

@bot.tree.command(name="openbox", description="Open a Mystery Box from your inventory")
async def slash_openbox(interaction: discord.Interaction):
    if not await _slash_casino_guard(interaction):
        return
    await interaction.response.send_message(embed=ui_embed("📦 MYSTERY BOX", "⏳ *Checking inventory...*", discord.Color.blurple(), author=interaction.user))
    err = await run_openbox(interaction.guild, interaction.user, lambda e: interaction.edit_original_response(embed=e))
    if err:
        await interaction.edit_original_response(content=err, embed=None)

@bot.tree.command(name="reseteconomy", description="Reset economy for one member or the whole server (Admin)")
@app_commands.describe(member="Specific member to reset (leave empty to reset everyone)")
@app_commands.default_permissions(administrator=True)
async def slash_reseteconomy(interaction: discord.Interaction, member: discord.Member = None):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("🚫 Administrator permission required.", ephemeral=True)
    await interaction.response.send_message(embed=await run_reseteconomy(interaction.guild, interaction.user, member))

# ==========================================
# 12. START BOT WITH AUTO-RETRY
# ==========================================
def run_bot_forever(token: str):
    delay = 5
    while True:
        try:
            bot.run(token, log_handler=None)
            delay = 5
        except discord.LoginFailure:
            log("ERROR: Invalid DISCORD_TOKEN. Check Render Environment variables.")
            time.sleep(60)
        except Exception as e:
            log(f"⚠️ Bot disconnected/crashed ({e}); retrying in {delay}s...")
            traceback.print_exc()
            time.sleep(delay)
            delay = min(delay * 2, 120)

if __name__ == "__main__":
    keep_alive()
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        log("ERROR: DISCORD_TOKEN environment variable not set!")
        while True:
            time.sleep(60)
    else:
        run_bot_forever(token)
