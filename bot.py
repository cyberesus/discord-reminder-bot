import asyncio
import json
import logging
import os
import re
import sqlite3
import time

import discord
from discord import app_commands
from discord.ext import tasks


LOG = logging.getLogger(__name__)
HOUR = 3600
DURATION = re.compile(r"(?:(\d{1,4})\s*d\s*)?(?:(\d{1,4})\s*h\s*)?(?:(\d{1,4})\s*m)?")


def parse_duration(value):
    match = DURATION.fullmatch(value.strip().lower())
    if match is None:
        raise ValueError
    days, hours, minutes = (int(part or 0) for part in match.groups())
    seconds = (days * 24 + hours) * HOUR + minutes * 60
    if seconds < 60 or seconds > 365 * 24 * HOUR:
        raise ValueError
    return seconds


def display_name(name):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(name))


class RenderBot(discord.Client):
    def __init__(self, database):
        super().__init__(intents=discord.Intents.default(), allowed_mentions=discord.AllowedMentions.none())
        self.tree = app_commands.CommandTree(self)
        self.lock = asyncio.Lock()
        self.db = sqlite3.connect(database)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                guild_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                interval_seconds INTEGER NOT NULL,
                user_ids TEXT NOT NULL,
                due_at INTEGER NOT NULL,
                message_id INTEGER UNIQUE,
                message_channel_id INTEGER
            );
            CREATE INDEX IF NOT EXISTS reminders_due_at ON reminders(due_at);
            CREATE TABLE IF NOT EXISTS deletions (
                message_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL
            );
        """)

    async def setup_hook(self):
        self.add_view(RenderedView(self))
        await self.tree.sync()
        self.scheduler.start()

    async def close(self):
        worker = self.scheduler.get_task()
        self.scheduler.cancel()
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)
        await super().close()
        self.db.close()

    def channel_id(self, guild_id):
        row = self.db.execute("SELECT channel_id FROM settings WHERE guild_id = ?", (guild_id,)).fetchone()
        return row["channel_id"] if row else None

    def queue_deletion(self, reminder):
        if reminder["message_id"] is not None:
            self.db.execute("INSERT OR IGNORE INTO deletions VALUES (?, ?)", (
                reminder["message_id"], reminder["message_channel_id"],
            ))

    async def delete_ping(self, message_id, channel_id):
        try:
            await self.get_partial_messageable(channel_id).get_partial_message(message_id).delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            LOG.warning("Nie udało się usunąć wiadomości %s", message_id, exc_info=True)
            return
        with self.db:
            self.db.execute("DELETE FROM deletions WHERE message_id = ?", (message_id,))

    @tasks.loop(seconds=5)
    async def scheduler(self):
        due_ids = self.db.execute(
            "SELECT id FROM reminders WHERE due_at <= ? ORDER BY due_at", (int(time.time()),)
        ).fetchall()
        for item in due_ids:
            async with self.lock:
                reminder = self.db.execute("SELECT * FROM reminders WHERE id = ?", (item["id"],)).fetchone()
                if reminder is None or reminder["due_at"] > time.time():
                    continue
                channel_id = self.channel_id(reminder["guild_id"])
                users = [discord.Object(user_id) for user_id in json.loads(reminder["user_ids"])]
                pings = " ".join(f"<@{user.id}>" for user in users)
                view = RenderedView(self)
                try:
                    message = await self.get_partial_messageable(channel_id).send(
                        f"Trzeba zrenderować **{display_name(reminder['name'])}**. {pings}",
                        view=view,
                        allowed_mentions=discord.AllowedMentions(users=users, roles=False, everyone=False),
                    )
                except discord.HTTPException:
                    LOG.warning("Nie udało się wysłać przypomnienia %s", item["id"], exc_info=True)
                    continue
                # The persistent view registered at startup handles every reminder message.
                view.stop()
                with self.db:
                    self.queue_deletion(reminder)
                    self.db.execute(
                        "UPDATE reminders SET due_at = ?, message_id = ?, message_channel_id = ? WHERE id = ?",
                        (int(time.time()) + HOUR, message.id, channel_id, item["id"]),
                    )
        for item in self.db.execute("SELECT * FROM deletions").fetchall():
            await self.delete_ping(item["message_id"], item["channel_id"])

    @scheduler.before_loop
    async def wait_for_discord(self):
        await self.wait_until_ready()


class RenderedView(discord.ui.View):
    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Zrenderowano", style=discord.ButtonStyle.success, custom_id="render:done")
    async def rendered(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.bot.lock:
            reminder = self.bot.db.execute(
                "SELECT * FROM reminders WHERE message_id = ? AND guild_id = ?",
                (interaction.message.id, interaction.guild_id),
            ).fetchone()
            if reminder is None:
                await interaction.followup.send("To przypomnienie jest już nieaktualne.", ephemeral=True)
                return
            due_at = int(time.time()) + reminder["interval_seconds"]
            channel = self.bot.get_partial_messageable(self.bot.channel_id(reminder["guild_id"]))
            try:
                await channel.send(
                    f"{interaction.user.mention} zrenderował(a) **{display_name(reminder['name'])}**."
                    f" Następne przypomnienie <t:{due_at}:R>.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                LOG.warning("Nie udało się ogłosić ukończenia renderu %s", reminder["id"], exc_info=True)
                await interaction.followup.send(
                    "Nie udało się opublikować potwierdzenia. Spróbuj ponownie.", ephemeral=True
                )
                return
            with self.bot.db:
                self.bot.queue_deletion(reminder)
                self.bot.db.execute(
                    "UPDATE reminders SET due_at = ?, message_id = NULL, message_channel_id = NULL WHERE id = ?",
                    (due_at, reminder["id"]),
                )
            await interaction.followup.send("Render zapisany. Licznik ruszył od początku.", ephemeral=True)


class RecipientsView(discord.ui.View):
    def __init__(self, bot, name, interval_seconds):
        super().__init__(timeout=300)
        self.bot = bot
        self.name = name
        self.interval_seconds = interval_seconds
        self.saved = False

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Wybierz osoby do pingowania", max_values=25)
    async def recipients(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        if self.saved:
            await interaction.response.send_message("To przypomnienie jest już zapisane.", ephemeral=True)
            return
        if any(user.bot for user in select.values):
            await interaction.response.send_message("Wybierz użytkowników bez kont botów.", ephemeral=True)
            return
        channel_id = self.bot.channel_id(interaction.guild_id)
        if channel_id is None:
            await interaction.response.send_message("Najpierw ustaw kanał komendą /render-kanal.", ephemeral=True)
            return
        due_at = int(time.time()) + self.interval_seconds
        with self.bot.db:
            self.bot.db.execute("""
                INSERT INTO reminders (id, guild_id, name, interval_seconds, user_ids, due_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (interaction.id, interaction.guild_id, self.name, self.interval_seconds,
                  json.dumps([user.id for user in select.values]), due_at))
        self.saved = True
        self.stop()
        await interaction.response.edit_message(
            content=f"Dodano **{display_name(self.name)}**. Pierwsze przypomnienie <t:{due_at}:R> na <#{channel_id}>.",
            view=None,
        )


class ReminderModal(discord.ui.Modal, title="Nowe przypomnienie o renderze"):
    name = discord.ui.TextInput(label="Nazwa renderu", max_length=100)
    duration = discord.ui.TextInput(label="Czas", placeholder="Np. 30m, 2h, 1d 6h", max_length=25)

    def __init__(self, bot):
        super().__init__(timeout=300)
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        name = self.name.value.strip()
        if not name:
            await interaction.response.send_message("Wpisz nazwę renderu.", ephemeral=True)
            return
        try:
            interval_seconds = parse_duration(self.duration.value)
        except ValueError:
            await interaction.response.send_message(
                "Podaj czas od 1 minuty do 365 dni, np. 30m, 2h lub 1d 6h.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            "Wybierz osoby do pingowania. Zatwierdzenie wyboru zapisze przypomnienie.",
            view=RecipientsView(self.bot, name, interval_seconds),
            ephemeral=True,
        )


class PanelView(discord.ui.View):
    def __init__(self, bot):
        super().__init__(timeout=300)
        self.bot = bot

    @discord.ui.button(label="Dodaj przypomnienie", style=discord.ButtonStyle.primary)
    async def add_reminder(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ReminderModal(self.bot))


def create_bot(database):
    bot = RenderBot(database)

    @bot.tree.command(name="render-kanal", description="Ustaw kanał dla przypomnień o renderach")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(kanal="Kanał tekstowy na przypomnienia i potwierdzenia")
    async def set_channel(interaction: discord.Interaction, kanal: discord.TextChannel):
        permissions = kanal.permissions_for(interaction.guild.me)
        if not (permissions.view_channel and permissions.send_messages):
            await interaction.response.send_message(
                "Bot potrzebuje na tym kanale uprawnień „Wyświetlanie kanału” i „Wysyłanie wiadomości”.",
                ephemeral=True,
            )
            return
        with bot.db:
            bot.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (interaction.guild_id, kanal.id))
        await interaction.response.send_message(f"Kanał przypomnień ustawiony na {kanal.mention}.", ephemeral=True)

    @bot.tree.command(name="render-panel", description="Otwórz panel dodawania przypomnień o renderach")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def panel(interaction: discord.Interaction):
        if bot.channel_id(interaction.guild_id) is None:
            await interaction.response.send_message("Najpierw ustaw kanał komendą /render-kanal.", ephemeral=True)
            return
        await interaction.response.send_message("Przypomnienia o renderach", view=PanelView(bot), ephemeral=True)

    @bot.tree.command(name="render-usun", description="Usuń wybrane przypomnienie o renderze")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(przypomnienie="Wybierz przypomnienie z listy lub wyszukaj po nazwie")
    async def remove_reminder(interaction: discord.Interaction, przypomnienie: str):
        if not przypomnienie.isascii() or not przypomnienie.isdecimal() or len(przypomnienie) > 19:
            await interaction.response.send_message("Wybierz przypomnienie z listy.", ephemeral=True)
            return
        reminder_id = int(przypomnienie)
        if reminder_id > 2**63 - 1:
            await interaction.response.send_message("Wybierz przypomnienie z listy.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with bot.lock:
            reminder = bot.db.execute(
                "SELECT * FROM reminders WHERE guild_id = ? AND id = ?", (interaction.guild_id, reminder_id)
            ).fetchone()
            if reminder is not None:
                with bot.db:
                    bot.queue_deletion(reminder)
                    bot.db.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
        if reminder is None:
            await interaction.followup.send("Tego przypomnienia już nie ma na tym serwerze.", ephemeral=True)
            return
        await interaction.followup.send(f"Usunięto **{display_name(reminder['name'])}**.", ephemeral=True)

    @remove_reminder.autocomplete("przypomnienie")
    async def reminder_choices(interaction: discord.Interaction, current: str):
        query = current.strip().casefold()
        reminders = bot.db.execute(
            "SELECT id, name FROM reminders WHERE guild_id = ? ORDER BY name, id", (interaction.guild_id,)
        )
        choices = []
        for reminder in reminders:
            reminder_id = str(reminder["id"])
            name = reminder["name"]
            if query not in name.casefold() and query not in reminder_id:
                continue
            suffix = f" · #{reminder_id}"
            choices.append(app_commands.Choice(name=name[:100 - len(suffix)] + suffix, value=reminder_id))
            if len(choices) == 25:
                break
        return choices

    return bot


if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("Ustaw zmienną środowiskową DISCORD_TOKEN.")
    create_bot(os.environ.get("RENDER_DB", "renders.sqlite3")).run(token)
