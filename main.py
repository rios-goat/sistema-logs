import os, json, hashlib, logging, sqlite3, asyncio, urllib.request
from pathlib import Path
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import discord
from discord import app_commands
from discord.ext import commands, tasks

TOKEN=os.getenv("DISCORD_TOKEN")
DB_PATH=os.getenv("DB_PATH","data/logs.db")
REVIEW_ID=int(os.getenv("LOGS_REVIEW_CHANNEL_ID","0") or 0)
AUDIT_ID=int(os.getenv("LOGS_AUDIT_CHANNEL_ID","0") or 0)
REGISTRATION_CHANNEL_ID=1566053094029135923
GUILD_ID=int(os.getenv("GUILD_ID","1554264275684565103") or 0)
LOGS_STAFF_ROLE_ID=1569043605228748940
LOGS_STAFF_USER_ID=1340377944215785502
Path(DB_PATH).parent.mkdir(parents=True,exist_ok=True)
logging.basicConfig(level=logging.INFO,format="%(asctime)s | %(levelname)s | %(message)s")
log=logging.getLogger("SistemaLOGS")
def now(): return datetime.now(timezone.utc).isoformat(timespec="seconds")
def db():
    c=sqlite3.connect(DB_PATH,timeout=20); c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON"); c.execute("PRAGMA journal_mode=WAL"); return c
def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS weekly_rankings_sent(week_start TEXT PRIMARY KEY,sent_at TEXT NOT NULL,message_id INTEGER);
        CREATE TABLE IF NOT EXISTS wallets(user_id INTEGER PRIMARY KEY,balance INTEGER NOT NULL CHECK(balance>=0),updated TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS registrations(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,roblox TEXT NOT NULL,account TEXT NOT NULL,views INTEGER NOT NULL,likes INTEGER NOT NULL,followers INTEGER NOT NULL,logs INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'PENDENTE',proof_url TEXT,proof_hash TEXT,proof_type TEXT,flags TEXT NOT NULL DEFAULT '[]',reviewer INTEGER,reason TEXT,created TEXT NOT NULL,reviewed TEXT);
        CREATE TABLE IF NOT EXISTS movements(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,amount INTEGER NOT NULL,balance_after INTEGER NOT NULL,kind TEXT NOT NULL,reason TEXT NOT NULL,actor INTEGER NOT NULL,registration_id INTEGER,created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS proof_hashes(hash TEXT PRIMARY KEY,registration_id INTEGER NOT NULL,user_id INTEGER NOT NULL,created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS member_responses(id INTEGER PRIMARY KEY AUTOINCREMENT,registration_id INTEGER NOT NULL,user_id INTEGER NOT NULL,response TEXT NOT NULL,created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS live_registrations(
            id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,roblox TEXT NOT NULL,discord_nick TEXT NOT NULL,comex_role TEXT NOT NULL,
            views INTEGER NOT NULL,likes INTEGER NOT NULL,logs INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'PENDENTE',
            proof_url TEXT NOT NULL,proof_hash TEXT,proof_type TEXT,flags TEXT NOT NULL DEFAULT '[]',
            reviewer INTEGER,reason TEXT,created TEXT NOT NULL,reviewed TEXT
        );
        CREATE TABLE IF NOT EXISTS live_proof_hashes(hash TEXT PRIMARY KEY,live_id INTEGER NOT NULL,user_id INTEGER NOT NULL,created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS registration_announcements(kind TEXT NOT NULL,registration_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,message_id INTEGER NOT NULL,PRIMARY KEY(kind,registration_id));
        CREATE TABLE IF NOT EXISTS log_transfers(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER NOT NULL, receiver_id INTEGER NOT NULL,
            amount INTEGER NOT NULL, reason TEXT NOT NULL,
            sender_accepted INTEGER NOT NULL DEFAULT 0,
            receiver_accepted INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'PENDENTE',
            reviewer_id INTEGER, created TEXT NOT NULL, reviewed TEXT
        );
        CREATE INDEX IF NOT EXISTS live_created ON live_registrations(created,status);

        CREATE INDEX IF NOT EXISTS reg_user ON registrations(user_id,id);
        CREATE INDEX IF NOT EXISTS mov_user ON movements(user_id,id);
        """)
        ranking_cols={row[1] for row in c.execute("PRAGMA table_info(weekly_rankings_sent)")}
        if "message_id" not in ranking_cols: c.execute("ALTER TABLE weekly_rankings_sent ADD COLUMN message_id INTEGER")
        cols={row[1] for row in c.execute("PRAGMA table_info(registrations)")}
        if "guild_id" not in cols:
            c.execute("ALTER TABLE registrations ADD COLUMN guild_id INTEGER NOT NULL DEFAULT 0")
            # O cadastro #20 do proprietário foi identificado como o registro oficial de 69 curtidas.
            c.execute("UPDATE registrations SET guild_id=? WHERE id=20 AND user_id=?",(1554264275684565103,1340377944215785502))
        if "proof_type" not in cols: c.execute("ALTER TABLE registrations ADD COLUMN proof_type TEXT")
        if "proof_urls" not in cols: c.execute("ALTER TABLE registrations ADD COLUMN proof_urls TEXT NOT NULL DEFAULT '[]'")
        if "proof_types" not in cols: c.execute("ALTER TABLE registrations ADD COLUMN proof_types TEXT NOT NULL DEFAULT '[]'")
        live_cols={row[1] for row in c.execute("PRAGMA table_info(live_registrations)")}
        if "proof_urls" not in live_cols: c.execute("ALTER TABLE live_registrations ADD COLUMN proof_urls TEXT NOT NULL DEFAULT '[]'")
        if "proof_types" not in live_cols: c.execute("ALTER TABLE live_registrations ADD COLUMN proof_types TEXT NOT NULL DEFAULT '[]'")
        defaults={"views_unit":20,"views_logs":1,"likes_unit":5,"likes_logs":1,"followers_unit":100,"followers_logs":1,"live_views_unit":20,"live_views_logs":1,"live_likes_unit":100,"live_likes_logs":20}
        for k,v in defaults.items(): c.execute("INSERT OR IGNORE INTO settings VALUES(?,?)",(k,v))
        # Migração única: atualiza instalações existentes para 5 curtidas = 1 LOG.
        if not c.execute("SELECT 1 FROM settings WHERE k='likes_rule_v2'").fetchone():
            c.execute("INSERT INTO settings(k,v) VALUES('likes_unit',5) ON CONFLICT(k) DO UPDATE SET v=5")
            c.execute("INSERT INTO settings(k,v) VALUES('likes_logs',1) ON CONFLICT(k) DO UPDATE SET v=1")
            c.execute("INSERT INTO settings(k,v) VALUES('likes_rule_v2',1)")
def rules():
    with db() as c: return {r["k"]:r["v"] for r in c.execute("SELECT * FROM settings")}
def calculate(v,l,f):
    r=rules(); return l*r["likes_logs"]//r["likes_unit"]
def calculate_live(views):
    r=rules()
    return views//r["live_views_unit"]*r["live_views_logs"]
def live_registration(rid):
    with db() as c: return c.execute("SELECT * FROM live_registrations WHERE id=?",(rid,)).fetchone()
def approve_live(rid,actor,reason):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        r=c.execute("SELECT * FROM live_registrations WHERE id=?",(rid,)).fetchone()
        if not r: return False,"Cadastro LIVE não encontrado.",None,None
        if r["status"]!="PENDENTE": return False,"Esse cadastro LIVE já foi analisado.",None,None
        b=movement(c,r["user_id"],r["logs"],"LIVE_APROVADA",f"Cadastro LIVE #{rid} aprovado: {reason}",actor,rid)
        c.execute("UPDATE live_registrations SET status='APROVADO',reviewer=?,reason=?,reviewed=? WHERE id=?",(actor,reason,now(),rid))
    return True,f"Cadastro LIVE #{rid} aprovado: {r['logs']} LOGS creditados. Saldo: {b}.",r["user_id"],r["logs"]
def reject_live(rid,actor,reason):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        r=c.execute("SELECT * FROM live_registrations WHERE id=?",(rid,)).fetchone()
        if not r: return False,"Cadastro LIVE não encontrado.",None,None
        if r["status"]!="PENDENTE": return False,"Esse cadastro LIVE já foi analisado.",None,None
        c.execute("UPDATE live_registrations SET status='REPROVADO',reviewer=?,reason=?,reviewed=? WHERE id=?",(actor,reason,now(),rid))
    return True,f"Cadastro LIVE #{rid} reprovado.",r["user_id"],0
async def post_live_review(rid):
    r=live_registration(rid)
    if not r or not REVIEW_ID: return
    ch=bot.get_channel(REVIEW_ID)
    if not ch:
        try: ch=await bot.fetch_channel(REVIEW_ID)
        except Exception: log.exception("Canal de análise LIVE indisponível"); return
    flags=json.loads(r["flags"])
    try: urls=json.loads(r["proof_urls"] or "[]")
    except Exception: urls=[]
    if not urls and r["proof_url"]: urls=[r["proof_url"]]
    types=json.loads(r["proof_types"] or "[]") if r["proof_types"] else []
    image_urls=[u for idx,u in enumerate(urls) if (types[idx] if idx<len(types) else "").startswith("image/") or u.split("?",1)[0].lower().endswith((".png",".jpg",".jpeg",".gif",".webp"))]
    bot_view=LiveReviewView(rid,r["user_id"],r["roblox"],r["discord_nick"],r["comex_role"],r["views"],r["logs"],flags,r["proof_url"],bool(image_urls),image_urls)
    await ch.send(view=bot_view)

def balance(uid):
    with db() as c:
        r=c.execute("SELECT balance FROM wallets WHERE user_id=?",(uid,)).fetchone()
        return r["balance"] if r else 0
def movement(c,uid,amount,kind,reason,actor,rid=None):
    r=c.execute("SELECT balance FROM wallets WHERE user_id=?",(uid,)).fetchone()
    before=r["balance"] if r else 0; after=before+amount
    if after<0: raise ValueError("Saldo insuficiente.")
    c.execute("INSERT INTO wallets VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET balance=excluded.balance,updated=excluded.updated",(uid,after,now()))
    c.execute("INSERT INTO movements(user_id,amount,balance_after,kind,reason,actor,registration_id,created) VALUES(?,?,?,?,?,?,?,?)",(uid,amount,after,kind,reason,actor,rid,now()))
    return after
def admin():
    async def check(i):
        if not i.guild or (i.user.id != LOGS_STAFF_USER_ID and not i.user.guild_permissions.administrator):
            raise app_commands.CheckFailure("Comando exclusivo para administradores ou para o proprietário autorizado do bot.")
        return True
    return app_commands.check(check)
def logs_staff_member(member):
    if not member: return False
    if member.id==LOGS_STAFF_USER_ID: return True
    if getattr(member,"guild_permissions",None) and member.guild_permissions.administrator: return True
    return any(role.id==LOGS_STAFF_ROLE_ID for role in getattr(member,"roles",[]))
def logs_staff():
    async def check(i):
        if not i.guild or not logs_staff_member(i.user):
            raise app_commands.CheckFailure("Apenas administradores, o cargo autorizado ou o usuário autorizado podem usar esta função.")
        return True
    return app_commands.check(check)
def registration(rid):
    with db() as c: return c.execute("SELECT * FROM registrations WHERE id=?",(rid,)).fetchone()
def approve(rid,actor,reason):
    with db() as c:
        c.execute("BEGIN IMMEDIATE"); r=c.execute("SELECT * FROM registrations WHERE id=?",(rid,)).fetchone()
        if not r: return False,"Cadastro não encontrado.",None,None
        if r["status"]!="PENDENTE": return False,"Esse cadastro já foi analisado.",None,None
        b=movement(c,r["user_id"],r["logs"],"CADASTRO_APROVADO",f"Cadastro #{rid} aprovado: {reason}",actor,rid)
        c.execute("UPDATE registrations SET status='APROVADO',reviewer=?,reason=?,reviewed=? WHERE id=?",(actor,reason,now(),rid))
    return True,f"Cadastro #{rid} aprovado: {r['logs']} LOGS creditados. Saldo: {b}.",r["user_id"],r["logs"]
def reject(rid,actor,reason):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        r=c.execute("SELECT * FROM registrations WHERE id=?",(rid,)).fetchone()
        if not r: return False,"Cadastro não encontrado.",None,None
        if r["status"]!="PENDENTE": return False,"Esse cadastro já foi analisado.",None,None
        c.execute("UPDATE registrations SET status='REPROVADO',reviewer=?,reason=?,reviewed=? WHERE id=?",(actor,reason,now(),rid))
    return True,f"Cadastro #{rid} reprovado.",r["user_id"],0

async def audit(guild,message):
    if not AUDIT_ID: return
    try:
        channel=(guild.get_channel(AUDIT_ID) if guild else None) or await bot.fetch_channel(AUDIT_ID)
        await channel.send(view=SimpleNoticeView(f"## 📋 Sistema de LOGS • Auditoria\n{message}\n\n-# Registro automático • {datetime.now(timezone.utc).strftime('%d/%m/%Y %H:%M UTC')}"))
    except Exception:
        log.exception("Falha ao registrar auditoria.")

def registration_embed(kind,rid,status="PENDENTE",reason=None,reviewer=None):
    with db() as c:
        if kind=="live":
            r=c.execute("SELECT * FROM live_registrations WHERE id=?",(rid,)).fetchone()
            if not r: return None
            title=f"🔴 REGISTRO DE LIVE • #{rid}"
            details=f"**Membro:** <@{r['user_id']}>\n**Nick Roblox:** {r['roblox']}\n**Nick Discord:** {r['discord_nick']}\n**Cargo COMEX:** {r['comex_role']}\n\n👁️ **Visualizações:** {r['views']:,}\n💰 **LOGS preliminares:** {r['logs']:,}"
        else:
            r=c.execute("SELECT * FROM registrations WHERE id=?",(rid,)).fetchone()
            if not r: return None
            title=f"📥 REGISTRO DE VÍDEO • #{rid}"
            details=f"**Membro:** <@{r['user_id']}>\n**Nick Roblox:** {r['roblox']}\n**Conta social:** {r['account']}\n\n👁️ **Visualizações:** {r['views']:,}\n❤️ **Curtidas:** {r['likes']:,}\n👥 **Seguidores:** {r['followers']:,}\n💰 **LOGS preliminares:** {r['logs']:,}"
    label={"PENDENTE":"🟡 PENDENTE DE ANÁLISE","APROVADO":"✅ APROVADO","REPROVADO":"❌ REPROVADO"}.get(status,status)
    details+=f"\n\n**Status:** {label}"
    if reason: details+=f"\n**Observação:** {reason[:900]}"
    if reviewer: details+=f"\n**Analisado por:** <@{reviewer}>"
    accent=0xF1C40F if status=="PENDENTE" else (0x2ECC71 if status=="APROVADO" else 0xE74C3C)
    return panel_view(title,details,accent)
async def post_registration_notice(guild,kind,rid):
    try:
        channel=(guild.get_channel(REGISTRATION_CHANNEL_ID) if guild else None) or await bot.fetch_channel(REGISTRATION_CHANNEL_ID)
        message=await channel.send(view=registration_embed(kind,rid))
        with db() as c:
            c.execute("INSERT OR REPLACE INTO registration_announcements(kind,registration_id,channel_id,message_id) VALUES(?,?,?,?)",(kind,rid,channel.id,message.id))
    except Exception:
        log.exception("Falha ao publicar aviso de novo cadastro no canal de registros.")

async def update_registration_notice(kind,rid,status,reason,reviewer):
    try:
        with db() as c:
            saved=c.execute("SELECT channel_id,message_id FROM registration_announcements WHERE kind=? AND registration_id=?",(kind,rid)).fetchone()
        if not saved: return
        channel=bot.get_channel(saved["channel_id"]) or await bot.fetch_channel(saved["channel_id"])
        message=await channel.fetch_message(saved["message_id"])
        await message.edit(content=None,embed=None,view=registration_embed(kind,rid,status,reason,reviewer))
    except discord.NotFound:
        log.warning("Aviso público do cadastro %s #%s não foi encontrado.",kind,rid)
    except Exception:
        log.exception("Falha ao atualizar status público do cadastro %s #%s.",kind,rid)

async def notify_member(bot,rid,approved,reason,logs):
    r=registration(rid)
    if not r: return
    try:
        user=bot.get_user(r["user_id"]) or await bot.fetch_user(r["user_id"])
        heading="## ✅ Seus LOGS foram aprovados!" if approved else "## ❌ Seu cadastro de LOGS foi reprovado"
        detail=f"**Cadastro:** #{rid}\n**Resultado:** {'Aprovado' if approved else 'Reprovado'}\n**LOGS creditados:** {logs if approved else 0}\n**Motivo/observação da equipe:** {reason}\n\nSe quiser contestar ou explicar algo, use o botão abaixo."
        await user.send(view=MemberDecisionView(rid,heading,detail))
    except discord.Forbidden:
        log.warning("Não foi possível enviar DM ao usuário %s (mensagens privadas fechadas).",r["user_id"])
    except Exception:
        log.exception("Falha ao enviar resultado por DM.")
async def post_review(bot,rid):
    r=registration(rid)
    if not r or not REVIEW_ID: return
    ch=bot.get_channel(REVIEW_ID)
    if not ch:
        try: ch=await bot.fetch_channel(REVIEW_ID)
        except Exception: log.exception("Canal de análise indisponível"); return
    flags=json.loads(r["flags"])
    stats=f"👁️ **Views:** {r['views']:,}\n❤️ **Curtidas:** {r['likes']:,}\n👥 **Seguidores:** {r['followers']:,}"
    verification="\n".join(f"• {flag}" for flag in flags) if flags else "✅ Nenhuma duplicidade detectada.\nA conferência visual continua necessária."
    try: urls=json.loads(r["proof_urls"] or "[]")
    except Exception: urls=[]
    if not urls and r["proof_url"]: urls=[r["proof_url"]]
    types=json.loads(r["proof_types"] or "[]") if r["proof_types"] else []
    image_urls=[u for idx,u in enumerate(urls) if (types[idx] if idx<len(types) else "").startswith("image/") or u.split("?",1)[0].lower().endswith((".png",".jpg",".jpeg",".gif",".webp"))]
    await ch.send(view=ReviewView(rid,r["user_id"],r["roblox"],r["account"],stats,r["logs"],verification,r["proof_url"],bool(image_urls),image_urls))

class LiveReviewModal(discord.ui.Modal):
    def __init__(self,rid,approved):
        super().__init__(title="Aprovar LIVE" if approved else "Reprovar LIVE",timeout=300)
        self.rid=rid; self.approved=approved
        self.reason=discord.ui.TextInput(label="Motivo / observação",placeholder="Explique a decisão...",style=discord.TextStyle.paragraph,min_length=3,max_length=500,required=True)
        self.add_item(self.reason)
    async def on_submit(self,i):
        reason=str(self.reason.value).strip()
        ok,msg,uid,logs=approve_live(self.rid,i.user.id,reason) if self.approved else reject_live(self.rid,i.user.id,reason)
        await i.response.send_message(msg,ephemeral=True)
        if ok:
            await update_registration_notice("live",self.rid,"APROVADO" if self.approved else "REPROVADO",reason,i.user.id)
            heading="## ✅ Sua LIVE foi aprovada!" if self.approved else "## ❌ Seu cadastro de LIVE foi reprovado"
            detail=f"**Cadastro LIVE:** #{self.rid}\n**LOGS creditados:** {logs if self.approved else 0}\n**Motivo:** {reason}"
            try:
                user=i.client.get_user(uid) or await i.client.fetch_user(uid)
                await user.send(view=SimpleNoticeView(heading+"\n"+detail))
            except Exception: log.exception("Falha ao notificar membro do cadastro LIVE.")
            await audit(i.guild,f"{'✅ LIVE aprovada' if self.approved else '❌ LIVE reprovada'}: cadastro #{self.rid}, membro <@{uid}>. Responsável: {i.user.mention}. Motivo: {reason}")
            if i.message:
                try: await i.message.edit(view=None)
                except Exception: log.exception("Falha ao atualizar painel LIVE.")
class LiveReviewView(discord.ui.LayoutView):
    def __init__(self,rid,user_id,roblox,discord_nick,role,views,logs,flags,proof_url,is_image,proof_urls=None):
        super().__init__(timeout=None)
        yes=discord.ui.Button(label="Aprovar",style=discord.ButtonStyle.success,custom_id=f"logs:live:approve:{rid}",emoji="✅")
        no=discord.ui.Button(label="Reprovar",style=discord.ButtonStyle.danger,custom_id=f"logs:live:reject:{rid}",emoji="❌")
        async def yes_cb(i): await i.response.send_modal(LiveReviewModal(rid,True))
        async def no_cb(i): await i.response.send_modal(LiveReviewModal(rid,False))
        yes.callback=yes_cb; no.callback=no_cb
        items=[discord.ui.TextDisplay(f"# 🔴 Cadastro de LIVE #{rid}\n**Responsável:** <@{user_id}>\n**Nick Roblox:** {roblox}\n**Nick Discord:** {discord_nick}\n**Cargo COMEX:** {role}"),
            discord.ui.Separator(),discord.ui.TextDisplay(f"### 📊 Resultado da LIVE\n👁️ **Visualizações:** {views:,}\n💰 **LOGS calculados:** {logs}"),
            discord.ui.TextDisplay("### 🛡️ Verificação\n"+("\n".join("• "+x for x in flags) if flags else "✅ Nenhuma duplicidade detectada; confira a comprovação."))]
        gallery_urls=proof_urls or ([proof_url] if is_image and proof_url else [])
        if gallery_urls: items.append(discord.ui.MediaGallery(*[discord.MediaGalleryItem(url,description=f"Comprovação LIVE {n}") for n,url in enumerate(gallery_urls,1)]))
        items.append(discord.ui.Separator())
        buttons=[yes,no]
        if not is_image: buttons.append(discord.ui.Button(label="Abrir comprovação",style=discord.ButtonStyle.link,url=proof_url,emoji="📎"))
        items.extend([discord.ui.ActionRow(*buttons),discord.ui.TextDisplay("-# Sistema de LOGS • Revisão manual obrigatória")])
        self.add_item(discord.ui.Container(*items,accent_colour=0xE74C3C))
    async def interaction_check(self,i):
        if not i.guild or not logs_staff_member(i.user):
            await i.response.send_message("Somente administradores, o cargo autorizado ou o usuário autorizado podem revisar.",ephemeral=True); return False
        return True
class ReviewReasonModal(discord.ui.Modal):
    def __init__(self,rid,approved):
        super().__init__(title="Motivo da aprovação" if approved else "Motivo da reprovação",timeout=300)
        self.rid=rid; self.approved=approved
        self.reason=discord.ui.TextInput(label="Motivo / observação",placeholder="Explique a decisão para o membro...",style=discord.TextStyle.paragraph,min_length=3,max_length=500,required=True)
        self.add_item(self.reason)
    async def on_submit(self,i):
        reason=str(self.reason.value).strip()
        if self.approved: ok,msg,uid,logs=approve(self.rid,i.user.id,reason)
        else: ok,msg,uid,logs=reject(self.rid,i.user.id,reason)
        await i.response.send_message(msg,ephemeral=True)
        if ok:
            await update_registration_notice("video",self.rid,"APROVADO" if self.approved else "REPROVADO",reason,i.user.id)
            await notify_member(i.client,self.rid,self.approved,reason,logs)
            await audit(i.guild,f"{'✅ Aprovado' if self.approved else '❌ Reprovado'}: cadastro #{self.rid}, membro <@{uid}>. Responsável: {i.user.mention}. Motivo: {reason}")
            await atualizar_ranking_do_registro(self.rid)
            if i.message:
                try: await i.message.edit(view=None)
                except Exception: log.exception("Não foi possível atualizar painel de análise.")
class ReviewView(discord.ui.LayoutView):
    def __init__(self,rid,user_id,roblox,account,stats,logs,verification,proof_url=None,is_image=False,proof_urls=None):
        super().__init__(timeout=None)
        yes=discord.ui.Button(label="Aprovar",style=discord.ButtonStyle.success,custom_id=f"logs:approve:{rid}",emoji="✅")
        no=discord.ui.Button(label="Reprovar",style=discord.ButtonStyle.danger,custom_id=f"logs:reject:{rid}",emoji="❌")
        async def yes_cb(i): await i.response.send_modal(ReviewReasonModal(rid,True))
        async def no_cb(i): await i.response.send_modal(ReviewReasonModal(rid,False))
        yes.callback=yes_cb; no.callback=no_cb
        items=[
            discord.ui.TextDisplay(f"# 📥 Cadastro de LOGS #{rid}\n**Membro:** <@{user_id}>\n**Roblox:** {roblox}\n**Conta social:** {account}"),
            discord.ui.Separator(),
            discord.ui.TextDisplay(f"### 📊 Estatísticas\n{stats}"),
            discord.ui.TextDisplay(f"### 💰 Resultado\n**{logs} LOGS**"),
            discord.ui.Separator(),
            discord.ui.TextDisplay(f"### 🛡️ Verificação\n{verification}")
        ]
        gallery_urls=proof_urls or ([proof_url] if is_image and proof_url else [])
        if gallery_urls:
            items.append(discord.ui.MediaGallery(*[discord.MediaGalleryItem(url,description=f"Comprovante {n}") for n,url in enumerate(gallery_urls,1)]))
        items.append(discord.ui.Separator())
        buttons=[yes,no]
        if proof_url and not is_image:
            buttons.append(discord.ui.Button(label="Abrir comprovante",style=discord.ButtonStyle.link,url=proof_url,emoji="📎"))
        items.append(discord.ui.ActionRow(*buttons))
        items.append(discord.ui.TextDisplay("-# Sistema de LOGS • A decisão exige conferência humana"))
        self.add_item(discord.ui.Container(*items,accent_colour=0x9167FF))
    async def interaction_check(self,i):
        if not i.guild or not logs_staff_member(i.user):
            await i.response.send_message("Somente administradores, o cargo autorizado ou o usuário autorizado podem revisar.",ephemeral=True); return False
        return True
class MemberReplyModal(discord.ui.Modal):
    def __init__(self,rid):
        super().__init__(title=f"Resposta ao cadastro #{rid}",timeout=600); self.rid=rid
        self.reply=discord.ui.TextInput(label="Sua resposta",placeholder="Escreva sua explicação ou contestação...",style=discord.TextStyle.paragraph,min_length=3,max_length=1000,required=True)
        self.add_item(self.reply)
    async def on_submit(self,i):
        r=registration(self.rid)
        if not r or r["user_id"]!=i.user.id:
            return await i.response.send_message("Este cadastro não pertence a você.",ephemeral=True)
        answer=str(self.reply.value).strip()
        with db() as c: c.execute("INSERT INTO member_responses(registration_id,user_id,response,created) VALUES(?,?,?,?)",(self.rid,i.user.id,answer,now()))
        await i.response.send_message("Sua resposta foi enviada à equipe para análise.",ephemeral=True)
        notice=f"## 📨 Contestação do cadastro #{self.rid}\n**Membro:** <@{i.user.id}>\n**Resposta:** {answer}"
        for channel_id in (REVIEW_ID,AUDIT_ID):
            if channel_id:
                try:
                    ch=i.client.get_channel(channel_id) or await i.client.fetch_channel(channel_id)
                    await ch.send(view=SimpleNoticeView(notice))
                except Exception: log.exception("Falha ao encaminhar resposta do membro.")
def panel_view(title,message,accent=0x9167FF):
    view=discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(discord.ui.TextDisplay(f"# {title}"),discord.ui.Separator(),discord.ui.TextDisplay(message),accent_colour=accent))
    return view

class SimpleNoticeView(discord.ui.LayoutView):
    def __init__(self,message):
        super().__init__(timeout=None)
        self.add_item(discord.ui.Container(discord.ui.TextDisplay(message),accent_colour=0x9167FF))
class MemberDecisionView(discord.ui.LayoutView):
    def __init__(self,rid,heading=None,detail=None):
        super().__init__(timeout=None)
        button=discord.ui.Button(label="Responder à decisão",style=discord.ButtonStyle.primary,custom_id=f"logs:reply:{rid}")
        async def callback(i): await i.response.send_modal(MemberReplyModal(rid))
        button.callback=callback
        self.add_item(discord.ui.Container(discord.ui.TextDisplay(heading or f"## Resultado do cadastro #{rid}"),discord.ui.Separator(),discord.ui.TextDisplay(detail or "Use o botão abaixo para responder."),discord.ui.ActionRow(button),accent_colour=0x9167FF))
def transfer_record(tid):
    with db() as c:
        return c.execute("SELECT * FROM log_transfers WHERE id=?",(tid,)).fetchone()

def finish_transfer(tid,actor):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        t=c.execute("SELECT * FROM log_transfers WHERE id=?",(tid,)).fetchone()
        if not t: return False,"Transferência não encontrada."
        if t["status"]!="PENDENTE": return False,"Essa transferência já foi finalizada."
        if not t["sender_accepted"] or not t["receiver_accepted"]:
            return False,"As duas pessoas precisam aceitar antes da aprovação."
        try:
            movement(c,t["sender_id"],-t["amount"],"TRANSFERENCIA_ENVIADA",f"Transferência #{tid} enviada para <@{t['receiver_id']}>: {t['reason']}",actor,tid)
            movement(c,t["receiver_id"],t["amount"],"TRANSFERENCIA_RECEBIDA",f"Transferência #{tid} recebida de <@{t['sender_id']}>: {t['reason']}",actor,tid)
        except ValueError:
            return False,"O saldo de quem envia ficou insuficiente. A transferência não foi realizada."
        c.execute("UPDATE log_transfers SET status='APROVADA',reviewer_id=?,reviewed=? WHERE id=?",(actor,now(),tid))
    return True,"Transferência aprovada e LOGS movimentados com sucesso."

class TransferView(discord.ui.LayoutView):
    def __init__(self,tid):
        super().__init__(timeout=None)
        t=transfer_record(tid)
        if not t:
            self.add_item(discord.ui.Container(discord.ui.TextDisplay("Transferência não encontrada."),accent_colour=0xE74C3C))
            return
        sender=f"<@{t['sender_id']}>"; receiver=f"<@{t['receiver_id']}>"
        status={"PENDENTE":"⏳ Aguardando confirmações","APROVADA":"✅ Transferência aprovada","REPROVADA":"❌ Transferência recusada"}.get(t["status"],t["status"])
        checklist=f"⏳ Quem envia: {'aceitou' if t['sender_accepted'] else 'aguardando'}\n⏳ Quem recebe: {'aceitou' if t['receiver_accepted'] else 'aguardando'}\n🛡️ ADM: {'aprovado' if t['status']=='APROVADA' else 'pendente' if t['status']=='PENDENTE' else 'finalizado'}"
        items=[
            discord.ui.TextDisplay(f"### 🔹 LOGS › Transferência de saldo #{tid}\n\n💱 **{t['amount']:,} LOGS**\n\n{status}\n━━━━━━━━━━━━━━━━━━━━"),
            discord.ui.TextDisplay(f"{sender} ➡️ {receiver}\n\n💼 **Movimento**\n➡️ Envia: {sender}\n⬅️ Recebe: {receiver}\n\n💰 **Resumo antes de confirmar**\nSaldo de quem envia agora: **{balance(t['sender_id']):,} LOGS**\nSaldo após transferência: **{max(0,balance(t['sender_id'])-t['amount']):,} LOGS**\n\n⏳ **Checklist**\n{checklist}\n\n📝 **Motivo**\n{t['reason']}\n\n🛡️ **Solicitado por**\n{sender}\nID: {t['sender_id']}"),
        ]
        buttons=[]
        if t["status"]=="PENDENTE":
            buttons.append(discord.ui.Button(label="✅ Quem envia aceita",style=discord.ButtonStyle.secondary,custom_id=f"logs:transfer:sender:{tid}",disabled=bool(t["sender_accepted"])))
            buttons.append(discord.ui.Button(label="✅ Quem recebe aceita",style=discord.ButtonStyle.secondary,custom_id=f"logs:transfer:receiver:{tid}",disabled=bool(t["receiver_accepted"])))
            buttons.append(discord.ui.Button(label="🛡️ ADM aprovar",style=discord.ButtonStyle.success,custom_id=f"logs:transfer:approve:{tid}",disabled=not (t["sender_accepted"] and t["receiver_accepted"])))
            buttons.append(discord.ui.Button(label="❌ ADM reprovar",style=discord.ButtonStyle.danger,custom_id=f"logs:transfer:reject:{tid}"))
            for button in buttons:
                async def callback(i,b=button):
                    if b.custom_id.startswith("logs:transfer:sender:"):
                        if i.user.id!=t["sender_id"]: return await i.response.send_message("Somente quem envia pode confirmar.",ephemeral=True)
                        await self.accept(i,tid,"sender")
                    elif b.custom_id.startswith("logs:transfer:receiver:"):
                        if i.user.id!=t["receiver_id"]: return await i.response.send_message("Somente quem recebe pode confirmar.",ephemeral=True)
                        await self.accept(i,tid,"receiver")
                    elif b.custom_id.startswith("logs:transfer:approve:"):
                        if not i.guild or (i.user.id != LOGS_STAFF_USER_ID and not i.user.guild_permissions.administrator): return await i.response.send_message("Somente administradores ou o proprietário autorizado podem aprovar.",ephemeral=True)
                        ok,msg=finish_transfer(tid,i.user.id)
                        if ok: await audit(i.guild,f"✅ Transferência #{tid} aprovada por {i.user.mention}: {t['amount']} LOGS de <@{t['sender_id']}> para <@{t['receiver_id']}>.")
                        await i.response.send_message(msg,ephemeral=True)
                        await i.message.edit(view=TransferView(tid))
                    else:
                        if not i.guild or (i.user.id != LOGS_STAFF_USER_ID and not i.user.guild_permissions.administrator): return await i.response.send_message("Somente administradores ou o proprietário autorizado podem reprovar.",ephemeral=True)
                        with db() as c: c.execute("UPDATE log_transfers SET status='REPROVADA',reviewer_id=?,reviewed=? WHERE id=? AND status='PENDENTE'",(i.user.id,now(),tid))
                        await i.response.send_message("Transferência reprovada. Nenhum saldo foi alterado.",ephemeral=True)
                        await audit(i.guild,f"❌ Transferência #{tid} reprovada por {i.user.mention}.")
                        await i.message.edit(view=TransferView(tid))
                button.callback=callback
            items.append(discord.ui.ActionRow(*buttons))
        items.append(discord.ui.TextDisplay("-# Sistema de LOGS • Transferência sujeita à confirmação das duas pessoas e aprovação administrativa."))
        self.add_item(discord.ui.Container(*items,accent_colour=0x9167FF))
    async def accept(self,i,tid,who):
        with db() as c:
            t=c.execute("SELECT * FROM log_transfers WHERE id=?",(tid,)).fetchone()
            if not t or t["status"]!="PENDENTE": return await i.response.send_message("Esta transferência não está mais pendente.",ephemeral=True)
            col="sender_accepted" if who=="sender" else "receiver_accepted"
            c.execute(f"UPDATE log_transfers SET {col}=1 WHERE id=?",(tid,))
        await i.response.edit_message(view=TransferView(tid))

RANKING_CHANNEL_ID=1562168419057401856
SAO_PAULO=ZoneInfo("America/Sao_Paulo")

async def publicar_ranking_semanal(forcar=False,semana_inicio_override=None):
    agora=datetime.now(SAO_PAULO)
    inicio_semana=(agora-timedelta(days=agora.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
    if semana_inicio_override is not None:
        semana_inicio=semana_inicio_override
        semana_fim=semana_inicio+timedelta(days=7)
    elif forcar and agora.weekday()!=0:
        semana_inicio=inicio_semana
        semana_fim=inicio_semana+timedelta(days=7)
    else:
        semana_inicio=inicio_semana-timedelta(days=7)
        semana_fim=inicio_semana
    inicio_utc=semana_inicio.astimezone(timezone.utc).isoformat(timespec="seconds")
    fim_utc=semana_fim.astimezone(timezone.utc).isoformat(timespec="seconds")
    chave=semana_inicio.date().isoformat()
    with db() as c:
        existente=c.execute("SELECT message_id FROM weekly_rankings_sent WHERE week_start=?",(chave,)).fetchone()
        if not forcar and semana_inicio_override is None and existente and existente["message_id"]:
            return False
        rows=c.execute("""
            SELECT user_id,SUM(views) views,SUM(likes) likes,COUNT(*) videos
            FROM registrations
            WHERE status='APROVADO' AND guild_id=? AND created>=? AND created<?
            GROUP BY user_id
        """,(1554264275684565103,inicio_utc,fim_utc)).fetchall()
    canal=bot.get_channel(RANKING_CHANNEL_ID) or await bot.fetch_channel(RANKING_CHANNEL_ID)
    def linhas_ranking(campo):
        ordenados=sorted(rows,key=lambda r:r[campo],reverse=True)[:10]
        if not ordenados: return "Nenhum vídeo aprovado nesta semana."
        medalhas=("🥇","🥈","🥉")
        return "\n".join(f"{medalhas[n-1] if n<=3 else f'**{n}.**'} <@{r['user_id']}> • **{r[campo]:,}** • 🎬 {r['videos']} vídeo(s)" for n,r in enumerate(ordenados,1))
    geral=sorted(rows,key=lambda r:r["views"]+r["likes"],reverse=True)[:10]
    if geral:
        medalhas=("🥇","🥈","🥉")
        geral_texto="\n".join(f"{medalhas[n-1] if n<=3 else f'**{n}.**'} <@{r['user_id']}> • 👁️ {r['views']:,} • ❤️ {r['likes']:,} • 🎬 {r['videos']} vídeo(s)" for n,r in enumerate(geral,1))
    else: geral_texto="Nenhum vídeo aprovado nesta semana."
    periodo=f"{semana_inicio.strftime('%d/%m/%Y')} até {(semana_fim-timedelta(seconds=1)).strftime('%d/%m/%Y')}"
    view=discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(
        discord.ui.TextDisplay("# 🏆 RANKING SEMANAL COMEX\n-# Desempenho dos membros • "+periodo),
        discord.ui.Separator(),
        discord.ui.TextDisplay("## 👁️ Mais visualizações\n"+linhas_ranking("views")),
        discord.ui.Separator(),
        discord.ui.TextDisplay("## ❤️ Mais curtidas\n"+linhas_ranking("likes")),
        discord.ui.Separator(),
        discord.ui.TextDisplay("## 🏆 Ranking geral\n"+geral_texto),
        discord.ui.Separator(),
        discord.ui.TextDisplay("-# Apenas vídeos aprovados entram na contagem. O ranking é recalculado quando um cadastro é aprovado ou reprovado."),
        accent_colour=0x5865F2
    ))
    mensagem=None
    if existente and existente["message_id"]:
        try:
            mensagem=await canal.fetch_message(existente["message_id"])
            await mensagem.edit(view=view,allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            mensagem=None
    if mensagem is None:
        mensagem=await canal.send(view=view,allowed_mentions=discord.AllowedMentions.none())
    with db() as c:
        c.execute("INSERT INTO weekly_rankings_sent(week_start,sent_at,message_id) VALUES(?,?,?) ON CONFLICT(week_start) DO UPDATE SET sent_at=excluded.sent_at,message_id=excluded.message_id",(chave,now(),mensagem.id))
    log.info("Ranking semanal atualizado no canal %s referente à semana %s.",RANKING_CHANNEL_ID,chave)
    return True

async def atualizar_ranking_do_registro(rid):
    try:
        with db() as c:
            r=c.execute("SELECT created,guild_id FROM registrations WHERE id=?",(rid,)).fetchone()
            if not r or r["guild_id"]!=1554264275684565103: return
            criado=datetime.fromisoformat(r["created"].replace("Z","+00:00")).astimezone(SAO_PAULO)
            inicio=(criado-timedelta(days=criado.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
            chave=inicio.date().isoformat()
            publicado=c.execute("SELECT message_id FROM weekly_rankings_sent WHERE week_start=?",(chave,)).fetchone()
        if publicado and publicado["message_id"]:
            await publicar_ranking_semanal(forcar=True,semana_inicio_override=inicio)
    except Exception:
        log.exception("Falha ao atualizar ranking após revisão do cadastro #%s.",rid)

class Bot(commands.Bot):
    async def setup_hook(self):
        init_db()
        with db() as c:
            pending=c.execute("SELECT * FROM registrations WHERE status='PENDENTE'").fetchall()
            live_pending=c.execute("SELECT * FROM live_registrations WHERE status='PENDENTE'").fetchall()
            reviewed=[x["id"] for x in c.execute("SELECT id FROM registrations WHERE status IN ('APROVADO','REPROVADO')")]
        for r in pending:
            flags=json.loads(r["flags"])
            stats=f"👁️ **Views:** {r['views']:,}\n❤️ **Curtidas:** {r['likes']:,}\n👥 **Seguidores:** {r['followers']:,}"
            verification="\n".join(f"• {flag}" for flag in flags) if flags else "✅ Nenhuma duplicidade detectada.\nA conferência visual continua necessária."
            media_type=(r["proof_type"] or "").lower()
            image_ext=bool(r["proof_url"] and r["proof_url"].split("?",1)[0].lower().endswith((".png",".jpg",".jpeg",".gif",".webp")))
            is_image=bool(r["proof_url"] and (media_type.startswith("image/") or image_ext))
            self.add_view(ReviewView(r["id"],r["user_id"],r["roblox"],r["account"],stats,r["logs"],verification,r["proof_url"],is_image))
        for r in live_pending:
            flags=json.loads(r["flags"]); media=(r["proof_type"] or "").lower()
            ext=r["proof_url"].split("?",1)[0].lower().endswith((".png",".jpg",".jpeg",".gif",".webp"))
            self.add_view(LiveReviewView(r["id"],r["user_id"],r["roblox"],r["discord_nick"],r["comex_role"],r["views"],r["logs"],flags,r["proof_url"],media.startswith("image/") or ext))
        for rid in reviewed: self.add_view(MemberDecisionView(rid))
        with db() as c:
            transfer_ids=[r["id"] for r in c.execute("SELECT id FROM log_transfers WHERE status='PENDENTE'")]
        for tid in transfer_ids: self.add_view(TransferView(tid))
        synced=await self.tree.sync()
        log.info("Comandos globais sincronizados: %s. Disponíveis em todos os servidores onde o bot estiver instalado.",len(synced))
        if not verificar_ranking_semanal.is_running():
            verificar_ranking_semanal.start()
            log.info("Agendador do ranking semanal iniciado.")
intents=discord.Intents.default()
intents.members=True
bot=Bot(command_prefix="!",intents=intents)
@bot.event
async def on_ready():
    log.info("Conectado como %s",bot.user)
    try:
        await publicar_ranking_semanal()
    except Exception:
        log.exception("Falha ao publicar o ranking semanal automático")

@tasks.loop(minutes=5)
async def verificar_ranking_semanal():
    agora=datetime.now(SAO_PAULO)
    if agora.weekday()==0:
        try:
            await publicar_ranking_semanal()
        except Exception:
            log.exception("Falha ao publicar o ranking semanal automático")

@verificar_ranking_semanal.before_loop
async def antes_de_verificar_ranking():
    await bot.wait_until_ready()

@bot.tree.command(name="atualizar_conta",description="Configura as regras de conversão de LOGS.")
@admin()
async def atualizar_conta(i:discord.Interaction,views_unidade:app_commands.Range[int,1,100000000]=None,views_logs:app_commands.Range[int,0,1000000]=None,curtidas_unidade:app_commands.Range[int,1,100000000]=None,curtidas_logs:app_commands.Range[int,0,1000000]=None,seguidores_unidade:app_commands.Range[int,1,100000000]=None,seguidores_logs:app_commands.Range[int,0,1000000]=None):
    vals={"views_unit":views_unidade,"views_logs":views_logs,"likes_unit":curtidas_unidade,"likes_logs":curtidas_logs,"followers_unit":seguidores_unidade,"followers_logs":seguidores_logs}
    vals={k:v for k,v in vals.items() if v is not None}
    if not vals: return await i.response.send_message("Informe pelo menos um campo para atualizar. Os demais podem ficar vazios.",ephemeral=True)
    with db() as c:
        for k,v in vals.items(): c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",(k,v))
    current=rules()
    summary=f"👁️ Views: {current['views_unit']} = {current['views_logs']} LOGS\n❤️ Curtidas: {current['likes_unit']} = {current['likes_logs']} LOGS\n👥 Seguidores: {current['followers_unit']} = {current['followers_logs']} LOGS"
    await i.response.send_message("✅ **Regras de vídeos atualizadas parcialmente.**\n"+summary,ephemeral=True)
    await audit(i.guild,f"⚙️ {i.user.mention} atualizou parcialmente as regras de conversão de vídeos.")
@bot.tree.command(name="editar_conta_live",description="Configura as regras de conversão das LIVES.")
@admin()
async def editar_conta_live(i:discord.Interaction,views_unidade:app_commands.Range[int,1,100000000]=None,views_logs:app_commands.Range[int,0,1000000]=None,curtidas_unidade:app_commands.Range[int,1,100000000]=None,curtidas_logs:app_commands.Range[int,0,1000000]=None):
    vals={"live_views_unit":views_unidade,"live_views_logs":views_logs,"live_likes_unit":curtidas_unidade,"live_likes_logs":curtidas_logs}
    vals={k:v for k,v in vals.items() if v is not None}
    if not vals: return await i.response.send_message("Informe pelo menos um campo para atualizar. Os demais podem ficar vazios.",ephemeral=True)
    with db() as c:
        for k,v in vals.items(): c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",(k,v))
    current=rules()
    summary=f"👁️ Views: {current['live_views_unit']} = {current['live_views_logs']} LOGS\n❤️ Curtidas: {current['live_likes_unit']} = {current['live_likes_logs']} LOGS"
    await i.response.send_message("✅ **Regras de LIVES atualizadas parcialmente.**\n"+summary,ephemeral=True)
    await audit(i.guild,f"⚙️ {i.user.mention} atualizou parcialmente as regras de conversão LIVE.")
@bot.tree.command(name="registrar_logs_live",description="Envia uma LIVE para análise e cálculo de LOGS.")
async def registrar_logs_live(i:discord.Interaction,nickroblox:app_commands.Range[str,1,80],nickdiscord:app_commands.Range[str,1,80],cargonocomex:app_commands.Range[str,1,100],viewsdalive:app_commands.Range[int,0,100000000],comprovacao:discord.Attachment,foto2:discord.Attachment=None,foto3:discord.Attachment=None,foto4:discord.Attachment=None,foto5:discord.Attachment=None,foto6:discord.Attachment=None,foto7:discord.Attachment=None,foto8:discord.Attachment=None,foto9:discord.Attachment=None,foto10:discord.Attachment=None):
    photos=[x for x in (comprovacao,foto2,foto3,foto4,foto5,foto6,foto7,foto8,foto9,foto10) if x]
    urls=[]; types=[]; hashes=[]; flags=[]
    for photo in photos:
        if photo.size>8*1024*1024: return await i.response.send_message(f"O arquivo {photo.filename} ultrapassa 8 MB.",ephemeral=True)
        if not (photo.content_type or "").startswith("image/"): return await i.response.send_message(f"O arquivo {photo.filename} não é uma imagem. Envie apenas fotos.",ephemeral=True)
        try: raw=await photo.read()
        except Exception: return await i.response.send_message(f"Não consegui ler {photo.filename}.",ephemeral=True)
        urls.append(photo.url); types.append(photo.content_type or ""); hashes.append(hashlib.sha256(raw).hexdigest())
    total=calculate_live(viewsdalive)
    with db() as c:
        for proof_hash in hashes:
            old=c.execute("SELECT live_id,user_id FROM live_proof_hashes WHERE hash=?",(proof_hash,)).fetchone()
            if old: flags.append(f"Foto idêntica já usada no cadastro LIVE #{old['live_id']} (usuário {old['user_id']}).")
        if not viewsdalive: flags.append("As visualizações estão zeradas.")
        cur=c.execute("INSERT INTO live_registrations(user_id,roblox,discord_nick,comex_role,views,likes,logs,proof_url,proof_hash,proof_type,proof_urls,proof_types,flags,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(i.user.id,nickroblox,nickdiscord,cargonocomex,viewsdalive,0,total,urls[0],hashes[0],types[0],json.dumps(urls),json.dumps(types),json.dumps(flags,ensure_ascii=False),now()))
        rid=cur.lastrowid
        for proof_hash in hashes: c.execute("INSERT OR IGNORE INTO live_proof_hashes VALUES(?,?,?,?)",(proof_hash,rid,i.user.id,now()))
    await i.response.send_message(view=panel_view("🔴 CADASTRO DE LIVE ENVIADO",f"**Cadastro:** #{rid}\n**Comprovantes:** {len(photos)} foto(s)\n**LOGS preliminares:** {total:,}\n\n🟡 **Status:** Pendente de análise\n-# O crédito ocorre somente após aprovação.",0xF1C40F),ephemeral=True)
    await post_live_review(rid)
    await post_registration_notice(i.guild,"live",rid)
    await audit(i.guild,f"🔴 Novo cadastro LIVE #{rid} enviado por {i.user.mention} com {len(photos)} foto(s).")

@bot.tree.command(name="publicar_ranking",description="Publica novamente o ranking semanal no canal oficial.")
@admin()
async def publicar_ranking(i:discord.Interaction):
    await i.response.defer(ephemeral=True)
    try:
        await publicar_ranking_semanal(forcar=True)
        await i.followup.send(view=panel_view("🏆 RANKING PUBLICADO",f"Ranking semanal publicado no canal <#{RANKING_CHANNEL_ID}>.",0x2ECC71),ephemeral=True)
    except Exception:
        log.exception("Falha ao publicar ranking manualmente")
        await i.followup.send(view=panel_view("❌ FALHA AO PUBLICAR","Não consegui publicar o ranking. Confira os logs do bot.",0xE74C3C),ephemeral=True)

@bot.tree.command(name="ranking_semanal",description="Top 3 semanal de views e curtidas dos vídeos aprovados.")
async def ranking_semanal(i:discord.Interaction):
    agora=datetime.now(SAO_PAULO)
    inicio_local=(agora-timedelta(days=agora.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
    fim_local=inicio_local+timedelta(days=7)
    inicio_utc=inicio_local.astimezone(timezone.utc).isoformat(timespec="seconds")
    fim_utc=fim_local.astimezone(timezone.utc).isoformat(timespec="seconds")
    with db() as c:
        views=c.execute("SELECT user_id,account,SUM(views) total,COUNT(*) videos FROM registrations WHERE status='APROVADO' AND guild_id=? AND created>=? AND created<? GROUP BY user_id,account ORDER BY total DESC LIMIT 3",(1554264275684565103,inicio_utc,fim_utc)).fetchall()
        likes=c.execute("SELECT user_id,account,SUM(likes) total,COUNT(*) videos FROM registrations WHERE status='APROVADO' AND guild_id=? AND created>=? AND created<? GROUP BY user_id,account ORDER BY total DESC LIMIT 3",(1554264275684565103,inicio_utc,fim_utc)).fetchall()
    def lines(rows):
        return "\n".join(f"**{n}.** <@{r['user_id']}> — **{r['total']:,}** • 🎬 **{r['videos']} vídeo(s)** ({r['account']})" for n,r in enumerate(rows,1)) or "Ainda não há vídeos aprovados nesta semana."
    layout=discord.ui.LayoutView(timeout=None)
    layout.add_item(discord.ui.Container(
        discord.ui.TextDisplay(f"# 🏆 RANKING SEMANAL • VÍDEOS\n-# Semana atual: {inicio_local.strftime('%d/%m/%Y')} a {(fim_local-timedelta(days=1)).strftime('%d/%m/%Y')} • Horário de Brasília"),
        discord.ui.Separator(),
        discord.ui.TextDisplay("## 👁️ Top 3 • Visualizações\n"+lines(views)),
        discord.ui.Separator(),
        discord.ui.TextDisplay("## ❤️ Top 3 • Curtidas\n"+lines(likes)),
        discord.ui.TextDisplay("-# A contagem considera apenas cadastros de vídeo aprovados nesta semana. Na próxima segunda-feira, visualizações e curtidas começam uma nova contagem; o histórico anterior permanece salvo."),
        accent_colour=0x9167FF))
    await i.response.send_message(view=layout)
@bot.tree.command(name="conferir_registros",description="Verifica os registros semanais de qualquer membro pelo ID.")
async def conferir_registros(i:discord.Interaction,usuario_id:str):
    if i.user.id != LOGS_STAFF_USER_ID:
        return await i.response.send_message(view=panel_view("🔒 ACESSO RESTRITO","Comando reservado ao proprietário do bot.",0xE74C3C),ephemeral=True)
    alvo=usuario_id.strip().replace("<@","").replace(">","").replace("!","")
    if not alvo.isdigit():
        return await i.response.send_message(view=panel_view("⚠️ ID INVÁLIDO","Informe um ID numérico válido do Discord.",0xE74C3C),ephemeral=True)
    alvo_id=int(alvo); agora=datetime.now(SAO_PAULO)
    # Sempre considera a semana atual: segunda-feira 00:00 até a próxima segunda 00:00.
    # Assim, ao virar a semana, o período muda automaticamente sem ajuste manual.
    inicio=(agora-timedelta(days=agora.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
    fim=inicio+timedelta(days=7)
    ini_utc=inicio.astimezone(timezone.utc).isoformat(timespec="seconds"); fim_utc=fim.astimezone(timezone.utc).isoformat(timespec="seconds")
    with db() as c:
        rows=c.execute("SELECT id,account,views,likes,status,created FROM registrations WHERE user_id=? AND guild_id=? AND created>=? AND created<? ORDER BY created",(alvo_id,1554264275684565103,ini_utc,fim_utc)).fetchall()
    if not rows:
        return await i.response.send_message(view=panel_view("📭 NENHUM REGISTRO",f"Não encontrei registros para o ID {alvo_id} no período {inicio:%d/%m/%Y} a {(fim-timedelta(days=1)):%d/%m/%Y}.",0xE67E22),ephemeral=True)
    lines=[]; total_views=total_likes=aprovados=0
    for r in rows:
        icon="✅" if r["status"]=="APROVADO" else ("❌" if r["status"]=="REPROVADO" else "🟡")
        lines.append(f"{icon} **Cadastro #{r['id']}** • {r['account']}\n👁️ {r['views']:,} views • ❤️ {r['likes']:,} curtidas • **{r['status']}**")
        if r["status"]=="APROVADO": total_views+=r["views"]; total_likes+=r["likes"]; aprovados+=1
    body="\n\n".join(lines)
    if len(body)>1700: body=body[:1650]+"\n… lista resumida"
    msg=f"**Membro:** <@{alvo_id}>\n**Período:** {inicio:%d/%m} a {(fim-timedelta(days=1)):%d/%m}\n\n## 📁 REGISTROS\n{body}\n\n## 📈 TOTAL APROVADO\n🎬 **{aprovados} vídeo(s)**\n👁️ **{total_views:,} views**\n❤️ **{total_likes:,} curtidas**"
    await i.response.send_message(view=panel_view("📊 CONFERÊNCIA SEMANAL",msg,0x5865F2),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
async def consultar_ids_roblox(nicks):
    if not nicks: return {}
    def requisitar():
        payload=json.dumps({"usernames":nicks,"excludeBannedUsers":False}).encode("utf-8")
        req=urllib.request.Request("https://users.roblox.com/v1/usernames/users",data=payload,headers={"Content-Type":"application/json","Accept":"application/json"},method="POST")
        with urllib.request.urlopen(req,timeout=12) as response: return json.loads(response.read().decode("utf-8"))
    try:
        dados=await asyncio.to_thread(requisitar)
        return {x["requestedUsername"].casefold():str(x["id"]) for x in dados.get("data",[]) if x.get("requestedUsername") and x.get("id")}
    except Exception:
        log.exception("Não foi possível consultar os IDs Roblox.")
        return {}

@bot.tree.command(name="listar_influenciadores",description="Publica a lista de membros com o cargo Influencer e seus dados.")
async def listar_influenciadores(i:discord.Interaction):
    if i.user.id != LOGS_STAFF_USER_ID:
        return await i.response.send_message(view=panel_view("🔒 ACESSO RESTRITO","Somente o responsável pelo bot pode publicar esta lista.",0xE74C3C),ephemeral=True)
    if not i.guild:
        return await i.response.send_message("Use este comando dentro do servidor.",ephemeral=True)
    await i.response.defer(thinking=True,ephemeral=True)
    role=i.guild.get_role(1564380284919480330)
    if not role:
        return await i.followup.send(view=panel_view("❌ CARGO NÃO ENCONTRADO","Não encontrei o cargo Influencer com o ID configurado neste servidor.",0xE74C3C),ephemeral=True)
    try:
        membros=[m async for m in i.guild.fetch_members(limit=None)]
    except discord.Forbidden:
        return await i.followup.send(view=panel_view("⚠️ INTENT NECESSÁRIA","Ative **Server Members Intent** em Discord Developer Portal → Bot → Privileged Gateway Intents e reinicie o bot. O código já solicita essa permissão.",0xE67E22),ephemeral=True)
    influencers=[m for m in membros if role in m.roles and not m.bot]
    if not influencers:
        return await i.followup.send(view=panel_view("📭 NENHUM INFLUENCIADOR","Não encontrei membros humanos com o cargo configurado.",0xE67E22),ephemeral=True)
    dados=[]
    with db() as c:
        for membro in influencers:
            video=c.execute("SELECT roblox,created FROM registrations WHERE user_id=? AND roblox IS NOT NULL AND roblox!='' ORDER BY created DESC LIMIT 1",(membro.id,)).fetchone()
            live=c.execute("SELECT roblox,created FROM live_registrations WHERE user_id=? AND roblox IS NOT NULL AND roblox!='' ORDER BY created DESC LIMIT 1",(membro.id,)).fetchone()
            candidatos=[r for r in (video,live) if r]
            registro=max(candidatos,key=lambda r:r["created"]) if candidatos else None
            nick=registro["roblox"].strip() if registro else None
            dados.append({"member":membro,"roblox":nick})
    nicks=list(dict.fromkeys(x["roblox"] for x in dados if x["roblox"]))
    ids={}
    for inicio in range(0,len(nicks),10):
        ids.update(await consultar_ids_roblox(nicks[inicio:inicio+10]))
    linhas=[]
    for item in dados:
        m=item["member"]; nick=item["roblox"]
        if nick:
            roblox_id=ids.get(nick.casefold(),"Não localizado")
            roblox=f"[{discord.utils.escape_markdown(nick)}](https://www.roblox.com/users/{roblox_id}/profile)" if roblox_id!="Não localizado" else discord.utils.escape_markdown(nick)
            id_text=f"**{roblox_id}**" if roblox_id!="Não localizado" else "**ID não localizado**"
        else:
            roblox="Não informado nos registros do bot"; id_text="—"
        linhas.append(f"**{discord.utils.escape_markdown(m.display_name)}** (<@{m.id}>)\n🎮 Roblox: {roblox}\n🆔 ID Roblox: {id_text}")
    blocos=[]; atual=[]; tamanho=0
    for linha in linhas:
        if atual and tamanho+len(linha)+2>1600:
            blocos.append("\n\n".join(atual)); atual=[]; tamanho=0
        atual.append(linha); tamanho+=len(linha)+2
    if atual: blocos.append("\n\n".join(atual))
    for n,bloco in enumerate(blocos,1):
        view=panel_view(f"⭐ LISTA DE INFLUENCIADORES • {n}/{len(blocos)}",f"**Cargo:** {role.mention}\n**Total:** {len(influencers)} membro(s)\n\n{bloco}\n\n-# Nick Roblox obtido do cadastro mais recente no bot. IDs consultados na plataforma Roblox.",0x9167FF)
        await i.channel.send(view=view,allowed_mentions=discord.AllowedMentions.none())
    await i.followup.send(view=panel_view("✅ LISTA PUBLICADA",f"A lista de **{len(influencers)} influenciador(es)** foi enviada neste canal em {len(blocos)} painel(is).",0x2ECC71),ephemeral=True)

@bot.tree.command(name="listar_registros_legados",description="Lista cadastros antigos ainda não classificados como COMEx.")
async def listar_registros_legados(i:discord.Interaction):
    if i.user.id != LOGS_STAFF_USER_ID:
        return await i.response.send_message(view=panel_view("🔒 ACESSO RESTRITO","Comando reservado ao proprietário do bot.",0xE74C3C),ephemeral=True)
    with db() as c:
        rows=c.execute("SELECT id,user_id,roblox,account,views,likes,status,created FROM registrations WHERE guild_id=0 ORDER BY id DESC LIMIT 25").fetchall()
    if not rows:
        return await i.response.send_message(view=panel_view("📭 REGISTROS ANTIGOS","Não há registros antigos sem servidor associado.",0xE67E22),ephemeral=True)
    blocos=[]; atual=[]; tamanho=0
    for r in rows:
        linha=f"**Cadastro #{r['id']}** • <@{r['user_id']}>\n**Roblox:** {str(r['roblox'] or 'Não informado')[:60]} • **Conta:** {str(r['account'] or 'Não informada')[:60]}\n👁️ {r['views']:,} views • ❤️ {r['likes']:,} curtidas • **{r['status']}**"
        if atual and tamanho+len(linha)+2>1500:
            blocos.append("\n\n".join(atual)); atual=[]; tamanho=0
        atual.append(linha); tamanho+=len(linha)+2
    if atual: blocos.append("\n\n".join(atual))
    total=len(rows)
    for numero,bloco in enumerate(blocos,1):
        titulo=f"📁 REGISTROS ANTIGOS • {numero}/{len(blocos)}"
        rodape=f"\n\n-# Exibindo até 25 cadastros sem servidor associado.\n-# Confira os registros antes de classificá-los como COMEx."
        view=panel_view(titulo,bloco+rodape,0x9167FF)
        if numero==1:
            await i.response.send_message(view=view,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
        else:
            await i.followup.send(view=view,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

@bot.tree.command(name="incluir_registros_comex",description="Classifica cadastros antigos selecionados como registros da COMEx.")
async def incluir_registros_comex(i:discord.Interaction,ids:str):
    if i.user.id != LOGS_STAFF_USER_ID:
        return await i.response.send_message("Comando reservado ao proprietário do bot.",ephemeral=True)
    partes=[p.strip().lstrip("#") for p in ids.replace(";",",").split(",") if p.strip()]
    if not partes or len(partes)>25 or any(not p.isdigit() for p in partes):
        return await i.response.send_message("Informe até 25 IDs numéricos de cadastro, separados por vírgula. Ex.: 21,22,24",ephemeral=True)
    cadastro_ids=[int(p) for p in partes]
    with db() as c:
        placeholders=",".join("?" for _ in cadastro_ids)
        cur=c.execute(f"UPDATE registrations SET guild_id=? WHERE id IN ({placeholders}) AND guild_id=0",(1554264275684565103,*cadastro_ids))
        alterados=cur.rowcount
    await i.response.send_message(f"✅ {alterados} cadastro(s) antigo(s) associado(s) à COMEx. Nenhum número ou saldo foi alterado. Teste o ranking com `/publicar_ranking`.",ephemeral=True)

@bot.tree.command(name="registrar_logs",description="Envia números e comprovante para análise.")
async def registrar_logs(i:discord.Interaction,roblox_nick:app_commands.Range[str,1,80],conta_social:app_commands.Range[str,1,150],curtidas:app_commands.Range[int,0,100000000],seguidores:app_commands.Range[int,0,100000000],views:app_commands.Range[int,0,100000000],comprovante:discord.Attachment=None,link_comprovante:str=None,foto2:discord.Attachment=None,foto3:discord.Attachment=None,foto4:discord.Attachment=None,foto5:discord.Attachment=None,foto6:discord.Attachment=None,foto7:discord.Attachment=None,foto8:discord.Attachment=None,foto9:discord.Attachment=None,foto10:discord.Attachment=None):
    photos=[x for x in (comprovante,foto2,foto3,foto4,foto5,foto6,foto7,foto8,foto9,foto10) if x]
    if not photos and not link_comprovante: return await i.response.send_message("Envie pelo menos uma foto ou link de comprovante.",ephemeral=True)
    urls=[]; types=[]; hashes=[]; flags=[]
    for photo in photos:
        if photo.size>8*1024*1024: return await i.response.send_message(f"O arquivo {photo.filename} ultrapassa 8 MB.",ephemeral=True)
        if not (photo.content_type or "").startswith("image/"): return await i.response.send_message(f"O arquivo {photo.filename} não é uma imagem. Envie apenas fotos.",ephemeral=True)
        try: raw=await photo.read()
        except Exception: return await i.response.send_message(f"Não consegui ler {photo.filename}.",ephemeral=True)
        urls.append(photo.url); types.append(photo.content_type or ""); hashes.append(hashlib.sha256(raw).hexdigest())
    if link_comprovante and not urls: urls.append(link_comprovante.strip()); types.append("")
    total=calculate(views,curtidas,seguidores)
    with db() as c:
        for proof_hash in hashes:
            old=c.execute("SELECT registration_id,user_id FROM proof_hashes WHERE hash=?",(proof_hash,)).fetchone()
            if old: flags.append(f"Foto idêntica já usada no cadastro #{old['registration_id']} (usuário {old['user_id']}).")
        if link_comprovante:
            old=c.execute("SELECT id FROM registrations WHERE proof_url=? LIMIT 1",(link_comprovante.strip(),)).fetchone()
            if old: flags.append(f"Link já usado no cadastro #{old['id']}.")
        if not any((views,curtidas,seguidores)): flags.append("Todos os números estão zerados.")
        cur=c.execute("INSERT INTO registrations(user_id,roblox,account,views,likes,followers,logs,proof_url,proof_hash,proof_type,proof_urls,proof_types,flags,created,guild_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(i.user.id,roblox_nick,conta_social,views,curtidas,seguidores,total,urls[0] if urls else None,hashes[0] if hashes else None,types[0] if types else "",json.dumps(urls),json.dumps(types),json.dumps(flags,ensure_ascii=False),now(),i.guild_id or 0))
        rid=cur.lastrowid
        for proof_hash in hashes: c.execute("INSERT OR IGNORE INTO proof_hashes VALUES(?,?,?,?)",(proof_hash,rid,i.user.id,now()))
    await i.response.send_message(view=panel_view("📥 CADASTRO ENVIADO",f"**Cadastro:** #{rid}\n**Comprovantes:** {len(photos)} foto(s)\n**LOGS calculados:** {total:,}\n\n🟡 **Status:** Pendente de análise\n-# O saldo só será creditado após aprovação.",0xF1C40F),ephemeral=True)
    await post_review(bot,rid)
    await post_registration_notice(i.guild,"video",rid)
    await audit(i.guild,f"📥 Novo cadastro #{rid} enviado por {i.user.mention} com {len(photos)} foto(s).")

@bot.tree.command(name="transferir_logs",description="Solicita uma transferência de LOGS para outro membro.")
async def transferir_logs(i:discord.Interaction,recebedor:discord.Member,quantidade:app_commands.Range[int,1,1000000000],motivo:app_commands.Range[str,1,250]):
    if recebedor.bot: return await i.response.send_message("Não é possível transferir LOGS para bots.",ephemeral=True)
    if recebedor.id==i.user.id: return await i.response.send_message("Você não pode transferir LOGS para si mesmo.",ephemeral=True)
    saldo=balance(i.user.id)
    if quantidade>saldo: return await i.response.send_message(f"Saldo insuficiente. Sua carteira tem **{saldo:,} LOGS**.",ephemeral=True)
    with db() as c:
        cur=c.execute("INSERT INTO log_transfers(sender_id,receiver_id,amount,reason,created) VALUES(?,?,?,?,?)",(i.user.id,recebedor.id,quantidade,motivo,now()))
        tid=cur.lastrowid
    await i.response.send_message(f"🔄 Pedido de transferência: {i.user.mention} e {recebedor.mention} precisam aceitar. Depois um ADM aprova aqui mesmo.",view=TransferView(tid))
    await audit(i.guild,f"🔄 Nova transferência #{tid}: {i.user.mention} solicitou {quantidade} LOGS para {recebedor.mention}. Motivo: {motivo}")

@bot.tree.command(name="carteira",description="Consulta sua carteira ou a de outro membro, sem mencionar ninguém.")
async def carteira(i,membro:discord.Member|None=None):
    alvo=membro or i.user
    nome=alvo.display_name
    saldo=balance(alvo.id)
    await i.response.send_message(view=panel_view("💰 CARTEIRA DE LOGS",f"**Membro:** {discord.utils.escape_markdown(nome)}\n\n# {saldo:,} LOGS\n-# Saldo disponível",0x2ECC71),ephemeral=True)
@bot.tree.command(name="meus_logs",description="Mostra seus cadastros e movimentações recentes.")
async def meus_logs(i):
    with db() as c:
        regs=c.execute("SELECT id,logs,status FROM registrations WHERE user_id=? ORDER BY id DESC LIMIT 8",(i.user.id,)).fetchall()
        movs=c.execute("SELECT amount,kind,reason FROM movements WHERE user_id=? ORDER BY id DESC LIMIT 8",(i.user.id,)).fetchall()
    cadastros="\n".join(f"**#{r['id']}** • **{r['logs']:,} LOGS** • {r['status']}" for r in regs) or "Nenhum cadastro encontrado."
    movimentos="\n".join(f"**{m['amount']:+,} LOGS** • {m['kind']}\n-# {m['reason']}" for m in movs) or "Nenhuma movimentação encontrada."
    await i.response.send_message(view=panel_view("📚 MEUS LOGS",f"## 📥 ÚLTIMOS CADASTROS\n{cadastros}\n\n## 💳 ÚLTIMAS MOVIMENTAÇÕES\n{movimentos}",0x9167FF),ephemeral=True)
@bot.tree.command(name="ranking_logs",description="Exibe os 10 maiores saldos.")
async def ranking_logs(i):
    with db() as c: rows=c.execute("SELECT user_id,balance FROM wallets WHERE balance>0 ORDER BY balance DESC LIMIT 10").fetchall()
    if not rows: ranking="Ainda não há saldos no ranking."
    else:
        medals=["🥇","🥈","🥉"]; lines=[]
        for n,r in enumerate(rows,1):
            user=i.guild.get_member(r["user_id"]) if i.guild else None
            if user is None: user=bot.get_user(r["user_id"])
            if user is None:
                try: user=await bot.fetch_user(r["user_id"])
                except (discord.NotFound,discord.Forbidden,discord.HTTPException): user=None
            name=(user.display_name if isinstance(user,discord.Member) else user.name) if user else "Membro não encontrado"
            prefix=medals[n-1] if n<=3 else f"**{n}º**"
            lines.append(f"{prefix} **{discord.utils.escape_markdown(name)}** — **{r['balance']:,} LOGS**")
        ranking="\n\n".join(lines)
    await i.response.send_message(view=panel_view("🏆 RANKING DE LOGS",ranking,0xD4AF37),allowed_mentions=discord.AllowedMentions.none())
@bot.tree.command(name="editar_saldo",description="Adiciona, remove ou define o saldo de um membro.")
@logs_staff()
@app_commands.choices(modo=[app_commands.Choice(name="Adicionar",value="adicionar"),app_commands.Choice(name="Remover",value="remover"),app_commands.Choice(name="Definir",value="definir")])
async def editar_saldo(i,membro:discord.Member,quantidade:app_commands.Range[int,0,1000000000],modo:app_commands.Choice[str],motivo:app_commands.Range[str,1,250]):
    try:
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            old=c.execute("SELECT balance FROM wallets WHERE user_id=?",(membro.id,)).fetchone(); before=old["balance"] if old else 0
            if modo.value=="definir":
                delta=quantidade-before; kind="SALDO_DEFINIDO"
            elif modo.value=="remover":
                delta=-quantidade; kind="SALDO_REMOVIDO"
            else:
                delta=quantidade; kind="SALDO_ADICIONADO"
            b=movement(c,membro.id,delta,kind,motivo,i.user.id)
    except ValueError as e:
        return await i.response.send_message(view=panel_view("⚠️ SALDO NÃO ALTERADO",str(e),0xE74C3C),ephemeral=True)
    await i.response.send_message(view=panel_view("✅ SALDO ATUALIZADO",f"**Membro:** {membro.mention}\n\n# {b:,} LOGS",0x2ECC71),ephemeral=True)
    await audit(i.guild,f"🛠️ {i.user.mention} usou o modo {modo.value} em {membro.mention}. Quantidade: {quantidade} LOGS. Motivo: {motivo}. Saldo final: {b} LOGS.")
@bot.tree.command(name="descontar_saldo",description="Desconta LOGS da carteira.")
@admin()
async def descontar_saldo(i,membro:discord.Member,quantidade:app_commands.Range[int,1,1000000000],motivo:app_commands.Range[str,1,250]):
    await i.response.defer(ephemeral=True)
    try:
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            b=movement(c,membro.id,-quantidade,"DESCONTO",motivo,i.user.id)
    except ValueError as e:
        return await i.edit_original_response(content=None,view=panel_view("⚠️ SALDO NÃO ALTERADO",str(e),0xE74C3C))
    except sqlite3.Error:
        log.exception("Erro SQLite ao descontar saldo")
        return await i.edit_original_response(content=None,view=panel_view("❌ ERRO NO BANCO DE DADOS","Não foi possível descontar os LOGS. Tente novamente.",0xE74C3C))
    except Exception:
        log.exception("Erro inesperado no comando descontar_saldo")
        return await i.edit_original_response(content=None,view=panel_view("❌ ERRO INESPERADO","Ocorreu um erro ao descontar os LOGS. O erro foi registrado para análise.",0xE74C3C))
    await i.edit_original_response(content=None,view=panel_view("➖ DESCONTO REALIZADO",f"**Membro:** {discord.utils.escape_markdown(membro.display_name)}\n**Descontados:** {quantidade:,} LOGS\n\n💰 **Saldo atual: {b:,} LOGS**",0xE67E22))
    try:
        await audit(i.guild,f"➖ {i.user.mention} descontou {quantidade} de {membro.mention}. Motivo: {motivo}")
    except Exception:
        log.exception("Saldo descontado, mas falhou o envio da auditoria")
@bot.tree.command(name="consultar_logs",description="Consulta saldo de qualquer membro.")
@admin()
async def consultar_logs(i,membro:discord.Member): await i.response.send_message(view=panel_view("💰 CONSULTA DE SALDO",f"**Membro:** {membro.mention}\n\n# {balance(membro.id):,} LOGS",0x2ECC71),ephemeral=True)
@bot.tree.command(name="registros_bot",description="Consulta auditoria de saldos, cadastros e transferências.")
@admin()
@app_commands.choices(tipo=[
    app_commands.Choice(name="Tudo",value="todos"),
    app_commands.Choice(name="Alterações de saldo",value="saldos"),
    app_commands.Choice(name="Cadastros aceitos/recusados",value="cadastros"),
    app_commands.Choice(name="Transferências aceitas/recusadas",value="transferencias")
])
async def registros_bot(i:discord.Interaction,tipo:app_commands.Choice[str],limite:app_commands.Range[int,1,20]=15):
    await i.response.defer(ephemeral=True)
    eventos=[]
    def data_local(valor):
        try: return datetime.fromisoformat(valor.replace("Z","+00:00")).astimezone(SAO_PAULO).strftime("%d/%m/%Y %H:%M")
        except Exception: return valor or "Data indisponível"
    try:
        with db() as c:
            if tipo.value in ("todos","saldos"):
                rows=c.execute("SELECT user_id,amount,balance_after,kind,reason,actor,created FROM movements ORDER BY id DESC LIMIT 100").fetchall()
                for r in rows:
                    acao="adicionou" if r["amount"]>0 else "removeu"
                    eventos.append((r["created"],f"💰 **ALTERAÇÃO DE SALDO**\n**Responsável:** <@{r['actor']}>\n**Membro:** <@{r['user_id']}>\n**Ação:** {acao} **{abs(r['amount']):,} LOGS** • Saldo final: **{r['balance_after']:,} LOGS**\n**Motivo:** {r['reason']}"))
            if tipo.value in ("todos","cadastros"):
                for tabela,nome in (("registrations","VÍDEO"),("live_registrations","LIVE")):
                    rows=c.execute(f"SELECT id,user_id,status,reviewer,reason,reviewed,created,logs FROM {tabela} WHERE status IN ('APROVADO','REPROVADO') ORDER BY reviewed DESC LIMIT 100").fetchall()
                    for r in rows:
                        aprovado=r["status"]=="APROVADO"
                        emoji="✅" if aprovado else "❌"
                        eventos.append((r["reviewed"] or r["created"],f"{emoji} **CADASTRO {nome} {'APROVADO' if aprovado else 'REPROVADO'} • #{r['id']}**\n**Membro:** <@{r['user_id']}>\n**Responsável pela decisão:** <@{r['reviewer']}>\n**LOGS:** {r['logs']:,}\n**Motivo:** {r['reason'] or 'Não informado'}"))
            if tipo.value in ("todos","transferencias"):
                rows=c.execute("SELECT id,sender_id,receiver_id,amount,reason,status,reviewer_id,created,reviewed FROM log_transfers WHERE status IN ('APROVADA','REPROVADA') ORDER BY COALESCE(reviewed,created) DESC LIMIT 100").fetchall()
                for r in rows:
                    aprovado=r["status"]=="APROVADA"
                    emoji="✅" if aprovado else "❌"
                    eventos.append((r["reviewed"] or r["created"],f"{emoji} **TRANSFERÊNCIA {'ACEITA' if aprovado else 'RECUSADA'} • #{r['id']}**\n**De:** <@{r['sender_id']}> → **Para:** <@{r['receiver_id']}>\n**Quantidade:** {r['amount']:,} LOGS\n**Responsável pela decisão:** <@{r['reviewer_id'] or 0}>\n**Motivo:** {r['reason']}"))
        eventos.sort(key=lambda item:item[0] or "",reverse=True)
        eventos=eventos[:limite]
        if not eventos:
            texto="Não encontrei registros concluídos nessa categoria."
        else:
            partes=[]
            for data,detalhe in eventos:
                partes.append(f"{detalhe}\n-# 🕒 {data_local(data)}")
            texto="\n\n──────────────\n\n".join(partes)
            if len(texto)>3900: texto=texto[:3850]+"\n… resultados restantes omitidos. Reduza o limite para visualizar melhor."
        titulos={"todos":"📚 AUDITORIA GERAL DO BOT","saldos":"💰 HISTÓRICO DE ALTERAÇÕES DE SALDO","cadastros":"📋 CADASTROS ACEITOS E RECUSADOS","transferencias":"🔁 TRANSFERÊNCIAS ACEITAS E RECUSADAS"}
        await i.followup.send(view=panel_view(titulos[tipo.value],f"**Eventos mais recentes:** {len(eventos)}\n\n{texto}",0x5865F2),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
    except sqlite3.Error:
        log.exception("Falha ao consultar auditoria geral.")
        await i.followup.send(view=panel_view("❌ ERRO NA CONSULTA","Não foi possível consultar os registros do banco de dados.",0xE74C3C),ephemeral=True)

@bot.tree.command(name="registros_editar_saldo",description="Mostra quem editou saldos, valores, motivos e saldos finais.")
@logs_staff()
async def registros_editar_saldo(i:discord.Interaction,limite:app_commands.Range[int,1,20]=15,membro:discord.Member|None=None):
    with db() as c:
        if membro:
            rows=c.execute("SELECT user_id,amount,balance_after,kind,reason,actor,created FROM movements WHERE user_id=? AND kind IN ('SALDO_ADICIONADO','SALDO_REMOVIDO','SALDO_DEFINIDO','DESCONTO') ORDER BY id DESC LIMIT ?",(membro.id,limite)).fetchall()
        else:
            rows=c.execute("SELECT user_id,amount,balance_after,kind,reason,actor,created FROM movements WHERE kind IN ('SALDO_ADICIONADO','SALDO_REMOVIDO','SALDO_DEFINIDO','DESCONTO') ORDER BY id DESC LIMIT ?",(limite,)).fetchall()
    if not rows:
        return await i.response.send_message(view=panel_view("📭 NENHUMA EDIÇÃO ENCONTRADA","Não há alterações de saldo registradas para esse filtro.",0xE67E22),ephemeral=True)
    linhas=[]
    for r in rows:
        try: data=datetime.fromisoformat(r["created"].replace("Z","+00:00")).astimezone(SAO_PAULO).strftime("%d/%m/%Y às %H:%M")
        except Exception: data=r["created"] or "Data indisponível"
        acao={"SALDO_ADICIONADO":"Adicionou LOGS","SALDO_REMOVIDO":"Removeu LOGS","SALDO_DEFINIDO":"Definiu o saldo","DESCONTO":"Descontou LOGS"}.get(r["kind"],r["kind"])
        linhas.append(f"### 💰 {acao}\n**Responsável:** <@{r['actor']}>\n**Membro afetado:** <@{r['user_id']}>\n**Alteração:** {r['amount']:+,} LOGS\n**Saldo após a edição:** {r['balance_after']:,} LOGS\n**Motivo:** {r['reason'] or 'Não informado'}\n-# 🕒 {data}")
    conteudo="\n\n──────────────\n\n".join(linhas)
    if len(conteudo)>3800: conteudo=conteudo[:3700]+"\n… conteúdo reduzido. Diminua o limite para ver menos registros."
    titulo="🧾 REGISTROS DE EDIÇÃO DE SALDO"
    if membro: titulo+=f" • {discord.utils.escape_markdown(membro.display_name)}"
    await i.response.send_message(view=panel_view(titulo,f"**Edições encontradas:** {len(rows)}\n\n{conteudo}",0x5865F2),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

@bot.tree.command(name="historico_logs",description="Consulta as últimas movimentações.")
@admin()
async def historico_logs(i):
    with db() as c: rows=c.execute("SELECT user_id,amount,balance_after,kind,actor FROM movements ORDER BY id DESC LIMIT 20").fetchall()
    body="\n\n".join(f"**<@{r['user_id']}>** • {r['amount']:+,} → **{r['balance_after']:,} LOGS**\n-# {r['kind']} • Responsável: <@{r['actor']}>" for r in rows) or "Sem movimentações."
    await i.response.send_message(view=panel_view("🧾 HISTÓRICO DE LOGS",body,0x5865F2),ephemeral=True)
@bot.tree.command(name="analisar_logs",description="Analisa dados e alertas de um cadastro.")
@admin()
async def analisar_logs(i,cadastro_id:app_commands.Range[int,1,2147483647]):
    with db() as c: r=c.execute("SELECT * FROM registrations WHERE id=?",(cadastro_id,)).fetchone()
    if not r: return await i.response.send_message("Cadastro não encontrado.",ephemeral=True)
    flags=json.loads(r["flags"])
    media_type=(r["proof_type"] or "").lower()
    image_ext=bool(r["proof_url"] and r["proof_url"].split("?",1)[0].lower().endswith((".png",".jpg",".jpeg",".gif",".webp")))
    is_image=bool(r["proof_url"] and (media_type.startswith("image/") or image_ext))
    items=[
        discord.ui.TextDisplay(f"# 🔎 Análise do cadastro #{cadastro_id}\n**Membro:** <@{r['user_id']}>\n**Roblox:** {r['roblox']}\n**Conta social:** {r['account']}"),
        discord.ui.Separator(),
        discord.ui.TextDisplay(f"### 📊 Estatísticas\n👁️ Views: **{r['views']:,}**\n❤️ Curtidas: **{r['likes']:,}**\n👥 Seguidores: **{r['followers']:,}**"),
        discord.ui.TextDisplay(f"### 💰 Resultado\n**{r['logs']} LOGS** • **Status:** {r['status']}"),
        discord.ui.Separator(),
        discord.ui.TextDisplay("### 🛡️ Alertas\n"+("\n".join(f"• {flag}" for flag in flags) if flags else "✅ Nenhum alerta automático; confira visualmente."))
    ]
    if is_image: items.append(discord.ui.MediaGallery(discord.MediaGalleryItem(r["proof_url"],description="Comprovante enviado")))
    if r["proof_url"] and not is_image:
        items.extend([discord.ui.Separator(),discord.ui.ActionRow(discord.ui.Button(label="Abrir comprovante",style=discord.ButtonStyle.link,url=r["proof_url"],emoji="📎"))])
    items.append(discord.ui.TextDisplay("-# Sistema de LOGS • Análise administrativa"))
    layout=discord.ui.LayoutView(timeout=None)
    layout.add_item(discord.ui.Container(*items,accent_colour=0x9167FF))
    await i.response.send_message(view=layout,ephemeral=True)
@bot.tree.command(name="aprovar_logs",description="Aprova cadastro e credita a carteira.")
@logs_staff()
async def aprovar_logs(i,cadastro_id:app_commands.Range[int,1,2147483647],motivo:app_commands.Range[str,3,500]):
    ok,msg,uid,logs=approve(cadastro_id,i.user.id,motivo); await i.response.send_message(msg,ephemeral=True)
    if ok:
        await update_registration_notice("video",cadastro_id,"APROVADO",motivo,i.user.id)
        await notify_member(bot,cadastro_id,True,motivo,logs)
        await audit(i.guild,f"✅ {i.user.mention} aprovou cadastro #{cadastro_id}. Motivo: {motivo}")
        await atualizar_ranking_do_registro(cadastro_id)
@bot.tree.command(name="reprovar_logs",description="Reprova cadastro com motivo.")
@logs_staff()
async def reprovar_logs(i,cadastro_id:app_commands.Range[int,1,2147483647],motivo:app_commands.Range[str,3,500]):
    ok,msg,uid,logs=reject(cadastro_id,i.user.id,motivo); await i.response.send_message(msg,ephemeral=True)
    if ok:
        await update_registration_notice("video",cadastro_id,"REPROVADO",motivo,i.user.id)
        await notify_member(bot,cadastro_id,False,motivo,logs)
        await audit(i.guild,f"❌ {i.user.mention} reprovou cadastro #{cadastro_id}: {motivo}")
        await atualizar_ranking_do_registro(cadastro_id)
if not TOKEN: raise RuntimeError("Configure DISCORD_TOKEN nas variáveis de ambiente.")
bot.run(TOKEN)
