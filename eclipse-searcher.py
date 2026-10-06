#!/usr/bin/env python3
import os, sqlite3, re, asyncio
from dotenv import load_dotenv
import discord
from discord import app_commands
from discord.ext import commands
import os, glob

print("CWD :", os.getcwd())
print("Fichiers :", os.listdir("."))
print("DB_PATH :", os.getenv("DB_PATH", "index.db"))
print("Existe ? :", os.path.exists(os.getenv("DB_PATH", "index.db")))

load_dotenv()
TOKEN    = os.getenv("DISCORD_TOKEN")
DB_PATH  = os.getenv("DB_PATH", "index.db")
MAX_ROWS = 25          # résultats affichés
PAGE_LEN = 1900        # limite Discord

# ─────────────────────────────────────────────────────────────
# Connexion SQLite (read-only, thread-safe)
# ─────────────────────────────────────────────────────────────
def connect_db():
    # mode read-only via URI pour ne pas modifier la base
    uri = f"file:{DB_PATH}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

db = connect_db()

# ─────────────────────────────────────────────────────────────
# Détection du type de recherche
# ─────────────────────────────────────────────────────────────
IP_RE  = re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$")
TEL_RE = re.compile(r"^\+?\d[\d\s\.\-]{5,}$")
CP_RE  = re.compile(r"^\d{5}$")
MAIL_RE= re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

def classify(q: str):
    """Retourne (colonne, valeur) si la requête cible un champ précis."""
    q = q.strip()
    if MAIL_RE.match(q): return "email", q.lower()
    if CP_RE.match(q):   return "code_postal", q
    if TEL_RE.match(q):  return "telephone", re.sub(r"[\s\.\-]", "", q)
    if IP_RE.match(q):   return None, q   # IP = on ignore (pas dans ta table)
    return None, q

# ─────────────────────────────────────────────────────────────
# Recherche
# ─────────────────────────────────────────────────────────────
def search(query: str, limit: int = MAX_ROWS):
    col, val = classify(query)
    cur = db.cursor()

    # 1) Recherche exacte sur champ ciblé
    if col:
        cur.execute(f"""
            SELECT * FROM personnes
            WHERE {col} = ?
            LIMIT ?
        """, (val, limit))
        rows = cur.fetchall()
        if rows: return rows

    # 2) Recherche FTS5 (pertinente pour nom/prénom/ville/adresse)
    #    On échappe les guillemets pour éviter les erreurs de syntaxe FTS
    safe = query.replace('"', '""')
    # Ajoute * pour recherche par préfixe (utile pour "dup" → "dupont")
    fts_query = " OR ".join(f'"{w}"*' for w in safe.split() if w)

    try:
        cur.execute("""
            SELECT p.* FROM personnes_fts f
            JOIN personnes p ON p.id = f.rowid
            WHERE personnes_fts MATCH ?
            ORDER BY rank
            LIMIT ?
        """, (fts_query, limit))
        rows = cur.fetchall()
        if rows: return rows
    except sqlite3.OperationalError:
        pass

    # 3) Fallback LIKE (si FTS ne trouve rien)
    like = f"%{query}%"
    cur.execute("""
        SELECT * FROM personnes
        WHERE nom LIKE ? OR prenom LIKE ? OR email LIKE ?
           OR ville LIKE ? OR adresse LIKE ? OR telephone LIKE ?
        LIMIT ?
    """, (like, like, like, like, like, like, limit))
    return cur.fetchall()

# ─────────────────────────────────────────────────────────────
# Formatage d'un enregistrement
# ─────────────────────────────────────────────────────────────
def fmt_row(r):
    parts = []
    ident = f"{r['nom'] or ''} {r['prenom'] or ''}".strip()
    if ident: parts.append(f"👤 **{ident}**")
    if r["date_naissance"]: parts.append(f"🎂 {r['date_naissance']}")
    if r["email"]:          parts.append(f"📧 `{r['email']}`")
    if r["telephone"]:      parts.append(f"📞 `{r['telephone']}`")
    addr = " ".join(p for p in [r["adresse"], r["code_postal"], r["ville"]] if p)
    if addr: parts.append(f"🏠 {addr}")
    if r["extra"]:
        try:
            import json
            ex = json.loads(r["extra"])
            if ex:
                kv = " | ".join(f"{k}: {v}" for k, v in list(ex.items())[:4])
                parts.append(f"ℹ️ {kv}")
        except: pass
    parts.append(f"📁 `{r['source']}`  — id `{r['id']}`")
    return "\n".join(parts)

# ─────────────────────────────────────────────────────────────
# Bot Discord
# ─────────────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_cli_prefix="!", intents=intents)

@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"✅ Connecté : {bot.user}")
    print(f"   Base : {DB_PATH}")

@bot.tree.command(name="search", description="Rechercher une personne dans la base indexée")
@app_commands.describe(query="Nom, email, téléphone, ville, code postal…")
async def slash_search(interaction: discord.Interaction, query: str):
    await interaction.response.defer(thinking=True)

    try:
        rows = await asyncio.to_thread(search, query, MAX_ROWS)
    except Exception as e:
        return await interaction.followup.send(f"❌ Erreur : `{e}`")

    if not rows:
        return await interaction.followup.send(f"🔍 Aucun résultat pour `{query}`.")

    header = f"🔍 **{len(rows)}** résultat(s) pour `{query}` :\n"
    messages = [header]
    buf = header
    for r in rows:
        block = fmt_row(r) + "\n\n"
        if len(buf) + len(block) > PAGE_LEN:
            messages.append(buf)
            buf = ""
        buf += block
    if buf: messages.append(buf)

    for i, m in enumerate(messages):
        if i == 0:
            await interaction.followup.send(m[:2000])
        else:
            await interaction.channel.send(m[:2000])

@bot.tree.command(name="stats", description="Statistiques de la base")
async def slash_stats(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    def q():
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM personnes")
        total = c.fetchone()[0]
        c.execute("SELECT source, COUNT(*) FROM personnes GROUP BY source ORDER BY 2 DESC LIMIT 10")
        top = c.fetchall()
        return total, top
    total, top = await asyncio.to_thread(q)
    lines = [f"📊 **{total:,}** enregistrements\n", "**Top sources :**"]
    for s, n in top:
        lines.append(f"• `{s}` — {n:,}")
    await interaction.followup.send("\n".join(lines))

@bot.tree.command(name="fields", description="Chercher par champ précis")
@app_commands.describe(champ="Champ à cibler", valeur="Valeur exacte")
@app_commands.choices(champ=[
    app_commands.Choice(name="email",     value="email"),
    app_commands.Choice(name="téléphone", value="telephone"),
    app_commands.Choice(name="code postal", value="code_postal"),
    app_commands.Choice(name="nom",       value="nom"),
    app_commands.Choice(name="prénom",    value="prenom"),
    app_commands.Choice(name="ville",     value="ville"),
])
async def slash_fields(interaction: discord.Interaction, champ: str, valeur: str):
    await interaction.response.defer(thinking=True)
    def q():
        c = db.cursor()
        c.execute(f"SELECT * FROM personnes WHERE {champ} = ? LIMIT {MAX_ROWS}", (valeur,))
        return c.fetchall()
    rows = await asyncio.to_thread(q)
    if not rows:
        return await interaction.followup.send(f"🔍 Rien pour `{champ}` = `{valeur}`.")
    out = "\n\n".join(fmt_row(r) for r in rows)
    await interaction.followup.send(out[:2000])

bot.run(TOKEN)