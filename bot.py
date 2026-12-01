"""
Bot de Telegram para vender acesso a um canal VIP com pagamento em SOL ou USDT (Solana).

- Aceita SOL, USDT (rede Solana) e BTC (on-chain).
- O usuário escolhe um plano e a moeda.
- MODO PRIVADO (padrão, sem CHANNEL_ID): o VIP acontece no privado do bot.
  Tudo que o ADMIN mandar pro bot (texto, foto, print, áudio) é repassado
  para todos os assinantes ativos.
- MODO GRUPO (com CHANNEL_ID): quem paga recebe link de convite do grupo/canal.
- O bot gera um VALOR ÚNICO (ex.: 0.100347 SOL) para identificar o pagamento.
- Um loop verifica a carteira na blockchain e, quando o valor exato chega,
  libera o acesso com um link de convite de uso único.
- Assinaturas vencidas são removidas automaticamente do canal.

O servidor só precisa do ENDEREÇO PÚBLICO da carteira. Nunca coloque a chave privada aqui.
"""
import asyncio
import logging
import os
import random
import sqlite3
import time
from datetime import datetime

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder


# ---------------------------------------------------------------- config ----
def load_env(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

BOT_TOKEN = os.environ["BOT_TOKEN"]
# Endereços PÚBLICOS da carteira Phantom (podem ser trocados por variável de ambiente)
WALLET = os.environ.get("WALLET_ADDRESS", "3XWzvs9n7B6T6pu3D7QvEaodNz4e12Ykki9CuVTy2Uj7")      # Solana (SOL e USDT)
BTC_ADDRESS = os.environ.get("BTC_ADDRESS", "bc1qufd5cma40lm0zg5fsaccy6d2s2duu7gfg68srk").strip()
EVM_ADDRESS = os.environ.get("EVM_ADDRESS", "0x5705f1ace3b0ab3bfc3eeb094ff1995c951f2a31").strip()  # Ethereum e Polygon
BTC_API = os.environ.get("BTC_API", "https://mempool.space/api")
CHANNEL_ID = int(os.environ["CHANNEL_ID"]) if os.environ.get("CHANNEL_ID") else None  # vazio = modo privado
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))     # seu user id no Telegram
RPC_URL = os.environ.get("RPC_URL", "https://api.mainnet-beta.solana.com")
SUPPORT = os.environ.get("SUPPORT_USERNAME", "")    # ex.: @seuusuario
PUBLIC_CHANNEL = os.environ.get("PUBLIC_CHANNEL_URL", "")
DB_PATH = os.environ.get("DB_PATH", "bot.db")

USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYb"
ORDER_TTL = 30 * 60        # pedido SOL/USDT expira em 30 min
BTC_ORDER_TTL = 3 * 3600   # pedido BTC expira em 3 h (confirmação é mais lenta)
SCAN_EVERY = 20            # segundos entre verificações na blockchain
EXPIRY_EVERY = 10 * 60     # segundos entre limpezas de assinaturas vencidas

# Planos em dólar. O valor em SOL/BTC/ETH/POL é calculado pela cotação na hora do pedido.
PLANS = {
    "day":   {"name": "💧 1 Dia",     "days": 1,  "usd": 10},
    "week":  {"name": "🔥 1 Semana",  "days": 7,  "usd": 30},
    "month": {"name": "💎 1 Mês",     "days": 30, "usd": 75},
}

# Formas de pagamento, na ordem em que aparecem (Solana no topo, Bitcoin logo abaixo).
# auto=True: o bot confirma sozinho na blockchain. auto=False: você confere e libera com /grant.
PAYMENTS = {
    "SOL":  {"label": "◎ Solana (SOL)",             "rede": "Solana",                        "auto": True},
    "BTC":  {"label": "₿ Bitcoin (BTC)",             "rede": "Bitcoin on-chain (<b>não</b> use Lightning)", "auto": True},
    "USDT": {"label": "💵 USDT (rede Solana)",       "rede": "USDT na rede <b>Solana</b> (SPL)", "auto": True},
    "ETH":  {"label": "⟠ Ethereum (ETH)",            "rede": "Ethereum (ERC-20 / mainnet)",    "auto": False},
    "POL":  {"label": "🟣 Polygon (POL)",            "rede": "Polygon (POL nativo)",           "auto": False},
}
# casas decimais usadas para guardar/mostrar o valor
DECIMALS = {"SOL": 9, "USDT": 6, "BTC": 8, "ETH": 8, "POL": 4}
COINGECKO_IDS = {"SOL": "solana", "BTC": "bitcoin", "ETH": "ethereum", "POL": "polygon-ecosystem-token"}
PRICE_API = "https://api.coingecko.com/api/v3/simple/price"

WELCOME = (
    "🪖 <b>Bem-vindo às Trincheiras VIP!</b>\n\n"
    "Calls de memecoins em tempo real"
    + (", direto aqui no privado do bot." if CHANNEL_ID is None else ".")
    + "\n\nPagamento em Solana, Bitcoin, USDT, Ethereum ou Polygon.\n"
    "Toque em <b>Comprar VIP</b> para começar 👇"
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("vipbot")


# -------------------------------------------------------------- database ----
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    plan TEXT NOT NULL,
    currency TEXT NOT NULL,
    amount_units INTEGER NOT NULL,      -- lamports (SOL) ou micro-USDT
    created_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | paid | expired | cancelled
    signature TEXT
);
CREATE TABLE IF NOT EXISTS subs (
    user_id INTEGER PRIMARY KEY,
    plan TEXT NOT NULL,
    expires_at INTEGER,                 -- NULL = vitalício
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS used_sigs (signature TEXT PRIMARY KEY);
""")
db.commit()


def fmt_units(units: int, currency: str) -> str:
    d = DECIMALS[currency]
    s = f"{units / 10**d:.{d}f}".rstrip("0").rstrip(".")
    return s


_price_cache: dict = {"t": 0, "p": {}}


async def usd_prices() -> dict:
    """Cotação em dólar (cache de 2 min)."""
    if time.time() - _price_cache["t"] < 120 and _price_cache["p"]:
        return _price_cache["p"]
    params = {"ids": ",".join(COINGECKO_IDS.values()), "vs_currencies": "usd"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
        async with s.get(PRICE_API, params=params) as r:
            data = await r.json(content_type=None)
    prices = {cur: float(data[cid]["usd"]) for cur, cid in COINGECKO_IDS.items() if cid in data}
    if prices:
        _price_cache.update(t=time.time(), p=prices)
    return _price_cache["p"]


# arredondamento do preço base (em unidades) e da "assinatura" de centavos aleatórios
ROUND_BASE = {"SOL": 10**5, "USDT": 10**6, "BTC": 10**3, "ETH": 10**3, "POL": 10**2}
UNIQUE_STEP = {"SOL": (1_000, 99), "USDT": (100, 99), "BTC": (1, 999), "ETH": (1, 999), "POL": (1, 99)}


def unique_amount(base_units: int, currency: str) -> int:
    """Preço base + centavos aleatórios, sem repetir pedidos pendentes."""
    rb = ROUND_BASE[currency]
    base = max(rb, (base_units // rb) * rb)
    step, maxn = UNIQUE_STEP[currency]
    taken = {r["amount_units"] for r in db.execute(
        "SELECT amount_units FROM orders WHERE status IN ('pending','review') AND currency=?", (currency,))}
    for _ in range(200):
        amt = base + random.randint(1, maxn) * step
        if amt not in taken:
            return amt
    raise RuntimeError("Sem valores únicos disponíveis, tente mais tarde")


# ------------------------------------------------------ payment matching ----
def expire_orders():
    now = int(time.time())
    db.execute("UPDATE orders SET status='expired' WHERE status='pending' AND ("
               "(currency='BTC' AND created_at<?) OR (currency!='BTC' AND created_at<?))",
               (now - BTC_ORDER_TTL, now - ORDER_TTL))
    db.commit()


async def match_payment(currency, units, txid, tx_time, on_paid) -> bool:
    """Liga um pagamento recebido ao pedido pendente com o mesmo valor exato."""
    if db.execute("SELECT 1 FROM used_sigs WHERE signature=?", (txid,)).fetchone():
        return False
    order = db.execute(
        "SELECT * FROM orders WHERE status='pending' AND currency=? "
        "AND amount_units=? AND created_at<=? ORDER BY id LIMIT 1",
        (currency, units, tx_time + 60)).fetchone()
    if not order:
        return False
    db.execute("UPDATE orders SET status='paid', signature=? WHERE id=?", (txid, order["id"]))
    db.execute("INSERT OR IGNORE INTO used_sigs VALUES (?)", (txid,))
    db.commit()
    log.info("Pagamento confirmado: pedido %s tx %s", order["id"], txid)
    await on_paid(order, txid)
    return True


# ------------------------------------------------------------- bitcoin ----
class Bitcoin:
    """Verifica pagamentos BTC pela API pública do mempool.space (só transações confirmadas)."""

    def __init__(self):
        self.session: aiohttp.ClientSession | None = None
        self.seen: set[str] = set()

    async def scan(self, on_paid):
        if not BTC_ADDRESS:
            return
        if not db.execute("SELECT 1 FROM orders WHERE status='pending' AND currency='BTC'").fetchone():
            return
        if self.session is None:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        async with self.session.get(f"{BTC_API}/address/{BTC_ADDRESS}/txs") as r:
            txs = await r.json(content_type=None)
        for tx in txs:
            txid = tx["txid"]
            if txid in self.seen or not tx.get("status", {}).get("confirmed"):
                continue  # espera 1 confirmação
            self.seen.add(txid)
            received = sum(v.get("value", 0) for v in tx.get("vout", [])
                           if v.get("scriptpubkey_address") == BTC_ADDRESS)
            if received > 0:
                await match_payment("BTC", received, txid,
                                    tx["status"].get("block_time") or int(time.time()), on_paid)


btc = Bitcoin()


async def scan_all(on_paid):
    expire_orders()
    for chain in (sol, btc):
        try:
            await chain.scan(on_paid)
        except Exception as e:
            log.warning("scan %s falhou: %s", type(chain).__name__, e)


# ------------------------------------------------------------ solana rpc ----
class Solana:
    def __init__(self):
        self.session: aiohttp.ClientSession | None = None
        self.usdt_account: str | None = None
        self.seen: set[str] = set()
        self.lock = asyncio.Lock()

    async def rpc(self, method, params):
        if self.session is None:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        async with self.session.post(RPC_URL, json=body) as r:
            data = await r.json(content_type=None)
        if "error" in data:
            raise RuntimeError(data["error"])
        return data["result"]

    async def resolve_usdt_account(self):
        """Conta de token USDT da carteira (só existe depois do primeiro recebimento)."""
        res = await self.rpc("getTokenAccountsByOwner",
                             [WALLET, {"mint": USDT_MINT}, {"encoding": "jsonParsed"}])
        if res["value"]:
            self.usdt_account = res["value"][0]["pubkey"]

    async def incoming(self, tx) -> list[tuple[str, int]]:
        """Retorna [(moeda, unidades_recebidas)] que a carteira recebeu nessa transação."""
        out = []
        meta = tx.get("meta") or {}
        if meta.get("err"):
            return out
        keys = [k["pubkey"] if isinstance(k, dict) else k
                for k in tx["transaction"]["message"]["accountKeys"]]
        if WALLET in keys:
            i = keys.index(WALLET)
            delta = meta["postBalances"][i] - meta["preBalances"][i]
            if delta > 0:
                out.append(("SOL", delta))
        pre = {b["accountIndex"]: int(b["uiTokenAmount"]["amount"])
               for b in meta.get("preTokenBalances") or []
               if b.get("owner") == WALLET and b.get("mint") == USDT_MINT}
        for b in meta.get("postTokenBalances") or []:
            if b.get("owner") == WALLET and b.get("mint") == USDT_MINT:
                delta = int(b["uiTokenAmount"]["amount"]) - pre.get(b["accountIndex"], 0)
                if delta > 0:
                    out.append(("USDT", delta))
        return out

    async def scan(self, on_paid):
        async with self.lock:
            now = int(time.time())
            pending = db.execute("SELECT * FROM orders WHERE status='pending' "
                                 "AND currency IN ('SOL','USDT')").fetchall()
            if not pending:
                return
            oldest = min(o["created_at"] for o in pending) - 120

            if self.usdt_account is None and any(o["currency"] == "USDT" for o in pending):
                await self.resolve_usdt_account()
            addrs = [WALLET] + ([self.usdt_account] if self.usdt_account else [])

            for addr in addrs:
                sigs = await self.rpc("getSignaturesForAddress",
                                      [addr, {"limit": 40, "commitment": "confirmed"}])
                for s in sigs:
                    sig = s["signature"]
                    if s.get("err") or sig in self.seen:
                        continue
                    if (s.get("blockTime") or now) < oldest:
                        continue
                    if db.execute("SELECT 1 FROM used_sigs WHERE signature=?", (sig,)).fetchone():
                        self.seen.add(sig)
                        continue
                    tx = await self.rpc("getTransaction", [sig, {
                        "encoding": "jsonParsed", "commitment": "confirmed",
                        "maxSupportedTransactionVersion": 0}])
                    if not tx:
                        continue  # ainda não disponível, tenta de novo depois
                    self.seen.add(sig)
                    for currency, units in await self.incoming(tx):
                        if await match_payment(currency, units, sig,
                                               tx.get("blockTime") or now, on_paid):
                            break


sol = Solana()
bot = Bot(BOT_TOKEN)
dp = Dispatcher()


# ------------------------------------------------------------- keyboards ----
def main_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="💎 Comprar VIP", callback_data="buy")
    kb.button(text="📊 Meu status", callback_data="status")
    if SUPPORT:
        kb.button(text="📩 Suporte", url=f"https://t.me/{SUPPORT.lstrip('@')}")
    if PUBLIC_CHANNEL:
        kb.button(text="🌐 Grupo público", url=PUBLIC_CHANNEL)
    kb.adjust(1)
    return kb.as_markup()


def plans_kb():
    kb = InlineKeyboardBuilder()
    for key, p in PLANS.items():
        kb.button(text=f"{p['name']} — ${p['usd']}", callback_data=f"plan:{key}")
    kb.button(text="⬅️ Voltar", callback_data="home")
    kb.adjust(1)
    return kb.as_markup()


def address_for(cur):
    return {"SOL": WALLET, "USDT": WALLET, "BTC": BTC_ADDRESS, "ETH": EVM_ADDRESS, "POL": EVM_ADDRESS}[cur]


def currency_kb(plan_key):
    kb = InlineKeyboardBuilder()
    for cur, info in PAYMENTS.items():
        if address_for(cur):
            kb.button(text=info["label"], callback_data=f"pay:{plan_key}:{cur}")
    kb.button(text="⬅️ Voltar", callback_data="buy")
    kb.adjust(1)
    return kb.as_markup()


def order_kb(order_id):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Já paguei", callback_data=f"check:{order_id}")
    kb.button(text="❌ Cancelar", callback_data=f"cancel:{order_id}")
    kb.adjust(2)
    return kb.as_markup()


# -------------------------------------------------------------- handlers ----
@dp.message(CommandStart())
async def start(m: Message):
    await m.answer(WELCOME, reply_markup=main_kb(), parse_mode="HTML")


@dp.callback_query(F.data == "home")
async def home(c: CallbackQuery):
    await c.message.edit_text(WELCOME, reply_markup=main_kb(), parse_mode="HTML")
    await c.answer()


@dp.callback_query(F.data == "buy")
async def buy(c: CallbackQuery):
    await c.message.edit_text("💎 <b>Escolha seu plano VIP:</b>", reply_markup=plans_kb(), parse_mode="HTML")
    await c.answer()


@dp.callback_query(F.data.startswith("plan:"))
async def choose_plan(c: CallbackQuery):
    key = c.data.split(":")[1]
    p = PLANS[key]
    await c.message.edit_text(f"<b>{p['name']} — ${p['usd']}</b>\n{p['days']} dia(s) de acesso VIP\n\n"
                              f"Escolha a forma de pagamento:",
                              reply_markup=currency_kb(key), parse_mode="HTML")
    await c.answer()


@dp.callback_query(F.data.startswith("pay:"))
async def create_order(c: CallbackQuery):
    _, key, cur = c.data.split(":")
    usd = PLANS[key]["usd"]
    d = DECIMALS[cur]
    if cur == "USDT":
        base_units = usd * 10**d
    else:
        try:
            price = (await usd_prices())[cur]
        except Exception as e:
            log.warning("cotação falhou: %s", e)
            return await c.answer("Não consegui pegar a cotação agora. Tente de novo em alguns segundos.",
                                  show_alert=True)
        base_units = int(usd / price * 10**d)
    db.execute("UPDATE orders SET status='cancelled' WHERE user_id=? AND status='pending'",
               (c.from_user.id,))
    amt = unique_amount(base_units, cur)
    cur_id = db.execute(
        "INSERT INTO orders (user_id, plan, currency, amount_units, created_at) VALUES (?,?,?,?,?)",
        (c.from_user.id, key, cur, amt, int(time.time()))).lastrowid
    db.commit()
    rede = PAYMENTS[cur]["rede"]
    addr = address_for(cur)
    ttl = BTC_ORDER_TTL if cur == "BTC" else ORDER_TTL
    extra = "\n🕐 Pagamentos em BTC liberam após 1 confirmação (normalmente 10–30 min)." if cur == "BTC" else ""
    fim = ("O acesso é liberado automaticamente após a confirmação."
           if PAYMENTS[cur]["auto"] else
           "Depois de enviar, toque em <b>✅ Já paguei</b>. A confirmação é manual e pode levar alguns minutos.")
    text = (
        f"💳 <b>Pagamento — {PLANS[key]['name']} (${PLANS[key]['usd']})</b>\n\n"
        f"Envie <b>exatamente</b>:\n<code>{fmt_units(amt, cur)}</code> {cur}\n\n"
        f"Rede: {rede}\n"
        f"Endereço (toque para copiar):\n<code>{addr}</code>\n\n"
        f"⚠️ O valor precisa ser exato (com os centavos) — é assim que identificamos seu pagamento.\n"
        f"Se a corretora descontar taxa do valor enviado, ajuste para chegar o valor exato.\n"
        f"⏳ Este pedido vale por {ttl // 60} minutos.{extra}\n\n{fim}"
    )
    await c.message.edit_text(text, reply_markup=order_kb(cur_id), parse_mode="HTML")
    await c.answer()


@dp.callback_query(F.data.startswith("check:"))
async def check(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    o = db.execute("SELECT * FROM orders WHERE id=? AND user_id=?", (oid, c.from_user.id)).fetchone()
    if o and o["status"] == "pending" and not PAYMENTS[o["currency"]]["auto"]:
        # Ethereum / Polygon: conferência manual pelo admin
        db.execute("UPDATE orders SET status='review' WHERE id=?", (oid,))
        db.commit()
        explorer = {"ETH": "https://etherscan.io/address/", "POL": "https://polygonscan.com/address/"}[o["currency"]]
        u = c.from_user
        if ADMIN_ID:
            await bot.send_message(
                ADMIN_ID,
                f"🔔 Conferir pagamento manual\n"
                f"Usuário: {u.full_name} (@{u.username or '-'}) — id {u.id}\n"
                f"Plano: {PLANS[o['plan']]['name']} — valor esperado: {fmt_units(o['amount_units'], o['currency'])} "
                f"{o['currency']}\n{explorer}{EVM_ADDRESS}\n\n"
                f"Se chegou, libere com:\n/grant {u.id} {o['plan']}")
        return await c.answer("📨 Recebido! Vamos conferir seu pagamento e liberar o VIP em breve.",
                              show_alert=True)
    await scan_all(on_paid)
    o = db.execute("SELECT status FROM orders WHERE id=? AND user_id=?",
                   (oid, c.from_user.id)).fetchone()
    msg = {
        "review": "📨 Seu pagamento está em conferência. Você será avisado aqui.",
        "paid": "✅ Pagamento confirmado! Seu VIP está ativo.",
        "expired": "⌛ Pedido expirado. Crie um novo pelo /start.",
        "cancelled": "Pedido cancelado.",
    }.get(o["status"] if o else "", "🔎 Ainda não encontrei o pagamento. Pode levar até 1 minuto — tente de novo.")
    await c.answer(msg, show_alert=True)


@dp.callback_query(F.data.startswith("cancel:"))
async def cancel(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    db.execute("UPDATE orders SET status='cancelled' WHERE id=? AND user_id=? AND status='pending'",
               (oid, c.from_user.id))
    db.commit()
    await c.message.edit_text(WELCOME, reply_markup=main_kb(), parse_mode="HTML")
    await c.answer("Pedido cancelado")


@dp.callback_query(F.data == "status")
async def status(c: CallbackQuery):
    s = db.execute("SELECT * FROM subs WHERE user_id=? AND active=1", (c.from_user.id,)).fetchone()
    if not s:
        txt = "Você não tem assinatura ativa."
    elif s["expires_at"] is None:
        txt = f"Plano {PLANS[s['plan']]['name']}: vitalício ✅"
    else:
        txt = (f"Plano {PLANS[s['plan']]['name']}\nVence em "
               f"{datetime.fromtimestamp(s['expires_at']).strftime('%d/%m/%Y %H:%M')}")
    await c.answer(txt, show_alert=True)


@dp.message(Command("grant"))
async def grant(m: Message):
    """Admin: /grant <user_id> <plano>  — libera acesso manualmente."""
    if m.from_user.id != ADMIN_ID:
        return
    try:
        _, uid, key = m.text.split()
        await activate(int(uid), key)
        db.execute("UPDATE orders SET status='paid' WHERE user_id=? AND status='review'", (int(uid),))
        db.commit()
        await m.answer("Acesso liberado ✅")
    except Exception as e:
        await m.answer(f"Uso: /grant <user_id> <{'|'.join(PLANS)}>\nErro: {e}")


@dp.message(Command("teste"))
async def teste(m: Message):
    """Admin: /teste — mostra quantos receberiam um post agora."""
    if m.from_user.id != ADMIN_ID:
        return
    await m.answer(f"Assinantes ativos que recebem seus posts: {len(active_subscribers())}")


@dp.message(Command("stats"))
async def stats(m: Message):
    if m.from_user.id != ADMIN_ID:
        return
    active = db.execute("SELECT COUNT(*) FROM subs WHERE active=1").fetchone()[0]
    lines = [f"Assinantes ativos: {active}"]
    for cur in DECIMALS:
        tot = db.execute("SELECT COALESCE(SUM(amount_units),0) FROM orders WHERE status='paid' AND currency=?",
                         (cur,)).fetchone()[0]
        lines.append(f"Recebido em {cur}: {fmt_units(tot, cur) or '0'}")
    await m.answer("\n".join(lines))


def active_subscribers():
    now = int(time.time())
    return [r["user_id"] for r in db.execute(
        "SELECT user_id FROM subs WHERE active=1 AND (expires_at IS NULL OR expires_at>?)", (now,))]


@dp.message(F.from_user.id == ADMIN_ID, F.chat.type == "private")
async def broadcast(m: Message):
    """Admin manda qualquer mensagem pro bot -> vai para todos os assinantes ativos."""
    if m.text and m.text.startswith("/"):
        return await m.answer("Comandos: /stats, /grant <user_id> <plano>, /teste\n"
                              "Qualquer outra mensagem que você mandar aqui vai para os assinantes VIP.")
    users = [u for u in active_subscribers() if u != ADMIN_ID]
    ok = fail = 0
    for uid in users:
        try:
            await bot.copy_message(uid, m.chat.id, m.message_id)
            ok += 1
        except Exception:
            fail += 1  # usuário bloqueou o bot, etc.
        await asyncio.sleep(0.05)  # respeita o limite do Telegram
    await m.reply(f"📤 Enviado para {ok} assinante(s)" + (f" • {fail} falharam" if fail else ""))


# ------------------------------------------------------- access control ----
async def activate(user_id: int, plan_key: str):
    days = PLANS[plan_key]["days"]
    now = int(time.time())
    cur = db.execute("SELECT * FROM subs WHERE user_id=?", (user_id,)).fetchone()
    if days is None or (cur and cur["active"] and cur["expires_at"] is None):
        expires = None
    else:
        start_at = max(now, cur["expires_at"]) if cur and cur["active"] and cur["expires_at"] else now
        expires = start_at + days * 86400
    db.execute("INSERT INTO subs (user_id, plan, expires_at, active) VALUES (?,?,?,1) "
               "ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan, expires_at=excluded.expires_at, active=1",
               (user_id, plan_key, expires))
    db.commit()
    venc = "vitalício" if expires is None else datetime.fromtimestamp(expires).strftime("%d/%m/%Y %H:%M")
    if CHANNEL_ID is None:
        await bot.send_message(user_id,
                               f"🎉 <b>Acesso VIP liberado!</b>\n\nA partir de agora os calls chegam "
                               f"aqui mesmo, neste chat. Deixe as notificações do bot ativadas 🔔\n\n"
                               f"Validade: {venc}", parse_mode="HTML")
        return
    link = await bot.create_chat_invite_link(CHANNEL_ID, member_limit=1, expire_date=now + 3600)
    await bot.send_message(user_id,
                           f"🎉 <b>Acesso liberado!</b>\n\nEntre pelo link (uso único, vale 1h):\n"
                           f"{link.invite_link}\n\nValidade: {venc}", parse_mode="HTML")


async def on_paid(order, sig):
    await activate(order["user_id"], order["plan"])
    if ADMIN_ID:
        await bot.send_message(
            ADMIN_ID,
            f"💰 Novo pagamento: {fmt_units(order['amount_units'], order['currency'])} "
            f"{order['currency']} — {PLANS[order['plan']]['name']} — user {order['user_id']}\n"
            + (f"https://mempool.space/tx/{sig}" if order["currency"] == "BTC"
               else f"https://solscan.io/tx/{sig}"))


async def scan_loop():
    while True:
        await scan_all(on_paid)
        await asyncio.sleep(SCAN_EVERY)


async def expiry_loop():
    while True:
        now = int(time.time())
        for s in db.execute("SELECT * FROM subs WHERE active=1 AND expires_at IS NOT NULL AND expires_at<?",
                            (now,)).fetchall():
            if CHANNEL_ID is not None:
                try:
                    await bot.ban_chat_member(CHANNEL_ID, s["user_id"])
                    await bot.unban_chat_member(CHANNEL_ID, s["user_id"], only_if_banned=True)
                except Exception as e:
                    log.warning("não consegui remover %s: %s", s["user_id"], e)
            db.execute("UPDATE subs SET active=0 WHERE user_id=?", (s["user_id"],))
            db.commit()
            try:
                await bot.send_message(s["user_id"], "⌛ Sua assinatura VIP venceu. Use /start para renovar.")
            except Exception:
                pass
        await asyncio.sleep(EXPIRY_EVERY)


async def main():
    asyncio.create_task(scan_loop())
    asyncio.create_task(expiry_loop())
    log.info("Bot rodando. Carteira: %s", WALLET)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
