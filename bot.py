import os, re, json, time, asyncio, sqlite3, logging
from datetime import datetime

import aiohttp
import discord
from aiohttp import web
from discord import app_commands
from discord.ext import tasks

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

TOKEN = os.getenv("DISCORD_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID") or 0)
GUILD_ID = int(os.getenv("GUILD_ID") or 0)
PROXY = os.getenv("PROXY_URL") or None
POLL_SECONDS = float(os.getenv("POLL_SECONDS") or 0.5)   # vérification toutes les 0,5 s
MAX_FREE = 3          # salons max pour un non-VIP
MAX_AGE = 30 * 60     # on n'envoie que les articles de moins de 30 min

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("vinted-bot")

# ───────────────────────── Base de données ─────────────────────────
DB = sqlite3.connect("data.db", check_same_thread=False)
DB.executescript("""
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS searches(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, user_id INTEGER,
    channel_id INTEGER UNIQUE, params TEXT);
CREATE TABLE IF NOT EXISTS seen(search_id INTEGER, item_id INTEGER, PRIMARY KEY(search_id, item_id));
""")

def get_setting(key, default=""):
    r = DB.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r[0] if r else default

def set_setting(key, value):
    DB.execute("INSERT INTO settings(key,value) VALUES(?,?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    DB.commit()

def is_admin(m: discord.Member) -> bool:
    if m.id == OWNER_ID or m.guild_permissions.administrator:
        return True
    return DB.execute("SELECT 1 FROM admins WHERE user_id=?", (m.id,)).fetchone() is not None

async def deny(i: discord.Interaction):
    await i.response.send_message("🚫 Réservé aux admins.", ephemeral=True)

# ───────────────────────── Client Vinted ─────────────────────────
CATS = {"homme": ("👨 Homme", 5), "femme": ("👩 Femme", 1904), "enfant": ("🧒 Enfant", 1193)}
STATUS = {"6": "Neuf avec étiquette", "1": "Neuf sans étiquette", "2": "Très bon état",
          "3": "Bon état", "4": "Satisfaisant"}
DOMAINS = {"fr": "🇫🇷 Vinted FR", "co.uk": "🇬🇧 Vinted UK", "de": "🇩🇪 Vinted DE",
           "it": "🇮🇹 Vinted IT", "es": "🇪🇸 Vinted ES"}

class Vinted:
    def __init__(self):
        self.sessions = {}
        self.pause_until = 0

    async def _session(self, domain):
        s = self.sessions.get(domain)
        if s and not s.closed:
            return s
        s = aiohttp.ClientSession(
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
                "Referer": f"https://www.vinted.{domain}/",
            },
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            timeout=aiohttp.ClientTimeout(total=20),
        )
        # 1ère visite = récupération du cookie de session
        try:
            async with s.get(f"https://www.vinted.{domain}/", proxy=PROXY):
                pass
        except Exception as e:
            log.warning("Cookie Vinted %s : %s", domain, e)
        self.sessions[domain] = s
        return s

    async def search(self, p):
        domain = p["domain"]
        if time.time() < self.pause_until:      # pause après un 429 (trop de requêtes)
            return []
        params = [("order", "newest_first"), ("per_page", "30"), ("page", "1")]
        if p.get("query"):
            params.append(("search_text", p["query"]))
        if p.get("cat"):
            params.append(("catalog_ids", str(CATS[p["cat"]][1])))
        if p.get("status"):
            params.append(("status_ids", ",".join(p["status"])))
        if p.get("pmin") is not None:
            params.append(("price_from", str(p["pmin"])))
        if p.get("pmax") is not None:
            params.append(("price_to", str(p["pmax"])))
        for _ in range(2):
            s = await self._session(domain)
            try:
                async with s.get(f"https://www.vinted.{domain}/api/v2/catalog/items",
                                 params=params, proxy=PROXY) as r:
                    if r.status in (401, 403):      # cookie expiré / bloqué → on recrée la session
                        await s.close()
                        self.sessions.pop(domain, None)
                        continue
                    if r.status == 429:
                        self.pause_until = time.time() + 60
                        log.warning("Vinted limite les requêtes (429) → pause 60 s")
                        return []
                    if r.status != 200:
                        log.warning("Vinted %s → HTTP %s", domain, r.status)
                        return []
                    data = await r.json(content_type=None)
                    return data.get("items", [])
            except Exception as e:
                log.warning("Requête Vinted échouée : %s", e)
                return []
        return []

vinted = Vinted()

def item_ts(it):
    ph = (it.get("photo") or {}).get("high_resolution") or {}
    ts = ph.get("timestamp") or it.get("created_at_ts")
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str):
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None

def item_price(it):
    pr = it.get("price")
    if isinstance(pr, dict):
        amount, cur = pr.get("amount"), pr.get("currency_code")
    else:
        amount, cur = pr, it.get("currency")
    sym = {"EUR": "€", "GBP": "£"}.get(cur, cur or "")
    return f"{amount} {sym}".strip()

def match_sizes(it, sizes):
    if not sizes:
        return True
    tokens = {t.strip().upper() for t in (it.get("size_title") or "").split("/")}
    return any(s.upper() in tokens for s in sizes)

def item_embed(it, domain):
    e = discord.Embed(title=(it.get("title") or "Article")[:250], url=it.get("url"), color=0x09B1BA)
    photo = (it.get("photo") or {}).get("url")
    if photo:
        e.set_image(url=photo)
    e.add_field(name="💶 Prix", value=item_price(it))
    e.add_field(name="📏 Taille", value=it.get("size_title") or "—")
    e.add_field(name="🏷️ Marque", value=it.get("brand_title") or "—")
    e.add_field(name="✨ État", value=it.get("status") or "—")
    user = it.get("user") or {}
    if user.get("login"):
        e.add_field(name="👤 Vendeur", value=user["login"])
    ts = item_ts(it)
    if ts:
        e.add_field(name="🕒 Publié", value=f"<t:{int(ts)}:R>")
    e.set_footer(text=f"Vinted {domain.upper()}")
    return e

# ───────────────────────── Panel ─────────────────────────
def panel_embed():
    try:
        color = int(get_setting("panel_color", "7c3aed").lstrip("#"), 16)
    except ValueError:
        color = 0x7C3AED
    e = discord.Embed(
        title=get_setting("panel_title", "🛍️ Vinted Sniper"),
        description=get_setting("panel_desc", "Clique sur **Recherche** pour créer ton salon privé.\n"
                                              "Tu reçois les articles Vinted correspondants en temps réel."),
        color=color)
    if get_setting("panel_image"):
        e.set_image(url=get_setting("panel_image"))
    return e

class PanelModal(discord.ui.Modal, title="Modifier le panel"):
    t = discord.ui.TextInput(label="Titre", max_length=100, required=False)
    d = discord.ui.TextInput(label="Description", style=discord.TextStyle.paragraph, max_length=2000, required=False)
    img = discord.ui.TextInput(label="Image (URL)", required=False)
    col = discord.ui.TextInput(label="Couleur (hex, ex: 7c3aed)", max_length=7, required=False)

    def __init__(self):
        super().__init__()
        self.t.default = get_setting("panel_title", "🛍️ Vinted Sniper")
        self.d.default = get_setting("panel_desc")
        self.img.default = get_setting("panel_image")
        self.col.default = get_setting("panel_color", "7c3aed")

    async def on_submit(self, i: discord.Interaction):
        for k, v in (("panel_title", self.t), ("panel_desc", self.d),
                     ("panel_image", self.img), ("panel_color", self.col)):
            set_setting(k, v.value.strip())
        await i.response.edit_message(embed=panel_embed())

class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Recherche", emoji="🔍", style=discord.ButtonStyle.primary, custom_id="panel:search")
    async def search(self, i: discord.Interaction, b: discord.ui.Button):
        v = SearchBuilder()
        await i.response.send_message(v.summary(), view=v, ephemeral=True)

    @discord.ui.button(label="Modifier le panel", emoji="⚙️", style=discord.ButtonStyle.secondary, custom_id="panel:edit")
    async def edit(self, i: discord.Interaction, b: discord.ui.Button):
        if not is_admin(i.user):
            return await deny(i)
        await i.response.send_modal(PanelModal())

# ───────────────────────── Construction de la recherche ─────────────────────────
class SearchModal(discord.ui.Modal, title="Ta recherche Vinted"):
    q = discord.ui.TextInput(label="Marque / mots-clés", placeholder="nike running", max_length=100, required=False)
    sizes = discord.ui.TextInput(label="Tailles (séparées par une virgule)", placeholder="S, M", required=False)
    pmin = discord.ui.TextInput(label="Prix min (€)", placeholder="0", max_length=6, required=False)
    pmax = discord.ui.TextInput(label="Prix max (€)", placeholder="60", max_length=6, required=False)

    def __init__(self, builder):
        super().__init__()
        self.builder = builder
        p = builder.p
        self.q.default = p["query"]
        self.sizes.default = ", ".join(p["sizes"])
        self.pmin.default = "" if p["pmin"] is None else str(p["pmin"])
        self.pmax.default = "" if p["pmax"] is None else str(p["pmax"])

    @staticmethod
    def _num(s):
        s = s.strip().replace(",", ".")
        try:
            return float(s) if s else None
        except ValueError:
            return None

    async def on_submit(self, i: discord.Interaction):
        p = self.builder.p
        p["query"] = self.q.value.strip()
        p["sizes"] = [s.strip() for s in self.sizes.value.split(",") if s.strip()]
        p["pmin"], p["pmax"] = self._num(self.pmin.value), self._num(self.pmax.value)
        await i.response.edit_message(content=self.builder.summary(), view=self.builder)

class SearchBuilder(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=900)
        self.p = {"domain": "fr", "cat": None, "status": [], "query": "", "sizes": [], "pmin": None, "pmax": None}

    def summary(self):
        p = self.p
        return "\n".join([
            "**🔍 Ta recherche**",
            f"Site : {DOMAINS[p['domain']]}",
            f"Catégorie : {CATS[p['cat']][0] if p['cat'] else '—'}",
            f"État : {', '.join(STATUS[s] for s in p['status']) or 'Tous'}",
            f"Mots-clés : {p['query'] or '—'}",
            f"Tailles : {', '.join(p['sizes']) or 'Toutes'}",
            f"Prix : {p['pmin'] if p['pmin'] is not None else 0} → {p['pmax'] if p['pmax'] is not None else '∞'} €",
        ])

    @discord.ui.select(placeholder="🌍 Pays", row=0,
                       options=[discord.SelectOption(label=v, value=k) for k, v in DOMAINS.items()])
    async def sel_domain(self, i, s):
        self.p["domain"] = s.values[0]
        await i.response.edit_message(content=self.summary(), view=self)

    @discord.ui.select(placeholder="👕 Homme / Femme / Enfant", row=1,
                       options=[discord.SelectOption(label=v[0], value=k) for k, v in CATS.items()])
    async def sel_cat(self, i, s):
        self.p["cat"] = s.values[0]
        await i.response.edit_message(content=self.summary(), view=self)

    @discord.ui.select(placeholder="✨ État (plusieurs possibles)", row=2, min_values=1, max_values=len(STATUS),
                       options=[discord.SelectOption(label=v, value=k) for k, v in STATUS.items()])
    async def sel_status(self, i, s):
        self.p["status"] = list(s.values)
        await i.response.edit_message(content=self.summary(), view=self)

    @discord.ui.button(label="Mots-clés / tailles / prix", emoji="✏️", style=discord.ButtonStyle.secondary, row=3)
    async def txt(self, i, b):
        await i.response.send_modal(SearchModal(self))

    @discord.ui.button(label="Lancer", emoji="🚀", style=discord.ButtonStyle.success, row=3)
    async def launch(self, i, b):
        if not self.p["query"] and not self.p["cat"]:
            return await i.response.send_message("Ajoute au moins des mots-clés ou une catégorie.", ephemeral=True)
        await i.response.defer(ephemeral=True)
        await create_search(i, self.p)

class SearchChannelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Supprimer cette recherche", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="search:delete")
    async def delete(self, i: discord.Interaction, b):
        row = DB.execute("SELECT id, user_id FROM searches WHERE channel_id=?", (i.channel_id,)).fetchone()
        if not row:
            return await i.response.send_message("Recherche introuvable.", ephemeral=True)
        if i.user.id != row[1] and not is_admin(i.user):
            return await deny(i)
        DB.execute("DELETE FROM searches WHERE id=?", (row[0],))
        DB.execute("DELETE FROM seen WHERE search_id=?", (row[0],))
        DB.commit()
        await i.response.send_message("🗑️ Suppression…")
        await i.channel.delete()

async def create_search(i: discord.Interaction, p):
    guild, member = i.guild, i.user
    count = DB.execute("SELECT COUNT(*) FROM searches WHERE guild_id=? AND user_id=?",
                       (guild.id, member.id)).fetchone()[0]
    vip_id = int(get_setting("vip_role_id", "0") or 0)
    is_vip = any(r.id == vip_id for r in member.roles)
    if count >= MAX_FREE and not (is_vip or is_admin(member)):
        return await i.followup.send(f"🚫 Limite de **{MAX_FREE} salons** atteinte. "
                                     "Passe **VIP** pour en avoir plus → `/paiement`", ephemeral=True)
    ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True, manage_channels=True),
        member: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False),
    }
    for (uid,) in DB.execute("SELECT user_id FROM admins").fetchall():
        m = guild.get_member(uid)
        if m:
            ow[m] = discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True)
    cat_id = int(get_setting("category_id", "0") or 0)
    category = guild.get_channel(cat_id) if cat_id else None
    base = re.sub(r"[^a-z0-9]", "", member.name.lower())[:12] or "membre"
    channel = await guild.create_text_channel(f"snipe-{base}-{count + 1}", overwrites=ow, category=category,
                                              topic=f"Recherche de {member} : {p['query'] or CATS[p['cat']][0]}")
    cur = DB.execute("INSERT INTO searches(guild_id,user_id,channel_id,params) VALUES(?,?,?,?)",
                     (guild.id, member.id, channel.id, json.dumps(p)))
    DB.commit()
    e = discord.Embed(title="✅ Recherche active", description=bot_summary(p), color=0x22C55E)
    await channel.send(content=member.mention, embed=e, view=SearchChannelView())
    await i.followup.send(f"✅ Ton salon est prêt : {channel.mention}", ephemeral=True)
    asyncio.create_task(poll_one((cur.lastrowid, channel.id, json.dumps(p)), {}))

def bot_summary(p):
    v = SearchBuilder(); v.p = p
    return v.summary().replace("**🔍 Ta recherche**\n", "") + "\n\nJe t'envoie les articles des **30 dernières minutes**, puis chaque nouveau dès sa mise en ligne."

# ───────────────────────── Boucle de sniping ─────────────────────────
async def poll_one(row, cache):
    sid, chan_id, params_json = row
    p = json.loads(params_json)
    channel = bot.get_channel(chan_id)
    if channel is None:            # salon supprimé à la main
        DB.execute("DELETE FROM searches WHERE id=?", (sid,))
        DB.execute("DELETE FROM seen WHERE search_id=?", (sid,))
        DB.commit()
        return
    key = json.dumps({k: p[k] for k in ("domain", "cat", "status", "query", "pmin", "pmax")}, sort_keys=True)
    if key not in cache:
        cache[key] = await vinted.search(p)
    now, new = time.time(), []
    for it in cache[key]:
        iid = it.get("id")
        if iid is None or DB.execute("SELECT 1 FROM seen WHERE search_id=? AND item_id=?", (sid, iid)).fetchone():
            continue
        DB.execute("INSERT OR IGNORE INTO seen VALUES(?,?)", (sid, iid))
        ts = item_ts(it)
        if ts and now - ts > MAX_AGE:
            continue
        if not match_sizes(it, p["sizes"]):
            continue
        new.append((ts or now, it))
    DB.commit()
    new.sort(key=lambda x: x[0])
    for _, it in new[-15:]:
        v = discord.ui.View()
        if it.get("url"):
            v.add_item(discord.ui.Button(label="Voir sur Vinted", url=it["url"]))
        try:
            await channel.send(embed=item_embed(it, p["domain"]), view=v)
        except discord.HTTPException as e:
            log.warning("Envoi impossible : %s", e)
        await asyncio.sleep(0.6)

@tasks.loop(seconds=POLL_SECONDS)
async def poll():
    cache = {}
    for row in DB.execute("SELECT id, channel_id, params FROM searches").fetchall():
        try:
            await poll_one(row, cache)
        except Exception:
            log.exception("Erreur poll")
        await asyncio.sleep(0.05)

# ───────────────────────── Bot & commandes ─────────────────────────
intents = discord.Intents.default()
intents.members = True    # active "Server Members Intent" dans le portail développeur

class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        self.add_view(PanelView())
        self.add_view(SearchChannelView())
        # site web (index.html) + route de ping, servis par le bot lui-même
        app = web.Application()
        here = os.path.dirname(os.path.abspath(__file__))
        app.router.add_get("/", lambda r: web.FileResponse(os.path.join(here, "index.html")))
        app.router.add_get("/health", lambda r: web.Response(text="ok"))
        app.router.add_get("/info", self.info)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT") or 8080)).start()
        self.loop.create_task(self_ping())
        if GUILD_ID:
            g = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=g)
            await self.tree.sync(guild=g)
        else:
            await self.tree.sync()
        poll.start()

    async def info(self, request):
        invite = ""
        if self.user:
            perms = discord.Permissions(manage_channels=True, manage_roles=True, view_channel=True,
                                        send_messages=True, embed_links=True, read_message_history=True)
            invite = discord.utils.oauth_url(self.user.id, permissions=perms,
                                             scopes=("bot", "applications.commands"))
        return web.json_response({"name": str(self.user) if self.user else "", "invite": invite,
                                  "server": os.getenv("SERVER_INVITE", ""),
                                  "guilds": len(self.guilds)})

bot = Bot()
tree = bot.tree

async def self_ping():
    """Le bot se ping lui-même toutes les 5 min (Render ne l'endort pas)."""
    url = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_URL")
    if not url:
        return
    await asyncio.sleep(60)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        while True:
            try:
                async with s.get(url.rstrip("/") + "/health"):
                    pass
            except Exception as e:
                log.warning("Self-ping : %s", e)
            await asyncio.sleep(300)

@poll.before_loop
async def _wait():
    await bot.wait_until_ready()

@tree.command(name="panel", description="Affiche le panel de recherche Vinted")
@app_commands.guild_only()
async def panel_cmd(i: discord.Interaction):
    await i.response.send_message(embed=panel_embed(), view=PanelView())

@tree.command(name="paiement", description="Voir les moyens de paiement pour passer VIP")
async def paiement(i: discord.Interaction):
    e = discord.Embed(title="💳 Moyens de paiement",
                      description=get_setting("payment_text", "Aucun moyen de paiement configuré."), color=0xF59E0B)
    await i.response.send_message(embed=e, ephemeral=True)

@tree.command(name="vip", description="(Admin) Donne le rôle VIP à un membre")
@app_commands.guild_only()
async def vip(i: discord.Interaction, membre: discord.Member):
    if not is_admin(i.user):
        return await deny(i)
    rid = int(get_setting("vip_role_id", "0") or 0)
    role = i.guild.get_role(rid) if rid else None
    if not role:
        return await i.response.send_message("⚠️ Configure d'abord le rôle : `/config vip_role`", ephemeral=True)
    await membre.add_roles(role, reason=f"VIP par {i.user}")
    await i.response.send_message(f"👑 {membre.mention} est maintenant **{role.name}**.")

# --- /config (admins) ---
config = app_commands.Group(name="config", description="Configuration du bot", guild_only=True)

class PayModal(discord.ui.Modal, title="Moyens de paiement"):
    txt = discord.ui.TextInput(label="Texte affiché par /paiement", style=discord.TextStyle.paragraph, max_length=2000)
    def __init__(self):
        super().__init__()
        self.txt.default = get_setting("payment_text")
    async def on_submit(self, i):
        set_setting("payment_text", self.txt.value)
        await i.response.send_message("✅ Moyens de paiement mis à jour.", ephemeral=True)

@config.command(name="paiement", description="Définir les moyens de paiement")
async def cfg_pay(i: discord.Interaction):
    if not is_admin(i.user):
        return await deny(i)
    await i.response.send_modal(PayModal())

@config.command(name="vip_role", description="Choisir le rôle VIP")
async def cfg_vip(i: discord.Interaction, role: discord.Role):
    if not is_admin(i.user):
        return await deny(i)
    set_setting("vip_role_id", str(role.id))
    await i.response.send_message(f"✅ Rôle VIP : {role.mention}", ephemeral=True)

@config.command(name="categorie", description="Catégorie où seront créés les salons")
async def cfg_cat(i: discord.Interaction, categorie: discord.CategoryChannel):
    if not is_admin(i.user):
        return await deny(i)
    set_setting("category_id", str(categorie.id))
    await i.response.send_message(f"✅ Les salons seront créés dans **{categorie.name}**.", ephemeral=True)

tree.add_command(config)

# --- /admin ---
admin = app_commands.Group(name="admin", description="Gestion des admins", guild_only=True)

@admin.command(name="add", description="(Admin) Ajouter un admin")
async def admin_add(i: discord.Interaction, membre: discord.Member):
    if not is_admin(i.user):
        return await deny(i)
    DB.execute("INSERT OR IGNORE INTO admins VALUES(?)", (membre.id,))
    DB.commit()
    await i.response.send_message(f"✅ {membre.mention} est maintenant admin du bot.")

@admin.command(name="remove", description="(Admin) Retirer un admin")
async def admin_remove(i: discord.Interaction, membre: discord.Member):
    if not is_admin(i.user):
        return await deny(i)
    DB.execute("DELETE FROM admins WHERE user_id=?", (membre.id,))
    DB.commit()
    await i.response.send_message(f"✅ {membre.mention} n'est plus admin du bot.")

@admin.command(name="list", description="Voir les admins et leurs rôles")
async def admin_list(i: discord.Interaction):
    ids = {r[0] for r in DB.execute("SELECT user_id FROM admins").fetchall()}
    if OWNER_ID:
        ids.add(OWNER_ID)
    lines = []
    for m in i.guild.members:
        if m.id in ids or (m.guild_permissions.administrator and not m.bot):
            roles = ", ".join(r.name for r in m.roles if r != i.guild.default_role) or "aucun rôle"
            lines.append(f"• {m.mention} — {roles}")
    await i.response.send_message(
        embed=discord.Embed(title="🛡️ Admins", description="\n".join(lines)[:4000] or "Aucun admin.", color=0xEF4444),
        ephemeral=True)

tree.add_command(admin)

@tree.command(name="membre", description="Voir les membres et leurs rôles")
@app_commands.guild_only()
async def membre(i: discord.Interaction):
    lines = []
    for m in i.guild.members:
        if m.bot:
            continue
        roles = ", ".join(r.name for r in m.roles if r != i.guild.default_role) or "aucun rôle"
        lines.append(f"• {m.mention} — {roles}")
    text = "\n".join(lines[:40])[:4000] or "Aucun membre."
    extra = f"\n… et {len(lines) - 40} autres" if len(lines) > 40 else ""
    await i.response.send_message(
        embed=discord.Embed(title=f"👥 Membres ({len(lines)})", description=text + extra, color=0x3B82F6),
        ephemeral=True)

if __name__ == "__main__":
    bot.run(TOKEN)
