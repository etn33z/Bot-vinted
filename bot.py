import os, json, re, time, asyncio
import aiohttp
import discord
from aiohttp import web
from discord import app_commands
from discord.ext import tasks

# ============ CONFIG ============
TOKEN = os.getenv("DISCORD_TOKEN", "COLLE_TON_TOKEN_ICI")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))        # ton ID Discord (super admin)
GUILD_ID = int(os.getenv("GUILD_ID", "0"))        # ID de ton serveur (sync instantanée)
VINTED = "https://www.vinted.fr"
POLL_SECONDS = 25
DB_FILE = "data.json"

# IDs de catégories Vinted (modifiables si Vinted les change)
CATALOGS = {"Homme": 5, "Femme": 1904, "Enfant": 1193}
ETATS = {"Neuf avec étiquette": 6, "Neuf sans étiquette": 1,
         "Très bon état": 2, "Bon état": 3, "Satisfaisant": 4}
_clothes = ["XS", "S", "M", "L", "XL", "XXL", "XXXL"]
_shoes = [str(n) for n in range(36, 47)]
SIZES = {
    "Homme": _clothes + _shoes,
    "Femme": _clothes + _shoes,
    "Enfant": ["3 mois", "6 mois", "12 mois", "2 ans", "3 ans", "4 ans", "5 ans",
               "6 ans", "8 ans", "10 ans", "12 ans", "14 ans"],
}

# ============ BASE DE DONNÉES (JSON) ============
DEFAULT = {
    "panel": {"title": "🛍️ Vinted Sniper",
              "description": "Clique sur **Rechercher** pour créer ton salon privé.\nTu reçois les articles Vinted en direct.",
              "image": "", "color": "#8b5cf6"},
    "payment": "Aucun moyen de paiement configuré pour l'instant.",
    "vip_role": 0, "category_id": 0, "max_free": 3,
    "admins": [], "vips": [], "searches": {},
}

def load():
    if os.path.exists(DB_FILE):
        with open(DB_FILE, encoding="utf-8") as f:
            d = json.load(f)
        for k, v in DEFAULT.items():
            d.setdefault(k, v)
        return d
    return json.loads(json.dumps(DEFAULT))

db = load()

def save():
    with open(DB_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=1)

# ============ PERMISSIONS ============
def is_admin(user):
    if user.id == OWNER_ID or user.id in db["admins"]:
        return True
    return isinstance(user, discord.Member) and user.guild_permissions.administrator

def is_vip(m):
    if m.id in db["vips"] or is_admin(m):
        return True
    return db["vip_role"] and any(r.id == db["vip_role"] for r in m.roles)

def admin_only():
    async def pred(i: discord.Interaction):
        if is_admin(i.user):
            return True
        await i.response.send_message("⛔ Réservé aux admins.", ephemeral=True)
        return False
    return app_commands.check(pred)

# ============ VINTED ============
class Vinted:
    def __init__(self):
        self.session = None

    async def ensure(self, force=False):
        if self.session is None or force:
            if self.session:
                await self.session.close()
            self.session = aiohttp.ClientSession(headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "fr-FR,fr;q=0.9"})
            try:  # récupère le cookie de session
                await self.session.get(VINTED + "/", timeout=aiohttp.ClientTimeout(total=15))
            except Exception:
                pass

    async def search(self, query, pmin, pmax, statuses, catalog):
        params = [("search_text", query), ("order", "newest_first"),
                  ("per_page", "30"), ("page", "1")]
        if pmin: params.append(("price_from", str(pmin)))
        if pmax: params.append(("price_to", str(pmax)))
        if catalog: params.append(("catalog_ids", str(catalog)))
        params += [("status_ids[]", str(s)) for s in statuses]
        for attempt in range(2):
            try:
                await self.ensure(force=attempt == 1)
                async with self.session.get(VINTED + "/api/v2/catalog/items", params=params,
                                            timeout=aiohttp.ClientTimeout(total=20)) as r:
                    if r.status == 200:
                        return (await r.json()).get("items", [])
            except Exception as e:
                print("Vinted erreur:", e)
        return []

vinted = Vinted()

def price_of(it):
    p = it.get("price")
    if isinstance(p, dict):
        return float(p.get("amount", 0)), p.get("currency_code", "EUR")
    try:
        return float(p or 0), it.get("currency", "EUR")
    except Exception:
        return 0.0, "EUR"

def ts_of(it):
    try:
        return int(it["photo"]["high_resolution"]["timestamp"])
    except Exception:
        return None

def size_ok(it, sizes):
    if not sizes:
        return True
    title = (it.get("size_title") or "").strip()
    parts = [p.strip().lower() for p in re.split(r"[/|\-]", title)] + [title.lower()]
    for s in sizes:
        s = s.lower()
        if any(p == s or p.startswith(s + " ") for p in parts):
            return True
    return False

def item_embed(it):
    amount, cur = price_of(it)
    e = discord.Embed(title=(it.get("title") or "Article")[:256],
                      url=it.get("url") or VINTED + it.get("path", ""), color=0x09B1BA)
    e.add_field(name="💶 Prix", value=f"{amount:g} {cur}")
    if it.get("brand_title"): e.add_field(name="🏷️ Marque", value=it["brand_title"])
    if it.get("size_title"): e.add_field(name="📏 Taille", value=it["size_title"])
    if it.get("status"): e.add_field(name="✨ État", value=str(it["status"]))
    u = it.get("user") or {}
    if u.get("login"): e.set_footer(text=f"Vendeur : {u['login']}")
    photo = (it.get("photo") or {}).get("url")
    if photo: e.set_image(url=photo)
    return e

# ============ BOT ============
intents = discord.Intents.default()
intents.members = True  # active "Server Members Intent" sur le portail développeur
bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)

@tree.error
async def on_err(i: discord.Interaction, err):
    if isinstance(err, app_commands.CheckFailure):
        return
    print("Erreur commande:", err)

def panel_embed():
    p = db["panel"]
    try:
        c = int(p["color"].lstrip("#"), 16)
    except Exception:
        c = 0x8B5CF6
    e = discord.Embed(title=p["title"], description=p["description"], color=c)
    if p["image"]:
        e.set_image(url=p["image"])
    return e

def money(v):
    v = (v or "").strip().replace(",", ".")
    try:
        return float(v) if v else None
    except ValueError:
        return None

# ---------- Panel ----------
class PanelEditModal(discord.ui.Modal, title="Modifier le panel"):
    def __init__(self):
        super().__init__()
        p = db["panel"]
        self.t = discord.ui.TextInput(label="Titre", default=p["title"], max_length=200)
        self.d = discord.ui.TextInput(label="Description", style=discord.TextStyle.paragraph,
                                      default=p["description"], max_length=2000)
        self.img = discord.ui.TextInput(label="Image (lien)", default=p["image"], required=False)
        self.c = discord.ui.TextInput(label="Couleur (ex: #8b5cf6)", default=p["color"], max_length=7)
        for x in (self.t, self.d, self.img, self.c):
            self.add_item(x)

    async def on_submit(self, i: discord.Interaction):
        db["panel"] = {"title": self.t.value, "description": self.d.value,
                       "image": self.img.value.strip(), "color": self.c.value.strip()}
        save()
        await i.response.edit_message(embed=panel_embed())

class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Rechercher", emoji="🔍", style=discord.ButtonStyle.primary, custom_id="vs:search")
    async def search(self, i: discord.Interaction, b):
        n = sum(1 for s in db["searches"].values() if s["user"] == i.user.id)
        if not is_vip(i.user) and n >= db["max_free"]:
            return await i.response.send_message(
                f"❌ Tu as déjà {db['max_free']} salons. Passe **VIP** pour en avoir plus (/paiement).", ephemeral=True)
        await i.response.send_message("Choisis ta catégorie, tes tailles et états :",
                                      view=SearchView(), ephemeral=True)

    @discord.ui.button(label="VIP / Paiement", emoji="💎", style=discord.ButtonStyle.secondary, custom_id="vs:pay")
    async def pay(self, i: discord.Interaction, b):
        await i.response.send_message(embed=pay_embed(), ephemeral=True)

    @discord.ui.button(label="Modifier", emoji="⚙️", style=discord.ButtonStyle.secondary, custom_id="vs:edit")
    async def edit(self, i: discord.Interaction, b):
        if not is_admin(i.user):
            return await i.response.send_message("⛔ Réservé aux admins.", ephemeral=True)
        await i.response.send_modal(PanelEditModal())

# ---------- Recherche ----------
class SearchModal(discord.ui.Modal, title="Ta recherche Vinted"):
    def __init__(self, cat, sizes, etats):
        super().__init__()
        self.cat, self.sizes, self.etats = cat, sizes, etats
        self.q = discord.ui.TextInput(label="Marque / mots-clés", placeholder="nike running", max_length=100)
        self.pmin = discord.ui.TextInput(label="Prix min (€)", required=False, max_length=7)
        self.pmax = discord.ui.TextInput(label="Prix max (€)", required=False, max_length=7)
        for x in (self.q, self.pmin, self.pmax):
            self.add_item(x)

    async def on_submit(self, i: discord.Interaction):
        await i.response.defer(ephemeral=True)
        guild, m = i.guild, i.user
        n = sum(1 for s in db["searches"].values() if s["user"] == m.id)
        if not is_vip(m) and n >= db["max_free"]:
            return await i.followup.send("❌ Limite de salons atteinte. Passe VIP.", ephemeral=True)
        ow = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
              guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                    embed_links=True, manage_channels=True),
              m: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False)}
        for aid in set(db["admins"] + [OWNER_ID]):
            am = guild.get_member(aid)
            if am:
                ow[am] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
        cat = guild.get_channel(db["category_id"]) if db["category_id"] else None
        name = re.sub(r"[^a-z0-9-]", "", f"{m.name}-{self.q.value}".lower().replace(" ", "-"))[:90] or "recherche"
        ch = await guild.create_text_channel(name, category=cat, overwrites=ow)
        db["searches"][str(ch.id)] = {
            "user": m.id, "query": self.q.value.strip(), "cat": self.cat, "sizes": self.sizes,
            "etats": self.etats, "pmin": money(self.pmin.value), "pmax": money(self.pmax.value),
            "seen": [], "init": False}
        save()
        e = discord.Embed(title="🔎 Recherche active", color=0x57F287)
        e.add_field(name="Mots-clés", value=self.q.value)
        e.add_field(name="Catégorie", value=self.cat)
        e.add_field(name="Tailles", value=", ".join(self.sizes) or "Toutes")
        e.add_field(name="États", value=", ".join(k for k, v in ETATS.items() if v in self.etats) or "Tous")
        e.add_field(name="Prix", value=f"{self.pmin.value or 0} → {self.pmax.value or '∞'} €")
        await ch.send(content=m.mention, embed=e, view=DeleteView())
        await i.followup.send(f"✅ Salon créé : {ch.mention}", ephemeral=True)

class SearchView(discord.ui.View):
    def __init__(self, cat=None, sizes=None, etats=None):
        super().__init__(timeout=600)
        self.cat, self.sizes, self.etats = cat, sizes or [], etats or []

        s1 = discord.ui.Select(placeholder="Catégorie", options=[
            discord.SelectOption(label=c, default=c == cat) for c in SIZES])
        async def c1(i):
            await i.response.edit_message(view=SearchView(s1.values[0], [], self.etats))
        s1.callback = c1
        self.add_item(s1)

        if cat:
            s2 = discord.ui.Select(placeholder="Tailles", min_values=0, max_values=len(SIZES[cat]),
                                   options=[discord.SelectOption(label=x, default=x in self.sizes) for x in SIZES[cat]])
            async def c2(i):
                self.sizes = list(s2.values); await i.response.defer()
            s2.callback = c2
            self.add_item(s2)

        s3 = discord.ui.Select(placeholder="États", min_values=0, max_values=len(ETATS),
                               options=[discord.SelectOption(label=k, value=str(v), default=v in self.etats)
                                        for k, v in ETATS.items()])
        async def c3(i):
            self.etats = [int(x) for x in s3.values]; await i.response.defer()
        s3.callback = c3
        self.add_item(s3)

    @discord.ui.button(label="Continuer", emoji="➡️", style=discord.ButtonStyle.success, row=4)
    async def go(self, i: discord.Interaction, b):
        if not self.cat:
            return await i.response.send_message("Choisis d'abord une catégorie.", ephemeral=True)
        await i.response.send_modal(SearchModal(self.cat, self.sizes, self.etats))

class DeleteView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Supprimer cette recherche", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="vs:del")
    async def delete(self, i: discord.Interaction, b):
        s = db["searches"].get(str(i.channel.id))
        if s and (s["user"] == i.user.id or is_admin(i.user)):
            db["searches"].pop(str(i.channel.id), None); save()
            await i.response.send_message("Suppression…")
            await i.channel.delete()
        else:
            await i.response.send_message("⛔ Pas autorisé.", ephemeral=True)

# ---------- Commandes ----------
def pay_embed():
    return discord.Embed(title="💳 Moyens de paiement VIP", description=db["payment"], color=0xF1C40F)

@tree.command(name="panel", description="Affiche le panel Vinted (admin)")
@admin_only()
async def panel(i: discord.Interaction):
    await i.response.send_message("Panel envoyé ✅", ephemeral=True)
    await i.channel.send(embed=panel_embed(), view=PanelView())

class PayModal(discord.ui.Modal, title="Moyens de paiement"):
    def __init__(self):
        super().__init__()
        self.t = discord.ui.TextInput(label="Texte affiché", style=discord.TextStyle.paragraph,
                                      default=db["payment"], max_length=1800)
        self.add_item(self.t)
    async def on_submit(self, i):
        db["payment"] = self.t.value; save()
        await i.response.send_message("✅ Moyens de paiement mis à jour.", ephemeral=True)

@tree.command(name="paiement", description="Voir les moyens de paiement pour passer VIP")
async def paiement(i: discord.Interaction):
    await i.response.send_message(embed=pay_embed(), ephemeral=True)

@tree.command(name="config_paiement", description="Configurer les moyens de paiement (admin)")
@admin_only()
async def config_paiement(i: discord.Interaction):
    await i.response.send_modal(PayModal())

@tree.command(name="config_vip", description="Choisir le rôle VIP (admin)")
@admin_only()
async def config_vip(i: discord.Interaction, role: discord.Role):
    db["vip_role"] = role.id; save()
    await i.response.send_message(f"✅ Rôle VIP : {role.mention}", ephemeral=True)

@tree.command(name="config_categorie", description="Catégorie où créer les salons (admin)")
@admin_only()
async def config_categorie(i: discord.Interaction, categorie: discord.CategoryChannel):
    db["category_id"] = categorie.id; save()
    await i.response.send_message(f"✅ Catégorie : {categorie.name}", ephemeral=True)

@tree.command(name="vip", description="Donner ou retirer le VIP (admin)")
@app_commands.choices(action=[app_commands.Choice(name="donner", value="donner"),
                              app_commands.Choice(name="retirer", value="retirer")])
@admin_only()
async def vip(i: discord.Interaction, membre: discord.Member, action: str = "donner"):
    role = i.guild.get_role(db["vip_role"]) if db["vip_role"] else None
    if action == "donner":
        if membre.id not in db["vips"]: db["vips"].append(membre.id)
        if role: await membre.add_roles(role)
        msg = f"💎 {membre.mention} est maintenant VIP."
    else:
        if membre.id in db["vips"]: db["vips"].remove(membre.id)
        if role: await membre.remove_roles(role)
        msg = f"{membre.mention} n'est plus VIP."
    save()
    await i.response.send_message(msg + ("" if role else "\n⚠️ Configure le rôle avec /config_vip."), ephemeral=True)

def roles_of(m):
    r = [x.mention for x in m.roles if x != m.guild.default_role]
    return " ".join(r) or "aucun rôle"

@tree.command(name="admin", description="Voir / ajouter / retirer les admins du bot")
@app_commands.choices(action=[app_commands.Choice(name="voir", value="voir"),
                              app_commands.Choice(name="ajouter", value="ajouter"),
                              app_commands.Choice(name="retirer", value="retirer")])
async def admin(i: discord.Interaction, action: str = "voir", membre: discord.Member = None):
    if action != "voir":
        if not is_admin(i.user):
            return await i.response.send_message("⛔ Réservé aux admins.", ephemeral=True)
        if not membre:
            return await i.response.send_message("Indique un membre.", ephemeral=True)
        if action == "ajouter" and membre.id not in db["admins"]:
            db["admins"].append(membre.id)
        if action == "retirer" and membre.id in db["admins"]:
            db["admins"].remove(membre.id)
        save()
        return await i.response.send_message(f"✅ {action} : {membre.mention}", ephemeral=True)
    ids = set(db["admins"] + [OWNER_ID]) | {m.id for m in i.guild.members if m.guild_permissions.administrator and not m.bot}
    lines = [f"{m.mention} — {roles_of(m)}" for x in ids if (m := i.guild.get_member(x))]
    await i.response.send_message(embed=discord.Embed(title="👑 Admins", description="\n".join(lines)[:4000] or "Aucun", color=0xE74C3C),
                                  ephemeral=True)

@tree.command(name="membre", description="Voir les membres et leurs rôles")
async def membre(i: discord.Interaction):
    ms = [m for m in i.guild.members if not m.bot]
    lines, total = [], 0
    for m in ms:
        l = f"{m.mention} — {roles_of(m)}"
        if total + len(l) > 3800:
            lines.append(f"… et {len(ms) - len(lines)} autres"); break
        lines.append(l); total += len(l)
    await i.response.send_message(embed=discord.Embed(title=f"👥 Membres ({len(ms)})", description="\n".join(lines), color=0x3498DB),
                                  ephemeral=True)

# ---------- Boucle de sniping ----------
async def process(cid, s, items):
    ch = bot.get_channel(int(cid))
    if ch is None:
        db["searches"].pop(cid, None); return
    seen = set(s["seen"])
    new = [it for it in items if it["id"] not in seen]
    s["seen"] = (s["seen"] + [it["id"] for it in new])[-500:]
    if not s["init"]:  # premier passage : articles des 30 dernières minutes
        s["init"] = True
        new = [it for it in new if (ts_of(it) or 0) >= time.time() - 1800]
    new = [it for it in new if size_ok(it, s["sizes"])]
    for it in sorted(new, key=lambda x: ts_of(x) or 0)[:15]:
        try:
            await ch.send(embed=item_embed(it))
        except Exception as e:
            print("Envoi erreur:", e)
        await asyncio.sleep(0.6)

@tasks.loop(seconds=POLL_SECONDS)
async def poll():
    groups = {}
    for cid, s in list(db["searches"].items()):
        key = (s["query"], s["pmin"], s["pmax"], tuple(s["etats"]), s["cat"])
        groups.setdefault(key, []).append((cid, s))
    for (q, pmin, pmax, etats, cat), lst in groups.items():
        items = await vinted.search(q, pmin, pmax, etats, CATALOGS.get(cat))
        for cid, s in lst:
            await process(cid, s, items)
        await asyncio.sleep(2)
    save()

# ---------- Site web + keepalive ----------
SITE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "site")
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")   # ex: https://mon-bot.onrender.com
PEER_URLS = [u.strip().rstrip("/") for u in os.getenv("PEER_URLS", "").split(",") if u.strip()]

async def start_web():
    cors = {"Access-Control-Allow-Origin": "*"}

    async def health(_):
        return web.Response(text="ok", headers=cors)

    async def stats(_):
        ready = bot.is_ready()
        return web.json_response({
            "online": ready,
            "latency": round(bot.latency * 1000) if ready else None,
            "searches": len(db["searches"]),
            "vips": len(db["vips"]),
            "servers": len(bot.guilds),
            "invite": os.getenv("INVITE_URL", ""),
            "discord": os.getenv("DISCORD_URL", ""),
        }, headers=cors)

    async def home(_):
        return web.FileResponse(os.path.join(SITE_DIR, "index.html"))

    app = web.Application()
    app.router.add_get("/", home)
    app.router.add_get("/health", health)
    app.router.add_get("/api/stats", stats)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080"))).start()

@tasks.loop(minutes=5)
async def keepalive():
    """Ping le bot lui-même (et d'éventuels autres services) toutes les 5 min."""
    targets = ([PUBLIC_URL] if PUBLIC_URL else []) + PEER_URLS
    async with aiohttp.ClientSession() as s:
        for t in targets:
            try:
                await s.get(t + "/health", timeout=aiohttp.ClientTimeout(total=20))
            except Exception as e:
                print("Keepalive erreur:", t, e)

@bot.event
async def setup_hook():
    await start_web()
    keepalive.start()
    bot.add_view(PanelView())
    bot.add_view(DeleteView())
    if GUILD_ID:
        g = discord.Object(id=GUILD_ID)
        tree.copy_global_to(guild=g)
        await tree.sync(guild=g)
    else:
        await tree.sync()
    poll.start()

@bot.event
async def on_ready():
    print("Connecté :", bot.user)

bot.run(TOKEN)
